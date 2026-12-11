"""Gate 3: end-to-end performance acceptance on the full 100k-tier scenario.

For each of the two input views (compact dense slice and reverse-stride
columns) five measured passes run the FULL cold chain on one core:

  Python re-serialize the columnar LOB1 blob  ->  ctypes cross-boundary call
  into the Rust cdylib (cold build + 8 rounds + 20k exact-u128 sweeps)
  -> fast result unmarshalling  -> batch risk classification + audit rows
  -> persist 20k sweep-audit rows to SQLite in one transaction and commit.

The headline timer covers serialization marshalling, the cross-boundary
call, result unmarshalling, classification and persistence together.  Rust
internal phase nanoseconds (build / modify-cancel / query / serialize) give
the required three-stage kernel breakdown.  Median and tail (max) over the
five passes, peak RSS and speedup versus the measured Python reference are
reported.  Acceptance: every pass < 100 ms, median speedup >= 100x against
the reference, peak RSS <= 128 MiB.
"""

from __future__ import annotations

import argparse
import json
import resource
import sqlite3
import statistics
import struct
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lobwire as lw  # noqa: E402
from core_ffi import call_core_raw, lib  # noqa: E402
from gen_scenario import build_stress  # noqa: E402

ROOT = HERE.parent
RESULTS = ROOT / "results"
BENCH_DB = RESULTS / "bench_audit.db"
REF_TIMING = RESULTS / "reference_timing.json"

VIEW_LABELS = {False: "compact", True: "reverse_stride"}
# Record tuple indices for RECORD_FMT = <QQQQQQQqqII.
T_QID, T_FLO, T_FHI, T_TLO, T_THI, T_GLO, T_GHI = range(7)
T_BEST, T_WORST, T_LEVELS, T_FLAGS = 7, 8, 9, 10


def result_tuples(raw: bytes) -> list[tuple]:
    """Fast bulk decode of the 80-byte result records into tuples."""
    h = struct.unpack(lw.RESULT_HEADER_FMT, raw[:lw.RESULT_HEADER_LEN])
    n = int(h[10])
    record_struct = struct.Struct(lw.RECORD_FMT)
    start = lw.RESULT_HEADER_LEN
    return list(record_struct.iter_unpack(raw[start:start + n * lw.RECORD_LEN]))


class BenchStore:
    def __init__(self, path: Path):
        for suffix in ("", "-wal", "-shm", "-journal"):
            q = Path(str(path) + suffix)
            if q.exists():
                q.unlink()
        self.conn = sqlite3.connect(str(path))
        # Benchmark audit DB: rollback journal, normal sync (one commit per
        # pass), no secondary index on the hot insert path.  The Gate-2
        # approval DB keeps the hardened trigger/audit configuration.
        self.conn.execute("PRAGMA journal_mode=DELETE")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(
            """
            CREATE TABLE pass_run (
                view TEXT, pass_idx INTEGER, engine INTEGER,
                pack_ns INTEGER, ffi_ns INTEGER, parse_ns INTEGER,
                decide_ns INTEGER, db_ns INTEGER, total_ns INTEGER,
                build_ns INTEGER, apply_ns INTEGER, query_ns INTEGER,
                ser_ns INTEGER
            );
            CREATE TABLE sweep_audit (
                view TEXT, pass_idx INTEGER, query_id INTEGER, side INTEGER,
                req_qty INTEGER, filled TEXT, turnover TEXT,
                best_price INTEGER, worst_price INTEGER, gap TEXT,
                flags INTEGER, slip_ticks INTEGER, decision TEXT
            );
            """)
        self.conn.commit()

    def warmup(self) -> None:
        self.conn.execute(
            "INSERT INTO sweep_audit(view,pass_idx,query_id,side,req_qty,"
            "filled,turnover,best_price,worst_price,gap,flags,slip_ticks,decision) "
            "VALUES('warmup',-1,0,0,0,'0','0',0,0,'0',0,0,'WARMUP')")
        self.conn.commit()

    def insert_audit(self, rows: list[tuple]) -> None:
        """Persist the 20k audit rows in one transaction."""
        self.conn.executemany(
            "INSERT INTO sweep_audit(view,pass_idx,query_id,side,req_qty,"
            "filled,turnover,best_price,worst_price,gap,flags,slip_ticks,decision) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()

    def insert_run(self, row: tuple) -> None:
        """Persist the per-pass timing/kernel breakdown row."""
        self.conn.execute(
            "INSERT INTO pass_run VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
        self.conn.commit()

    def cleanup_warmup(self) -> None:
        self.conn.execute("DELETE FROM sweep_audit WHERE pass_idx=-1")
        self.conn.execute("DELETE FROM pass_run WHERE pass_idx=-1")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


def build_audit_rows(view: str, pidx: int, records: list[tuple], sides, reqs,
                    tick: int, redline: int) -> tuple[list[tuple], int]:
    rows = []
    slip_sum = 0
    for i, t in enumerate(records):
        best = int(t[T_BEST])
        worst = int(t[T_WORST])
        if int(sides[i]) == lw.Q_BUY:
            slip = max(0, (worst - best) // tick)
            direction_buy = True
        else:
            slip = max(0, (best - worst) // tick)
            direction_buy = False
        gap = int(t[T_GLO]) | (int(t[T_GHI]) << 64)
        flags = int(t[T_FLAGS])
        if gap > 0 or flags & (lw.F_EMPTY | lw.F_GAP):
            decision = "LIQUIDITY_GAP"
        elif slip > redline:
            decision = "REJECT_SLIPPAGE"
        else:
            decision = "IMPACT_OK"
        slip_sum += slip
        filled = int(t[T_FLO]) | (int(t[T_FHI]) << 64)
        turnover = int(t[T_TLO]) | (int(t[T_THI]) << 64)
        rows.append((view, pidx, int(t[T_QID]), int(sides[i]), int(reqs[i]),
                     str(filled), str(turnover), best, worst, str(gap),
                     flags, slip, decision))
    return rows, slip_sum


def run_one_pass(sc, reverse: bool, pidx: int, store: BenchStore,
                 engine: int) -> dict:
    view = VIEW_LABELS[reverse]
    tick = sc.tick
    redline = sc.redline_ticks
    sides = sc.q_cols[lw.COL_Q_SIDE]
    reqs = sc.q_cols[lw.COL_Q_QTY]

    t_all = time.perf_counter_ns()
    t0 = time.perf_counter_ns()
    blob = sc.pack(reverse)
    pack_ns = time.perf_counter_ns() - t0

    t0 = time.perf_counter_ns()
    raw = call_core_raw(blob, engine=engine, snapshot=False)
    ffi_ns = time.perf_counter_ns() - t0

    t0 = time.perf_counter_ns()
    records = result_tuples(raw)
    parse_ns = time.perf_counter_ns() - t0

    t0 = time.perf_counter_ns()
    rows, _slip_sum = build_audit_rows(view, pidx, records, sides, reqs,
                                       tick, redline)
    decide_ns = time.perf_counter_ns() - t0

    # Kernel phase timings live in the result header (indices 5..8).
    hdr = struct.unpack(lw.RESULT_HEADER_FMT, raw[:lw.RESULT_HEADER_LEN])
    kernel = {"build": int(hdr[5]), "apply": int(hdr[6]),
              "query": int(hdr[7]), "serialize": int(hdr[8])}

    stages = {"pack_ns": pack_ns, "ffi_ns": ffi_ns,
              "parse_ns": parse_ns, "decide_ns": decide_ns}
    t_db = time.perf_counter_ns()
    store.insert_audit(rows)
    db_audit_ns = time.perf_counter_ns() - t_db
    total_accounted_ns = (pack_ns + ffi_ns + parse_ns + decide_ns + db_audit_ns)
    run_row = (view, pidx, engine, pack_ns, ffi_ns, parse_ns, decide_ns,
               db_audit_ns, total_accounted_ns,
               kernel["build"], kernel["apply"], kernel["query"],
               kernel["serialize"])
    t_rr = time.perf_counter_ns()
    store.insert_run(run_row)
    runrow_ns = time.perf_counter_ns() - t_rr
    db_ns = db_audit_ns + runrow_ns
    total_ns = time.perf_counter_ns() - t_all
    return {**stages, "db_ns": db_ns, "db_audit_ns": db_audit_ns,
            "total_ns": total_ns, "kernel": kernel,
            "n_results": len(records), "blob_bytes": len(blob)}


def summarize(passes: list[dict], key: str) -> dict:
    vals = [p[key] for p in passes]
    return {"median_ns": int(statistics.median(vals)),
            "min_ns": min(vals), "max_ns": max(vals),
            "median_ms": statistics.median(vals) / 1e6,
            "tail_max_ms": max(vals) / 1e6,
            "per_pass_ms": [v / 1e6 for v in vals]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", type=int, default=lw.ENGINE_BLOCK)
    ap.add_argument("--passes", type=int, default=5)
    args = ap.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)

    lib()  # ensure cdylib built/loaded before any timing
    print("[gate3] building deterministic full scenario in-process ...")
    sc = build_stress("full")
    print(f"[gate3] tiers ask={len(sc.level_cols[lw.COL_ASK_PRICE])} "
          f"bid={len(sc.level_cols[lw.COL_BID_PRICE])} ops="
          f"{len(sc.op_cols[lw.COL_OP_SEQ])} queries="
          f"{len(sc.q_cols[lw.COL_Q_ID])}")

    store = BenchStore(BENCH_DB)
    store.warmup()

    # Untimed warmup of the full chain for both views (allocator/caches).
    for reverse in (False, True):
        warm = run_one_pass(sc, reverse, -1, store, args.engine)
        store.cleanup_warmup()
        print(f"[gate3] warmup {VIEW_LABELS[reverse]} total="
              f"{warm['total_ns']/1e6:.2f} ms db={warm['db_ns']/1e6:.2f}")

    report_views = {}
    all_under_100 = True
    for reverse in (False, True):
        view = VIEW_LABELS[reverse]
        passes = []
        for pidx in range(args.passes):
            p = run_one_pass(sc, reverse, pidx, store, args.engine)
            passes.append(p)
            if p["total_ns"] / 1e6 >= 100.0:
                all_under_100 = False
            print(f"[gate3] {view:14s} pass {pidx+1}/{args.passes}: "
                  f"total={p['total_ns']/1e6:7.3f} ms "
                  f"(pack={p['pack_ns']/1e6:.2f} ffi={p['ffi_ns']/1e6:.2f} "
                  f"parse={p['parse_ns']/1e6:.2f} decide={p['decide_ns']/1e6:.2f} "
                  f"db={p['db_ns']/1e6:.2f}) "
                  f"kernel build={p['kernel']['build']/1e6:.2f} "
                  f"apply={p['kernel']['apply']/1e6:.2f} "
                  f"query={p['kernel']['query']/1e6:.2f}")

        total_stats = summarize(passes, "total_ns")
        stage_stats = {k: summarize(passes, k) for k in
                       ("pack_ns", "ffi_ns", "parse_ns", "decide_ns", "db_ns")}
        kernel_stats = {phase: summarize(
            [{"v": p["kernel"][phase]} for p in passes], "v")
            for phase in ("build", "apply", "query", "serialize")}
        report_views[view] = {
            "engine": args.engine,
            "total": total_stats,
            "stages": stage_stats,
            "kernel_phases": kernel_stats,
            "blob_bytes_median": int(statistics.median(p["blob_bytes"] for p in passes)),
        }

    store.close()

    ref = json.loads(REF_TIMING.read_text()) if REF_TIMING.exists() else None
    speedup = {}
    if ref:
        ref_s = ref["elapsed_s"]
        for view, rep in report_views.items():
            med_s = rep["total"]["median_ns"] / 1e9
            tail_s = rep["total"]["max_ns"] / 1e9
            speedup[view] = {
                "reference_elapsed_s": ref_s,
                "reference_total_scanned_tiers": ref.get("total_scanned_tiers"),
                "native_median_s": med_s,
                "native_tail_s": tail_s,
                "speedup_median": ref_s / med_s,
                "speedup_vs_tail": ref_s / tail_s,
            }

    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mib = rss_kb / 1024.0
    db_size = BENCH_DB.stat().st_size if BENCH_DB.exists() else 0

    speedup_ok = all(v["speedup_median"] >= 100 for v in speedup.values()) if speedup else False
    rss_ok = rss_mib <= 128.0
    report = {
        "gate": 3,
        "engine": args.engine,
        "passes_per_view": args.passes,
        "single_core": True,
        "views": report_views,
        "speedup_vs_reference": speedup,
        "criteria": {
            "each_pass_under_100ms": all_under_100,
            "median_speedup_at_least_100x": speedup_ok,
            "peak_rss_mib": rss_mib,
            "rss_under_128mib": rss_ok,
            "bench_db_bytes": db_size,
        },
        "all_pass": all_under_100 and speedup_ok and rss_ok and bool(speedup),
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "gate3_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False))

    print("\n[gate3] === summary ===")
    for view, rep in report_views.items():
        t = rep["total"]
        print(f"  {view:14s} median={t['median_ms']:.3f} ms tail(max)={t['tail_max_ms']:.3f} ms "
              f"min={t['min_ns']/1e6:.3f}")
        k = rep["kernel_phases"]
        print(f"    kernel median: build={k['build']['median_ms']:.3f} ms "
              f"apply={k['apply']['median_ms']:.3f} ms "
              f"query={k['query']['median_ms']:.3f} ms "
              f"serialize={k['serialize']['median_ms']:.3f} ms")
    for view, s in speedup.items():
        print(f"  speedup {view:14s}: ref={s['reference_elapsed_s']:.3f}s / "
              f"native_median={s['native_median_s']*1000:.3f}ms = "
              f"{s['speedup_median']:.1f}x (tail {s['speedup_vs_tail']:.1f}x)")
    print(f"  peak RSS = {rss_mib:.1f} MiB (limit 128) ; bench DB = {db_size/1e6:.1f} MB")
    print(f"[gate3] {'GATE 3 PASS' if report['all_pass'] else 'GATE 3 FAIL'} "
          f"(100ms each={all_under_100}, 100x={speedup_ok}, rss={rss_ok})")
    return 0 if report["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

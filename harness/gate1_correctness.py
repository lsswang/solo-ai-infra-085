"""Gate 1: zero-error alignment with the Python naive reference oracle.

For the chosen scale (default `full` = 100k tiers x 8 rounds x 120k ops x
20k sweeps), the independent Python linear-scan oracle is executed on the
compact view and its exact u128 results + final book snapshot are serialized
to `expected_<scale>.bin`.  Every Rust engine (Fenwick / Block / Naive) is
then run on BOTH physical views (compact dense and reverse-stride) with the
final snapshot, and every field of every one of the 20k results plus all
100k final tiers is compared exactly.  The adversarial edge suite is run
as part of the same gate.

Writes results/gate1_report.json and exits nonzero on any mismatch.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lobwire as lw  # noqa: E402
from core_ffi import run_core  # noqa: E402
from edge_cases import run_edge_suite  # noqa: E402
from reference_lob import run_file  # noqa: E402

ROOT = HERE.parent
STRESS = ROOT / "data" / "stress"
RESULTS = ROOT / "results"

RECORD_KEYS = (
    "query_id", "filled", "turnover", "best_price", "worst_price",
    "gap", "levels_scanned", "flags",
)


def ensure_data(scale: str) -> None:
    marker = STRESS / f"view_{scale}_compact.lob"
    if not marker.exists():
        subprocess.run([sys.executable, str(HERE / "gen_scenario.py"),
                        "--scale", scale], check=True)


def compare_against_expected(blob: bytes, expected: dict, engine: int,
                             want_snapshot: bool = True) -> dict:
    rep = run_core(blob, engine=engine, snapshot=want_snapshot)
    exp_results = expected["results"]
    mismatches = []
    n = min(len(rep["results"]), len(exp_results))
    for i in range(n):
        g, e = rep["results"][i], exp_results[i]
        diffs = {}
        for k in RECORD_KEYS:
            if g[k] != e[k]:
                diffs[k] = {"rust": g[k], "ref": e[k]}
        if diffs:
            mismatches.append({"index": i, "query_id": e["query_id"], "diffs": diffs})
            if len(mismatches) >= 5:
                break
    count_mismatch = sum(
        1 for i, (g, e) in enumerate(zip(rep["results"], exp_results))
        if any(g[k] != e[k] for k in RECORD_KEYS)
    )
    snap_ok = True
    snap_first = None
    if want_snapshot:
        if rep["ask_final"] != expected["ask_final"]:
            snap_ok = False
            for i, (a, b) in enumerate(zip(rep["ask_final"], expected["ask_final"])):
                if a != b:
                    snap_first = {"side": "ask", "rank": i, "rust": a, "ref": b}
                    break
        if snap_ok and rep["bid_final"] != expected["bid_final"]:
            snap_ok = False
            for i, (a, b) in enumerate(zip(rep["bid_final"], expected["bid_final"])):
                if a != b:
                    snap_first = {"side": "bid", "rank": i, "rust": a, "ref": b}
                    break
    return {
        "engine": engine,
        "engine_name": {0: "fenwick", 1: "block", 2: "naive"}[engine],
        "n_results": len(rep["results"]),
        "record_mismatches": count_mismatch,
        "snapshot_ok": snap_ok,
        "snapshot_first_diff": snap_first,
        "first_mismatches": mismatches,
        "kernel_times_ns": rep["times_ns"],
        "seq": rep["seq"],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", choices=["full", "smoke"], default="full")
    ap.add_argument("--skip-edge", action="store_true")
    args = ap.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)
    ensure_data(args.scale)

    compact_path = STRESS / f"view_{args.scale}_compact.lob"
    stride_path = STRESS / f"view_{args.scale}_stride.lob"
    expected_path = STRESS / f"expected_{args.scale}.bin"
    timing_path = RESULTS / f"reference_timing_{args.scale}.json"

    # Run the independent oracle (also the measured speedup baseline).
    t0 = time.perf_counter()
    ref_timing = run_file(compact_path, expected_path, timing_path)
    ref_wall = time.perf_counter() - t0
    if args.scale == "full":
        # Gate 3 consumes the canonical baseline path.
        (RESULTS / "reference_timing.json").write_text(
            json.dumps(ref_timing, indent=2))

    expected = lw.parse_result(expected_path.read_bytes())
    print(f"[gate1] reference: {ref_timing['elapsed_s']:.3f}s, "
          f"{ref_timing['total_scanned_tiers']:,} tier-steps, "
          f"{len(expected['results'])} results")

    combos = []
    all_ok = True
    for view_name, path in [("compact", compact_path), ("reverse_stride", stride_path)]:
        blob = path.read_bytes()
        for engine in (lw.ENGINE_FENWICK, lw.ENGINE_BLOCK, lw.ENGINE_NAIVE):
            t = time.perf_counter()
            res = compare_against_expected(blob, expected, engine)
            res["view"] = view_name
            res["python_compare_wall_s"] = time.perf_counter() - t
            combos.append(res)
            ok = res["record_mismatches"] == 0 and res["snapshot_ok"]
            all_ok = all_ok and ok
            print(f"[gate1] {view_name:14s} {res['engine_name']:8s} "
                  f"mismatches={res['record_mismatches']:4d} snapshot={res['snapshot_ok']} "
                  f"kernel_query={res['kernel_times_ns']['query']/1e6:.3f}ms "
                  f"{'OK' if ok else 'FAIL'}")
            for m in res["first_mismatches"][:2]:
                print("   mismatch:", json.dumps(m, ensure_ascii=False)[:400])
            if res["snapshot_first_diff"]:
                print("   snapshot diff:", res["snapshot_first_diff"])

    edge_report = None
    if not args.skip_edge:
        print("[gate1] running adversarial edge suite ...")
        edge_report = run_edge_suite(verbose=True)
        all_ok = all_ok and edge_report["ok"]

    report = {
        "gate": 1,
        "scale": args.scale,
        "all_pass": all_ok,
        "reference": ref_timing,
        "reference_inproc_wall_s": ref_wall,
        "combos": combos,
        "edge": {"ok": edge_report["ok"], "n_cases": edge_report["n_cases"],
                 "n_checks": edge_report["n_checks"],
                 "failures": edge_report["failures"]} if edge_report else None,
    }
    (RESULTS / f"gate1_report_{args.scale}.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False))
    if args.scale == "full":
        (RESULTS / "gate1_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False))
    print(f"[gate1] {'GATE 1 PASS — zero-error alignment' if all_ok else 'GATE 1 FAIL'}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

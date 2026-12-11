"""Reference oracle: the old naive per-query tier-by-tier linear scanner.

This is the authoritative baseline for Gate 1 zero-error alignment and the
speedup denominator for Gate 3.  It deliberately keeps the classic algorithm:
for every sweep, start at the best priority tier and accumulate
``price * take`` with arbitrary-precision Python ints until the request is
filled or the side is exhausted.  It shares only the LOB1 wire constants
with the native core; all book logic is independent.

CLI:
  python3 reference_lob.py --blob data/stress/view_compact.lob \
      --out data/stress/expected.bin --timing results/reference_timing.json
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lobwire as lw  # noqa: E402

REFERENCE_ENGINE_TAG = 99  # written into the result header engine field


class ReferenceBook:
    """Naive level-aggregated LOB over priority-ordered column arrays."""

    def __init__(self, blob: bytes):
        self.blob = blob
        self.header = lw.parse_header(blob)
        self.ask_prices = lw.read_column(blob, lw.COL_ASK_PRICE)
        self.ask_qty = lw.read_column(blob, lw.COL_ASK_QTY)
        self.bid_prices = lw.read_column(blob, lw.COL_BID_PRICE)
        self.bid_qty = lw.read_column(blob, lw.COL_BID_QTY)
        self.ask_rank = {int(p): i for i, p in enumerate(self.ask_prices)}
        self.bid_rank = {int(p): i for i, p in enumerate(self.bid_prices)}

        rnd = lw.read_column(blob, lw.COL_OP_ROUND)
        side = lw.read_column(blob, lw.COL_OP_SIDE)
        action = lw.read_column(blob, lw.COL_OP_ACTION)
        price = lw.read_column(blob, lw.COL_OP_PRICE)
        qty = lw.read_column(blob, lw.COL_OP_QTY)
        oid = lw.read_column(blob, lw.COL_OP_ORDER_ID)
        seq = lw.read_column(blob, lw.COL_OP_SEQ)
        self.ops = list(zip(rnd, side, action, price, qty, oid, seq))

        qid = lw.read_column(blob, lw.COL_Q_ID)
        qside = lw.read_column(blob, lw.COL_Q_SIDE)
        qqty = lw.read_column(blob, lw.COL_Q_QTY)
        self.queries = list(zip(qid, qside, qqty))
        self.total_scanned = 0

    def apply_op(self, op) -> None:
        _rnd, side, action, price, qty, _oid, _seq = op
        if side == lw.SIDE_ASK:
            rank = self.ask_rank[int(price)]
            cur = int(self.ask_qty[rank])
            if action == lw.ACT_ADD:
                new = cur + int(qty)
            elif action == lw.ACT_MOD:
                new = int(qty)
            elif action == lw.ACT_CANCEL:
                new = max(0, cur - int(qty))
            else:
                raise ValueError(f"bad action {action}")
            self.ask_qty[rank] = new
        elif side == lw.SIDE_BID:
            rank = self.bid_rank[int(price)]
            cur = int(self.bid_qty[rank])
            if action == lw.ACT_ADD:
                new = cur + int(qty)
            elif action == lw.ACT_MOD:
                new = int(qty)
            elif action == lw.ACT_CANCEL:
                new = max(0, cur - int(qty))
            else:
                raise ValueError(f"bad action {action}")
            self.bid_qty[rank] = new
        else:
            raise ValueError(f"bad side {side}")

    def sweep(self, side: int, want: int, qid: int) -> dict:
        """Classic linear walk from the best tier."""
        if side == lw.Q_BUY:  # market buy consumes the ask book
            prices, qtys = self.ask_prices, self.ask_qty
        elif side == lw.Q_SELL:  # market sell consumes the bid book
            prices, qtys = self.bid_prices, self.bid_qty
        else:
            raise ValueError(f"bad query side {side}")

        out = {
            "query_id": int(qid), "filled": 0, "turnover": 0,
            "best_price": 0, "worst_price": 0, "gap": 0,
            "levels_scanned": 0, "flags": 0,
        }
        want = int(want)
        if want == 0:
            out["flags"] = lw.F_ZERO_REQ
            return out

        remaining = want
        best = None
        worst = 0
        scanned = 0
        n = len(prices)
        for r in range(n):
            scanned += 1
            q = int(qtys[r])
            if q == 0:
                continue
            if best is None:
                best = int(prices[r])
            take = min(q, remaining)
            out["turnover"] += int(prices[r]) * take
            out["filled"] += take
            remaining -= take
            worst = int(prices[r])
            if remaining == 0:
                out["best_price"] = best
                out["worst_price"] = worst
                out["levels_scanned"] = scanned
                return out

        # Exhausted the whole side.
        out["best_price"] = best if best is not None else 0
        out["worst_price"] = worst
        out["levels_scanned"] = scanned
        out["gap"] = remaining
        out["flags"] = lw.F_GAP | (lw.F_EMPTY if out["filled"] == 0 else 0)
        return out

    def run(self) -> list[dict]:
        for op in self.ops:
            self.apply_op(op)
        results = []
        for qid, side, qty in self.queries:
            res = self.sweep(int(side), int(qty), int(qid))
            self.total_scanned += int(res["levels_scanned"])
            results.append(res)
        return results

    def snapshot(self):
        return [(int(p), int(q)) for p, q in zip(self.ask_prices, self.ask_qty)], \
               [(int(p), int(q)) for p, q in zip(self.bid_prices, self.bid_qty)]


def _u128_parts(v: int) -> tuple[int, int]:
    return v & ((1 << 64) - 1), v >> 64


def write_expected_blob(path: Path, book: ReferenceBook, results: list[dict],
                        elapsed_s: float) -> None:
    ask_final, bid_final = book.snapshot()
    out = bytearray()
    out += struct.pack(
        lw.RESULT_HEADER_FMT,
        lw.RESULT_MAGIC, 1, REFERENCE_ENGINE_TAG, 0, int(book.header["n_rounds"]),
        0, 0, 0, 0, int(elapsed_s * 1e9),
        len(results), len(ask_final), len(bid_final), lw.RECORD_LEN,
    )
    for r in results:
        fl, fh = _u128_parts(r["filled"])
        tl, th = _u128_parts(r["turnover"])
        gl, gh = _u128_parts(r["gap"])
        out += struct.pack(
            lw.RECORD_FMT,
            r["query_id"], fl, fh, tl, th, gl, gh,
            r["best_price"], r["worst_price"],
            r["levels_scanned"], r["flags"],
        )
    for p, q in ask_final:
        out += struct.pack("<qQ", p, q)
    for p, q in bid_final:
        out += struct.pack("<qQ", p, q)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def run_file(blob_path: Path, out_path: Path, timing_path: Path | None = None) -> dict:
    blob = blob_path.read_bytes()
    t0 = time.perf_counter()
    book = ReferenceBook(blob)
    results = book.run()
    elapsed = time.perf_counter() - t0
    write_expected_blob(out_path, book, results, elapsed)
    timing = {
        "blob": str(blob_path),
        "expected": str(out_path),
        "elapsed_s": elapsed,
        "total_scanned_tiers": book.total_scanned,
        "n_queries": len(results),
        "n_ops": len(book.ops),
        "n_ask": len(book.ask_prices),
        "n_bid": len(book.bid_prices),
        "python": sys.version.split()[0],
    }
    if timing_path is not None:
        timing_path.parent.mkdir(parents=True, exist_ok=True)
        timing_path.write_text(json.dumps(timing, indent=2))
    return timing


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--blob", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--timing", default=None)
    args = ap.parse_args()
    timing = run_file(Path(args.blob), Path(args.out),
                      Path(args.timing) if args.timing else None)
    print(f"[reference] {timing['n_queries']} sweeps in {timing['elapsed_s']:.3f}s "
          f"(scanned {timing['total_scanned_tiers']:,} tier-steps) -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

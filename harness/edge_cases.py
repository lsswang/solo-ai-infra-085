"""Gate-1 edge-case suite.

Hand-built adversarial books plus deterministic tiny fuzz books.  For every
case both physical views (compact / reverse-stride) are exercised through
all three Rust engines and compared field-by-field with the in-process Python
naive oracle (and with explicit hand-computed expectations for the classic
edge shapes: zero-lot orders, empty book, single-level partial fill, deep
liquidity exhaustion, holes, and 128-bit-wide products).
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lobwire as lw  # noqa: E402
from core_ffi import run_core  # noqa: E402
from reference_lob import ReferenceBook  # noqa: E402

RESULTS = Path(__file__).resolve().parent.parent / "results"


def _compare(blob: bytes, expected: dict, label: str, failures: list) -> None:
    ref = ReferenceBook(blob)
    ref_results = ref.run()
    ref_snap = ref.snapshot()
    # The blob under test is the same logical encoding the Rust side reads;
    # `expected` may carry hand checks keyed by query id.
    if expected.get("hand"):
        for qid, want in expected["hand"].items():
            got = ref_results[qid] if isinstance(qid, int) and qid < len(ref_results) else \
                next(r for r in ref_results if r["query_id"] == qid)
            for k, v in want.items():
                if got[k] != v:
                    failures.append(f"[{label}] oracle hand q{qid}.{k}: got {got[k]} want {v}")
    for engine, ename in [(lw.ENGINE_FENWICK, "fenwick"),
                          (lw.ENGINE_BLOCK, "block"),
                          (lw.ENGINE_NAIVE, "naive")]:
        rep = run_core(blob, engine=engine, snapshot=True)
        if len(rep["results"]) != len(ref_results):
            failures.append(f"[{label}/{ename}] result count {len(rep['results'])} != {len(ref_results)}")
            continue
        for i, (g, e) in enumerate(zip(rep["results"], ref_results)):
            for k in ("query_id", "filled", "turnover", "best_price", "worst_price",
                      "gap", "levels_scanned", "flags"):
                if g[k] != e[k]:
                    failures.append(
                        f"[{label}/{ename}] q{i} {k}: rust={g[k]} ref={e[k]}")
                    break
        if rep["ask_final"] != ref_snap[0]:
            for i, (a, b) in enumerate(zip(rep["ask_final"], ref_snap[0])):
                if a != b:
                    failures.append(f"[{label}/{ename}] ask snap rank{i}: rust={a} ref={b}")
                    break
        if rep["bid_final"] != ref_snap[1]:
            for i, (a, b) in enumerate(zip(rep["bid_final"], ref_snap[1])):
                if a != b:
                    failures.append(f"[{label}/{ename}] bid snap rank{i}: rust={a} ref={b}")
                    break


def _case(name, *, ask_prices, ask_qty, bid_prices, bid_qty, ops, queries,
          hand=None, code="EDGE", seed=1, redline=24):
    return dict(name=name, kwargs=dict(
        code=code, seed=seed, price_lo=min(ask_prices + bid_prices + [1]),
        tick=1, ask_prices=list(ask_prices), ask_qty=list(ask_qty),
        bid_prices=list(bid_prices), bid_qty=list(bid_qty),
        ops=ops, queries=queries, multiplier=10, redline_ticks=redline,
        n_rounds=1), hand=hand or {})


def build_cases():
    cases = []

    # 1. The original hand-computed smoke scenario.
    cases.append(_case(
        "hand_smoke",
        ask_prices=[101, 102, 103], ask_qty=[10, 20, 30],
        bid_prices=[100, 99, 98], bid_qty=[5, 15, 25],
        ops=[
            (0, lw.SIDE_ASK, lw.ACT_ADD, 102, 5, 1, 0),
            (0, lw.SIDE_BID, lw.ACT_MOD, 99, 100, 2, 1),
            (0, lw.SIDE_ASK, lw.ACT_CANCEL, 101, 4, 3, 2),
            (0, lw.SIDE_BID, lw.ACT_ADD, 98, 0, 4, 3),
            (0, lw.SIDE_BID, lw.ACT_CANCEL, 100, 999, 5, 4),
        ],
        queries=[(0, lw.Q_BUY, 15), (1, lw.Q_BUY, 1000),
                 (2, lw.Q_SELL, 50), (3, lw.Q_SELL, 0), (4, lw.Q_BUY, 0)],
        hand={
            0: dict(filled=15, turnover=1524, best_price=101, worst_price=102,
                    gap=0, levels_scanned=2, flags=0),
            1: dict(filled=61, turnover=6246, best_price=101, worst_price=103,
                    gap=939, levels_scanned=3, flags=lw.F_GAP),
            2: dict(filled=50, turnover=4950, best_price=99, worst_price=99,
                    gap=0, levels_scanned=2, flags=0),
            3: dict(flags=lw.F_ZERO_REQ, turnover=0, worst_price=0),
        },
    ))

    # 2. Empty book (all tiers zero).
    cases.append(_case(
        "empty_book",
        ask_prices=[101, 102, 103], ask_qty=[0, 0, 0],
        bid_prices=[100, 99, 98], bid_qty=[0, 0, 0],
        ops=[],
        queries=[(0, lw.Q_BUY, 100), (1, lw.Q_SELL, 5), (2, lw.Q_BUY, 0)],
        hand={
            0: dict(filled=0, turnover=0, best_price=0, worst_price=0,
                    gap=100, levels_scanned=3, flags=lw.F_EMPTY | lw.F_GAP),
            1: dict(gap=5, flags=lw.F_EMPTY | lw.F_GAP, levels_scanned=3),
            2: dict(flags=lw.F_ZERO_REQ),
        },
    ))

    # 3. Single level, partial fill then exhaustion.
    cases.append(_case(
        "single_level_partial",
        ask_prices=[100], ask_qty=[7], bid_prices=[99], bid_qty=[3],
        ops=[],
        queries=[(0, lw.Q_BUY, 3), (1, lw.Q_BUY, 100),
                 (2, lw.Q_SELL, 2), (3, lw.Q_SELL, 99)],
        hand={
            0: dict(filled=3, turnover=300, best_price=100, worst_price=100,
                    gap=0, levels_scanned=1, flags=0),
            1: dict(filled=7, turnover=700, gap=93, worst_price=100,
                    levels_scanned=1, flags=lw.F_GAP),
            2: dict(filled=2, turnover=198, worst_price=99),
            3: dict(filled=3, turnover=297, gap=96, flags=lw.F_GAP),
        },
    ))

    # 4. Holes interspersed with liquidity.
    cases.append(_case(
        "holes_deep_exhaust",
        ask_prices=[10, 11, 12, 13, 14], ask_qty=[0, 5, 0, 0, 7],
        bid_prices=[9, 8, 7, 6, 5], bid_qty=[0, 0, 4, 0, 6],
        ops=[],
        queries=[(0, lw.Q_BUY, 6), (1, lw.Q_BUY, 100), (2, lw.Q_SELL, 5)],
        hand={
            0: dict(filled=6, turnover=69, best_price=11, worst_price=14,
                    levels_scanned=5, flags=0),
            1: dict(filled=12, turnover=10*0 + 11*5 + 14*7, gap=88,
                    worst_price=14, levels_scanned=5, flags=lw.F_GAP),
            2: dict(filled=5, turnover=7*4 + 5*1, best_price=7, worst_price=5,
                    levels_scanned=5, flags=0),
        },
    ))

    # 5. 128-bit exact wide products (no 64-bit overflow / float).
    big_p1 = 10**18
    big_q1 = 10**18
    big_p2 = 9_000_000_000_000_000_000
    big_q2 = 10_000_000_000_000_000_000
    cases.append(_case(
        "wide_u128_products",
        ask_prices=[big_p1, big_p2], ask_qty=[big_q1, big_q2],
        bid_prices=[1, 2], bid_qty=[10**19, 10**19],
        ops=[],
        queries=[(0, lw.Q_BUY, 10**18),
                 (1, lw.Q_BUY, 10**19),
                 (2, lw.Q_SELL, 10**19)],
        hand={
            0: dict(filled=10**18, turnover=10**36, worst_price=big_p1,
                    levels_scanned=1, flags=0),
            1: dict(filled=10**19, turnover=10**36 + big_p2 * 9 * 10**18,
                    worst_price=big_p2, levels_scanned=2, flags=0),
            2: dict(filled=10**19, turnover=1*10**19 + 2*0,  # first bid rank q=1e19 price1
                    worst_price=1, levels_scanned=1, flags=0),
        },
    ))

    # 6. Maximum-width product through a MOD update signed-delta path.
    max_p = 9_223_372_036_854_775_807  # i64::MAX
    max_q = 18_000_000_000_000_000_000  # < u64::MAX
    cases.append(_case(
        "max_width_mod_update",
        ask_prices=[max_p], ask_qty=[0],
        bid_prices=[1], bid_qty=[1],
        ops=[(0, lw.SIDE_ASK, lw.ACT_MOD, max_p, max_q, 1, 0)],
        queries=[(0, lw.Q_BUY, max_q)],
        hand={0: dict(filled=max_q, turnover=max_p * max_q,
                      worst_price=max_p, best_price=max_p,
                      levels_scanned=1, flags=0)},
    ))

    # 7. Zero-lot operations and over-cancels.
    cases.append(_case(
        "zero_ops_and_overcancel",
        ask_prices=[100, 101], ask_qty=[10, 20],
        bid_prices=[99, 98], bid_qty=[10, 20],
        ops=[
            (0, lw.SIDE_ASK, lw.ACT_ADD, 100, 0, 1, 0),
            (0, lw.SIDE_ASK, lw.ACT_MOD, 101, 0, 2, 1),
            (0, lw.SIDE_BID, lw.ACT_CANCEL, 99, 9999, 3, 2),
            (0, lw.SIDE_BID, lw.ACT_CANCEL, 98, 0, 4, 3),
        ],
        queries=[(0, lw.Q_BUY, 10), (1, lw.Q_SELL, 10)],
        hand={
            0: dict(filled=10, turnover=1000, worst_price=100, levels_scanned=1),
            # bid rank0 (99) was clamped to 0 by the over-cancel; rank1 (98)
            # still holds 20, so the 10-lot sell fills entirely at 98.
            1: dict(filled=10, turnover=980, best_price=98, worst_price=98,
                    gap=0, levels_scanned=2, flags=0),
        },
    ))

    # 8-12. Deterministic tiny fuzz books.
    for seed in range(101, 106):
        rng = random.Random(seed)
        n = rng.randrange(1, 41)
        ap = [1000 + k for k in range(n)]
        bp = [999 - k for k in range(n)]
        aq = [rng.choice([0, 0, 1, 7, 100, 1000, 5000]) for _ in range(n)]
        bq = [rng.choice([0, 0, 1, 7, 100, 1000, 5000]) for _ in range(n)]
        ops = []
        for s in range(rng.randrange(0, 60)):
            side = rng.choice([lw.SIDE_ASK, lw.SIDE_BID])
            prices = ap if side == lw.SIDE_ASK else bp
            r = rng.randrange(n)
            action = rng.choice([lw.ACT_ADD, lw.ACT_MOD, lw.ACT_CANCEL])
            q = rng.choice([0, 1, 5, 10, 999, 100000])
            ops.append((0, side, action, prices[r], q, s + 1, s))
        queries = []
        for i in range(rng.randrange(1, 30)):
            qside = rng.choice([lw.Q_BUY, lw.Q_SELL])
            q = rng.choice([0, 1, 3, 10, 500, 100000, 10**9])
            queries.append((i, qside, q))
        cases.append(_case(f"fuzz_seed_{seed}", ask_prices=ap, ask_qty=aq,
                           bid_prices=bp, bid_qty=bq, ops=ops, queries=queries,
                           seed=seed))
    return cases


def run_edge_suite(verbose: bool = True) -> dict:
    failures: list[str] = []
    per_case = []
    for case in build_cases():
        kw = dict(case["kwargs"])
        for reverse in (False, True):
            blob = lw.build_view(reverse=reverse, **kw)
            tag = f"{case['name']}/{'stride' if reverse else 'compact'}"
            before = len(failures)
            try:
                _compare(blob, case, tag, failures)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"[{tag}] exception {type(exc).__name__}: {exc}")
            per_case.append({"case": case["name"], "view": "stride" if reverse else "compact",
                             "ok": len(failures) == before})
        if verbose:
            print(f"  edge {case['name']:28s} checked both views x3 engines")
    report = {"n_cases": len(build_cases()), "n_checks": len(per_case),
              "failures": failures, "ok": not failures, "per_case": per_case}
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "edge_report.json").write_text(json.dumps(report, indent=2))
    if verbose:
        if failures:
            print(f"EDGE SUITE FAIL: {len(failures)} mismatches")
            for f in failures[:20]:
                print("  -", f)
        else:
            print(f"EDGE SUITE PASS: {len(per_case)} view-checks, all exact")
    return report


if __name__ == "__main__":
    rep = run_edge_suite()
    raise SystemExit(0 if rep["ok"] else 1)

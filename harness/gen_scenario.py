"""Deterministic scenario generator for the lobcore acceptance suite.

Produces:
  data/stress/view_compact.lob     100k tiers x 8 rounds x 120k ops x 20k sweeps
  data/stress/view_stride.lob      same logical data, reverse-stride layout
  data/stress/meta.json            parameters + post-round totals
  data/approval/app_<code>.lob     small contract books for the approval console
  data/approval/plan.json          gate-2 scenario plan (query ids, thresholds)

All randomness comes from a seeded `random.Random`; the generator also keeps
a Python mirror of every level quantity while emitting operations so that
cancel/add streams stay coherent and the destructive cancel wave that pushes
the worst price past the slippage red line is exactly designed.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from array import array
from dataclasses import dataclass
from pathlib import Path

import lobwire as lw

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STRESS_DIR = DATA / "stress"
APPROVAL_DIR = DATA / "approval"

SEED_STRESS = 20261211
SEED_APPROVAL = 771211

FULL_CFG = dict(n_side=50_000, n_ops=120_000, n_queries=20_000,
                waves_per_round=1_500, block=64)
SMOKE_CFG = dict(n_side=2_000, n_ops=4_000, n_queries=2_000,
                 waves_per_round=200, block=64)

GRID_ANCHOR = 51_000  # best ask price for the stress grid (tick=1)


@dataclass
class ScenarioData:
    code: str
    seed: int
    price_lo: int
    tick: int
    multiplier: int
    redline_ticks: int
    n_rounds: int
    level_cols: dict
    op_cols: dict
    q_cols: dict
    final_ask_qty: int = 0
    final_bid_qty: int = 0

    def pack(self, reverse: bool = False) -> bytes:
        return lw.build_view_columns(
            code=self.code, seed=self.seed, price_lo=self.price_lo, tick=self.tick,
            multiplier=self.multiplier, redline_ticks=self.redline_ticks,
            n_rounds=self.n_rounds, level_cols=self.level_cols,
            op_cols=self.op_cols, q_cols=self.q_cols, reverse=reverse,
        )

    def write_views(self, directory: Path, stem: str) -> tuple[Path, Path]:
        directory.mkdir(parents=True, exist_ok=True)
        p_compact = directory / f"{stem}_compact.lob"
        p_stride = directory / f"{stem}_stride.lob"
        p_compact.write_bytes(self.pack(False))
        p_stride.write_bytes(self.pack(True))
        return p_compact, p_stride


def _initial_qty(r: int, rng: random.Random) -> int:
    """Tapered liquidity profile: thick top, thin deep, occasional holes."""
    if r < 32:
        return 120_000 + rng.randrange(0, 80_001)
    if r < 256:
        return max(1_000, 20_000 - (r - 32) * 60) + rng.randrange(0, 4_001)
    if r < 2_000:
        return max(200, 4_000 - (r - 256) * 2) + rng.randrange(0, 801)
    if rng.random() < 0.10:
        return 0
    return 100 + int(2600 * math.exp(-(r - 2000) / 9000.0)) + rng.randrange(0, 301)


def build_stress(scale: str = "full") -> ScenarioData:
    cfg = FULL_CFG if scale == "full" else SMOKE_CFG
    n = cfg["n_side"]
    rng = random.Random(SEED_STRESS if scale == "full" else SEED_STRESS + 1)

    ask_prices = array("q", (GRID_ANCHOR + k for k in range(n)))
    bid_prices = array("q", (GRID_ANCHOR - 1 - k for k in range(n)))
    price_lo = GRID_ANCHOR - n  # deepest bid price
    sa = [_initial_qty(r, rng) for r in range(n)]
    sb = [_initial_qty(r, rng) for r in range(n)]
    # The wire level section is the INITIAL snapshot; `sa/sb` below are only
    # a generation-time mirror used to choose coherent operations.
    ask_qty_init = array("Q", sa)
    bid_qty_init = array("Q", sb)

    op_round = array("I")
    op_side = array("I")
    op_action = array("I")
    op_price = array("q")
    op_qty = array("Q")
    op_oid = array("Q")
    op_seq = array("Q")
    seq = 0

    def emit(rnd, side, action, price, qty, oid):
        nonlocal seq
        op_round.append(rnd)
        op_side.append(side)
        op_action.append(action)
        op_price.append(price)
        op_qty.append(qty)
        op_oid.append(oid)
        op_seq.append(seq)
        seq += 1

    per_round = cfg["n_ops"] // 8
    waves = cfg["waves_per_round"]
    assert per_round * 8 == cfg["n_ops"] and waves < per_round

    for rnd in range(8):
        # --- Dense cancel waves across shifting mid/deep bands (the
        #     structural reason deep sweeps are expensive for a linear scan).
        for _ in range(waves):
            side = lw.SIDE_ASK if (rnd % 2 == 0 or rng.randrange(3) != 0) else lw.SIDE_BID
            st = sa if side == lw.SIDE_ASK else sb
            lo = 150 + rnd * 120
            hi = min(n - 1, 2_500 + rnd * 900)
            r = rng.randrange(lo, max(lo + 1, hi + 1))
            if st[r] <= 0:
                q = 0
            elif rng.random() < 0.25:
                q = st[r]  # full drain
            else:
                q = int(st[r] * rng.uniform(0.55, 1.0))
            price = ask_prices[r] if side == lw.SIDE_ASK else bid_prices[r]
            emit(rnd, side, lw.ACT_CANCEL, price, q, seq + 1)
            st[r] = max(0, st[r] - q)

        # --- Regular 挂/改/撤 churn.
        for _ in range(per_round - waves):
            kind = rng.choices(
                [lw.ACT_ADD, lw.ACT_MOD, lw.ACT_CANCEL],
                weights=[0.34, 0.33, 0.33], k=1,
            )[0]
            side = lw.SIDE_ASK if rng.random() < 0.5 else lw.SIDE_BID
            st = sa if side == lw.SIDE_ASK else sb
            if rng.random() < 0.15:
                r = rng.randrange(n)
            else:
                r = min(n - 1, int(rng.expovariate(1.0 / (n * 0.22))))
            price = ask_prices[r] if side == lw.SIDE_ASK else bid_prices[r]

            if kind == lw.ACT_ADD:
                if rng.random() < 0.002:
                    q = 0  # zero-lot placement
                else:
                    q = rng.choice([1, 10, 100, 500, 1000, 5000]) * rng.randrange(1, 21)
                emit(rnd, side, lw.ACT_ADD, price, q, seq + 1)
                st[r] += q
            elif kind == lw.ACT_MOD:
                if rng.random() < 0.03:
                    q = 0
                else:
                    q = max(0, int(st[r] * rng.uniform(0.2, 1.6)) + rng.randrange(0, 3000))
                emit(rnd, side, lw.ACT_MOD, price, q, seq + 1)
                st[r] = q
            else:
                if st[r] > 0 and rng.random() < 0.75:
                    q = min(st[r], rng.choice([1, 10, 100, 1000, 5000]) * rng.randrange(1, 12))
                else:
                    q = rng.randrange(0, 500)
                emit(rnd, side, lw.ACT_CANCEL, price, q, seq + 1)
                st[r] = max(0, st[r] - q)

    # --- 20k sweep requests with a deliberately depth-shaped mix.
    # The generation mirror `sa/sb` equals the post-eight-round wire state, so
    # large orders are sized from exact prefix sums to land at chosen sweep
    # depths (shallow / medium / deep / ultra-deep / exhaustion+gap).  This
    # is the "large lots pierce deep tiers, liquidity dries up" workload that
    # makes a naive tier-by-tier scanner visible.
    def prefixes(state):
        p = [0] * (len(state) + 1)
        acc = 0
        for i, v in enumerate(state):
            acc += v
            p[i + 1] = acc
        return p

    pa, pb = prefixes(sa), prefixes(sb)
    u64_max = (1 << 64) - 1

    def rr(lo: int, hi: int) -> int:
        lo = max(0, min(lo, hi - 1))
        return rng.randrange(lo, hi)

    q_id = array("Q")
    q_side = array("I")
    q_qty = array("Q")
    for i in range(cfg["n_queries"]):
        side = lw.Q_BUY if rng.random() < 0.5 else lw.Q_SELL
        if i % 2500 == 0:
            q = 0  # zero-lot sweep at scale
        else:
            roll = rng.random()
            pref = pa if side == lw.Q_BUY else pb
            state = sa if side == lw.Q_BUY else sb
            total = pref[-1]
            if roll < 0.55:
                q = rng.randrange(1, 5_001)
            elif roll < 0.75:
                d = rr(0, min(200, n))
                q = pref[d] + rng.randrange(1, max(2, int(state[d]) + 1))
            elif roll < 0.90:
                d = rr(min(200, n - 1), min(5_000, n))
                q = pref[d] + rng.randrange(1, max(2, int(state[d]) + 1))
            elif roll < 0.98:
                d = rr(min(5_000, n - 1), n)
                q = pref[d] + rng.randrange(1, max(2, int(state[d]) + 1))
            else:
                q = total + rng.randrange(1, 100_000_000)  # exceeds book -> gap
            q = max(0, min(int(q), u64_max))
        q_id.append(i)
        q_side.append(side)
        q_qty.append(q)

    assert seq == cfg["n_ops"]
    return ScenarioData(
        code="RB2510", seed=SEED_STRESS, price_lo=price_lo, tick=1,
        multiplier=10, redline_ticks=24, n_rounds=8,
        level_cols={
            lw.COL_ASK_PRICE: ask_prices, lw.COL_ASK_QTY: ask_qty_init,
            lw.COL_BID_PRICE: bid_prices, lw.COL_BID_QTY: bid_qty_init,
        },
        op_cols={
            lw.COL_OP_ROUND: op_round, lw.COL_OP_SIDE: op_side,
            lw.COL_OP_ACTION: op_action, lw.COL_OP_PRICE: op_price,
            lw.COL_OP_QTY: op_qty, lw.COL_OP_ORDER_ID: op_oid, lw.COL_OP_SEQ: op_seq,
        },
        q_cols={lw.COL_Q_ID: q_id, lw.COL_Q_SIDE: q_side, lw.COL_Q_QTY: q_qty},
        final_ask_qty=sum(sa), final_bid_qty=sum(sb),
    )


def _liquid_profile(n: int, rng: random.Random):
    out = []
    for r in range(n):
        if r < 200:
            out.append(50_000 + rng.randrange(0, 150_001))
        elif r < 600:
            out.append(max(1_000, 5_000 - (r - 200) * 8) + rng.randrange(0, 1_001))
        else:
            out.append(max(200, 1_500 - (r - 600) * 2) + rng.randrange(0, 301))
    return out


def build_approval(kind: str, code: str, seed: int, rounds: int = 8,
                   n: int = 1_200) -> ScenarioData:
    """Small contract book for the approval console.

    kind='liquid': deep enough top book that the designated 200k-lot buy
    stays within a few ticks (impact unchanged across console cases).
    kind='slip': the first 64 ask ranks are deliberately drained to thin
    residuals across the rounds, so the designated 300k-lot buy walks well
    past the 24-tick red line.
    """
    rng = random.Random(seed)
    ask_prices = array("q", (3201 + k for k in range(n)))   # best ask 3201
    bid_prices = array("q", (3200 - k for k in range(n)))   # best bid 3200
    price_lo = 3200 - (n - 1)                              # 2001

    sa = _liquid_profile(n, rng)
    sb = _liquid_profile(n, rng)
    # Initial snapshot goes on the wire; sa/sb are the op-generation mirror.
    ask_qty_init = array("Q", sa)
    bid_qty_init = array("Q", sb)

    op_round = array("I"); op_side = array("I"); op_action = array("I")
    op_price = array("q"); op_qty = array("Q"); op_oid = array("Q"); op_seq = array("Q")
    seq = 0

    def emit(rnd, side, action, price, qty):
        nonlocal seq
        op_round.append(rnd); op_side.append(side); op_action.append(action)
        op_price.append(price); op_qty.append(qty)
        op_oid.append(seq + 1); op_seq.append(seq)
        seq += 1

    if kind == "slip":
        # Designed drain: ranks 0..63 reduced to tiny residuals.  Rank r is
        # assigned to batch r//8, so the 1-round blob only drains ranks 0..7
        # (the genuine stale snapshot) while the 8-round blob drains all 64.
        for r in range(64):
            rnd = r // 8
            if rnd >= rounds:
                continue
            residual = 1_000 + (r % 7) * 500 + rng.randrange(0, 200)
            q = max(0, sa[r] - residual)
            if q > 0:
                emit(rnd, lw.SIDE_ASK, lw.ACT_CANCEL, ask_prices[r], q)
                sa[r] -= q
        # Dense churn waves on ask ranks >= 200 and all bid ranks so the
        # eight batches look like real intensive cancel/modify activity.
        for rnd in range(rounds):
            for _ in range(120):
                side = lw.SIDE_ASK if rng.random() < 0.5 else lw.SIDE_BID
                st = sa if side == lw.SIDE_ASK else sb
                if side == lw.SIDE_ASK:
                    r = rng.randrange(200, n)
                else:
                    r = rng.randrange(0, n)
                if st[r] > 0 and rng.random() < 0.8:
                    q = int(st[r] * rng.uniform(0.4, 1.0))
                else:
                    q = rng.randrange(0, 2000)
                price = ask_prices[r] if side == lw.SIDE_ASK else bid_prices[r]
                emit(rnd, side, lw.ACT_CANCEL, price, q)
                st[r] = max(0, st[r] - q)
            for _ in range(60):
                side = lw.SIDE_BID if rng.random() < 0.5 else lw.SIDE_ASK
                st = sa if side == lw.SIDE_ASK else sb
                r = rng.randrange(200 if side == lw.SIDE_ASK else 0, n)
                if rng.random() < 0.5:
                    q = rng.choice([100, 500, 1000, 5000]) * rng.randrange(1, 10)
                    emit(rnd, side, lw.ACT_ADD,
                         ask_prices[r] if side == lw.SIDE_ASK else bid_prices[r], q)
                    st[r] += q
                else:
                    q = max(0, int(st[r] * rng.uniform(0.5, 1.4)))
                    emit(rnd, side, lw.ACT_MOD,
                         ask_prices[r] if side == lw.SIDE_ASK else bid_prices[r], q)
                    st[r] = q
    else:
        # Mild, liquidity-preserving eight-batch churn.
        for rnd in range(rounds):
            for _ in range(60):
                side = lw.SIDE_ASK if rng.random() < 0.5 else lw.SIDE_BID
                st = sa if side == lw.SIDE_ASK else sb
                r = rng.randrange(0, n)
                price = ask_prices[r] if side == lw.SIDE_ASK else bid_prices[r]
                kind_op = rng.choice([lw.ACT_ADD, lw.ACT_MOD, lw.ACT_CANCEL])
                if kind_op == lw.ACT_ADD:
                    q = rng.choice([100, 500, 1000, 2000]) * rng.randrange(1, 5)
                    emit(rnd, side, lw.ACT_ADD, price, q)
                    st[r] += q
                elif kind_op == lw.ACT_MOD:
                    q = max(0, int(st[r] * rng.uniform(0.8, 1.2)))
                    emit(rnd, side, lw.ACT_MOD, price, q)
                    st[r] = q
                else:
                    q = min(st[r], rng.choice([100, 500, 1000]))
                    emit(rnd, side, lw.ACT_CANCEL, price, q)
                    st[r] = max(0, st[r] - q)

    # Designated query id 0 plus a small mixed batch.
    q_id = array("Q"); q_side = array("I"); q_qty = array("Q")
    designated_q = 300_000 if kind == "slip" else 200_000
    q_id.append(0); q_side.append(lw.Q_BUY); q_qty.append(designated_q)
    for i in range(1, 9):
        q_id.append(i)
        q_side.append(lw.Q_BUY if rng.random() < 0.5 else lw.Q_SELL)
        q_qty.append(rng.choice([100, 1_000, 10_000, 50_000, 150_000]))

    return ScenarioData(
        code=code, seed=seed, price_lo=price_lo, tick=1,
        multiplier=10, redline_ticks=24, n_rounds=rounds,
        level_cols={
            lw.COL_ASK_PRICE: ask_prices, lw.COL_ASK_QTY: ask_qty_init,
            lw.COL_BID_PRICE: bid_prices, lw.COL_BID_QTY: bid_qty_init,
        },
        op_cols={
            lw.COL_OP_ROUND: op_round, lw.COL_OP_SIDE: op_side,
            lw.COL_OP_ACTION: op_action, lw.COL_OP_PRICE: op_price,
            lw.COL_OP_QTY: op_qty, lw.COL_OP_ORDER_ID: op_oid, lw.COL_OP_SEQ: op_seq,
        },
        q_cols={lw.COL_Q_ID: q_id, lw.COL_Q_SIDE: q_side, lw.COL_Q_QTY: q_qty},
        final_ask_qty=sum(sa), final_bid_qty=sum(sb),
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", choices=["full", "smoke", "both"], default="full")
    args = ap.parse_args()
    scales = ["full", "smoke"] if args.scale == "both" else [args.scale]

    STRESS_DIR.mkdir(parents=True, exist_ok=True)
    APPROVAL_DIR.mkdir(parents=True, exist_ok=True)

    for scale in scales:
        sc = build_stress(scale)
        c, s = sc.write_views(STRESS_DIR, f"view_{scale}")
        meta = {
            "scale": scale, "code": sc.code, "seed": sc.seed,
            "price_lo": sc.price_lo, "tick": sc.tick,
            "multiplier": sc.multiplier, "redline_ticks": sc.redline_ticks,
            "n_rounds": sc.n_rounds,
            "n_ask": len(sc.level_cols[lw.COL_ASK_PRICE]),
            "n_bid": len(sc.level_cols[lw.COL_BID_PRICE]),
            "n_ops": len(sc.op_cols[lw.COL_OP_SEQ]),
            "n_queries": len(sc.q_cols[lw.COL_Q_ID]),
            "compact_blob": str(c.relative_to(ROOT)),
            "stride_blob": str(s.relative_to(ROOT)),
            "initial_ask_qty": sum(sc.level_cols[lw.COL_ASK_QTY]),
            "initial_bid_qty": sum(sc.level_cols[lw.COL_BID_QTY]),
            "final_ask_qty": sc.final_ask_qty,
            "final_bid_qty": sc.final_bid_qty,
        }
        (STRESS_DIR / f"meta_{scale}.json").write_text(json.dumps(meta, indent=2))
        if scale == "full":
            (STRESS_DIR / "meta.json").write_text(json.dumps(meta, indent=2))
        print(f"[gen] {scale}: compact={c.stat().st_size/1e6:.2f} MB "
              f"stride={s.stat().st_size/1e6:.2f} MB ops={meta['n_ops']} q={meta['n_queries']}")

    # Approval contract books.
    plan = {"contracts": {}}
    app_specs = [
        ("rb2510_slip_full", "slip", "RB2510", SEED_APPROVAL, 8, "app_rb2510_full"),
        ("rb2510_slip_r1", "slip", "RB2510", SEED_APPROVAL, 1, "app_rb2510_r1"),
        ("hc2510_liquid", "liquid", "HC2510", SEED_APPROVAL + 1, 8, "app_hc2510"),
        ("hc2511_liquid", "liquid", "HC2511", SEED_APPROVAL + 2, 8, "app_hc2511"),
        ("rb2511_liquid", "liquid", "RB2511", SEED_APPROVAL + 3, 8, "app_rb2511"),
        ("fg2510_liquid", "liquid", "FG2510", SEED_APPROVAL + 4, 8, "app_fg2510"),
    ]
    for key, kind, code, seed, rounds, stem in app_specs:
        sc = build_approval(kind, code, seed, rounds=rounds)
        c, s = sc.write_views(APPROVAL_DIR, stem)
        plan["contracts"][key] = {
            "code": code, "kind": kind, "rounds": rounds,
            "compact_blob": str(c.relative_to(ROOT)),
            "stride_blob": str(s.relative_to(ROOT)),
            "designated_query_id": 0,
            "designated_qty": sc.q_cols[lw.COL_Q_QTY][0],
            "redline_ticks": sc.redline_ticks,
        }
        print(f"[gen] approval {key}: {c.name} {c.stat().st_size/1e3:.1f} KB "
              f"q0={sc.q_cols[lw.COL_Q_QTY][0]}")
    (APPROVAL_DIR / "plan.json").write_text(json.dumps(plan, indent=2))
    print("[gen] done")


if __name__ == "__main__":
    main()

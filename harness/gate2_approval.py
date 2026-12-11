"""Gate 2: risk circuit-breaker approval console end-to-end scenarios.

Runs the native kernel on the generated approval contract books and drives
the SQLite approval console through every required path:
  1. dense cancels push worst price past the slippage red line -> REJECT_SLIPPAGE
  2. stale (unrefreshed) book sequence                       -> REJECT_STALE
  3. liquid unchanged impact + healthy contract              -> APPROVED
  4. monotonic exchange breaker pulled (unlock refused,
     SQL trigger enforced) with the SAME impact metrics      -> BLOCK_BREAKER
  5. risk-officer quota exhausted for one contract           -> QUEUE_QUOTA
  6. adjacent liquid non-broken contract                      -> APPROVED
  7. insufficient contract margin                             -> REJECT_MARGIN
  8. every ticket number permanently locked: UPDATE/DELETE
     blocked by triggers and sha256 verification preserves originals.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lobwire as lw  # noqa: E402
from approval import (  # noqa: E402
    APPROVED, BLOCK_BREAKER, BreakerMonotonicError, QUEUE_QUOTA,
    REJECT_MARGIN, REJECT_SLIPPAGE, REJECT_STALE, ApprovalDB, fresh_db,
    slippage_ticks,
)
from core_ffi import run_core  # noqa: E402

ROOT = HERE.parent
APP_DIR = ROOT / "data" / "approval"
RESULTS = ROOT / "results"
DB_PATH = RESULTS / "approval_audit.db"


def sweep_q0(filename: str, engine: int = lw.ENGINE_BLOCK):
    blob = (APP_DIR / filename).read_bytes()
    rep = run_core(blob, engine=engine, snapshot=False)
    q0 = next(r for r in rep["results"] if r["query_id"] == 0)
    header = lw.parse_header(blob)
    return q0, header, rep["times_ns"]


def attempt_raw_sql(db: ApprovalDB, sql: str, params=()):
    try:
        db.conn.execute(sql, params)
        db.conn.commit()
        return {"blocked": False, "error": None}
    except sqlite3.DatabaseError as exc:  # IntegrityError/OperationalError
        db.conn.rollback()
        return {"blocked": True, "error": f"{type(exc).__name__}: {exc}"}


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    db = fresh_db(DB_PATH)
    steps = []
    failures = []

    def check(name, actual, expected, ok, detail=None):
        steps.append({"step": name, "expected": expected, "actual": actual,
                      "pass": bool(ok), "detail": detail or {}})
        if not ok:
            failures.append(f"{name}: expected {expected!r}, got {actual!r}")
        print(f"[gate2] {'PASS' if ok else 'FAIL'} {name}: {actual}")

    # ---- contract registry: margin balances, per-contract officer quota ----
    db.register_contract("RB2510", 50_000_000_000, 5_000_000_000, 24)
    db.register_contract("HC2510", 50_000_000_000, 5_000_000_000, 24)
    db.register_contract("HC2511", 50_000_000_000, 500_000_000, 24)
    db.register_contract("RB2511", 50_000_000_000, 5_000_000_000, 24)
    db.register_contract("FG2510", 50_000_000, 5_000_000_000, 24)

    # ---- 1. Slippage spike on the repeatedly stressed RB2510 ----
    slip, h_full, _ = sweep_q0("app_rb2510_full_compact.lob")
    slip_stride, _, _ = sweep_q0("app_rb2510_full_stride.lob")
    stride_identical = all(slip[k] == slip_stride[k] for k in
                           ("filled", "turnover", "best_price", "worst_price",
                            "gap", "levels_scanned", "flags"))
    db.advance_seq("RB2510", 8)
    slip_ticks = slippage_ticks("BUY", slip, 1)
    t1 = db.adjudicate(code="RB2510", direction="BUY", req_qty=300_000,
                       sweep=slip, book_seq=8, query_id=0)
    check("01_slippage_spike_rejected", t1["decision"], REJECT_SLIPPAGE,
          t1["decision"] == REJECT_SLIPPAGE and slip_ticks > 24,
          {"slip_ticks": slip_ticks, "redline": 24,
           "best": slip["best_price"], "worst": slip["worst_price"],
           "turnover": slip["turnover"], "ticket": t1["id"],
           "stride_view_identical": stride_identical, "reason": t1["reason"]})

    # ---- 2. Stale book state (1-round snapshot, seq=1 vs current 8) ----
    old, h_r1, _ = sweep_q0("app_rb2510_r1_compact.lob")
    old_slip = slippage_ticks("BUY", old, 1)
    t2 = db.adjudicate(code="RB2510", direction="BUY", req_qty=300_000,
                       sweep=old, book_seq=1, query_id=0)
    check("02_stale_book_state_rejected", t2["decision"], REJECT_STALE,
          t2["decision"] == REJECT_STALE,
          {"old_seq": 1, "current_seq": 8, "old_slip_ticks": old_slip,
           "ticket": t2["id"], "reason": t2["reason"]})

    # ---- 3. Liquid HC2510 with unchanged-good impact -> APPROVED ----
    good, h_liq, _ = sweep_q0("app_hc2510_compact.lob")
    good_slip = slippage_ticks("BUY", good, 1)
    db.advance_seq("HC2510", 8)
    t3 = db.adjudicate(code="HC2510", direction="BUY", req_qty=200_000,
                       sweep=good, book_seq=8, query_id=0)
    check("03_liquid_contract_approved", t3["decision"], APPROVED,
          t3["decision"] == APPROVED and good_slip <= 24,
          {"slip_ticks": good_slip, "best": good["best_price"],
           "worst": good["worst_price"], "turnover": good["turnover"],
           "margin_required": t3["margin_required"], "ticket": t3["id"],
           "quota_after": db.get_contract("HC2510")["approver_quota"],
           "margin_after": db.get_contract("HC2510")["margin_remaining"]})

    # ---- 4. Monotonic breaker on HC2510, SAME impact metrics -> BLOCK ----
    db.set_breaker("HC2510", True)
    unlock_api_error = None
    try:
        db.set_breaker("HC2510", False)
    except BreakerMonotonicError as exc:
        unlock_api_error = str(exc)
    raw_unlock = attempt_raw_sql(
        db, "UPDATE contracts SET breaker=0 WHERE code='HC2510'")
    t4 = db.adjudicate(code="HC2510", direction="BUY", req_qty=200_000,
                       sweep=good, book_seq=8, query_id=0)
    check("04_breaker_lock_intercepts", t4["decision"], BLOCK_BREAKER,
          t4["decision"] == BLOCK_BREAKER and unlock_api_error is not None
          and raw_unlock["blocked"],
          {"ticket": t4["id"], "reason": t4["reason"],
           "api_unlock_refused": unlock_api_error, "sql_unlock": raw_unlock,
           "impact_unchanged": {"slip_ticks": good_slip,
                                 "turnover": good["turnover"]}})

    # Re-assert the switch stayed locked after every attempt.
    breaker_now = int(db.get_contract("HC2510")["breaker"])
    check("04b_breaker_monotonic_state", breaker_now, 1, breaker_now == 1)

    # ---- 5. HC2511 officer quota exhausted -> QUEUE_QUOTA ----
    h11, h_hc11, _ = sweep_q0("app_hc2511_compact.lob")
    hc11_slip = slippage_ticks("BUY", h11, 1)
    db.advance_seq("HC2511", 8)
    required_11 = 200_000 * int(h11["best_price"]) * 10 * 1200 // 10_000
    t5 = db.adjudicate(code="HC2511", direction="BUY", req_qty=200_000,
                       sweep=h11, book_seq=8, query_id=0)
    check("05_quota_exhausted_queued", t5["decision"], QUEUE_QUOTA,
          t5["decision"] == QUEUE_QUOTA and 500_000_000 < required_11,
          {"ticket": t5["id"], "quota": 500_000_000,
           "margin_required": required_11, "slip_ticks": hc11_slip,
           "reason": t5["reason"]})

    # ---- 6. Adjacent liquid RB2511, breaker off + quota intact -> APPROVED ----
    rb11, _, _ = sweep_q0("app_rb2511_compact.lob")
    rb11_slip = slippage_ticks("BUY", rb11, 1)
    db.advance_seq("RB2511", 8)
    t6 = db.adjudicate(code="RB2511", direction="BUY", req_qty=200_000,
                       sweep=rb11, book_seq=8, query_id=0)
    check("06_adjacent_liquid_approved", t6["decision"], APPROVED,
          t6["decision"] == APPROVED and rb11_slip <= 24
          and int(db.get_contract("RB2511")["breaker"]) == 0,
          {"ticket": t6["id"], "slip_ticks": rb11_slip,
           "reason": t6["reason"]})

    # ---- 7. FG2510 margin buffer insufficient -> REJECT_MARGIN ----
    fg, _, _ = sweep_q0("app_fg2510_compact.lob")
    db.advance_seq("FG2510", 8)
    t7 = db.adjudicate(code="FG2510", direction="BUY", req_qty=200_000,
                       sweep=fg, book_seq=8, query_id=0)
    check("07_margin_insufficient_rejected", t7["decision"], REJECT_MARGIN,
          t7["decision"] == REJECT_MARGIN,
          {"ticket": t7["id"], "margin_remaining": 50_000_000,
           "margin_required": t7["margin_required"], "reason": t7["reason"]})

    # ---- 8. Permanent lock / audit integrity of every old ticket ----
    tickets = db.list_tickets()
    expected_ids = [f"APV-{i:06d}" for i in range(1, len(tickets) + 1)]
    ids_ok = [t["id"] for t in tickets] == expected_ids
    lock_audit = []
    for t in tickets:
        tid = t["id"]
        hash_before = db.verify_ticket(tid)
        upd = attempt_raw_sql(
            db, "UPDATE tickets SET decision='APPROVED' WHERE id=?", (tid,))
        dele = attempt_raw_sql(db, "DELETE FROM tickets WHERE id=?", (tid,))
        hash_after = db.verify_ticket(tid)
        row = db.conn.execute(
            "SELECT decision,reason,payload_hash FROM tickets WHERE id=?",
            (tid,)).fetchone()
        original_kept = (row["decision"] == t["decision"]
                         and row["reason"] == t["reason"]
                         and row["payload_hash"] == t["payload_hash"])
        lock_audit.append({"ticket": tid, "hash_valid": hash_before and hash_after,
                           "update_blocked": upd["blocked"],
                           "delete_blocked": dele["blocked"],
                           "original_fields_kept": original_kept,
                           "update_error": upd["error"],
                           "delete_error": dele["error"]})
    locks_ok = all(a["hash_valid"] and a["update_blocked"]
                   and a["delete_blocked"] and a["original_fields_kept"]
                   for a in lock_audit)
    check("08_tickets_permanently_locked",
          f"{len(tickets)} tickets, all triggers+hash verified",
          "all locked & intact", ids_ok and locks_ok,
          {"ids_sequential": ids_ok, "audit": lock_audit})

    (RESULTS / "approval_tickets.json").write_text(
        json.dumps(tickets, indent=2, ensure_ascii=False))

    report = {
        "gate": 2,
        "all_pass": not failures and ids_ok and locks_ok,
        "n_steps": len(steps),
        "n_tickets": len(tickets),
        "steps": steps,
        "ticket_ids": [t["id"] for t in tickets],
        "failures": failures,
    }
    (RESULTS / "gate2_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False))
    db.close()
    print(f"[gate2] ticket count={len(tickets)} ids={expected_ids}")
    print(f"[gate2] {'ALL SCENARIOS PASS' if report['all_pass'] else 'FAILURES: ' + str(failures)}")
    return 0 if report["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Risk circuit-breaker approval console (command line front-end).

Examples:
  python3 harness/approval_console.py init --db results/approval_audit.db
  python3 harness/approval_console.py register --db results/approval_audit.db \
      --code RB2510 --margin 50000000000 --quota 5000000000 --redline 24
  python3 harness/approval_console.py breaker --db ... --code HC2510 --on
  python3 harness/approval_console.py adjudicate --db ... \
      --blob data/approval/app_rb2510_full_compact.lob --query-id 0 \
      --contract RB2510 --direction BUY --qty 300000 --seq 8
  python3 harness/approval_console.py tickets --db ...
  python3 harness/approval_console.py verify --db ... --id APV-000001
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lobwire as lw  # noqa: E402
from approval import ApprovalDB, BreakerMonotonicError  # noqa: E402
from core_ffi import run_core  # noqa: E402


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def main() -> int:
    ap = argparse.ArgumentParser(description="lobcore risk approval console")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--db", required=True)

    p_reg = sub.add_parser("register")
    p_reg.add_argument("--db", required=True)
    p_reg.add_argument("--code", required=True)
    p_reg.add_argument("--margin", type=int, required=True)
    p_reg.add_argument("--quota", type=int, required=True)
    p_reg.add_argument("--redline", type=int, default=24)
    p_reg.add_argument("--multiplier", type=int, default=10)
    p_reg.add_argument("--rate-bp", type=int, default=1200)
    p_reg.add_argument("--seq", type=int, default=0)

    p_br = sub.add_parser("breaker")
    p_br.add_argument("--db", required=True)
    p_br.add_argument("--code", required=True)
    g = p_br.add_mutually_exclusive_group(required=True)
    g.add_argument("--on", action="store_true")
    g.add_argument("--off", action="store_true")

    p_q = sub.add_parser("quota")
    p_q.add_argument("--db", required=True)
    p_q.add_argument("--code", required=True)
    p_q.add_argument("--amount", type=int, required=True)

    p_seq = sub.add_parser("seq")
    p_seq.add_argument("--db", required=True)
    p_seq.add_argument("--code", required=True)
    p_seq.add_argument("--seq", type=int, required=True)

    p_t = sub.add_parser("tickets")
    p_t.add_argument("--db", required=True)

    p_v = sub.add_parser("verify")
    p_v.add_argument("--db", required=True)
    p_v.add_argument("--id", required=True)

    p_a = sub.add_parser("adjudicate")
    p_a.add_argument("--db", required=True)
    p_a.add_argument("--blob", required=True)
    p_a.add_argument("--engine", type=int, default=lw.ENGINE_BLOCK)
    p_a.add_argument("--query-id", type=int, default=0)
    p_a.add_argument("--contract", required=True)
    p_a.add_argument("--direction", choices=["BUY", "SELL"], required=True)
    p_a.add_argument("--qty", type=int, required=True)
    p_a.add_argument("--seq", type=int, default=None,
                     help="book sequence carried by the impact snapshot; "
                          "defaults to the contract's current_seq")
    p_a.add_argument("--tick", type=int, default=1)

    args = ap.parse_args()
    db = ApprovalDB(args.db)

    if args.cmd == "init":
        _print({"db": args.db, "schema": "ready",
                "triggers": ["tickets_no_update", "tickets_no_delete",
                             "contracts_breaker_monotonic"]})
    elif args.cmd == "register":
        db.register_contract(args.code, args.margin, args.quota,
                              redline_ticks=args.redline,
                              multiplier=args.multiplier,
                              margin_rate_bp=args.rate_bp,
                              current_seq=args.seq)
        _print({"registered": args.code, **dict(db.get_contract(args.code))})
    elif args.cmd == "breaker":
        try:
            db.set_breaker(args.code, locked=bool(args.on))
        except BreakerMonotonicError as exc:
            _print({"error": str(exc), "refused": True})
            return 2
        _print({"code": args.code, "breaker": int(db.get_contract(args.code)["breaker"])})
    elif args.cmd == "quota":
        db.set_quota(args.code, args.amount)
        _print({"code": args.code, "approver_quota":
                int(db.get_contract(args.code)["approver_quota"])})
    elif args.cmd == "seq":
        new_seq = db.advance_seq(args.code, args.seq)
        _print({"code": args.code, "current_seq": new_seq})
    elif args.cmd == "tickets":
        _print(db.list_tickets())
    elif args.cmd == "verify":
        _print({"id": args.id, "hash_valid": db.verify_ticket(args.id)})
    elif args.cmd == "adjudicate":
        blob = Path(args.blob).read_bytes()
        rep = run_core(blob, engine=args.engine, snapshot=False)
        sweep = next(r for r in rep["results"] if r["query_id"] == args.query_id)
        seq = args.seq if args.seq is not None else \
            int(db.get_contract(args.contract)["current_seq"])
        ticket = db.adjudicate(
            code=args.contract, direction=args.direction, req_qty=args.qty,
            sweep=sweep, book_seq=seq, query_id=args.query_id, tick=args.tick)
        _print(ticket)
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

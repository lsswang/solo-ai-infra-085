"""Risk circuit-breaker approval console (persistence + adjudication).

The console consumes the native kernel's impact output (exact u128 turnover,
best/worst fill prices, liquidity gap, book sequence) together with contract
margin balance, the monotonic exchange circuit-breaker switch and the risk
officer's per-contract approval quota, and emits a numbered, permanently
locked approval ticket.

Audit guarantees:
  * every adjudication (including rejections / queueing) inserts one ticket
    with a monotonic number `APV-000001 ...`;
  * SQLite triggers refuse UPDATE and DELETE on `tickets`;
  * a sha256 payload hash lets `verify_ticket` prove the original fields;
  * the breaker switch is monotonic at both the API and the SQL trigger
    level (0 -> 1 only; unlocking is refused).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import lobwire as lw

# Decision codes.
APPROVED = "APPROVED"
REJECT_SLIPPAGE = "REJECT_SLIPPAGE"
REJECT_STALE = "REJECT_STALE"
REJECT_LIQUIDITY = "REJECT_LIQUIDITY"
REJECT_MARGIN = "REJECT_MARGIN"
BLOCK_BREAKER = "BLOCK_BREAKER"
QUEUE_QUOTA = "QUEUE_QUOTA"

ALL_DECISIONS = [
    APPROVED, REJECT_SLIPPAGE, REJECT_STALE, REJECT_LIQUIDITY,
    REJECT_MARGIN, BLOCK_BREAKER, QUEUE_QUOTA,
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    code TEXT PRIMARY KEY,
    margin_remaining INTEGER NOT NULL,
    breaker INTEGER NOT NULL DEFAULT 0 CHECK (breaker IN (0,1)),
    approver_quota INTEGER NOT NULL,
    current_seq INTEGER NOT NULL DEFAULT 0,
    redline_ticks INTEGER NOT NULL DEFAULT 24,
    multiplier INTEGER NOT NULL DEFAULT 10,
    margin_rate_bp INTEGER NOT NULL DEFAULT 1200,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    seq_no INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    contract TEXT NOT NULL,
    direction TEXT NOT NULL,
    query_id INTEGER,
    book_seq INTEGER NOT NULL,
    req_qty INTEGER NOT NULL,
    best_price INTEGER NOT NULL,
    worst_price INTEGER NOT NULL,
    slippage_ticks INTEGER NOT NULL,
    filled TEXT NOT NULL,
    turnover TEXT NOT NULL,
    gap TEXT NOT NULL,
    margin_required INTEGER NOT NULL,
    margin_before INTEGER NOT NULL,
    quota_before INTEGER NOT NULL,
    breaker_state INTEGER NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    sealed INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS seq_counter (
    name TEXT PRIMARY KEY,
    next_val INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS tickets_no_update
BEFORE UPDATE ON tickets
BEGIN
    SELECT RAISE(ABORT, 'approval ticket is permanently locked: UPDATE refused');
END;
CREATE TRIGGER IF NOT EXISTS tickets_no_delete
BEFORE DELETE ON tickets
BEGIN
    SELECT RAISE(ABORT, 'approval ticket is permanently locked: DELETE refused');
END;
CREATE TRIGGER IF NOT EXISTS contracts_breaker_monotonic
BEFORE UPDATE OF breaker ON contracts
WHEN NEW.breaker < OLD.breaker
BEGIN
    SELECT RAISE(ABORT, 'circuit breaker switch is monotonic: unlock refused');
END;
"""

_TICKET_FIELDS = [
    "id", "seq_no", "created_at", "contract", "direction", "query_id",
    "book_seq", "req_qty", "best_price", "worst_price", "slippage_ticks",
    "filled", "turnover", "gap", "margin_required", "margin_before",
    "quota_before", "breaker_state", "decision", "reason", "sealed",
]


class BreakerMonotonicError(RuntimeError):
    pass


class UnknownContractError(KeyError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def slippage_ticks(direction: str, sweep: dict, tick: int) -> int:
    """Adverse price excursion in ticks for a sweep result."""
    best = int(sweep["best_price"])
    worst = int(sweep["worst_price"])
    if direction.upper() == "BUY":  # buy consumes ascending ask: worst >= best
        return max(0, (worst - best) // max(1, tick))
    # sell consumes descending bid: best (high) >= worst (low)
    return max(0, (best - worst) // max(1, tick))


def classify_batch(sweep: dict, direction: str, tick: int, redline: int) -> tuple[str, int]:
    """Hot-path risk rule used by the Gate-3 batch audit (pure, no DB)."""
    slip = slippage_ticks(direction, sweep, tick)
    if int(sweep["gap"]) > 0 or int(sweep["flags"]) & (lw.F_EMPTY | lw.F_GAP):
        return "LIQUIDITY_GAP", slip
    if slip > redline:
        return REJECT_SLIPPAGE, slip
    return "IMPACT_OK", slip


def payload_hash(ticket: dict) -> str:
    canonical = json.dumps(
        {k: ticket[k] for k in _TICKET_FIELDS},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def register_contract(self, code: str, margin_remaining: int,
                          approver_quota: int, redline_ticks: int = 24,
                          multiplier: int = 10, margin_rate_bp: int = 1200,
                          current_seq: int = 0) -> None:
        self.conn.execute(
            """INSERT INTO contracts(code, margin_remaining, breaker,
                   approver_quota, current_seq, redline_ticks, multiplier,
                   margin_rate_bp, created_at)
               VALUES(?,?,0,?,?,?,?,?,?)
               ON CONFLICT(code) DO UPDATE SET
                   margin_remaining=excluded.margin_remaining,
                   approver_quota=excluded.approver_quota,
                   redline_ticks=excluded.redline_ticks,
                   multiplier=excluded.multiplier,
                   margin_rate_bp=excluded.margin_rate_bp""",
            (code, int(margin_remaining), int(approver_quota), int(current_seq),
             int(redline_ticks), int(multiplier), int(margin_rate_bp), now_iso()),
        )
        self.conn.commit()

    def get_contract(self, code: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM contracts WHERE code=?", (code,)).fetchone()
        if row is None:
            raise UnknownContractError(code)
        return row

    def advance_seq(self, code: str, seq: int) -> int:
        self.conn.execute(
            "UPDATE contracts SET current_seq=MAX(current_seq,?) WHERE code=?",
            (int(seq), code))
        self.conn.commit()
        return int(self.get_contract(code)["current_seq"])

    def set_breaker(self, code: str, locked: bool) -> None:
        """Monotonic breaker switch: only 0 -> 1 is allowed."""
        if not locked:
            cur = int(self.get_contract(code)["breaker"])
            if cur == 1:
                raise BreakerMonotonicError(
                    f"{code}: exchange breaker is locked and cannot be unlocked")
            return
        cur = int(self.get_contract(code)["breaker"])
        if cur == 0:
            self.conn.execute("UPDATE contracts SET breaker=1 WHERE code=?", (code,))
            self.conn.commit()

    def set_quota(self, code: str, amount: int) -> None:
        self.conn.execute(
            "UPDATE contracts SET approver_quota=? WHERE code=?", (int(amount), code))
        self.conn.commit()

    def list_tickets(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM tickets ORDER BY seq_no").fetchall()
        return [dict(r) for r in rows]

    def verify_ticket(self, ticket_id: str) -> bool:
        row = self.conn.execute(
            "SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if row is None:
            return False
        stored = dict(row)
        expected_hash = stored.pop("payload_hash")
        return payload_hash(stored) == expected_hash

    def _next_ticket_id(self) -> tuple[int, str]:
        self.conn.execute(
            "INSERT INTO seq_counter(name,next_val) VALUES('ticket',0) "
            "ON CONFLICT(name) DO NOTHING")
        self.conn.execute(
            "UPDATE seq_counter SET next_val=next_val+1 WHERE name='ticket'")
        seq_no = int(self.conn.execute(
            "SELECT next_val FROM seq_counter WHERE name='ticket'").fetchone()[0])
        return seq_no, f"APV-{seq_no:06d}"

    def adjudicate(self, *, code: str, direction: str, req_qty: int,
                   sweep: dict, book_seq: int, query_id: int | None = None,
                   tick: int = 1) -> dict:
        """Run the full approval pipeline and persist a locked ticket."""
        c = self.get_contract(code)
        direction = direction.upper()
        slip = slippage_ticks(direction, sweep, tick)
        best = int(sweep["best_price"])
        margin_required = (
            int(req_qty) * best * int(c["multiplier"])
            * int(c["margin_rate_bp"]) // 10_000
        )

        # Decision precedence mirrors the acceptance scenario order.
        if int(book_seq) != int(c["current_seq"]):
            decision, reason = REJECT_STALE, (
                f"stale book snapshot seq={book_seq} while console current_seq="
                f"{c['current_seq']}; refresh the book before approval")
        elif int(sweep["gap"]) > 0 or int(sweep["flags"]) & lw.F_EMPTY:
            decision, reason = REJECT_LIQUIDITY, (
                f"liquidity gap={sweep['gap']} (flags={sweep['flags']}); "
                "requested size cannot be fully filled")
        elif slip > int(c["redline_ticks"]):
            decision, reason = REJECT_SLIPPAGE, (
                f"worst-price slippage {slip} ticks exceeds redline "
                f"{c['redline_ticks']} ticks")
        elif int(c["margin_remaining"]) < margin_required:
            decision, reason = REJECT_MARGIN, (
                f"contract margin remaining {c['margin_remaining']} < required "
                f"{margin_required}")
        elif int(c["breaker"]) == 1:
            decision, reason = BLOCK_BREAKER, (
                "exchange circuit-breaker lock is active (monotonic switch)")
        elif int(c["approver_quota"]) < margin_required:
            decision, reason = QUEUE_QUOTA, (
                f"risk-officer quota {c['approver_quota']} < required "
                f"{margin_required}; routed to pending review queue")
        else:
            decision, reason = APPROVED, "fresh book, slippage/margin/breaker/quota all pass"

        seq_no, tid = self._next_ticket_id()
        ticket = {
            "id": tid,
            "seq_no": seq_no,
            "created_at": now_iso(),
            "contract": code,
            "direction": direction,
            "query_id": query_id,
            "book_seq": int(book_seq),
            "req_qty": int(req_qty),
            "best_price": best,
            "worst_price": int(sweep["worst_price"]),
            "slippage_ticks": slip,
            "filled": str(int(sweep["filled"])),
            "turnover": str(int(sweep["turnover"])),
            "gap": str(int(sweep["gap"])),
            "margin_required": margin_required,
            "margin_before": int(c["margin_remaining"]),
            "quota_before": int(c["approver_quota"]),
            "breaker_state": int(c["breaker"]),
            "decision": decision,
            "reason": reason,
            "sealed": 1,
        }
        ticket["payload_hash"] = payload_hash(ticket)
        self.conn.execute(
            """INSERT INTO tickets(id,seq_no,created_at,contract,direction,query_id,
                   book_seq,req_qty,best_price,worst_price,slippage_ticks,filled,
                   turnover,gap,margin_required,margin_before,quota_before,
                   breaker_state,decision,reason,payload_hash,sealed)
               VALUES(:id,:seq_no,:created_at,:contract,:direction,:query_id,
                   :book_seq,:req_qty,:best_price,:worst_price,:slippage_ticks,
                   :filled,:turnover,:gap,:margin_required,:margin_before,
                   :quota_before,:breaker_state,:decision,:reason,
                   :payload_hash,:sealed)""",
            ticket,
        )
        if decision == APPROVED:
            # Consume margin occupancy and officer quota atomically.
            self.conn.execute(
                "UPDATE contracts SET margin_remaining=margin_remaining-?, "
                "approver_quota=approver_quota-? WHERE code=?",
                (margin_required, margin_required, code))
        self.conn.commit()
        return ticket


def fresh_db(path: str | Path) -> ApprovalDB:
    """Delete any previous DB (and WAL sidecars) and open a clean console."""
    p = Path(path)
    for suffix in ("", "-wal", "-shm"):
        q = Path(str(p) + suffix)
        if q.exists():
            q.unlink()
    return ApprovalDB(p)

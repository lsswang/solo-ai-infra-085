"""LOB1 columnar wire format: shared pack/parse helpers for the Python
reference oracle, the scenario generator and the acceptance gates.

The Rust kernel (`src/wire.rs`) implements the same layout independently.

Layout (all little-endian, packed):
  * 192-byte header (`HEADER_FMT`)
  * 14 directory entries of 32 bytes (`DIR_FMT`) at offset 192
  * column payloads starting at offset 640
Each directory entry describes one column: id, elem size (4/8), count,
physical stride, reverse flag, absolute payload offset.  Compact views use
stride == elem size and reverse == 0; the reverse-stride view uses padded
strides and reverse == 1 (physical record j holds logical index n-1-j).
"""

from __future__ import annotations

import struct
from array import array
from typing import Sequence

MAGIC = b"LOB1"
VERSION = 1
HEADER_LEN = 192
DIR_OFFSET = HEADER_LEN
DIR_ENTRY_LEN = 32
N_COLS = 14
DATA_START = DIR_OFFSET + N_COLS * DIR_ENTRY_LEN  # 640

FLAG_REVERSE_STRIDE = 1

COL_ASK_PRICE = 0
COL_ASK_QTY = 1
COL_BID_PRICE = 2
COL_BID_QTY = 3
COL_OP_ROUND = 4
COL_OP_SIDE = 5
COL_OP_ACTION = 6
COL_OP_PRICE = 7
COL_OP_QTY = 8
COL_OP_ORDER_ID = 9
COL_OP_SEQ = 10
COL_Q_ID = 11
COL_Q_SIDE = 12
COL_Q_QTY = 13

SIDE_BID = 0
SIDE_ASK = 1
ACT_ADD = 0
ACT_MOD = 1
ACT_CANCEL = 2
Q_BUY = 0
Q_SELL = 1

F_GAP = 1
F_EMPTY = 2
F_ZERO_REQ = 4

ENGINE_FENWICK = 0
ENGINE_BLOCK = 1
ENGINE_NAIVE = 2

RESULT_MAGIC = 0x52534C31
RESULT_HEADER_FMT = "<IIIIQQQQQQIIII"
RESULT_HEADER_LEN = struct.calcsize(RESULT_HEADER_FMT)  # 80
RECORD_FMT = "<QQQQQQQqqII"
RECORD_LEN = struct.calcsize(RECORD_FMT)  # 80
assert RESULT_HEADER_LEN == 80 and RECORD_LEN == 80

HEADER_FMT = "<4sHHIQ16sqqIIIIIQQ104s"
assert struct.calcsize(HEADER_FMT) == HEADER_LEN
DIR_FMT = "<6IQ"
assert struct.calcsize(DIR_FMT) == DIR_ENTRY_LEN

# column id -> (array typecode, elem bytes)
COL_TYPES = {
    COL_ASK_PRICE: ("q", 8),
    COL_ASK_QTY: ("Q", 8),
    COL_BID_PRICE: ("q", 8),
    COL_BID_QTY: ("Q", 8),
    COL_OP_ROUND: ("I", 4),
    COL_OP_SIDE: ("I", 4),
    COL_OP_ACTION: ("I", 4),
    COL_OP_PRICE: ("q", 8),
    COL_OP_QTY: ("Q", 8),
    COL_OP_ORDER_ID: ("Q", 8),
    COL_OP_SEQ: ("Q", 8),
    COL_Q_ID: ("Q", 8),
    COL_Q_SIDE: ("I", 4),
    COL_Q_QTY: ("Q", 8),
}


def _as_array(values: Sequence, typecode: str) -> "array":
    if isinstance(values, array) and values.typecode == typecode:
        return values
    a = array(typecode)
    a.extend(values)
    return a


def pack_column(values: Sequence, col_id: int, reverse: bool) -> tuple[bytes, int, int]:
    """Return (payload bytes, stride, reverse_flag) for one column."""
    typecode, elem_size = COL_TYPES[col_id]
    arr = _as_array(values, typecode)
    count = len(arr)
    if not reverse:
        return arr.tobytes(), elem_size, 0
    # Reverse-ordered, padded stride: 16 bytes for 8-byte elements, 8 for 4.
    stride = 16 if elem_size == 8 else 8
    step = stride // elem_size
    buf = array(typecode, [0]) * (count * step)
    rev = array(typecode, arr[::-1])
    buf[0::step] = rev
    return buf.tobytes(), stride, 1


def build_view(
    *,
    code: str,
    seed: int,
    price_lo: int,
    tick: int,
    ask_prices: Sequence[int],
    ask_qty: Sequence[int],
    bid_prices: Sequence[int],
    bid_qty: Sequence[int],
    ops: Sequence[tuple],
    queries: Sequence[tuple],
    reverse: bool = False,
    multiplier: int = 10,
    redline_ticks: int = 24,
    n_rounds: int | None = None,
) -> bytes:
    """Build a complete LOB1 blob.

    `ops` rows: (round, side, action, price, qty, order_id, seq) in logical
    emission order.  `queries` rows: (query_id, side, qty) in id order.
    """
    n_ask = len(ask_prices)
    n_bid = len(bid_prices)
    n_ops = len(ops)
    n_q = len(queries)
    if n_rounds is None:
        n_rounds = max((o[0] for o in ops), default=0) + 1

    # Split op rows into parallel columns.
    op_round = array("I")
    op_side = array("I")
    op_action = array("I")
    op_price = array("q")
    op_qty = array("Q")
    op_oid = array("Q")
    op_seq = array("Q")
    for row in ops:
        rnd, side, action, price, qty, oid, seq = row
        op_round.append(rnd)
        op_side.append(side)
        op_action.append(action)
        op_price.append(price)
        op_qty.append(qty)
        op_oid.append(oid)
        op_seq.append(seq)

    q_id = array("Q")
    q_side = array("I")
    q_qty = array("Q")
    for row in queries:
        qid, side, qty = row
        q_id.append(qid)
        q_side.append(side)
        q_qty.append(qty)

    columns = [
        (COL_ASK_PRICE, ask_prices),
        (COL_ASK_QTY, ask_qty),
        (COL_BID_PRICE, bid_prices),
        (COL_BID_QTY, bid_qty),
        (COL_OP_ROUND, op_round),
        (COL_OP_SIDE, op_side),
        (COL_OP_ACTION, op_action),
        (COL_OP_PRICE, op_price),
        (COL_OP_QTY, op_qty),
        (COL_OP_ORDER_ID, op_oid),
        (COL_OP_SEQ, op_seq),
        (COL_Q_ID, q_id),
        (COL_Q_SIDE, q_side),
        (COL_Q_QTY, q_qty),
    ]

    flags = FLAG_REVERSE_STRIDE if reverse else 0
    code_b = code.encode("ascii")[:16].ljust(16, b"\x00")
    header = struct.pack(
        HEADER_FMT,
        MAGIC,
        VERSION,
        HEADER_LEN,
        flags,
        seed & 0xFFFFFFFFFFFFFFFF,
        code_b,
        price_lo,
        tick,
        n_ask,
        n_bid,
        n_rounds,
        n_ops,
        n_q,
        multiplier,
        redline_ticks,
        b"\x00" * 104,
    )

    # Lay out directory + payloads and fix offsets.
    payloads: list[bytes] = []
    descs: list[tuple] = []
    offset = DATA_START
    for cid, values in columns:
        payload, stride, rev_flag = pack_column(values, cid, reverse)
        _, elem_size = COL_TYPES[cid]
        descs.append((cid, elem_size, len(_as_array(values, COL_TYPES[cid][0])), stride, rev_flag, 0, offset))
        payloads.append(payload)
        offset += len(payload)

    directory = b"".join(struct.pack(DIR_FMT, *d) for d in descs)
    return header + directory + b"".join(payloads)


def build_view_columns(
    *,
    code: str,
    seed: int,
    price_lo: int,
    tick: int,
    multiplier: int,
    redline_ticks: int,
    n_rounds: int,
    level_cols: dict[int, Sequence],
    op_cols: dict[int, Sequence],
    q_cols: dict[int, Sequence],
    reverse: bool = False,
) -> bytes:
    """Fast columnar packer: columns are already parallel `array`s."""
    ask_prices = level_cols[COL_ASK_PRICE]
    ask_qty = level_cols[COL_ASK_QTY]
    bid_prices = level_cols[COL_BID_PRICE]
    bid_qty = level_cols[COL_BID_QTY]
    n_ask = len(ask_prices)
    n_bid = len(bid_prices)
    n_ops = len(op_cols[COL_OP_SEQ])
    n_q = len(q_cols[COL_Q_ID])

    columns = [
        (COL_ASK_PRICE, ask_prices),
        (COL_ASK_QTY, ask_qty),
        (COL_BID_PRICE, bid_prices),
        (COL_BID_QTY, bid_qty),
        (COL_OP_ROUND, op_cols[COL_OP_ROUND]),
        (COL_OP_SIDE, op_cols[COL_OP_SIDE]),
        (COL_OP_ACTION, op_cols[COL_OP_ACTION]),
        (COL_OP_PRICE, op_cols[COL_OP_PRICE]),
        (COL_OP_QTY, op_cols[COL_OP_QTY]),
        (COL_OP_ORDER_ID, op_cols[COL_OP_ORDER_ID]),
        (COL_OP_SEQ, op_cols[COL_OP_SEQ]),
        (COL_Q_ID, q_cols[COL_Q_ID]),
        (COL_Q_SIDE, q_cols[COL_Q_SIDE]),
        (COL_Q_QTY, q_cols[COL_Q_QTY]),
    ]

    flags = FLAG_REVERSE_STRIDE if reverse else 0
    code_b = code.encode("ascii")[:16].ljust(16, b"\x00")
    header = struct.pack(
        HEADER_FMT,
        MAGIC, VERSION, HEADER_LEN, flags, seed & 0xFFFFFFFFFFFFFFFF,
        code_b, price_lo, tick, n_ask, n_bid, n_rounds, n_ops, n_q,
        multiplier, redline_ticks, b"\x00" * 104,
    )

    payloads: list[bytes] = []
    descs: list[tuple] = []
    offset = DATA_START
    for cid, values in columns:
        payload, stride, rev_flag = pack_column(values, cid, reverse)
        _, elem_size = COL_TYPES[cid]
        count = len(_as_array(values, COL_TYPES[cid][0]))
        descs.append((cid, elem_size, count, stride, rev_flag, 0, offset))
        payloads.append(payload)
        offset += len(payload)

    directory = b"".join(struct.pack(DIR_FMT, *d) for d in descs)
    return header + directory + b"".join(payloads)


def parse_header(blob: bytes) -> dict:
    fields = struct.unpack(HEADER_FMT, blob[:HEADER_LEN])
    keys = [
        "magic", "version", "header_size", "flags", "seed", "code",
        "price_lo", "tick", "n_ask", "n_bid", "n_rounds", "n_ops",
        "n_queries", "multiplier", "redline_ticks", "reserved",
    ]
    h = dict(zip(keys, fields))
    h["code"] = h["code"].split(b"\x00", 1)[0].decode("ascii", "replace")
    h["reverse"] = bool(h["flags"] & FLAG_REVERSE_STRIDE)
    return h


def parse_directory(blob: bytes) -> dict[int, dict]:
    out = {}
    for k in range(N_COLS):
        e = DIR_OFFSET + k * DIR_ENTRY_LEN
        cid, elem_size, count, stride, reverse, _reserved, offset = struct.unpack(
            DIR_FMT, blob[e : e + DIR_ENTRY_LEN]
        )
        out[cid] = {
            "elem_size": elem_size,
            "count": count,
            "stride": stride,
            "reverse": bool(reverse),
            "offset": offset,
        }
    return out


def read_column(blob: bytes, cid: int) -> array:
    """Read a whole column back into a dense logical-order array."""
    d = parse_directory(blob)[cid]
    typecode, _elem = COL_TYPES[cid]
    arr = array(typecode)
    count = d["count"]
    for i in range(count):
        j = count - 1 - i if d["reverse"] else i
        off = d["offset"] + j * d["stride"]
        arr.append(struct.unpack_from("<" + typecode, blob, off)[0])
    return arr


def parse_result(raw: bytes) -> dict:
    """Parse a Rust result blob into header stats and per-query dicts."""
    h = struct.unpack(RESULT_HEADER_FMT, raw[:RESULT_HEADER_LEN])
    (magic, version, engine, status, seq, build_ns, apply_ns, query_ns,
     serialize_ns, total_ns, n_results, n_ask, n_bid, rec_len) = h
    if magic != RESULT_MAGIC:
        raise ValueError(f"bad result magic {magic:#x}")
    records = []
    base = RESULT_HEADER_LEN
    for i in range(n_results):
        vals = struct.unpack_from(RECORD_FMT, raw, base + i * RECORD_LEN)
        (qid, f_lo, f_hi, t_lo, t_hi, g_lo, g_hi, best, worst,
         levels, flags) = vals
        records.append(
            {
                "query_id": qid,
                "filled": f_lo | (f_hi << 64),
                "turnover": t_lo | (t_hi << 64),
                "gap": g_lo | (g_hi << 64),
                "best_price": best,
                "worst_price": worst,
                "levels_scanned": levels,
                "flags": flags,
            }
        )
    snap_off = base + n_results * RECORD_LEN
    ask_final = []
    bid_final = []
    if n_ask:
        for i in range(n_ask):
            p, q = struct.unpack_from("<qQ", raw, snap_off + i * 16)
            ask_final.append((p, q))
        snap_off += n_ask * 16
    if n_bid:
        for i in range(n_bid):
            p, q = struct.unpack_from("<qQ", raw, snap_off + i * 16)
            bid_final.append((p, q))
    return {
        "engine": engine,
        "status": status,
        "seq": seq,
        "times_ns": {
            "build": build_ns,
            "apply": apply_ns,
            "query": query_ns,
            "serialize": serialize_ns,
            "total": total_ns,
        },
        "results": records,
        "ask_final": ask_final,
        "bid_final": bid_final,
    }

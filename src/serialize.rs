//! Serialize a [`RunReport`] into the FFI result blob.
//!
//! Header (80 bytes, packed LE):
//!   u32 magic=RL1, u32 version, u32 engine, u32 status
//!   u64 seq, build_ns, apply_ns, query_ns, serialize_ns, total_ns
//!   u32 n_results, n_ask, n_bid, rec_len(=80)
//! Then `n_results` fixed 80-byte records (see [`RESULT_REC_LEN`]).
//! If the report carries a snapshot, append ask `n_ask` and bid `n_bid`
//! pairs of `(i64 price, u64 qty)` in priority order (16 bytes each).

use crate::types::*;

pub const RESULT_HEADER_LEN: usize = 80;

pub fn encode_report(report: &RunReport, serialize_ns: u64, status: u32) -> Vec<u8> {
    let n = report.results.len();
    let snap_len = report.ask_final.len() * 16 + report.bid_final.len() * 16;
    let mut out = Vec::with_capacity(
        RESULT_HEADER_LEN + n * RESULT_REC_LEN + snap_len,
    );

    put_u32(&mut out, RESULT_MAGIC);
    put_u32(&mut out, RESULT_VERSION);
    put_u32(&mut out, report.engine);
    put_u32(&mut out, status);
    put_u64(&mut out, report.seq);
    put_u64(&mut out, report.times.build_ns);
    put_u64(&mut out, report.times.apply_ns);
    put_u64(&mut out, report.times.query_ns);
    put_u64(&mut out, serialize_ns);
    put_u64(&mut out, report.times.total_ns);
    put_u32(&mut out, n as u32);
    put_u32(&mut out, report.ask_final.len() as u32);
    put_u32(&mut out, report.bid_final.len() as u32);
    put_u32(&mut out, RESULT_REC_LEN as u32);

    for (idx, r) in report.results.iter().enumerate() {
        let (fl, fh) = u128_lo_hi(r.filled);
        let (tl, th) = u128_lo_hi(r.turnover);
        let (gl, gh) = u128_lo_hi(r.gap);
        put_u64(&mut out, r.query_id);
        put_u64(&mut out, fl);
        put_u64(&mut out, fh);
        put_u64(&mut out, tl);
        put_u64(&mut out, th);
        put_u64(&mut out, gl);
        put_u64(&mut out, gh);
        put_i64(&mut out, r.best_price);
        put_i64(&mut out, r.worst_price);
        put_u32(&mut out, r.levels_scanned);
        put_u32(&mut out, r.flags);
        debug_assert_eq!(out.len() - RESULT_HEADER_LEN, (idx + 1) * RESULT_REC_LEN);
    }

    for (p, q) in &report.ask_final {
        put_i64(&mut out, *p);
        put_u64(&mut out, *q);
    }
    for (p, q) in &report.bid_final {
        put_i64(&mut out, *p);
        put_u64(&mut out, *q);
    }
    out
}

/// Decode a result record at byte offset `base` into a [`SweepOut`]
/// (used by tests / the Rust bench if needed).
/// Layout matches the encoder and the Python `<QQQQQQQqqII>` parser.
pub fn decode_record(buf: &[u8], base: usize, query_id: u64) -> SweepOut {
    let filled = (rd_u64(buf, base + 8) as u128) | ((rd_u64(buf, base + 16) as u128) << 64);
    let turnover = (rd_u64(buf, base + 24) as u128) | ((rd_u64(buf, base + 32) as u128) << 64);
    let gap = (rd_u64(buf, base + 40) as u128) | ((rd_u64(buf, base + 48) as u128) << 64);
    SweepOut {
        query_id,
        filled,
        turnover,
        best_price: rd_i64(buf, base + 56),
        worst_price: rd_i64(buf, base + 64),
        gap,
        levels_scanned: rd_u32(buf, base + 72),
        flags: rd_u32(buf, base + 76),
    }
}

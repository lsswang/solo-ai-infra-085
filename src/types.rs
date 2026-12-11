//! Core types, wire constants and exact-integer result records.
//!
//! The on-disk / FFI wire format is columnar (`LOB1`): a fixed 192-byte
//! header followed by a 14-entry column directory (32 bytes each) and then
//! the column payloads.  Every column may be either densely packed (compact
//! view) or stored reverse-ordered with a per-element stride (strided view).
//! The Python harness (`harness/lobwire.py`) is the other implementation of
//! the same format; the Rust parser here is deliberately independent.

use std::fmt;

pub const MAGIC: &[u8; 4] = b"LOB1";
pub const VERSION: u16 = 1;
pub const HEADER_LEN: usize = 192;
pub const DIR_OFFSET: usize = HEADER_LEN;
pub const DIR_ENTRY_LEN: usize = 32;
pub const N_COLS: u32 = 14;
pub const DATA_START: usize = DIR_OFFSET + N_COLS as usize * DIR_ENTRY_LEN; // 640

pub const FLAG_REVERSE_STRIDE: u32 = 1 << 0;

// Column ids (directory order is fixed).
pub const COL_ASK_PRICE: u32 = 0;
pub const COL_ASK_QTY: u32 = 1;
pub const COL_BID_PRICE: u32 = 2;
pub const COL_BID_QTY: u32 = 3;
pub const COL_OP_ROUND: u32 = 4;
pub const COL_OP_SIDE: u32 = 5;
pub const COL_OP_ACTION: u32 = 6;
pub const COL_OP_PRICE: u32 = 7;
pub const COL_OP_QTY: u32 = 8;
pub const COL_OP_ORDER_ID: u32 = 9;
pub const COL_OP_SEQ: u32 = 10;
pub const COL_Q_ID: u32 = 11;
pub const COL_Q_SIDE: u32 = 12;
pub const COL_Q_QTY: u32 = 13;

// Op side: which side of the book the resting order belongs to.
pub const SIDE_BID: u32 = 0; // buy order  -> bid book (priority: high price first)
pub const SIDE_ASK: u32 = 1; // sell order -> ask book (priority: low price first)

// Op action (level-state semantics).
pub const ACT_ADD: u32 = 0; // level_qty += op_qty            (挂单)
pub const ACT_MOD: u32 = 1; // level_qty = op_qty             (改量, absolute)
pub const ACT_CANCEL: u32 = 2; // level_qty = saturating_sub    (撤单)

// Query aggressor side.
pub const Q_BUY: u32 = 0; // market buy  -> sweep ask book
pub const Q_SELL: u32 = 1; // market sell -> sweep bid book

// Sweep result flags.
pub const F_GAP: u32 = 1 << 0; // book liquidity smaller than requested
pub const F_EMPTY: u32 = 1 << 1; // side book has no resting quantity
pub const F_ZERO_REQ: u32 = 1 << 2; // zero-lot sweep request

// Engine selection for FFI / bench.
pub const ENGINE_FENWICK: u32 = 0;
pub const ENGINE_BLOCK: u32 = 1;
pub const ENGINE_NAIVE: u32 = 2;

// Result blob magic / version.
pub const RESULT_MAGIC: u32 = 0x52_53_4C_31; // "RL1" little-endian-ish tag
pub const RESULT_VERSION: u32 = 1;
pub const RESULT_REC_LEN: usize = 80;

/// Error codes returned to the harness.  `code == 0` means success.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CoreError {
    pub code: u32,
    pub msg: String,
}

impl CoreError {
    pub fn new(code: u32, msg: impl Into<String>) -> Self {
        CoreError { code, msg: msg.into() }
    }
    pub fn bad_format(msg: impl Into<String>) -> Self {
        Self::new(1, msg)
    }
    pub fn overflow(msg: impl Into<String>) -> Self {
        Self::new(2, msg)
    }
    pub fn bad_arg(msg: impl Into<String>) -> Self {
        Self::new(3, msg)
    }
}

impl fmt::Display for CoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "lobcore[{}]: {}", self.code, self.msg)
    }
}

impl std::error::Error for CoreError {}

pub type Result<T> = std::result::Result<T, CoreError>;

/// Immutable metadata parsed from the LOB1 header.
#[derive(Debug, Clone)]
pub struct BookMeta {
    pub flags: u32,
    pub seed: u64,
    pub code: String,
    pub price_lo: i64,
    pub tick: i64,
    pub n_ask: u32,
    pub n_bid: u32,
    pub n_rounds: u32,
    pub n_ops: u32,
    pub n_queries: u32,
    pub multiplier: u64,
    pub redline_ticks: u64,
    pub reverse: bool,
}

/// One decoded operation (logical column index order).
#[derive(Debug, Clone, Copy)]
pub struct Op {
    pub round: u32,
    pub side: u32,
    pub action: u32,
    pub price: i64,
    pub qty: u64,
    pub order_id: u64,
    pub seq: u64,
}

/// One decoded sweep request.
#[derive(Debug, Clone, Copy)]
pub struct Query {
    pub id: u64,
    pub side: u32,
    pub qty: u64,
}

/// Exact outcome of one sweep.  All money/volume accumulators are 128-bit;
/// no floating point is used anywhere in the kernel.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct SweepOut {
    pub query_id: u64,
    pub filled: u128,
    pub turnover: u128,
    pub best_price: i64,
    pub worst_price: i64,
    pub gap: u128,
    pub levels_scanned: u32,
    pub flags: u32,
}

/// Per-phase wall time captured inside one pipeline run.
#[derive(Debug, Clone, Copy, Default)]
pub struct PhaseTimes {
    pub build_ns: u64,
    pub apply_ns: u64,
    pub query_ns: u64,
    pub serialize_ns: u64,
    pub total_ns: u64,
}

/// Full report of one cold pipeline run.
pub struct RunReport {
    pub meta: BookMeta,
    pub engine: u32,
    pub staged_levels: bool,
    pub seq: u64,
    pub results: Vec<SweepOut>,
    pub ask_final: Vec<(i64, u64)>,
    pub bid_final: Vec<(i64, u64)>,
    pub times: PhaseTimes,
}

/// Options for a pipeline run.
#[derive(Debug, Clone, Copy)]
pub struct RunOptions {
    pub engine: u32,
    /// Materialize reverse-strided columns into dense staging vectors before
    /// building the engine (route comparison; default false = in-place walk).
    pub staged_levels: bool,
    /// Include the final per-level book snapshot in the serialized blob.
    pub snapshot: bool,
    /// Block size for the blocked route; 0 means the default (64).
    pub block_size: u32,
}

impl Default for RunOptions {
    fn default() -> Self {
        RunOptions {
            engine: ENGINE_BLOCK,
            staged_levels: false,
            snapshot: false,
            block_size: 0,
        }
    }
}

// ---------- little-endian helpers (unaligned-safe) ----------

#[inline]
pub fn rd_u16(b: &[u8], o: usize) -> u16 {
    u16::from_le_bytes([b[o], b[o + 1]])
}
#[inline]
pub fn rd_u32(b: &[u8], o: usize) -> u32 {
    u32::from_le_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]])
}
#[inline]
pub fn rd_u64(b: &[u8], o: usize) -> u64 {
    u64::from_le_bytes([
        b[o], b[o + 1], b[o + 2], b[o + 3],
        b[o + 4], b[o + 5], b[o + 6], b[o + 7],
    ])
}
#[inline]
pub fn rd_i64(b: &[u8], o: usize) -> i64 {
    i64::from_le_bytes([
        b[o], b[o + 1], b[o + 2], b[o + 3],
        b[o + 4], b[o + 5], b[o + 6], b[o + 7],
    ])
}

#[inline]
pub fn put_u32(out: &mut Vec<u8>, v: u32) {
    out.extend_from_slice(&v.to_le_bytes());
}
#[inline]
pub fn put_u64(out: &mut Vec<u8>, v: u64) {
    out.extend_from_slice(&v.to_le_bytes());
}
#[inline]
pub fn put_i64(out: &mut Vec<u8>, v: i64) {
    out.extend_from_slice(&v.to_le_bytes());
}

/// Split a u128 into low/high u64 for the FFI result record.
#[inline]
pub fn u128_lo_hi(v: u128) -> (u64, u64) {
    ((v & u64::MAX as u128) as u64, (v >> 64) as u64)
}

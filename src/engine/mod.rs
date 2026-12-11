//! Limit-order-book engines.
//!
//! Three independent implementations of the same level-priority semantics are
//! provided so the acceptance harness can cross-check them against the Python
//! naive oracle and benchmark the structural trade-offs:
//!
//! * [`fenwick::FenwickSide`] — coordinate-compressed dense ranks + dual
//!   u128 Fenwick nodes (quantity / turnover), O(log n) point update and
//!   prefix-binary-lifting sweep.
//! * [`block::BlockSide`] — cache-friendly columnar blocked array with
//!   per-block u128 aggregates; O(1) update delta, block-skip sweep with a
//!   short in-block linear scan.
//! * [`naive::NaiveSide`] — flat level array with a per-query linear walk,
//!   the native analogue of the reference script (correctness baseline and
//!   structural speed baseline).
//!
//! Sweeps are *estimates against the current snapshot*: they never mutate
//! resting quantities, so a batch of 20k queries is order-independent.

pub mod block;
pub mod fenwick;
pub mod naive;

use std::collections::HashMap;

use crate::types::*;

/// One side of the book, with ranks in price-priority order (index 0 = best).
pub trait SideEngine {
    /// Apply one level-state operation; `op.side` is already dispatched.
    fn apply(&mut self, op: &Op) -> Result<()>;
    /// Estimate a market sweep of `want` lots against this side.
    fn sweep(&self, qid: u64, want: u64) -> Result<SweepOut>;
    fn level(&self, rank: usize) -> (i64, u64);
    fn len(&self) -> usize;
}

/// Resolve a 64-bit price to its compressed priority rank.
pub fn price_map(prices: &[i64]) -> HashMap<i64, u32> {
    let mut m = HashMap::with_capacity(prices.len() * 2);
    for (i, p) in prices.iter().enumerate() {
        m.insert(*p, i as u32);
    }
    m
}

/// Shared level-state transition (add / absolute modify / clamp cancel).
pub fn transition(cur: u64, action: u32, qty: u64) -> Result<u64> {
    match action {
        ACT_ADD => cur
            .checked_add(qty)
            .ok_or_else(|| CoreError::overflow("level quantity u64 overflow on ADD")),
        ACT_MOD => Ok(qty),
        ACT_CANCEL => Ok(cur.saturating_sub(qty)),
        other => Err(CoreError::bad_arg(format!("unknown action {other}"))),
    }
}

/// Build the engine selected by id from priority-ordered column vectors.
/// `block_size == 0` selects the blocked route default (64).
pub fn build_engine(
    engine: u32,
    ask_prices: Vec<i64>,
    ask_qty: Vec<u64>,
    bid_prices: Vec<i64>,
    bid_qty: Vec<u64>,
    block_size: usize,
) -> Result<Book> {
    if ask_prices.len() != ask_qty.len() || bid_prices.len() != bid_qty.len() {
        return Err(CoreError::bad_format("price/qty column length mismatch"));
    }
    for p in ask_prices.iter().chain(bid_prices.iter()) {
        if *p < 0 {
            return Err(CoreError::bad_format(format!(
                "negative futures price {p} unsupported by exact u128 turnover path"
            )));
        }
    }
    let bs = if block_size == 0 { block::DEFAULT_BLOCK } else { block_size };
    let ask: Box<dyn SideEngine> = match engine {
        ENGINE_FENWICK => Box::new(fenwick::FenwickSide::new(ask_prices, ask_qty)?),
        ENGINE_BLOCK => Box::new(block::BlockSide::with_block(ask_prices, ask_qty, bs)?),
        ENGINE_NAIVE => Box::new(naive::NaiveSide::new(ask_prices, ask_qty)?),
        other => return Err(CoreError::bad_arg(format!("unknown engine {other}"))),
    };
    let bid: Box<dyn SideEngine> = match engine {
        ENGINE_FENWICK => Box::new(fenwick::FenwickSide::new(bid_prices, bid_qty)?),
        ENGINE_BLOCK => Box::new(block::BlockSide::with_block(bid_prices, bid_qty, bs)?),
        ENGINE_NAIVE => Box::new(naive::NaiveSide::new(bid_prices, bid_qty)?),
        other => return Err(CoreError::bad_arg(format!("unknown engine {other}"))),
    };
    Ok(Book { ask, bid, engine })
}

/// The complete two-sided book.
pub struct Book {
    pub ask: Box<dyn SideEngine>,
    pub bid: Box<dyn SideEngine>,
    pub engine: u32,
}

impl Book {
    pub fn apply_op(&mut self, op: &Op) -> Result<()> {
        match op.side {
            SIDE_ASK => self.ask.apply(op),
            SIDE_BID => self.bid.apply(op),
            other => Err(CoreError::bad_arg(format!("unknown op side {other}"))),
        }
    }

    pub fn sweep_query(&self, q: &Query) -> Result<SweepOut> {
        let mut out = match q.side {
            Q_BUY => self.ask.sweep(q.id, q.qty)?,
            Q_SELL => self.bid.sweep(q.id, q.qty)?,
            other => return Err(CoreError::bad_arg(format!("unknown query side {other}"))),
        };
        out.query_id = q.id;
        Ok(out)
    }

    pub fn snapshot(&self) -> (Vec<(i64, u64)>, Vec<(i64, u64)>) {
        let ask = (0..self.ask.len()).map(|r| self.ask.level(r)).collect();
        let bid = (0..self.bid.len()).map(|r| self.bid.level(r)).collect();
        (ask, bid)
    }
}

/// Exact `price * qty` as u128 with overflow detection.
#[inline]
pub fn level_notional(price: i64, qty: u64) -> Result<u128> {
    (price as u128)
        .checked_mul(qty as u128)
        .ok_or_else(|| CoreError::overflow("price*qty u128 overflow"))
}

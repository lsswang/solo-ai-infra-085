//! Route C: flat level array with the old-script per-query linear walk.
//!
//! This is the native twin of the Python reference oracle: every sweep
//! starts at the best tier and accumulates price*qty tier by tier until
//! the request is filled or the side is exhausted.  It is intentionally
//! O(depth) per query and serves both as an independent correctness
//! cross-check and as the structural speed baseline inside the native
//! benchmark.

use std::collections::HashMap;

use crate::engine::{level_notional, price_map, transition, SideEngine};
use crate::types::*;

pub struct NaiveSide {
    prices: Vec<i64>,
    qty: Vec<u64>,
    rank_of: HashMap<i64, u32>,
    n: usize,
}

impl NaiveSide {
    pub fn new(prices: Vec<i64>, qty: Vec<u64>) -> Result<Self> {
        let n = prices.len();
        Ok(NaiveSide { rank_of: price_map(&prices), prices, qty, n })
    }
}

impl SideEngine for NaiveSide {
    fn apply(&mut self, op: &Op) -> Result<()> {
        let rank = *self
            .rank_of
            .get(&op.price)
            .ok_or_else(|| CoreError::bad_format(format!("op price {} outside tier grid", op.price)))?;
        let r = rank as usize;
        self.qty[r] = transition(self.qty[r], op.action, op.qty)?;
        Ok(())
    }

    fn sweep(&self, qid: u64, want: u64) -> Result<SweepOut> {
        let mut out = SweepOut { query_id: qid, ..Default::default() };
        if want == 0 {
            out.flags = F_ZERO_REQ;
            return Ok(out);
        }
        let mut rem = want as u128;
        let mut turnover = 0u128;
        let mut filled = 0u128;
        let mut best: Option<i64> = None;
        let mut worst: i64 = 0;
        let mut scanned = 0u32;
        for r in 0..self.n {
            scanned += 1;
            let q = self.qty[r] as u128;
            if q == 0 {
                continue;
            }
            if best.is_none() {
                best = Some(self.prices[r]);
            }
            let take = q.min(rem);
            turnover = turnover
                .checked_add(level_notional(self.prices[r], take as u64)?)
                .ok_or_else(|| CoreError::overflow("naive sweep turnover"))?;
            filled += take;
            rem -= take;
            worst = self.prices[r];
            if rem == 0 {
                out.filled = filled;
                out.turnover = turnover;
                out.best_price = best.unwrap_or(0);
                out.worst_price = worst;
                out.levels_scanned = scanned;
                return Ok(out);
            }
        }
        out.filled = filled;
        out.turnover = turnover;
        out.best_price = best.unwrap_or(0);
        out.worst_price = worst;
        out.levels_scanned = scanned;
        out.gap = rem;
        out.flags = if filled == 0 { F_EMPTY | F_GAP } else { F_GAP };
        Ok(out)
    }

    fn level(&self, rank: usize) -> (i64, u64) {
        (self.prices[rank], self.qty[rank])
    }

    fn len(&self) -> usize {
        self.n
    }
}

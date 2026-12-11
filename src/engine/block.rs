//! Route B: cache-friendly blocked columnar array.
//!
//! Levels stay in two dense columns (`prices: Vec<i64>`, `qty: Vec<u64>`)
//! in priority order.  Every `BLOCK` ranks form a block with two exact
//! u128 aggregates (`blk_q`, `blk_n`).  A point update mutates one u64
//! and adjusts the block aggregates by the signed delta in O(1); a sweep
//! skips whole blocks whose aggregate is below the remaining size and only
//! linearly scans inside the crossing block (at most `BLOCK` tiers).
//! This keeps pointer chasing and resident footprint small while retaining
//! exact arithmetic.  The block size is tunable and benchmarked.

use std::collections::HashMap;

use crate::engine::{level_notional, price_map, transition, SideEngine};
use crate::types::*;

pub const DEFAULT_BLOCK: usize = 64;

pub struct BlockSide {
    prices: Vec<i64>,
    qty: Vec<u64>,
    rank_of: HashMap<i64, u32>,
    block: usize,
    blk_q: Vec<u128>,
    blk_n: Vec<u128>,
    total_q: u128,
    total_n: u128,
    n: usize,
}

impl BlockSide {
    pub fn new(prices: Vec<i64>, qty: Vec<u64>) -> Result<Self> {
        Self::with_block(prices, qty, DEFAULT_BLOCK)
    }

    pub fn with_block(prices: Vec<i64>, qty: Vec<u64>, block: usize) -> Result<Self> {
        let block = block.max(1);
        let n = prices.len();
        let nb = (n + block - 1) / block;
        let mut blk_q = vec![0u128; nb];
        let mut blk_n = vec![0u128; nb];
        let mut total_q = 0u128;
        let mut total_n = 0u128;
        for r in 0..n {
            let b = r / block;
            let q = qty[r] as u128;
            let nv = level_notional(prices[r], qty[r])?;
            blk_q[b] = blk_q[b]
                .checked_add(q)
                .ok_or_else(|| CoreError::overflow("block q u128"))?;
            blk_n[b] = blk_n[b]
                .checked_add(nv)
                .ok_or_else(|| CoreError::overflow("block notional u128"))?;
            total_q += q;
            total_n = total_n.checked_add(nv).ok_or_else(|| CoreError::overflow("total notional u128"))?;
        }
        Ok(BlockSide {
            rank_of: price_map(&prices),
            prices,
            qty,
            block,
            blk_q,
            blk_n,
            total_q,
            total_n,
            n,
        })
    }

    fn first_active_rank(&self) -> Option<usize> {
        for b in 0..self.blk_q.len() {
            if self.blk_q[b] == 0 {
                continue;
            }
            let lo = b * self.block;
            let hi = (lo + self.block).min(self.n);
            for r in lo..hi {
                if self.qty[r] > 0 {
                    return Some(r);
                }
            }
        }
        None
    }

    fn last_active_rank(&self) -> Option<usize> {
        for b in (0..self.blk_q.len()).rev() {
            if self.blk_q[b] == 0 {
                continue;
            }
            let lo = b * self.block;
            let hi = (lo + self.block).min(self.n);
            for r in (lo..hi).rev() {
                if self.qty[r] > 0 {
                    return Some(r);
                }
            }
        }
        None
    }
}

impl SideEngine for BlockSide {
    fn apply(&mut self, op: &Op) -> Result<()> {
        let rank = *self
            .rank_of
            .get(&op.price)
            .ok_or_else(|| CoreError::bad_format(format!("op price {} outside tier grid", op.price)))?;
        let r = rank as usize;
        let old = self.qty[r];
        let new = transition(old, op.action, op.qty)?;
        if new == old {
            return Ok(());
        }
        let dq = new as i128 - old as i128;
        let dn = self.prices[r] as i128 * dq;
        let b = r / self.block;
        if dq >= 0 {
            let d = dq as u128;
            self.blk_q[b] = self.blk_q[b].checked_add(d).ok_or_else(|| CoreError::overflow("blk_q add"))?;
            self.blk_n[b] = self.blk_n[b].checked_add(self.prices[r] as u128 * d).ok_or_else(|| CoreError::overflow("blk_n add"))?;
            self.total_q = self.total_q.checked_add(d).ok_or_else(|| CoreError::overflow("total q add"))?;
            self.total_n = self.total_n.checked_add(self.prices[r] as u128 * d).ok_or_else(|| CoreError::overflow("total n add"))?;
        } else {
            let d = (-dq) as u128;
            self.blk_q[b] = self.blk_q[b].checked_sub(d).ok_or_else(|| CoreError::overflow("blk_q sub"))?;
            self.blk_n[b] = self.blk_n[b].checked_sub(self.prices[r] as u128 * d).ok_or_else(|| CoreError::overflow("blk_n sub"))?;
            self.total_q = self.total_q.checked_sub(d).ok_or_else(|| CoreError::overflow("total q sub"))?;
            self.total_n = self.total_n.checked_sub(self.prices[r] as u128 * d).ok_or_else(|| CoreError::overflow("total n sub"))?;
        }
        self.qty[r] = new;
        let _ = dn; // signed delta kept for documentation/debugging; u128 path above is exact
        Ok(())
    }

    fn sweep(&self, qid: u64, want: u64) -> Result<SweepOut> {
        let mut out = SweepOut { query_id: qid, ..Default::default() };
        if want == 0 {
            out.flags = F_ZERO_REQ;
            return Ok(out);
        }
        if self.total_q == 0 {
            out.flags = F_EMPTY | F_GAP;
            out.gap = want as u128;
            out.levels_scanned = self.n as u32;
            return Ok(out);
        }
        out.best_price = self.prices[self.first_active_rank().expect("total_q > 0")];

        let mut rem = want as u128;
        let mut turnover = 0u128;
        let mut filled = 0u128;

        for b in 0..self.blk_q.len() {
            let bq = self.blk_q[b];
            if bq == 0 {
                continue;
            }
            if bq < rem {
                // Entire block is consumed.
                turnover = turnover
                    .checked_add(self.blk_n[b])
                    .ok_or_else(|| CoreError::overflow("block sweep turnover"))?;
                filled += bq;
                rem -= bq;
                continue;
            }
            // Crossing happens inside this block: linear scan at most BLOCK.
            let lo = b * self.block;
            let hi = (lo + self.block).min(self.n);
            for r in lo..hi {
                let q = self.qty[r] as u128;
                if q == 0 {
                    continue;
                }
                let take = q.min(rem);
                turnover = turnover
                    .checked_add(level_notional(self.prices[r], take as u64)?)
                    .ok_or_else(|| CoreError::overflow("level sweep turnover"))?;
                filled += take;
                rem -= take;
                out.worst_price = self.prices[r];
                if rem == 0 {
                    out.filled = filled;
                    out.turnover = turnover;
                    out.levels_scanned = (r + 1) as u32;
                    return Ok(out);
                }
            }
            // The aggregate said bq >= rem but the scan did not terminate;
            // that cannot happen with consistent aggregates.
            return Err(CoreError::bad_format("block sweep invariant failure"));
        }

        // Book exhausted before the request was filled.
        out.filled = self.total_q;
        out.turnover = self.total_n;
        out.gap = rem;
        out.worst_price = self.prices[self.last_active_rank().expect("total_q > 0")];
        out.levels_scanned = self.n as u32;
        out.flags = F_GAP;
        Ok(out)
    }

    fn level(&self, rank: usize) -> (i64, u64) {
        (self.prices[rank], self.qty[rank])
    }

    fn len(&self) -> usize {
        self.n
    }
}

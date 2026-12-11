//! Route A: coordinate-compressed ranks with dual wide Fenwick nodes.
//!
//! The 64-bit price domain of the 100k tiers is compressed onto dense
//! priority ranks `0..n` (rank 0 = best).  Two Fenwick arrays of `u128`
//! carry cumulative quantity and cumulative exact turnover
//! (`price * qty`); a point level update is O(log n) and a sweep locates
//! the crossing tier with Fenwick binary lifting in O(log n), then reads
//! one prefix notional.  No 64-bit accumulation and no floats.

use std::collections::HashMap;

use crate::engine::{level_notional, price_map, transition, SideEngine};
use crate::types::*;

pub struct FenwickSide {
    prices: Vec<i64>,
    qty: Vec<u64>,
    rank_of: HashMap<i64, u32>,
    /// Fenwick nodes, 1-indexed; node `i` covers `(i - lowbit(i), i]`.
    bit_q: Vec<u128>,
    bit_n: Vec<u128>,
    total_q: u128,
    total_n: u128,
    n: usize,
}

impl FenwickSide {
    pub fn new(prices: Vec<i64>, qty: Vec<u64>) -> Result<Self> {
        let n = prices.len();
        let mut bit_q = vec![0u128; n + 1];
        let mut bit_n = vec![0u128; n + 1];
        let mut total_q = 0u128;
        let mut total_n = 0u128;
        for r in 0..n {
            let q = qty[r] as u128;
            let nv = level_notional(prices[r], qty[r])?;
            bit_q[r + 1] = q;
            bit_n[r + 1] = nv;
            total_q = total_q.checked_add(q).ok_or_else(|| CoreError::overflow("total qty u128"))?;
            total_n = total_n.checked_add(nv).ok_or_else(|| CoreError::overflow("total notional u128"))?;
        }
        // Linear O(n) Fenwick construction.
        for i in 1..=n {
            let j = i + (i & i.wrapping_neg());
            if j <= n {
                bit_q[j] = bit_q[j]
                    .checked_add(bit_q[i])
                    .ok_or_else(|| CoreError::overflow("fenwick q node u128"))?;
                bit_n[j] = bit_n[j]
                    .checked_add(bit_n[i])
                    .ok_or_else(|| CoreError::overflow("fenwick notional node u128"))?;
            }
        }
        Ok(FenwickSide {
            rank_of: price_map(&prices),
            prices,
            qty,
            bit_q,
            bit_n,
            total_q,
            total_n,
            n,
        })
    }

    #[inline]
    fn add_signed(node: &mut [u128], mut i: usize, delta: i128, n: usize, what: &str) -> Result<()> {
        if delta == 0 {
            return Ok(());
        }
        if delta > 0 {
            let d = delta as u128;
            while i <= n {
                node[i] = node[i]
                    .checked_add(d)
                    .ok_or_else(|| CoreError::overflow(format!("{what} fenwick add overflow")))?;
                i += i & i.wrapping_neg();
            }
        } else {
            let d = (-delta) as u128;
            while i <= n {
                node[i] = node[i]
                    .checked_sub(d)
                    .ok_or_else(|| CoreError::overflow(format!("{what} fenwick sub underflow")))?;
                i += i & i.wrapping_neg();
            }
        }
        Ok(())
    }

    fn prefix(&self, mut k: usize, node: &[u128], what: &str) -> Result<u128> {
        let mut s = 0u128;
        while k > 0 {
            s = s
                .checked_add(node[k])
                .ok_or_else(|| CoreError::overflow(format!("{what} prefix overflow")))?;
            k -= k & k.wrapping_neg();
        }
        Ok(s)
    }

    fn prefix_q(&self, k: usize) -> Result<u128> {
        self.prefix(k, &self.bit_q, "qty")
    }
    fn prefix_n(&self, k: usize) -> Result<u128> {
        self.prefix(k, &self.bit_n, "notional")
    }

    /// Smallest 0-based rank `r` with `prefix_q(r+1) >= target`.
    /// Returns `None` when even the whole book is below target.
    fn lower_bound_q(&self, target: u128) -> Result<Option<usize>> {
        let n = self.n;
        if n == 0 || target == 0 {
            return Ok(if target == 0 { Some(0) } else { None });
        }
        let mut idx: usize = 0;
        let mut acc: u128 = 0;
        // Highest power of two <= n (avoid newer ilog2 APIs for Rust 1.63).
        let highest = 1usize << (usize::BITS - 1 - n.leading_zeros());
        let mut step = highest;
        while step > 0 {
            let next = idx + step;
            if next <= n {
                let v = self.bit_q[next];
                let cand = acc
                    .checked_add(v)
                    .ok_or_else(|| CoreError::overflow("lower_bound qty overflow"))?;
                if cand < target {
                    acc = cand;
                    idx = next;
                }
            }
            step >>= 1;
        }
        if idx >= n {
            Ok(None)
        } else {
            Ok(Some(idx))
        }
    }
}

impl SideEngine for FenwickSide {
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
        let idx = r + 1;
        Self::add_signed(&mut self.bit_q, idx, dq, self.n, "qty")?;
        Self::add_signed(&mut self.bit_n, idx, dn, self.n, "notional")?;
        self.qty[r] = new;
        if dq >= 0 {
            let d = dq as u128;
            self.total_q = self.total_q.checked_add(d).ok_or_else(|| CoreError::overflow("total qty add"))?;
            self.total_n = self.total_n.checked_add(self.prices[r] as u128 * d).ok_or_else(|| {
                CoreError::overflow("total notional add")
            })?;
        } else {
            let d = (-dq) as u128;
            self.total_q = self.total_q.checked_sub(d).ok_or_else(|| CoreError::overflow("total qty sub"))?;
            self.total_n = self.total_n
                .checked_sub(self.prices[r] as u128 * d)
                .ok_or_else(|| CoreError::overflow("total notional sub"))?;
        }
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
        let best_r = self
            .lower_bound_q(1)?
            .expect("total_q > 0 implies a positive rank");
        out.best_price = self.prices[best_r];

        match self.lower_bound_q(want as u128)? {
            Some(r) => {
                let pre_q = self.prefix_q(r)?;
                let take = want as u128 - pre_q;
                debug_assert!(take >= 1 && take <= self.qty[r] as u128);
                let pre_n = self.prefix_n(r)?;
                let taken_notional = level_notional(self.prices[r], take as u64)?;
                out.turnover = pre_n
                    .checked_add(taken_notional)
                    .ok_or_else(|| CoreError::overflow("sweep turnover u128"))?;
                out.filled = want as u128;
                out.worst_price = self.prices[r];
                out.levels_scanned = (r + 1) as u32;
            }
            None => {
                out.filled = self.total_q;
                out.turnover = self.total_n;
                out.gap = (want as u128)
                    .checked_sub(self.total_q)
                    .expect("lower_bound None means total < want");
                let last_r = self
                    .lower_bound_q(self.total_q)?
                    .expect("total_q > 0");
                out.worst_price = self.prices[last_r];
                out.levels_scanned = self.n as u32;
                out.flags = F_GAP;
            }
        }
        Ok(out)
    }

    fn level(&self, rank: usize) -> (i64, u64) {
        (self.prices[rank], self.qty[rank])
    }

    fn len(&self) -> usize {
        self.n
    }
}

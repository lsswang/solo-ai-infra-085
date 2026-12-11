//! `LOB1` columnar wire parsing and layout-aware column access.

use crate::types::*;

/// One column directory entry.
#[derive(Debug, Clone, Copy)]
pub struct ColDesc {
    pub id: u32,
    pub elem_size: u32, // 4 or 8
    pub count: u32,
    pub stride: u32, // physical byte stride between record starts
    pub reverse: bool,
    pub offset: u64, // absolute offset of payload in the blob
}

impl ColDesc {
    /// Physical byte offset of the record holding logical index `i`.
    #[inline]
    pub fn phys_off(&self, logical_i: usize) -> usize {
        let j = if self.reverse { self.count as usize - 1 - logical_i } else { logical_i };
        self.offset as usize + j * self.stride as usize
    }
}

/// Parsed view over an immutable input blob.
pub struct BlobView<'a> {
    pub data: &'a [u8],
    pub meta: BookMeta,
    cols: [Option<ColDesc>; N_COLS as usize],
}

impl<'a> BlobView<'a> {
    pub fn parse(data: &'a [u8]) -> Result<Self> {
        if data.len() < HEADER_LEN + DIR_ENTRY_LEN * N_COLS as usize {
            return Err(CoreError::bad_format(format!(
                "blob too short: {} bytes", data.len()
            )));
        }
        if &data[0..4] != MAGIC {
            return Err(CoreError::bad_format("bad magic (expected LOB1)"));
        }
        let version = rd_u16(data, 4);
        let header_size = rd_u16(data, 6);
        if version != VERSION || header_size as usize != HEADER_LEN {
            return Err(CoreError::bad_format(format!(
                "unsupported version/header: v={} h={}", version, header_size
            )));
        }
        let flags = rd_u32(data, 8);
        let seed = rd_u64(data, 12);
        let code_bytes = &data[20..36];
        let code_raw: Vec<u8> = code_bytes.iter().copied().take_while(|b| *b != 0).collect();
        let code = String::from_utf8_lossy(&code_raw).to_string();
        let price_lo = rd_i64(data, 36);
        let tick = rd_i64(data, 44);
        let n_ask = rd_u32(data, 52);
        let n_bid = rd_u32(data, 56);
        let n_rounds = rd_u32(data, 60);
        let n_ops = rd_u32(data, 64);
        let n_queries = rd_u32(data, 68);
        let multiplier = rd_u64(data, 72);
        let redline_ticks = rd_u64(data, 80);

        if tick <= 0 {
            return Err(CoreError::bad_format("tick must be positive"));
        }
        if n_ask as u64 + n_bid as u64 == 0 {
            return Err(CoreError::bad_format("empty book (no price tiers)"));
        }

        let mut cols: [Option<ColDesc>; N_COLS as usize] = [None; N_COLS as usize];
        for k in 0..N_COLS as usize {
            let e = DIR_OFFSET + k * DIR_ENTRY_LEN;
            let id = rd_u32(data, e);
            let elem_size = rd_u32(data, e + 4);
            let count = rd_u32(data, e + 8);
            let stride = rd_u32(data, e + 12);
            let reverse = rd_u32(data, e + 16) != 0;
            let offset = rd_u64(data, e + 24);
            if id as usize >= N_COLS as usize {
                return Err(CoreError::bad_format(format!("unknown column id {id}")));
            }
            if elem_size != 4 && elem_size != 8 {
                return Err(CoreError::bad_format(format!("bad elem_size {elem_size}")));
            }
            if stride < elem_size {
                return Err(CoreError::bad_format("stride smaller than elem size"));
            }
            let region_end = offset
                .checked_add(count as u64 * stride as u64)
                .ok_or_else(|| CoreError::bad_format("column region overflow"))?;
            if region_end as usize > data.len() {
                return Err(CoreError::bad_format(format!(
                    "column {id} region out of bounds: end={region_end} len={}",
                    data.len()
                )));
            }
            let desc = ColDesc { id, elem_size, count, stride, reverse, offset };
            if cols[id as usize].is_some() {
                return Err(CoreError::bad_format(format!("duplicate column {id}")));
            }
            cols[id as usize] = Some(desc);
        }

        // Cross-check counts against header.
        let expect = [
            (COL_ASK_PRICE, n_ask),
            (COL_ASK_QTY, n_ask),
            (COL_BID_PRICE, n_bid),
            (COL_BID_QTY, n_bid),
            (COL_OP_ROUND, n_ops),
            (COL_OP_SIDE, n_ops),
            (COL_OP_ACTION, n_ops),
            (COL_OP_PRICE, n_ops),
            (COL_OP_QTY, n_ops),
            (COL_OP_ORDER_ID, n_ops),
            (COL_OP_SEQ, n_ops),
            (COL_Q_ID, n_queries),
            (COL_Q_SIDE, n_queries),
            (COL_Q_QTY, n_queries),
        ];
        for (cid, want_count) in expect {
            let d = cols[cid as usize]
                .ok_or_else(|| CoreError::bad_format(format!("missing column {cid}")))?;
            if d.count != want_count {
                return Err(CoreError::bad_format(format!(
                    "column {cid} count {} != header {want_count}",
                    d.count
                )));
            }
        }

        Ok(BlobView {
            data,
            meta: BookMeta {
                flags,
                seed,
                code,
                price_lo,
                tick,
                n_ask,
                n_bid,
                n_rounds,
                n_ops,
                n_queries,
                multiplier,
                redline_ticks,
                reverse: flags & FLAG_REVERSE_STRIDE != 0,
            },
            cols,
        })
    }

    #[inline]
    pub fn col(&self, id: u32) -> &ColDesc {
        self.cols[id as usize].as_ref().expect("column present after parse")
    }

    /// Read one 64-bit element at logical index `i`.
    #[inline]
    pub fn get_i64(&self, id: u32, i: usize) -> Result<i64> {
        let d = self.col(id);
        if d.elem_size != 8 {
            return Err(CoreError::bad_format(format!("column {id} is not 8-byte")));
        }
        let o = d.phys_off(i);
        if o + 8 > self.data.len() {
            return Err(CoreError::bad_format("i64 read out of bounds"));
        }
        Ok(rd_i64(self.data, o))
    }

    #[inline]
    pub fn get_u64(&self, id: u32, i: usize) -> Result<u64> {
        let d = self.col(id);
        if d.elem_size != 8 {
            return Err(CoreError::bad_format(format!("column {id} is not 8-byte")));
        }
        let o = d.phys_off(i);
        if o + 8 > self.data.len() {
            return Err(CoreError::bad_format("u64 read out of bounds"));
        }
        Ok(rd_u64(self.data, o))
    }

    #[inline]
    pub fn get_u32(&self, id: u32, i: usize) -> Result<u32> {
        let d = self.col(id);
        if d.elem_size != 4 {
            return Err(CoreError::bad_format(format!("column {id} is not 4-byte")));
        }
        let o = d.phys_off(i);
        if o + 4 > self.data.len() {
            return Err(CoreError::bad_format("u32 read out of bounds"));
        }
        Ok(rd_u32(self.data, o))
    }

    /// Materialize an 8-byte column into a dense logical-order `Vec`.
    pub fn dense_i64(&self, id: u32) -> Result<Vec<i64>> {
        let n = self.col(id).count as usize;
        let mut out = Vec::with_capacity(n);
        for i in 0..n {
            out.push(self.get_i64(id, i)?);
        }
        Ok(out)
    }

    pub fn dense_u64(&self, id: u32) -> Result<Vec<u64>> {
        let n = self.col(id).count as usize;
        let mut out = Vec::with_capacity(n);
        for i in 0..n {
            out.push(self.get_u64(id, i)?);
        }
        Ok(out)
    }

    pub fn dense_u32(&self, id: u32) -> Result<Vec<u32>> {
        let n = self.col(id).count as usize;
        let mut out = Vec::with_capacity(n);
        for i in 0..n {
            out.push(self.get_u32(id, i)?);
        }
        Ok(out)
    }

    /// Decode all operations in logical (emission/sequence) order.
    pub fn ops(&self) -> Result<Vec<Op>> {
        let n = self.meta.n_ops as usize;
        let mut ops = Vec::with_capacity(n);
        for i in 0..n {
            ops.push(Op {
                round: self.get_u32(COL_OP_ROUND, i)?,
                side: self.get_u32(COL_OP_SIDE, i)?,
                action: self.get_u32(COL_OP_ACTION, i)?,
                price: self.get_i64(COL_OP_PRICE, i)?,
                qty: self.get_u64(COL_OP_QTY, i)?,
                order_id: self.get_u64(COL_OP_ORDER_ID, i)?,
                seq: self.get_u64(COL_OP_SEQ, i)?,
            });
        }
        Ok(ops)
    }

    /// Decode all sweep requests in logical id order.
    pub fn queries(&self) -> Result<Vec<Query>> {
        let n = self.meta.n_queries as usize;
        let mut qs = Vec::with_capacity(n);
        for i in 0..n {
            qs.push(Query {
                id: self.get_u64(COL_Q_ID, i)?,
                side: self.get_u32(COL_Q_SIDE, i)?,
                qty: self.get_u64(COL_Q_QTY, i)?,
            });
        }
        Ok(qs)
    }
}

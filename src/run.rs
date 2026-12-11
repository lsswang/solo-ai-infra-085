//! Cold-start pipeline: parse `LOB1` view -> build book -> apply 8 rounds ->
//! run the sweep batch -> (optionally) snapshot.  Phase timings are captured
//! here so the acceptance harness can split build / modify-cancel / query.

use std::time::Instant;

use crate::engine::build_engine;
use crate::types::*;
use crate::wire::BlobView;

/// Gather the four level columns.
///
/// `staged == false`: in-place strided walk — each column descriptor is
/// resolved once and logical ranks are read through the physical stride /
/// reverse mapping directly into the engine-owned column vectors (no
/// intermediate dense buffer).
///
/// `staged == true`: dense staging — every column is first compacted into a
/// contiguous logical-order `Vec` via the generic column API, and only then
/// handed to the engine.  This is the alternative route measured by
/// `lobbench`; it costs an extra full pass and extra resident bytes.
fn ingest_levels(view: &BlobView<'_>, staged: bool) -> Result<(Vec<i64>, Vec<u64>, Vec<i64>, Vec<u64>)> {
    let na = view.meta.n_ask as usize;
    let nb = view.meta.n_bid as usize;
    if staged {
        let ap = view.dense_i64(COL_ASK_PRICE)?;
        let aq = view.dense_u64(COL_ASK_QTY)?;
        let bp = view.dense_i64(COL_BID_PRICE)?;
        let bq = view.dense_u64(COL_BID_QTY)?;
        debug_assert_eq!(ap.len(), na);
        debug_assert_eq!(aq.len(), na);
        debug_assert_eq!(bp.len(), nb);
        debug_assert_eq!(bq.len(), nb);
        return Ok((ap, aq, bp, bq));
    }

    // Tight in-place strided traversal with descriptors resolved once.
    let d_ap = view.col(COL_ASK_PRICE);
    let d_aq = view.col(COL_ASK_QTY);
    let d_bp = view.col(COL_BID_PRICE);
    let d_bq = view.col(COL_BID_QTY);
    let data = view.data;

    let mut ap = Vec::with_capacity(na);
    let mut aq = Vec::with_capacity(na);
    for i in 0..na {
        let o = d_ap.phys_off(i);
        if o + 8 > data.len() {
            return Err(CoreError::bad_format("ask price read oob"));
        }
        ap.push(rd_i64(data, o));
        let o = d_aq.phys_off(i);
        if o + 8 > data.len() {
            return Err(CoreError::bad_format("ask qty read oob"));
        }
        aq.push(rd_u64(data, o));
    }
    let mut bp = Vec::with_capacity(nb);
    let mut bq = Vec::with_capacity(nb);
    for i in 0..nb {
        let o = d_bp.phys_off(i);
        if o + 8 > data.len() {
            return Err(CoreError::bad_format("bid price read oob"));
        }
        bp.push(rd_i64(data, o));
        let o = d_bq.phys_off(i);
        if o + 8 > data.len() {
            return Err(CoreError::bad_format("bid qty read oob"));
        }
        bq.push(rd_u64(data, o));
    }
    Ok((ap, aq, bp, bq))
}

/// Run one complete cold pipeline over an encoded view.
pub fn run_view(data: &[u8], opts: RunOptions) -> Result<RunReport> {
    let wall = Instant::now();
    let view = BlobView::parse(data)?;
    let meta = view.meta.clone();

    // Phase 1: columnar ingestion + book construction (拆列建簿).
    let t_build = Instant::now();
    let (ap, aq, bp, bq) = ingest_levels(&view, opts.staged_levels)?;
    let mut book = build_engine(opts.engine, ap, aq, bp, bq, opts.block_size as usize)?;
    let build_ns = t_build.elapsed().as_nanos() as u64;

    // Phase 2: decode and apply the eight add/modify/cancel batches (改撤).
    let t_apply = Instant::now();
    let ops = view.ops()?;
    if ops.len() as u32 != meta.n_ops {
        return Err(CoreError::bad_format("op count mismatch"));
    }
    for op in &ops {
        book.apply_op(op)?;
    }
    let apply_ns = t_apply.elapsed().as_nanos() as u64;

    // Phase 3: decode sweep requests and evaluate the whole batch (查询).
    let t_query = Instant::now();
    let queries = view.queries()?;
    let mut results = Vec::with_capacity(queries.len());
    for q in &queries {
        results.push(book.sweep_query(q)?);
    }
    let query_ns = t_query.elapsed().as_nanos() as u64;

    let (ask_final, bid_final) = if opts.snapshot {
        let s = book.snapshot();
        (s.0, s.1)
    } else {
        (Vec::new(), Vec::new())
    };

    Ok(RunReport {
        seq: meta.n_rounds as u64,
        meta,
        engine: opts.engine,
        staged_levels: opts.staged_levels,
        results,
        ask_final,
        bid_final,
        times: PhaseTimes {
            build_ns,
            apply_ns,
            query_ns,
            serialize_ns: 0,
            total_ns: wall.elapsed().as_nanos() as u64,
        },
    })
}

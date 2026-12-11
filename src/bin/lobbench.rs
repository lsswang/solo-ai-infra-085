//! Route benchmark for the lobcore kernel.
//!
//! Runs the full cold pipeline over the two generated views for every
//! candidate structure / ingestion strategy, repeats each combo, and emits
//! `results/route_bench.json` plus a human-readable table.  Used to choose
//! the Gate-3 engine with measured evidence rather than assumption.
//!
//! Usage:
//!   lobbench <compact.lob> <stride.lob> [--passes 7] [--out results/route_bench.json]

use std::path::Path;
use std::time::Instant;

use lobcore::{run_view, RunOptions, ENGINE_BLOCK, ENGINE_FENWICK, ENGINE_NAIVE};

struct Stats {
    median_total_ms: f64,
    min_total_ms: f64,
    max_total_ms: f64,
    median_build_ms: f64,
    median_apply_ms: f64,
    median_query_ms: f64,
    runs_total_ms: Vec<f64>,
    checksum: String,
    n_results: usize,
}

fn median_u64(mut v: Vec<u64>) -> u64 {
    v.sort_unstable();
    v[v.len() / 2]
}

fn vm_hwm_kb() -> u64 {
    if let Ok(s) = std::fs::read_to_string("/proc/self/status") {
        for line in s.lines() {
            if let Some(rest) = line.strip_prefix("VmHWM:") {
                return rest.split_whitespace().nth(0).and_then(|x| x.parse().ok()).unwrap_or(0);
            }
        }
    }
    0
}

fn measure(data: &[u8], engine: u32, block_size: u32, staged: bool,
          warmup: usize, passes: usize) -> Stats {
    let opts = RunOptions { engine, staged_levels: staged, snapshot: false, block_size };
    for _ in 0..warmup {
        let _ = run_view(data, opts).expect("warmup run failed");
    }
    let mut totals = Vec::with_capacity(passes);
    let mut builds = Vec::new();
    let mut applies = Vec::new();
    let mut queries = Vec::new();
    let mut checksum = 0u128;
    let mut n_results = 0;
    for _ in 0..passes {
        let t = Instant::now();
        let rep = run_view(data, opts).expect("measured run failed");
        totals.push(t.elapsed().as_nanos() as u64);
        builds.push(rep.times.build_ns);
        applies.push(rep.times.apply_ns);
        queries.push(rep.times.query_ns);
        n_results = rep.results.len();
        checksum = checksum.wrapping_add(rep.results.iter().fold(0u128, |a, r| {
            a.wrapping_add(r.turnover).wrapping_add(r.filled).wrapping_add(r.gap)
        }));
    }
    let med_total = median_u64(totals.clone()) as f64 / 1e6;
    let min_total = *totals.iter().min().unwrap() as f64 / 1e6;
    let max_total = *totals.iter().max().unwrap() as f64 / 1e6;
    Stats {
        median_total_ms: med_total,
        min_total_ms: min_total,
        max_total_ms: max_total,
        median_build_ms: median_u64(builds) as f64 / 1e6,
        median_apply_ms: median_u64(applies) as f64 / 1e6,
        median_query_ms: median_u64(queries) as f64 / 1e6,
        runs_total_ms: totals.iter().map(|n| *n as f64 / 1e6).collect(),
        checksum: checksum.to_string(),
        n_results,
    }
}

struct Combo {
    view: &'static str,
    engine: u32,
    block: u32,
    staged: bool,
    label: String,
}

fn engine_name(e: u32) -> &'static str {
    match e {
        ENGINE_FENWICK => "fenwick",
        ENGINE_BLOCK => "block",
        ENGINE_NAIVE => "naive",
        _ => "?",
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 3 {
        eprintln!("usage: lobbench <compact.lob> <stride.lob> [--passes N] [--out path]");
        std::process::exit(2);
    }
    let compact_path = args[1].clone();
    let stride_path = args[2].clone();
    let mut passes = 7usize;
    let mut out_path = "results/route_bench.json".to_string();
    let mut i = 3;
    while i < args.len() {
        match args[i].as_str() {
            "--passes" => {
                passes = args[i + 1].parse().unwrap();
                i += 2;
            }
            "--out" => {
                out_path = args[i + 1].clone();
                i += 2;
            }
            other => {
                eprintln!("unknown arg {other}");
                std::process::exit(2);
            }
        }
    }
    let warmup = 2;
    let compact = std::fs::read(&compact_path).expect("read compact view");
    let stride = std::fs::read(&stride_path).expect("read stride view");

    let mut combos: Vec<Combo> = Vec::new();
    for (view, _data, reverse) in [("compact", &compact, false), ("reverse_stride", &stride, true)] {
        let _ = reverse;
        combos.push(Combo { view, engine: ENGINE_FENWICK, block: 0, staged: false,
            label: format!("{view}/fenwick-rank-bit") });
        for bs in [32u32, 64, 128] {
            combos.push(Combo { view, engine: ENGINE_BLOCK, block: bs, staged: false,
                label: format!("{view}/block-b{bs}") });
        }
        combos.push(Combo { view, engine: ENGINE_NAIVE, block: 0, staged: false,
            label: format!("{view}/naive-linear") });
    }
    // Ingestion-strategy alternatives on the reverse-stride view.
    combos.push(Combo { view: "reverse_stride", engine: ENGINE_BLOCK, block: 64, staged: true,
        label: "reverse_stride/block-b64/dense-stage".to_string() });
    combos.push(Combo { view: "reverse_stride", engine: ENGINE_FENWICK, block: 0, staged: true,
        label: "reverse_stride/fenwick/dense-stage".to_string() });

    println!("{:<42} {:>10} {:>10} {:>10} {:>10} {:>10} {:>10}",
             "combo", "median", "min", "tail", "build", "apply", "query");
    let mut json_rows = String::new();
    json_rows.push_str("[\n");
    let mut prev_checksum: Option<(String, String)> = None;
    for (idx, c) in combos.iter().enumerate() {
        let data = if c.view == "compact" { &compact } else { &stride };
        let s = measure(data, c.engine, c.block, c.staged, warmup, passes);
        println!("{:<42} {:>8.3}ms {:>8.3}ms {:>8.3}ms {:>8.3}ms {:>8.3}ms {:>8.3}ms",
                 c.label, s.median_total_ms, s.min_total_ms, s.max_total_ms,
                 s.median_build_ms, s.median_apply_ms, s.median_query_ms);
        // Checksum cross-engine agreement within each view.
        let key = (c.view.to_string(), s.checksum.clone());
        if let Some((v, cs)) = &prev_checksum {
            if v == c.view && cs != &s.checksum {
                println!("  !! CHECKSUM MISMATCH in view {} ({} vs {})", c.view, cs, s.checksum);
            }
        }
        prev_checksum = Some(key);

        let runs: Vec<String> = s.runs_total_ms.iter().map(|x| format!("{x:.6}")).collect();
        let row = format!(
            "  {{\"label\":\"{}\",\"view\":\"{}\",\"engine\":\"{}\",\"block_size\":{},\"staged_levels\":{},\
             \"n_results\":{},\"checksum\":\"{}\",\"median_total_ms\":{:.6},\"min_total_ms\":{:.6},\
             \"tail_max_ms\":{:.6},\"median_build_ms\":{:.6},\"median_apply_ms\":{:.6},\
             \"median_query_ms\":{:.6},\"runs_total_ms\":[{}]}}",
            c.label, c.view, engine_name(c.engine), c.block, c.staged,
            s.n_results, s.checksum, s.median_total_ms, s.min_total_ms, s.max_total_ms,
            s.median_build_ms, s.median_apply_ms, s.median_query_ms, runs.join(","));
        json_rows.push_str(&row);
        if idx + 1 < combos.len() {
            json_rows.push_str(",\n");
        } else {
            json_rows.push_str("\n");
        }
    }
    json_rows.push_str("]\n");

    let hwm = vm_hwm_kb();
    let json = format!(
        "{{\"tool\":\"lobbench\",\"passes\":{passes},\"warmup\":{warmup},\
         \"vm_hwm_kb\":{hwm},\"vm_hwm_mib\":{:.2},\"combos\":{json_rows}}}\n",
        hwm as f64 / 1024.0
    );
    if let Some(parent) = Path::new(&out_path).parent() {
        if !parent.as_os_str().is_empty() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    std::fs::write(&out_path, json).expect("write route_bench.json");
    println!("\nwrote {out_path} (VmHWM {:.1} MiB)", hwm as f64 / 1024.0);
}

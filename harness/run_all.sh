#!/usr/bin/env bash
# Full acceptance pipeline for the lobcore project.
# Cold build -> deterministic data -> Gate1 correctness -> Gate2 approval
# console -> multi-route benchmark -> Gate3 performance -> report.
# Timed stages are pinned to one CPU when `taskset` is available so the
# reference baseline and the native passes share a literal single-core path.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"

# Some sandboxes mount a tiny/full root filesystem for /tmp while the project
# lives on a large data mount; route compiler temp files under the workspace.
export TMPDIR="${TMPDIR:-$ROOT/.tmp}"
mkdir -p "$TMPDIR"

# Single-core pinning for the measured stages (fall back to unpinned).
if command -v taskset >/dev/null 2>&1; then
    PIN=(taskset -c 0)
    echo "[run_all] timing stages pinned to CPU 0 via taskset"
else
    PIN=()
    echo "[run_all] taskset not found; running unpinned (chain is single-threaded)"
fi

echo "=============================================================="
echo "[run_all] lobcore acceptance  (root=$ROOT)"
echo "=============================================================="

echo "[run_all] (1/6) native Rust core build (release)"
cargo build --release
python3 -m py_compile harness/*.py

echo "[run_all] (2/6) generate deterministic scenarios (100k tiers x8 x20k)"
python3 harness/gen_scenario.py --scale full

echo "[run_all] (3/6) Gate 1: zero-error alignment vs Python reference"
"${PIN[@]}" python3 harness/gate1_correctness.py --scale full

echo "[run_all] (4/6) Gate 2: risk approval console scenarios"
python3 harness/gate2_approval.py

echo "[run_all] (5/6) multi-route benchmark (Fenwick / Block / Naive / layouts)"
"${PIN[@]}" ./target/release/lobbench \
    data/stress/view_full_compact.lob \
    data/stress/view_full_stride.lob \
    --passes 7 --out results/route_bench.json

echo "[run_all] (6/6) Gate 3: five-pass end-to-end performance"
"${PIN[@]}" python3 harness/gate3_perf.py --engine 1 --passes 5

echo "[run_all] aggregate acceptance report"
python3 harness/summarize.py

echo "=============================================================="
echo "[run_all] ALL STAGES COMPLETE. See results/ACCEPTANCE_REPORT.md"
echo "=============================================================="

# lobcore — 十万档期货限价簿原生冲击成本内核 + 风控熔断审批台

面向高频期货撮合回放的编译型原生限价簿核心：在 **100,000 个 64 位价格/挂单量档位**上
连续演绎 **8 个批次**的挂单 / 改量 / 撤单，并对 **20,000 笔**不同方向市价扫单批量估算
滑点与加权冲击成本。成交额、实际成交量、最差成交价、流动性缺口全部使用
**128 位精确整数（`u128`）**核算，内核无浮点、无 64 位累加溢出；Python 朴素线性扫描
参照脚本作为独立 oracle 逐字段对齐；SQLite 风控审批台对裁定单永久编号锁死、留痕审计。

最终验收数据与三关结论见 [`results/ACCEPTANCE_REPORT.md`](results/ACCEPTANCE_REPORT.md)
（由 `harness/summarize.py` 从各关 JSON 自动汇总）。

## 一键复现三关

```bash
cd /workspace
bash harness/run_all.sh
```

或分步：

```bash
cargo build --release
python3 harness/gen_scenario.py --scale full          # 生成两套 LOB1 视图 + 审批合约簿
python3 harness/gate1_correctness.py --scale full      # 关1：零误差对齐 + 边界套件
python3 harness/gate2_approval.py                      # 关2：审批台全场景 + 锁单审计
./target/release/lobbench \
    data/stress/view_full_compact.lob \
    data/stress/view_full_stride.lob --out results/route_bench.json
python3 harness/gate3_perf.py --engine 1 --passes 5     # 关3：五趟端到端计时/加速比/RSS
python3 harness/summarize.py
```

仅做快速开发验证可用 `python3 harness/gen_scenario.py --scale smoke`
（2,000 档 / 4,000 操作 / 2,000 扫单）。

## 目录结构

```
Cargo.toml                  纯 std Rust crate（无第三方依赖，离线可编）
src/
  types.rs                  线格式常量、SweepOut/RunReport、u128 拆包、错误码
  wire.rs                   LOB1 列式二进制解析 + 列目录 + 跨步/反序读取
  run.rs                    冷启动流水线：建簿→八轮改撤→批量扫单，三段计时
  serialize.rs              FFI 结果块序列化（80B 定长记录 + 终态快照）
  ffi.rs                    C ABI：lob_run_view / holder 生命周期 / last_error
  lib.rs
  engine/
    mod.rs                  SideEngine trait、价格→秩压缩映射、操作状态转移
    fenwick.rs              路线A：压缩秩 + 双路 u128 Fenwick（量/额），二进制提升前缀二分
    block.rs                路线B：缓存友好分块列数组（B=64）+ 块 u128 聚合，块跳/块内扫
    naive.rs                路线C：扁平数组逐档线性扫（原生参照基线）
  bin/lobbench.rs           多路线×多块宽×两种摄取策略实测对比
harness/
  lobwire.py                LOB1 格式的 Python 同构实现（打包/解析/结果解码）
  core_ffi.py               ctypes 桥接 cdylib
  gen_scenario.py           确定性场景生成（full/smoke + 6 个审批合约簿）
  reference_lob.py          朴素逐档线性扫描参照脚本（oracle + 加速比分母计时）
  edge_cases.py             12 类边界/模糊用例 × 两视图 × 三引擎
  approval.py               风控审批台：SQLite schema/触发器/裁定流水线/哈希
  approval_console.py       审批台 CLI
  gate1_correctness.py     关1
  gate2_approval.py         关2
  gate3_perf.py             关3（五趟、序列化+FFI+落库同表计时、RSS、加速比）
  summarize.py              汇总 ACCEPTANCE_REPORT.md
  run_all.sh                全流程编排
data/                       生成的 LOB1 视图与审批簿（运行后出现）
results/                    三关 JSON、route_bench.json、SQLite 审计库、报告
```

## 语义约定（Rust 内核与参照脚本严格一致）

- **价格优先次序**：买单簿（`SIDE_BID`）按价格由高到低，`rank 0` 为最优买价；
  卖单簿（`SIDE_ASK`）按价格由低到高，`rank 0` 为最优卖价。
  市价买（`Q_BUY`）扫卖单簿，市价卖（`Q_SELL`）扫买单簿。
- **十万档位**：LOB1 用 14 个列式数组描述；压力场景每侧 50,000 档（合计 100,000），
  价格落在整数 tick 网格上；档位列本身即优先级顺序，64 位价格经 `HashMap`/压缩秩映射到稠密秩。
- **操作（八批次，按逻辑序号顺序施加）**：
  - `ADD` 挂单：`level_qty += op_qty`（`qty=0` 为零手数委托，no-op，不产生幻影档）；
  - `MOD` 改量：`level_qty = op_qty`（绝对新量，`qty=0` 即清空）；
  - `CANCEL` 撤单：`level_qty = saturating_sub(op_qty)`（超撤钳零，与参照一致）。
- **扫单核算**（只读快照、不消耗簿量，故 2 万笔查询与顺序无关）：
  从 rank 0 逐档（或经 Fenwick 二分/块聚合）累计；跨档时
  `turnover = Σ price_i · take_i`（u128），`filled` 为实际成交量，
  `worst_price` 为最后成交档价格，`best_price` 为首个有量档价格，
  请求量大于簿内总量时 `gap = requested - filled` 并置流动性缺口标志，
  扫遍全侧时 `levels_scanned = n`。
- **精度**：`price` 为非负 `i64`、`qty` 为 `u64`，单档乘积最大约 `(2^63-1)(2^64-1) < 2^128`；
  所有节点/累加用 `u128` 并带 `checked_*`，越界返回错误码而非回绕。
  Python 参照使用任意精度整数，Gate1 逐字段比对十进制/拆包后的 u128 值。

## 两种输入视图与摄取路线

- **compact（紧凑切片）**：所有列按逻辑顺序密排，stride = 元素宽度。
- **reverse_stride（反序跨步）**：每列物理上按逻辑反序存放并带填充跨步
  （8 字节列 stride=16，4 字节列 stride=8）；目录项给出 `offset/stride/reverse`，
  内核按 `phys(j)=offset+(count-1-i)*stride` 原位跨步遍历，无需先密排。
- `lobbench` 实测「原位跨步」与「密排暂存」同速，而后者多一整趟拷贝与常驻缓冲，
  故 FFI 热路径采用**原位跨步**；块宽 32/64/128 实测接近，选定 **64**。

## 三条内核路线（实测对比，见 results/route_bench.json）

| 路线 | 单档修改 | 单笔扫档 | 特点 |
| --- | --- | --- | --- |
| Fenwick 双 u128 节点 | O(log n) | O(log n) 二进制提升定位跨档 | 查询稳定最快档之一；12 万次对数更新使改撤阶段更贵；双宽节点内存较大 |
| **Block 分块列数组（选定）** | O(1) 调块聚合 | 块聚合跳块 + 块内 ≤64 线性 | 缓存友好、常驻最小、改撤最快、深扫靠块跳过 |
| Naive 扁平线性 | O(1) | O(depth) | 与 Python 参照同构的原生基线；全量深扫 ~190ms/批 |

## 风控熔断审批台

`harness/approval.py` + SQLite（`results/approval_audit.db`）：

- `contracts`：合约保证金余量、**单调**交易所熔断开关（仅 0→1，API 与 SQL 触发器双拒绝解锁）、
  风控官对该合约的审批额度、当前盘口序列号、滑点红线、合约乘数/保证金率。
- `tickets`：每次裁定（含驳回/排队）都生成单调编号 `APV-000001…` 工单，
  `BEFORE UPDATE/DELETE` 触发器 `RAISE(ABORT)` 永久锁死，
  并以业务字段 canonical JSON 的 sha256 载荷哈希供 `verify_ticket` 审计。
- 裁定优先级：**盘口序列号新鲜度 → 流动性缺口 → 滑点红线 → 保证金余量 →
  熔断锁 → 风控额度（不足转 `QUEUE_QUOTA` 排队）→ `APPROVED`（扣减保证金/额度）**。
- Gate2 场景（`gate2_approval.py`）：RB2510 八轮密集撤单把 30 万手买扫最差价推到
  **滑点 65 档 > 红线 24** → `REJECT_SLIPPAGE`；1 轮旧快照 seq=1 vs 当前 seq=8 →
  `REJECT_STALE`；流动性合约同指标 → `APPROVED`；仅拉 HC2510 熔断 → `BLOCK_BREAKER`
  且解锁被拒；HC2511 额度不足 → `QUEUE_QUOTA`；相邻 RB2511 未熔断且额度充足 →
  `APPROVED`；FG2510 保证金不足 → `REJECT_MARGIN`；7 张工单全部通过篡改/删除/哈希审计。

CLI 示例：

```bash
python3 harness/approval_console.py adjudicate --db results/approval_audit.db \
  --blob data/approval/app_rb2510_full_compact.lob --query-id 0 \
  --contract RB2510 --direction BUY --qty 300000 --seq 8
python3 harness/approval_console.py tickets --db results/approval_audit.db
python3 harness/approval_console.py verify --db results/approval_audit.db --id APV-000001
```

## 性能验收口径（Gate3）

每趟计时在 Python 侧包裹完整链路：`build_view` 重新序列化整个 LOB1 blob
（紧凑 ~7.3MB / 反序跨步 ~14.6MB）→ `ctypes` 调用 `liblobcore.so`
（冷建簿+八轮改撤+20k 扫单，结果经 holder 拷回并释放）→ `iter_unpack` 反序列化
→ 批量滑点裁定 → SQLite `sweep_audit` 2 万行单事务写入并 commit。
每视图 1 次不计入预热 + 5 趟实测，记录中位与长尾（max）；
加速比分母为 Gate1 中 Python 参照脚本对**同一 workload** 的实测端到端耗时
（深度 shaped workload：74,541,808 档步，约 12s）；
工作集峰值取 Python 进程 `ru_maxrss`（含 ctypes 内核与 SQLite），上限 128MiB。

最近一次冷启动终审的实测数字以 `results/ACCEPTANCE_REPORT.md` 为准。

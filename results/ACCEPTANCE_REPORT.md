# 十万档期货限价簿原生内核 — 终审验收报告

- 生成时间（UTC）：2026-12-11 06:45:08
- 运行环境：Linux-6.8.0-100-generic-aarch64-with-glibc2.36 / Python 3.11.2 / rustc 1.63.0
- 主机逻辑核 8（汇总进程亲和 8）；计时链路为单线程顺序执行，`run_all.sh` 的 Gate1 参照 / lobbench / Gate3 阶段在可用时经 `taskset -c 0` 绑定单核（本次已归档运行日志）
- 工程根目录：`/workspace`

## 0. 验收总览

| 关卡 | 结果 |
| --- | --- |
| Gate 1 零误差对齐（两视图×三引擎×20k 扫单+10 万档终态+边界套件） | ✅ PASS |
| Gate 2 风控审批台全场景（滑点/旧态/熔断/额度/相邻对照/锁单） | ✅ PASS |
| Gate 3 性能（五趟、单趟<100ms、≥100×、RSS≤128MiB） | ✅ PASS |

## 1. Gate 1 — 与 Python 朴素参照脚本零误差对齐

参照脚本：`view_full_compact.lob`，20000 笔扫单、120000 笔改撤、100000 档；朴素线性累加耗时 **11.129s**，累计扫档 **74,541,808** 档步。

| 输入视图 | 引擎路线 | 结果字段不一致数 | 终态快照一致 | 内核查询中位(ms) |
| --- | --- | ---: | --- | ---: |
| compact | fenwick | 0 | ✅ | 2.516 |
| compact | block | 0 | ✅ | 3.230 |
| compact | naive | 0 | ✅ | 187.551 |
| reverse_stride | fenwick | 0 | ✅ | 2.523 |
| reverse_stride | block | 0 | ✅ | 3.069 |
| reverse_stride | naive | 0 | ✅ | 185.665 |

边界套件：12 个手工/模糊场景 × 两视图 × 三引擎 = 24 组检查 → ✅ 全部精确一致

覆盖的边界：零手数委托/扫单、空盘口（全零量）、单档部分吃单与耗尽、深档空洞与流动性枯竭缺口、u128 最大宽度乘积（i64::MAX×近 u64::MAX）、MOD 宽值更新的有符号差值路径、超量撤单钳零、5 组确定性随机小簿模糊。

## 2. Gate 2 — 风控熔断审批台

审批库：`results/approval_audit.db`（SQLite，工单 7 张，编号 APV-000001, APV-000002, APV-000003, APV-000004, APV-000005, APV-000006, APV-000007）。

| # | 场景 | 期望裁定 | 实际裁定 | 结果 | 关键证据 |
| --- | --- | --- | --- | --- | --- |
| 1 | 01_slippage_spike_rejected | `REJECT_SLIPPAGE` | `REJECT_SLIPPAGE` | ✅ | 滑点 65 档/红线 24; APV-000001 |
| 2 | 02_stale_book_state_rejected | `REJECT_STALE` | `REJECT_STALE` | ✅ | 旧态 seq 1≠8，旧簿滑点 11; APV-000002 |
| 3 | 03_liquid_contract_approved | `APPROVED` | `APPROVED` | ✅ | 滑点 2 档/红线 24; APV-000003; 保证金需求 768,240,000 |
| 4 | 04_breaker_lock_intercepts | `BLOCK_BREAKER` | `BLOCK_BREAKER` | ✅ | APV-000004; SQL 解锁被触发器拒绝 |
| 5 | 04b_breaker_monotonic_state | `1` | `1` | ✅ |  |
| 6 | 05_quota_exhausted_queued | `QUEUE_QUOTA` | `QUEUE_QUOTA` | ✅ | 滑点 1 档/红线 24; APV-000005; 保证金需求 768,240,000 |
| 7 | 06_adjacent_liquid_approved | `APPROVED` | `APPROVED` | ✅ | 滑点 1 档/红线 24; APV-000006 |
| 8 | 07_margin_insufficient_rejected | `REJECT_MARGIN` | `REJECT_MARGIN` | ✅ | APV-000007; 保证金需求 768,240,000 |
| 9 | 08_tickets_permanently_locked | `all locked & intact` | `7 tickets, all triggers+hash verified` | ✅ | 7 单编号连续；UPDATE/DELETE 全部 ABORT；sha256 校验通过 |

熔断开关为单调 0→1：API 解锁抛 `BreakerMonotonicError`，SQL 直改被 `contracts_breaker_monotonic` 触发器 ABORT；工单表 `tickets_no_update/tickets_no_delete` 触发器 + 载荷哈希保证老单原貌永久锁定。

## 3. Gate 3 — 十万档 × 八轮改撤 × 两万扫单的五趟端到端性能

引擎：`1`（1=分块列数组 Block-b64，经路线实测选定）；每视图 5 趟；计时范围含 Python 重序列化封送、ctypes 跨界调用、结果反序列化、批量风险裁定与 SQLite 2 万行审计落库+提交。

| 视图 | 中位总耗时(ms) | 长尾 max(ms) | 最小(ms) | 单趟<100ms | 加速比(中位) | 加速比(尾) |
| --- | ---: | ---: | ---: | :---: | ---: | ---: |
| compact | 54.761 | 57.472 | 53.658 | ✅ | 203.2× | 193.6× |
| reverse_stride | 66.579 | 67.315 | 61.058 | ✅ | 167.2× | 165.3× |

三段内核开销（五趟中位，毫秒）：

| 视图 | 拆列建簿 build | 八轮改撤 apply | 两万扫单 query | 序列化 |
| --- | ---: | ---: | ---: | ---: |
| compact | 1.424 | 6.097 | 2.856 | 0.100 |
| reverse_stride | 1.517 | 6.138 | 2.864 | 0.098 |

Python 侧分段中位（毫秒）：

| 视图 | 序列化 pack | FFI 跨界 | 结果解析 | 风险裁定+行构造 | SQLite 落库 |
| --- | ---: | ---: | ---: | ---: | ---: |
| compact | 0.692 | 10.844 | 1.445 | 9.773 | 32.195 |
| reverse_stride | 9.317 | 11.166 | 1.460 | 9.513 | 34.490 |

- 峰值工作集（Python 进程 ru_maxrss，含 ctypes 内核与 SQLite）：**86.3 MiB** / 上限 128 MiB → ✅
- 参照脚本同 workload 端到端 11.129s （74,541,808 档步）；加速比分母取该实测值。
- 判定：每趟<100ms = ✅；中位加速≥100× = ✅；RSS≤128MiB = ✅。

## 4. 多路线实测对比（Rust 进程内冷跑，7 趟中位）

lobbench 峰值 VmHWM：39.5 MiB；所有路线对同一视图的结果校验和一致（互验通过）。

| 路线组合 | 中位总(ms) | 长尾(ms) | build(ms) | apply(ms) | query(ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| compact/fenwick-rank-bit | 21.400 | 25.851 | 2.857 | 16.076 | 2.463 |
| compact/block-b32 | 13.664 | 14.797 | 2.085 | 7.302 | 4.300 |
| compact/block-b64 | 12.259 | 13.567 | 2.122 | 7.055 | 3.109 |
| compact/block-b128 | 12.321 | 13.203 | 2.169 | 7.131 | 2.893 |
| compact/naive-linear | 184.966 | 191.330 | 1.239 | 4.356 | 179.347 |
| reverse_stride/fenwick-rank-bit | 18.753 | 19.715 | 2.142 | 14.353 | 2.206 |
| reverse_stride/block-b32 | 10.596 | 11.629 | 1.490 | 5.026 | 3.932 |
| reverse_stride/block-b64 | 10.067 | 10.460 | 1.477 | 5.676 | 2.763 |
| reverse_stride/block-b128 | 9.333 | 9.855 | 1.421 | 5.427 | 2.522 |
| reverse_stride/naive-linear | 182.242 | 183.831 | 1.282 | 3.385 | 176.862 |
| reverse_stride/block-b64/dense-stage | 10.516 | 10.845 | 1.632 | 6.062 | 2.680 |
| reverse_stride/fenwick/dense-stage | 19.777 | 21.372 | 2.306 | 15.351 | 2.112 |

选型结论：分块列数组 Block-b64 在两种视图下总耗时最低/接近最低，单档更新 O(1)（避开 Fenwick 12 万次对数 u128 节点更新），块内线性扫最多 64 档、块聚合跳过深档；Fenwick 查询 O(log n) 略快但改撤更贵、双 u128 节点常驻更大；朴素线性路线查询 ~190–220ms（原生），与 Python 参照同构，证明对数/分块结构让底层线性扫簿无处遁形。反序跨步的「原位跨步遍历」与「密排暂存」多轮实测互有快慢、差异在噪声内，而原位跨步省去整趟暂存拷贝与额外驻留，故 FFI 热路径采用原位跨步。

## 5. 复现方式

```bash
cd /workspace
cargo build --release                      # 纯 std Rust，无第三方依赖，离线可编
python3 harness/gen_scenario.py --scale full   # 生成两套 LOB1 视图与审批合约簿
python3 harness/gate1_correctness.py --scale full
python3 harness/gate2_approval.py
./target/release/lobbench data/stress/view_full_compact.lob data/stress/view_full_stride.lob --out results/route_bench.json
python3 harness/gate3_perf.py --engine 1 --passes 5
python3 harness/summarize.py
# 或一键： bash harness/run_all.sh
```

## 6. 语义与精度约定

- 价格为 i64 正整数、挂单量为 u64；成交额/成交量/缺口全部用 u128 精确整数核算，任何中间累加带 checked 溢出检测；全程无浮点。
- 买单簿按价格由高到低（rank0=最优买价）、卖单簿由低到高（rank0=最优卖价）；市价买扫卖单簿、市价卖扫买单簿；扫单为对当前快照的只读估算，不消耗簿量，故 2 万笔查询与顺序无关。
- 操作级语义：ADD 档位量 += qty（零手数为 no-op）；MOD 档位量置为 qty；CANCEL 档位量饱和递减（超撤钳零）。
- 输入线格式 LOB1 为列式：192B 头 + 14 项×32B 列目录；compact 为密排，reverse_stride 为反序+跨步填充；Rust 与 Python 各自独立实现同一格式。
- 审批裁定优先级：盘口序列号新鲜度 → 流动性缺口 → 滑点红线 → 保证金余量 → 单调熔断开关 → 风控官额度（不足转排队待审）→ 通过并扣减额度。


# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2027-01-01 11:05 CST | **每次重要变更或发版后直接覆盖更新本文件（≤100L）**。

## 1. 代码基线与节点水位
- **`VPS-C` (`154.51.60.56`, 唯一运行节点)**: 线上 `master@fd99c68` (PR `#282`, `/opt/AI-SUM`, `ai-sum-scheduler.service`, 统一走 `/opt/select-coin/.venv/bin/python3`, 库路径 `/opt/AI-SUM/select-sum.db`)；`DRAWDOWN_GATE_V2_ENABLED=True` 已运行 `2` 批 (`2026-12-31 19:38:17`, `2027-01-01 05:25:28`)。
- **`VPS-B` (`13.140.249.133`)**: 冷备沙盒（拟 `2027-01-08` 删除），业务已停机。
- **`VPS-A`**: 永久弃用。

## 2. 2027-01-01 `V2.1` 缺陷收敛 PR (`fix/v2-1-pool-missing-cex-trend-guards`, 待人工 Merged)
- **Commit 1 (`Stage A`, `P0-0/P0-1`, `9bf1890`) — 严格 0 评分/状态漂移 (`445/445`)**:
  - `scripts/audit_p2_phase4_backtest.py`: 修复 `cex_flow_snapshots` 按 `created_at <= as_of` 取值、从 `hop2_tracking`/`bubblemap_holders` 还原 `hop2`/`flow_coverage`、对齐前 3 引擎 `uni_row` 门禁及 `_PreInsertConn` 趋势视角，线上 `19:38:17` (`223/223`) 与 `05:25:28` (`222/222`) 逐列 100% 复现。
  - `meta-verdict/arbitrator.py`, `report_generator.py`: 新增纯展示字段 `cex_flow_disp` 分列展示币量流/估值漂移/真实窗口，新增 `escape_md_cell` 消除裸 `|` 拆列（修复 `INX [ETH]` `8→10` 列），移除 `OVERHEATING` 静态“暴涨”兜底。
- **Commit 2 (`Stage B`, `P0-2/P0-3/P0-4`) — 证据/同池/缺测/趋势护栏**:
  - `meta-verdict/asof_price_metrics.py`, `collector.py`: 移除 SQL `LOWER()` 直击 `idx_gecko_token_scan_desc`；拆分 `has_liq`/`has_pool` 确保缺池列仍滤幻象巨池；锁死唯一活跃非粉尘 `primary_pool` 对齐现价/储备/量能/`V/L` 及 `24h/7d/30d`；新增 `price_staleness` (`STALE_24H`)、`price_completeness` (`COMPLETE/PARTIAL/MISSING`) 与 `avail_peak_dd_pct`/`avail_span_days`（`>=3d` 破位触发 `AVAIL_PEAK_DD_BREACH`，零旧累计回退）。
  - `meta-verdict/arbitrator.py`: 跨链主流包装币标 `UNVERIFIED_CROSS_CHAIN`、重名标 `DUPLICATE_SYMBOL`，短窗 (`<18h`) 或未确认映射禁触发 `CEX_QTY_INFLOW_PRESSURE` 与 `OUTFLOW_ACC`（原子 `window` 写真实时长）；`_v2_on` 下 `cex_flow_status` 与 `macro_data` 优先 `qty_net_flow_usd`；`asof_evaluated` 下缺 `>=2` 窗或 `STALE_24H` 封顶 `NEUTRAL/WATCHLIST`，非 `COMPLETE` 禁入 `ULTRA_ACC`/`L1-*`。
  - `meta-verdict/trend_analyzer.py`, `run.py`, `price_fit_radar.py`, `history_report.py`, `unified-scan/run.py`: 新增 `rule_version`（`'V2.1'`/`'V1_ROLLBACK'`）并按同大版本族隔离滑窗与 `consec_acc`，删除 `scores[-1] != current_score` 同分吞批 Bug；无正涨幅高分首现不再误标 `OVERHEATING` 且不与 `HIGH_DIVERGENCE` 叠扣；`history_report.py:2339` 传完整 `batch_scan_time`；`unified-scan/run.py` 单快照直接聚合 `latest_holders` 吸筹占比。
  - `tests/test_contract_invariants.py`: 新增 `INV-11 ~ INV-20` 十项负向不变量单测（纳入 `ci-gate.yml`）。

## 3. 前序基线与观察期门禁
- 前序已合入: `plan-carbon Phase 2` 正交双轨 (`b3a41d5`)、`P0-1~P0-4`/`P1-1`/`P1-2` 契约加固、`P2` 回撤门禁 v2 与 `token_history_v2` 双写 (`fd99c68`)。
- 样本门禁: **`INSUFFICIENT_FORWARD_SAMPLE`**（`V2` 同版本仅运行 `2` 批 / `9h 47m << 14d`），`V2.1` 合并后满 `14d` 同版本前向留出集前严禁调阈值或晋升实盘策略。

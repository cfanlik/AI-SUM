# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-29 14:35 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与节点水位
- **`VPS-C` (`154.51.60.56`, 唯一运行节点)**: `master@b3a41d5`（`/opt/AI-SUM`，`ai-sum-scheduler.service` 守护，统一走 `/opt/select-coin/.venv/bin/python3` 与 `AI_SUM_SINGLE_NODE=1`）。
- **`VPS-B` (`13.140.249.133`)**: 冷备沙盒（拟 `2027-01-08` 删除），业务已停机。
- **`VPS-A`**: 永久弃用。

## 2. 2026-12-28 `plan-carbon Phase 2` 正交双轨 (`master@b3a41d5`)
- **多链同址保护与空链兼容 (`meta-verdict/history_report.py`, `collector.py`, `price_fit_radar.py`)**: 重建复合唯一键前，对 `select.db` 中 `COUNT(DISTINCT chain) > 1` 地址强制写 `chain=''` 防覆写，单链写小写 `chain`；`token_history` 读取统一兼容空链并输出 `price_ref_date`/`price_ref_age_days`/`rolling_7d_ret`。
- **正交双轨与写穿 (`arbitrator.py`, `collector.py`, `run.py`)**: 新增 11 个双轨列并全量经 `run.py` 原子写穿 `meta_snapshots`；`chain_flow_score` 剥离 `p_pen` 与 `-50%` 价格扣分、保留 `opus_score - o_pen` 防全站 `DIST=0` 致盲并补 `_low_cov` 门禁（`INSUFFICIENT_FLOW_COVERAGE`）；`run.py` 三处内存字典升 `(chain.lower(), addr.lower())` 复合键；旧列 `meta_score`/`meta_verdict`/`stage`/`lifecycle_status`/`hold_delta_72h_pct` 零改动。
- **无穿越 `72h` 与双量纲 (`collector.py`, `opus-scan/time_series_builder.py`, `db_loader.py`)**: 新增锚定 `latest_snap_time` 的 `hold_delta_72h_cst_pct` 与清洁全池交集 `hold_delta_72h_clean_pct`/`cohort_inter_cnt`；补四类 infra 过滤；`TimeSeriesResult` 增 `cex_delta_pp`/`cex_delta_rel_pct`。
- **生效状态**: `ai-sum-scheduler` 已重启至 `b3a41d5`；生产库 `meta_snapshots` 的 11 个新列将在下一轮 `run_pipeline.py` 执行 `ensure_tables` 与写穿后落盘（下游 `monitor` 已兼容老 schema 过渡）。

## 3. 前序基线与下一阶段 (`Phase 4`)
- **前序 `2026-12-27` 基线**: 全链路新池流水覆盖率门禁（`coverage_helper.py`）、`dex_penetration` `bm_schedule_config` 取批、12+ 处 `s3_blocked=1` 过滤与离线 `ci-gate.yml`。
- **待独立 `HIGH` 中文 PR (`Phase 4`)**: `opus` 阈值切 `cex_delta_pp`、`Gate 0.5` 远古锚点改滚动窗口、`token_history` 重建 `UNIQUE(chain, token_address, computed_date)`（待 `>=14d` `paper_mode=0` 双轨样本后评估并联动 `auto-job`）。

## 4. 2026-12-29 `plan-carbon` 闭环底座 (`P0-3 / P1-1 / P1-2 / P2-1`)
- `meta-verdict/history_report.py`: 修复 `gecko_fallback_map` 死变量与 `volume_24h→vol_24h` / `reserve_usd→reserve` 字段名及物理键适配，上游缺行情显式留 `NULL` + `liq_status='MISSING_MARKET_DATA'`（不填假 `0`，不改旧唯一键）。
- `meta-verdict/collector.py`: 旁路新增 `shadow_cost_*` 观测字段（持仓加权均价估计与覆盖率门禁），保持 `cb_verdict`/`cb_score`/`meta_score`/`chain_flow_score` 100% 零变动。
- `signal_validation/monitor_feedback_loop.py`: 新增显式 `(chain, token_address)` 只读 `whaleradar.db:realtime_signal_overlay` 读取器、原子写穿 `holder_structure_daily`/`holder_structure_latest` 表，以及独立库 `data/execution-feedback.db:execution_feedback`（硬拆 `pm=0` vs `pm=1`、跨批可见防自回流、零触碰 `signal-validation.db:signal_decision_result`）。

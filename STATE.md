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

## 5. 2026-12-31 `P0-1~P0-4 + P1-1读取侧 + P1-2` 契约加固（沙盒待审核合并）
- **同刻无穿越行情与影子门禁 (`meta-verdict/asof_price_metrics.py`, `collector.py`, `run.py`)**: 物理键 `(chain, token_address)` + `scan_time <= as_of_time` 计算 `ret_24h_asof`/`rolling_7d_ret_strict`/`drawdown_30d_pct` 与纯影子 `evaluate_drawdown_gate_v2`；`meta_snapshots` 幂等增 10 列，严格冻结既有 8 列零漂移；`collector.py` 切内核级只读连接。
- **原子归因与全报告诚实化 (`arbitrator.py`, `price_fit_radar.py`, `report_generator.py`, `cex_divergence_analyzer.py`)**: 维度 E/Gate 0.5 拆原子 `gate_atoms`，未命中 `CEX_INFLOW_DUMP` 禁现虚假充值措辞；`load_cex_flow_data` 强制 `mode=ro` + `query_only=ON` 并动态兼容 `qty_net_flow_usd`/`flow_basis`；第 1/2/4/5/9 屏去僵尸 `ChainAlert` 标题与互斥死代码，PoR 无笔数显式 `NOT_EVALUATED`。
- **物理键防串币与只读拆分 (`defillama_resonator.py`, `history_report.py`, `gecko_price_resolver.py`)**: `defillama_resonator` 拆 `_open_src_ro`/`_open_sum_rw`、按物理键更新且去 `stage` emoji；`find_first_signal` 与 `resolve_archived_entry_from_history` 消除裸 `token_symbol` 串币。
- **既有持仓结构表接电 (`history_report.py`, `signal_validation/run_holder_structure_sync.py`, `run_pipeline.py`)**: `token_history` 增 `acc_count_full`/`acc_hold_pct_full`/`reclassified_acc_cnt`；`OPTIONAL_STEPS` 挂 `holder-structure-sync`（三层 CEX 分类，默认写入独立 `data/holder-structure.db`）。
- **CI 收口 (`tests/test_contract_invariants.py`, `tests/test_cex_flow_meta_convergence.py`, `.github/workflows/ci-gate.yml`)**: 新增 7 条通用契约不变量与离线 CEX 夹具测试并纳入 CI。

## 6. 2026-12-31 `P2`（`Phase 4` `high` 风险 PR 分支 `feat/p2-phase4-drawdown-gate-v2`，待人工 Merged）
- **回撤门禁 v2 切换 (`meta-verdict/config.py`, `asof_price_metrics.py`, `arbitrator.py`, `price_fit_radar.py`, `run.py`, `report_generator.py`)**: 支持 `DRAWDOWN_GATE_V2_ENABLED`（默认 `true`，可 `.env` 设 `false` 秒级回退）、`LOW_ACC_STAKE_GATE_ENABLED`、`TOKEN_HISTORY_V2_READ_ENABLED`；以 `r7<=-15% / dd30<=-30% / r24<=-20% / CEX币量流入 / 高换手破位` 单一真源替代远古累计维度 A/D/E 与 `Gate 0.5`（单次扣分 `2.50~4.00`，无双重 `-1.20`），修复 `OVERHEATING` 降级 `L2-Bet` 及首屏 `30dDD` 展示；`get_prev_consec_acc` 支持 `before_scan_time` 防穿越。
- **微仓占比准入 (`unified-scan/config.py`, `verdict_engine.py`, `run.py`, `meta-verdict/collector.py`)**: `unified-scan` 新增 `G4`（`acc_hold_pct < 2.5%` 禁保送 `DIAMOND`）；`arbitrator` 分两档（`<1.0%` 抑制 `ACC->NEUTRAL/WATCH`，`[1.0%, 2.5%)` 折价 `0.80` 封顶 `L2-Bet`）。
- **`token_history_v2` 复合键双写 (`meta-verdict/history_report.py`, `gecko_price_resolver.py`, `asof_price_metrics.py`)**: 保留旧表 `40,084` 行零破坏，新建 `UNIQUE(chain, token_address, computed_date)` 复合键表与 3 索引并无损回填，跨链同址/重名不再互相覆盖。
- **样本门禁**: `INSUFFICIENT_FORWARD_SAMPLE`（双轨 `6` 批 / `2.32d < 14.0d`），建议观察期满后再点击 Merged；回测脚本 `scripts/audit_p2_phase4_backtest.py`；双模式离线 CI `43/43 OK` + `opus 3/3 OK`。

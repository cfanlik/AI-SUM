# AI-SUM 精简架构速查

> 本文为高频检索架构索引；早期审计长文（`AI_CONTEXT.md`、`CODEX_AUDIT_REPORT.md` 等）已归档至 `docs/archive/`。

## 模块与数据流向矩阵

| 层级 / 模块 | 职责与运行模式 | 核心数据源与输出表 |
| :--- | :--- | :--- |
| **`run_pipeline.py`** | 串行调度器：`/tmp/ai_sum_pipeline.lock` 排他锁 + `check_stale_gate()` 批次新鲜度门禁 | 读 `select.db` 批号；串联以下扫描与报告 |
| **五大主扫描引擎** | `master-scan/`、`opus-scan/ (--offline)`、`unified-scan/ (--offline)`、`bigcoin/`、`cost-basis-scan/` | 读 `select.db`；写 `watchlist`, `opus_snapshots`, `whale_snapshots`, `unified_results`, `cost_basis_snapshots` |
| **`alpha_oi_scan/`** | Alpha 合约多空 OI 筛选与 `leverage_crash_radar.py` 暴跌预警 | 读 `select.db` (`futures_snapshots`)；辅助交叉评分 |
| **`meta-verdict/`** | `run.py` 五引擎加权仲裁 + `pump_detector.py` (11 维 `D1-D11` + `S11`) + `history_report.py` + `gecko_price_resolver.py` | 写 `meta_snapshots`, `token_lifecycle`, `token_history`, `pump_alerts`, `hop2_tracking` |
| **`anomaly_watch/` & `signal_validation/`** | 周期异动观测、全量样本回测与漏斗校验 | 写 `data/signal-validation.db`, `data/backtest-validation.db` |

# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-09 | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`dev` 最新基线**: 在 `39bd083`（修复 `alpha_filter` OI 负增速穿仓、`leverage_crash_radar` 微市值除零与看板 D 表头重复）基础上完成三件套文档收敛。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 运行 `/opt/AI-SUM`（`/opt/ai-sum` 软链）与 4 项周期 cron；独立库水位与 `VPS-B` 隔离，受 `/opt/scripts/vpsc_independent.lock` 保护。
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: 运行 `/opt/AI-SUM`（`/opt/ai-sum` 软链）与 4 项 crontab（`01:00 cleaner`, `0/6/12/18:15 anomaly`, 周日 `01:30 weekly`, 1 日 `02:00 monthly`）。
- **`VPS-A` (`118.193.33.162`)**: 已弃用，不予同步。

## 2. 数据库水位与回归状态
- **线上主要库体 (`VPS-B` 2026-12-09 参考)**: `/opt/AI-SUM/select-sum.db` (`321 MB`)、`/opt/AI-SUM/data/signal-validation.db` (`21 MB`)、`/opt/AI-SUM/data/backtest-validation.db` (`11 MB`)，只读依赖 `/opt/select-coin/data/select.db` (`7.4 GB`)。
- **测试基线**: 主回归套 7 个文件与独立 `tests/test_opus_distribution.py` 均在沙盒验证通过；历史上未决演进与 `METHODOLOGY` 旧记录已封存至 `docs/archive/`。

## 3. 下一会话交接 (Next Handoff)
1. 核对 `VPS-C` 拉取最新 `dev` 后 4 项 cron（尤其 `anomaly_watch` 与 `meta-verdict`）的日志产出无异常及 `/opt/AI-SUM/log/last_processed_batch.json` 正常推进。
2. 若未来向 `auto-job` 新增跨源信号接口，先在 `core/cross_context.py` 与 `?mode=ro` 下验证 `alpha_oi_scan` / `meta_snapshots` 字段兼容性。

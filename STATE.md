# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-14 | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`dev` 最新基线**: 已含 `d0f53fb`（`run_pipeline.py` 新增 `--fast-deriv` 2h 快扫模式与 `alpha-oi-scan` 步骤、`alpha_filter.py` 注入 `bj_time.ensure_beijing_tz()`、修复 `meta-verdict/history_report.py` 局部 `import statistics` 作用域遮蔽导致的 `NameError`）。
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: 运行 `/opt/AI-SUM` 与 5 项 crontab（含新增 `25 */2 * * *` `--fast-deriv --source cron` 填平 `08:03~24:00` 16h 衍生品断更空窗；部署初始化快扫已完成 1,170 标的评估）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，本轮未触碰。
- **`VPS-A` (`118.193.33.162`)**: 已弃用，不予同步。

## 2. 数据库水位与回归状态
- **线上主要库体 (`VPS-B`)**: `/opt/AI-SUM/select-sum.db`、`/opt/AI-SUM/data/signal-validation.db` (`21 MB`)、`/opt/AI-SUM/data/backtest-validation.db` (`11 MB`)，只读依赖 `/opt/select-coin/data/select.db` (`7.4 GB`)。
- **测试基线**: `compileall` 通过；8 个主回归测试文件（含 `tests/test_fast_deriv_1214.py`）22 tests 全绿；独立进程 `tests/test_opus_distribution.py` 3 tests 全绿。

## 3. 下一会话交接 (Next Handoff)
1. 核对 `/opt/AI-SUM/log/fast_deriv.log` 每 2 小时 `--fast-deriv` 定时执行记录与 `alpha_oi_daily_tracking` `scan_time` 时效（`<= 2.5h`）。
2. 若后续 `VPS-C` 确认需要接通 `--fast-deriv`，在用户确认后同步代码与 cron。

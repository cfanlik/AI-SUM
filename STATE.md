# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-16 | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`dev` 最新基线**: 在 `9879b77` 基础上完成 `alpha_oi_scan/alpha_filter.py` 写锁加固（`connect(..., timeout=25.0)` + `PRAGMA busy_timeout=25000` + 幂等建表短路 + `_run_write_tx_with_retry` 在 `busy/locked` 时显式 `conn.rollback()` 后等待 `2.0s` 最多重试 1 次），消除 `--fast-deriv` `12:25` 写锁 4h 断档隐患且总重试预算 `< 60s << 180s`。
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: 运行 `/opt/AI-SUM` 与 5 项 crontab（含 `25 */2 * * *` `--fast-deriv --source cron`，最近 `14:25`/`16:25` 均准时产出 1,172 行）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，本轮未触碰。
- **`VPS-A` (`118.193.33.162`)**: 已弃用，不予同步。

## 2. 数据库水位与回归状态
- **线上主要库体 (`VPS-B`)**: `/opt/AI-SUM/select-sum.db` (WAL 模式)、`/opt/AI-SUM/data/signal-validation.db`、`/opt/AI-SUM/data/backtest-validation.db`，只读依赖 `/opt/select-coin/data/select.db`。
- **测试基线**: `compileall` 零报错；8 套主回归文件（含 `tests/test_fast_deriv_1214.py` 新增锁等待释放成功与持续持锁原子回滚 2 个单测）共 `24 tests OK`；独立进程 `tests/test_opus_distribution.py` `3 tests OK`。

## 3. 下一会话交接 (Next Handoff)
1. 观察后续偶数整点 `25 */2 * * *` `--fast-deriv` 日志，确认不再出现未等待 `database is locked` 失败。

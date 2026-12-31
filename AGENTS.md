# AI-SUM 开发规范 (SSOT)

> 本文档为 `cfanlik/AI-SUM` 静态开发与调度契约；排坑见 `GOTCHAS.md`，当前节点水位见 `STATE.md`，模块概览见 `docs/ARCHITECTURE.md`。

## 1. 节点架构与路径映射
| 节点 | 角色 | 运行路径与软链 | 状态 |
| :--- | :--- | :--- | :--- |
| **`VPS-C` (`154.51.60.56`)** | **长期运行单节点核心** | `/opt/AI-SUM`（`/opt/ai-sum -> /opt/AI-SUM`） | 风险分级全自动（`low/medium` 直推/自动合入 `master`；`high` 需人工 PR `Merged`）；声明式 `ai-sum-scheduler.service` (5 任务)，单节点跳过 `sync_to_vpsc.py` |
| **`VPS-B` (`13.140.249.133`)** | **冷备沙盒（拟 `2027-01-08` 人工销毁）** | — | 全部服务与定时任务已停用 |
| **`VPS-A` (`118.193.33.162`)** | **[已弃用 / DEPRECATED]** | — | 严禁推送、部署或跨机操作 |

## 2. 开发与运行不变量
1. **强制北京时间 (UTC+8)**：所有模块入口必须通过 `bj_time.ensure_beijing_tz()` 统一时区，严禁混用 UTC/本地时区切片。
2. **串行防重入与新鲜度门禁**：主链路仅由 `run_pipeline.py` 调度，使用排他锁 `/tmp/ai_sum_pipeline.lock` 与 `check_stale_gate()` 比对上游 `select.db` 批次；调试可用 `--force` 绕过门禁。
3. **沙盒隔离原则**：修改与测试强制在隔离沙盒进行（`VPS-B` `2027-01-08` 删机前可用 `/tmp/<MMDD>/AI-SUM-master`，之后统一 `VPS-C /var/tmp/agy-sandbox/<MMDD>/AI-SUM-master`），禁止直接改 `/opt/AI-SUM` 或向 Git 提交 `.db`、`report/`、`log/`、`.env`。
4. **上游只读边界**：上游 `/opt/select-coin/data/select.db` 一律以 SQLite 只读模式 `ATTACH`/连接，写入仅落 `select-sum.db`、`data/signal-validation.db` 或 `data/backtest-validation.db`。

## 3. 门禁校验命令（推 `dev` 前必跑）
- **语法全检**: `/usr/bin/python3 -m compileall -q master-scan opus-scan unified-scan bigcoin cost-basis-scan meta-verdict alpha_oi_scan anomaly_watch signal_validation tests`
- **离线 CI 门禁（`ci-gate.yml` 9 组 + 独立进程 `test_opus_distribution.py`，`local == CI`）**: `python3 -m unittest tests/test_fixes_1209.py tests/test_cross_project_fixes.py tests/test_post_slim_fixes.py tests/test_anomaly_freshness.py tests/test_gecko_dirty_pool_resolver.py tests/test_p0_p1_fixes_1227.py tests/test_p0_3_p1_p2_closed_loop_1229.py tests/test_contract_invariants.py tests/test_cex_flow_meta_convergence.py`
- **主回归套 (含 2 组需生产 DB 的 `screen9/screen10`)**: `/usr/bin/python3 -m unittest tests/test_fixes_1209.py tests/test_cross_project_fixes.py tests/test_post_slim_fixes.py tests/test_screen10_alpha_oi.py tests/test_anomaly_freshness.py tests/test_gecko_dirty_pool_resolver.py tests/test_screen9_and_db_lock.py`
- **独立进程测试**: `/usr/bin/python3 -m unittest tests/test_opus_distribution.py`（禁止合并入上方同一进程）
- **VPS 发布**: `git push origin dev` 后于 `VPS-B`（及按需对齐 `VPS-C`）执行 `git pull --ff-only origin dev`。

## 调度管理
- 定时任务统一在 `config/schedules.json` 声明，由 `scheduler.py` (`deploy/ai-sum-scheduler.service`) 托管，不再依赖系统 `crontab`。

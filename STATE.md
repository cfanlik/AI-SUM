# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-28 16:38 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与节点水位

- **2026-12-28 工程门禁基线 (`075f260`)**: 新增纯标准库离线 `ci-gate.yml`（主回归 8 组 + 独立进程 `test_opus_distribution.py`）与中文 PR 模板（未触碰 `log/`）。
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: `dev` 最新部署（运行 `/opt/AI-SUM` 与 5 项 crontab）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 已于 `2026-12-28` 切换为唯一运行节点（基线 `master@6d4b1b6`，仓内 `config/schedules.json` + `scheduler.py` (`ai-sum-scheduler.service`) 替代 `crontab`，统一走 `/opt/select-coin/.venv/bin/python3` 与 `AI_SUM_SINGLE_NODE=1`）；**`VPS-A`** 永久弃用。

## 2. 2026-12-27 P0+P1 报告去失真与覆盖率门禁整改
- **P0-B 全链路新池流水覆盖率门禁 (`coverage_helper.py`, `master-scan`, `unified-scan`, `meta-verdict`)**:
  - 源头计算真实用户流水覆盖率 `flow_coverage`（`buy_amt_usd > 0` 占比）；当 `< 0.50`（处于老池 `[0.682, 1.0]` 与新池 `[0.004, 0.366]` 零重叠隔离带）或 `DIAMOND` `acc_cnt < 8` 时，在 `master-scan`、`unified-scan`、`meta-verdict` 同步拦截正向 `DIAMOND/RED/ACC` 加分，单独归入报告「新入池流水覆盖不足观察区 (`INSUFFICIENT_FLOW_COVERAGE`)」，并清理 `watchlist` 18 条低覆盖新币假 `ACTIVE` 记录。
- **P0-C & P1-A/B/C/D 报告如实标注、取批修复与毒化收口**:
  - `report_generator.py`: 动态展示在线引擎数（`4/5 引擎在线, cost-basis 停用, C2 均价补位`），第二屏均价列标注样本量 `(n=k)` 或 `NOT_EVALUATED`；`pump_detector.py` `underwater_ratio` 改 `None -> NOT_EVALUATED` 且 `control_level` 改序数映射；`cex_dex_coordination` 显式输出 `NOT_EVALUATED`；
  - `dex_penetration_analyzer.py`: 废除随机 hex `MAX(batch_id)`，优先读 `bm_schedule_config.last_completed_task_id` 并补 `(chain, token_address)` 与假巨池过滤；
  - 全仓 12+ 处补齐 `gecko_gate_reason NOT LIKE '%s3_blocked=1%'` 过滤，清理 `snapshot_diff_cache` 765 行 `12-19` 污染缓存；`position_handover` 移除 `buy_amt_usd (qty)` 充当 USD 成本；`history_report`/`weekly_report` 对 `cost_basis_snapshots` 加北京时间 `48h` 新鲜度门禁。
- **门禁与 5 批次回测 `Diff Audit`**: `compileall` OK；主回归+专项 `37/37 OK` + 新增 `6/6 OK` + 独立进程 `test_opus_distribution` `3/3 OK`；`12-24~12-26` 连续 5 批次（`1,130` 样本点）回测确认老 185 池真 `ACC`（`PHAROS/4/WLFI/CAP/AGT`）零误伤，11 个无基线新池假 `ACC` 100% 移入观察区。

## 3. 下一会话交接 (Next Handoff)
- 核验下轮 `03:00` / `19:00` 定时流水线报告观察区与 `dex_penetration` 最新批次对齐；
- 待 `2027-01-09` 新 48h 墙钟与 Hop-2 口径满 14 天样本后，结合前向收益重标定派发阈值与 `hop2_score` 权重，并随上游新 41 池基线回填自动解锁观察区标的。

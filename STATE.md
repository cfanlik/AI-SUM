# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-24 14:02 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: `dev@0280b8e`（运行 `/opt/AI-SUM` 与 5 项 crontab，含 `25 */2 * * *` `--fast-deriv --source cron`）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，零触碰；**`VPS-A`** 永久弃用。

## 2. 2026-12-24 P0-5 + P1-4 整改 (`0280b8e`, 叠加 `64a7133`/`1a019e9`)
- **P1-4 (`0280b8e`)**:
  - `alpha_oi_scan/oi_dex_weight_calibrator.py` 与 `alpha_oi_scan/leverage_crash_radar.py`: 建表 DDL 移除 `DEFAULT CURRENT_TIMESTAMP`（改 `DEFAULT ''`），`INSERT` 显式写入北京时间 (UTC+8)；固化 `dex_dist_flag` 负 ICIR 归零与 `dist_resonance_active` 仅用 `horizon_hours=24` 口径注释。
  - **门禁**: `compileall` OK；10 组主回归 + Panel D + P0 + P1 `29/29 OK`；独立进程 `test_opus_distribution.py` `3/3 OK`；线上验证 `cal._bj_now_str()` 与北京时间误差 `0s`。
- **既有 P0-5 基线 (`64a7133`)**: `meta-verdict/pump_detector.py` 消除 `LOWER(token_address)` 全表扫描 7.7GB `bubblemap_holders` 并补 `as_of <= scan_time`（`EQP` 走 `COVERING INDEX idx_bm_token_time`，单币实测 `19.8~115.9ms`）。

## 3. 下一会话交接 (Next Handoff)
- 核验下轮 `25 */2 * * *` `--fast-deriv` 自动写入 `oi_dex_weight_calibration.created_at` 与 `oi_trajectory_snapshots.created_at` 均为 UTC+8，且全量 `meta-verdict` 中 `pump_detector` 由 `2141s` 回归 `< 30s`；
- `VPS-C`/`master` 维持未同步状态，须人工审批 PR 后方可执行 `git pull --ff-only`。

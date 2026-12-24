# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-24 13:48 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: `dev@64a7133`（运行 `/opt/AI-SUM` 与 5 项 crontab，含 `25 */2 * * *` `--fast-deriv --source cron`）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，零触碰；**`VPS-A`** 永久弃用。

## 2. 2026-12-24 P0-5 性能优化 (`64a7133`, 叠加 `1a019e9`)
- **消除 `pump_detector.py` `LOWER(token_address)` 全表扫描 7.7GB `bubblemap_holders`**:
  - `meta-verdict/pump_detector.py`: 新增 `_normalize_query_address`（仅对 `0x` 开头 EVM 地址小写化，Solana/Sui 区分大小写地址原样保留）；S11 条件 2/4 移除 `LOWER()` 并补充 `as_of <= scan_time`（`futures_snapshots` 加 `scan_time <= ?`；`bubblemap_holders` 改为两步精确查询命中 `COVERING INDEX idx_bm_token_time`）。
  - **线上真实只读实测 (`/opt/select-coin/data/select.db`)**:
    - `EQP q1`: `SEARCH bubblemap_holders USING COVERING INDEX idx_bm_token_time (token_address=? AND snapshot_time<?)`（零 `SCAN`）。
    - `EQP q2`: `SEARCH bubblemap_holders USING INDEX idx_bm_token_time (token_address=? AND snapshot_time=?)`（零 `SCAN`）。
    - 单币实测：`GWEI 115.95ms` | `UAI 39.98ms` | `pippin 19.80ms`（对比此前全表扫导致 `pump_detector` 独占 `2141s` / 94.6% 耗时）。
  - **门禁**: `compileall` OK；7 组主回归 + `tests/test_p0_1224_pump_detector_index.py` `26/26 OK`；独立进程 `test_opus_distribution.py` `3/3 OK`。
- **既有基线保留 (`1a019e9`, `60e6f51`, `66407b4`)**: 看板 D 60d 动态权重校准、`oi_trajectory_snapshots`、市值分母归零修复与 Hop-2 超节点排除均保持生效。

## 3. 下一会话交接 (Next Handoff)
- 核验下轮全量 `meta-verdict` 运行中 `pump_detector` 耗时是否由 `2141s` 回归 `< 30s`（整批 `< 300s`）；
- **P1-4 待办**: 修复 `alpha_oi_scan/oi_dex_weight_calibrator.py:147` `created_at` 为显式北京时间（禁 `CURRENT_TIMESTAMP` UTC）；核对 `48h` `dex_dist_flag` 负 ICIR 口径；
- `VPS-C`/`master` 维持未同步状态，须人工审批 PR 后方可执行 `git pull --ff-only`。

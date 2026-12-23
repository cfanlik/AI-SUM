# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-23 14:45 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: `dev@60e6f51`（运行 `/opt/AI-SUM` 与 5 项 crontab，含 `25 */2 * * *` `--fast-deriv --source cron`）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，零触碰；**`VPS-A`** 永久弃用。

## 2. 2026-12-23 核心修复
- **Alpha OI 市值分母归零修复 (`60e6f51`)**:
  - `alpha_oi_scan/alpha_filter.py`: 修复 `alpha_tokens_daily` 去重无序旧行覆盖新行、跨链别名归一 `_CHAIN_ALIAS` 同链优先、`gecko_market_data` 从仅取最高 `reserve_usd` 历史峰池改为 `(COALESCE(reserve_usd,0)>=10000) DESC, scan_time DESC, reserve_usd DESC`，并保留 `is_offline=1` 已毕业 CEX 标。
  - **线上 `--fast-deriv` 实测 (`2026-12-23 14:42:02 CST`)**: `TOTAL=1,182`, 非零 `oi_mcap_ratio=89` (`L1-Alpha-OI=7`, `L2-Squeeze=25`, `L2-潜力蓄势=4`, `L3-Crash-Risk=19`, `L4=34`)；`EVAA=2.4098 (L3)`, `MYX=0.5289 (L2)`, `BANK=0.4909 (L2)`, `BTW=0.058 (L4)`, `AEON=0.0409 (L4)`，`BLESS`/`FOLKS` 保持 `MCAP_DATA_CONFLICT` 拦截。
  - **门禁**: `compileall` 零错；7 套主回归 `23/23` OK（含新增 `test_screen10_alpha_oi.py` 4 项）；独立进程 `test_opus_distribution.py` `3/3` OK。
- **Hop-2 动态排除 `is_supernode=1` (`66407b4`) 与上游 C2 均价联动**: 保留既往有效机制，`hop2_whale_scanner` 零泄露，`meta-verdict` 门禁 2 随下轮批复核。

## 3. 下一会话交接 (Next Handoff)
- 核验 `19:00` 批后 `meta-verdict` 报告中 `cb_vwap` 与 `alpha_oi` 最新输出；
- `VPS-C`/`master` 维持未同步状态，需人工审批 PR 后方可执行 `git pull --ff-only`。

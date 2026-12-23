# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-23 16:48 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: `dev@1a019e9`（运行 `/opt/AI-SUM` 与 5 项 crontab，含 `25 */2 * * *` `--fast-deriv --source cron`）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，零触碰；**`VPS-A`** 永久弃用。

## 2. 2026-12-23 核心升级
- **看板 D 时序演进与 60d 零硬编码动态权重校准 (`1a019e9`)**:
  - 新增 `alpha_oi_scan/oi_dex_weight_calibrator.py`，每轮读取近 60 天严格 `as_of <= event_time` 样本计算 `RankIC`/`wkIC`/`ICIR`（`max(0, ICIR)` 默认启用，`max(0, IC)` 同步落盘对照，任一因子 `n < 200` 回退等权），并动态重算 `DOUBLE_SHORT_RESONANCE` 条件提升与 `WHALE_LOCK_GUARD`（`PASS` 集 `P50` 分位）。
  - 升级 `alpha_oi_scan/leverage_crash_radar.py`（过滤 `is_partial=0`、`span_h <= 36h`、`max_step_gap <= 12h`）落盘 `oi_trajectory_snapshots` 并接入 `run_pipeline.py --fast-deriv`；`meta-verdict/report_generator.py` 看板 D 仅渲染 1 次标题。
  - **线上落库实测 (`scan_time=2026-12-23 12:48:54`)**:
    - `oi_dex_weight_calibration`: **`4` 行**（`24h/48h × LONG/SHORT`, `status=OK`, `n=7,552/7,127`, `9` 周）；`dist_cond_lift_24h=5.148%`（`n1=162 / n0=333`, `dist_resonance_active=1`）；`whale_lock_rho_threshold=0.95494`（`P50`, `pass_n=1,346`）。
    - `oi_trajectory_snapshots`: **`185` 行**，命中 `2` 标：`MIRA` (`S2_NEGFR_DELEV`, `pct5=-21.06%`, `L=42.17`, `S=-31.71`, `double_short_resonance=1`)、`ZEC` (`L2_LOW_LSR_SQUEEZE`, `pct5=+24.83%`, `L=11.44`, `S=-13.33`)。
  - **门禁**: `compileall` 零错；`test_oi_trajectory_panel_d.py` `2/2`、7 组主回归 `23/23`、独立进程 `test_opus_distribution.py` `3/3` 全绿。
- **Alpha OI 市值分母归零修复 (`60e6f51`)** 与 **Hop-2 `is_supernode=1` 排除 (`66407b4`)**: 保持线上生效；`EVAA=2.4098 (L3)`, `MYX=0.5289 (L2)`, `BANK=0.4909 (L2)`, `BTW=0.058 (L4)`。

## 3. 下一会话交接 (Next Handoff)
- 核验下轮 `25 */2 * * *` `--fast-deriv` 自动刷新 `oi_dex_weight_calibration` 与 `oi_trajectory_snapshots`；核验 `19:00` 批后 `meta-verdict` 看板 D 渲染；
- 注意上游 `select.db` 的 `multi_cex_futures_snapshots` 存在 315 次同名跨所跳价碰撞，严禁用于收益/背离计算；
- `VPS-C`/`master` 维持未同步状态，须人工审批 PR 后方可执行 `git pull --ff-only`。

# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-23 11:41 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: `dev@66407b4`（运行 `/opt/AI-SUM` 与 5 项 crontab，含 `25 */2 * * *` `--fast-deriv --source cron`）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，零触碰；**`VPS-A`** 永久弃用。

## 2. 2026-12-23 核心修复
- **Hop-2 动态排除 `is_supernode=1` (`66407b4`)**:
  - `meta-verdict/collector.py`（`h2_infra_sql`）与 `meta-verdict/hop2_whale_scanner.py` 动态探测 `is_supernode` 列并追加 `AND COALESCE(is_supernode, 0) = 0`（兼容无该列旧库），与 `select-coin` `OKX_HOP2_SKIP_SUPERNODE=true` 对齐。
  - **线上 `4096e7ff071b` 只读验证**: `hop2_whale_scanner` 输出 **`40 币 / 88 户 / $50,924,576`**（清除 `Binance Hot Wallet` / `Bybit` / `Gate` / `Gnosis Safe` 等假巨鲸，`AISUM_SUPERNODE_LEAKS=0`）；`hop2_acc_count` `0/219` 变化。
  - **门禁**: `compileall` 零错；7 套主回归 **`23/23` OK**（含新增 `tests/test_supernode_filter_1223.py` `3/3` OK）；独立进程 `tests/test_opus_distribution.py` `3/3 OK`；既有 `test_screen6_screen7_consistency.py` 因硬编码 `2026-11-30` 日期在旧基线已 fail，非本轮回归。
- **`alpha_oi_scan/alpha_filter.py` 市值可靠性 5 重白盒校验 (`f2e29e8`, 保留)**:
  - 拦截 `NON_ALPHA_CROSSCHAIN_UNVERIFIED=214`、`MCAP_DATA_CONFLICT=72`、`MCAP_PRICE_MISMATCH=41`、`MCAP_STALE_GT14D=13`、`MCAP_LOW_LIQ_POOL=2`（`L3-Crash-Risk 20→0`, `L2-Squeeze 24→0`, `L2-潜力蓄势 13→0`, `L1-Alpha-OI 27→1`）。
- **上游均价恢复联动**: `select-coin` 方案 C2 已完成 `4096e7ff071b` `2,413` 户 / `202` 币 DEX 均价写穿，`meta-verdict/collector.py:384-398` `cb_vwap` 中位数与 `arbitrator.py:268` 门禁 2 将于下轮 `meta-verdict` 恢复生效。

## 3. 下一会话交接 (Next Handoff)
- 核验下轮 `19:00` 后 `meta-verdict` 报告中 `cb_vwap` 恢复非空与门禁 2 状态，及 `hop2_tracking` / 第七屏清除 `supernode` 假巨鲸；
- 核验 `12:25` 偶数整点 `--fast-deriv` 确认 `ZEC`/`FIL`/`DOT`/`HOME`/`FIGHT` 不再误判 `L3/L2`；
- 解决上游 `gecko_market_data` 大批快照停滞 `>14d` 与市值倒挂源头问题。

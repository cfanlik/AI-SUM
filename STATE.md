# AI-SUM 当前运行状态快照 (STATE)

> 更新时间: 2026-12-23 CST | **每次重要变更或发版后直接覆盖更新本文件**。

## 1. 代码基线与双端节点水位
- **`VPS-B` (`13.140.249.133`, 中短期开发)**: `dev@f2e29e8`（运行 `/opt/AI-SUM` 与 5 项 crontab，含 `25 */2 * * *` `--fast-deriv --source cron`）。
- **`VPS-C` (`154.51.60.56`, 长期运行核心)**: 受 `/opt/scripts/vpsc_independent.lock` 保护，零触碰；**`VPS-A`** 永久弃用。

## 2. 2026-12-23 核心修复 (`f2e29e8`)
- **`alpha_oi_scan/alpha_filter.py` 市值可靠性 5 重白盒校验**:
  - 拦截 `NON_ALPHA_CROSSCHAIN_UNVERIFIED`（非 `alpha_tokens_daily` 登记标的禁拿单链包装市值除全网永续 OI，如 `ZEC` 虚高 44x 误判 `L3`）、`MCAP_DATA_CONFLICT`（`mcap > fdv * 1.05`）、`MCAP_LOW_LIQ_POOL`（`reserve < $10k` 或 `mcap < $50k`）、`MCAP_PRICE_MISMATCH`（Gecko vs 永续偏差 `>50%`）、`MCAP_STALE_GT14D`（快照超 `14d`）。
  - 全量 `1,168` 币回测（对比 `2026-12-23 10:25:04`）：`L3-Crash-Risk` `20→0`, `L2-Squeeze` `24→0`, `L2-潜力蓄势` `13→0`, `L1-Alpha-OI` `27→1`（合计 `83` 币阶段切换；失效明细：`NON_ALPHA_CROSSCHAIN_UNVERIFIED=214`, `MCAP_DATA_CONFLICT=72`, `MCAP_PRICE_MISMATCH=41`, `MCAP_STALE_GT14D=13`, `MCAP_LOW_LIQ_POOL=2`）。
  - **门禁**: `compileall` 零错；7 组主回归 `21/21 OK`；独立进程 `test_opus_distribution.py` `3/3 OK`。
- **历史既有修复**: 保持 `s3_blocked=1` 全链路过滤及 `alpha_filter.py` 写锁退避重试。

## 3. 下一会话交接 (Next Handoff)
- 核验 `12:25` 偶数整点 `--fast-deriv` 产出确认 `ZEC`/`FIL`/`DOT`/`HOME`/`FIGHT` 不再误判 `L3/L2`；
- 解决上游 `gecko_market_data` 大批快照停滞 `>14d` 与市值倒挂源头问题（必要时接入 CMC/DefiLlama 流通市值交叉核验）。

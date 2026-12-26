# AI-SUM 避坑红线与工程暗雷 (GOTCHAS)

> 合并历史方法论陷阱与线上故障教训；涉及模块导入、Gecko 价格回溯、OI 扫描及 Git 同步前必读。

## 1. 禁止红线 (Do Not)

| 禁止操作 (Do Not) | 后果与根因 (Why It Fails) | 正确做法 |
| :--- | :--- | :--- |
| **禁止混跑 `meta-verdict` 与 `opus-scan` 单测于同进程** | 两者目录下均有 `config.py`，同占 `sys.modules["config"]` 会导致互相覆盖并报错失败。 | `test_opus_distribution.py` 必须独立进程运行；多模块测试参考 `test_post_slim_fixes.py` 保存恢复 `sys.modules["config"]`。 |
| **禁止在 Git 中修改或清空 `log/` 文件** | `VPS-C` 因 logrotate 清理过早年入库的 `.log-*.gz`，存在大量工作区 `D log/...` 删除记录；新提交若碰 `log/` 会造成 `VPS-C` `git pull --ff-only` 冲突阻塞。 | `log/` 目录完全由 `/etc/logrotate.d/ai-sum`（日轮转/保留 60 天/gzip/`copytruncate`）本地管理，严禁提交入仓。 |
| **禁止用 60d 截断后行情强算入场价** | 60 天前发出的老信号在 `gecko_market_data` 无信号期快照，误用近期价会导致假 0% 胜率或大幅漂移。 | 统一走 `gecko_price_resolver.resolve_signal_backtest_prices`，校验 `gecko_min_time`；窗口前样本一律置 `truncated_no_entry` 返回 `None`。 |
| **禁止直接采信多池幽灵/微流动性定价** | `pancakeswap_v2` / `uniswap-v4` 粉尘池曾产生 `2.36e-18` 伪低价尖刺污染回测均值。 | 依赖 `gecko_price_resolver` 同池中位数回退与流动性隔离，禁止裸取单条 `price_usd`。 |
| **禁止拿 `is_partial=1` 批次或零市值除数算 OI 指标** | 漏采批次会触发假负增速，百 K 微市值除零会导致 `leverage_crash_radar` 与 `alpha_filter` 误判放行或崩溃。 | `futures_helper` 过滤 `COALESCE(is_partial, 0) = 0`；`alpha_filter` 拦截剧烈负 OI 出流，雷达严格防零分母。 |
| **禁止绕开 `SUM_DB_PATH` 直连生产库跑测** | 会向 `/opt/AI-SUM/select-sum.db` 写入脏测试快照或触发 SQLite 锁死。 | 单测通过 `TemporaryDirectory` + `SUM_DB_PATH` / `AI_SUM_DB_PATH` 隔离；手工审计只读打开。 |
| **禁止漏过 `gecko_gate_reason` 毒化过滤** | `bubblemap_holders` 无 `s3_blocked` 独立列，限流毒化行标记在 `gecko_gate_reason` 文本中，漏滤会混入假零值快照。 | 统一调用 `coverage_helper.s3_valid_clause(conn, db_alias)` 追加 `COALESCE(gecko_gate_reason, '') NOT LIKE '%s3_blocked=1%'`（兼容无该列测试表）。 |
| **禁止将 `buy_amt_usd` 当作美元成本** | 历史表列名 `buy_amt_usd` 实为代币数量 (`qty`)，若回退充当 `cost_usd` 会产生异量纲混算虚高估值。 | `position_handover` 等成本统计仅读 `COALESCE(gmgn_buy_cost_usd, 0.0)`；现价估值用 `hold_amount * price_usd`。 |
| **禁止绕过 `flow_coverage >= 0.50` 新池准入门禁** | 缺基线新入池代币（真实用户 `buy_amt_usd>0` 占比 `< 50%`）或极少吸筹户数会污染 `DIAMOND`/`ACC` 榜单与 `watchlist`。 | `master-scan`/`unified-scan`/`meta-verdict` 源头统一校验 `flow_coverage >= 0.50` 及 `DIAMOND` 吸筹户数 `>= 8`；低覆盖新池仅入观察区 `INSUFFICIENT_FLOW_COVERAGE`。 |

## 2. 隐藏暗雷与运维要点
1. **报告表头与输出边界**：`report/` 目录已被 `.gitignore` 忽略，仅供周期脚本落盘渲染；修改看板生成器（如 `meta-verdict/report_generator.py`）须检查跨分栏表头不重复且字段对齐。
2. **D1 量缩安全门控 (Volume Guard)**：`pump_detector` 对 24h 交易量 `< $1,000` 的死币强制给 0 分，严禁仅靠“量缩比例”高估僵尸代币。
3. **验证双库与独立锁**：`anomaly_watch` 与 `signal_validation` 使用 `data/signal-validation.db` 与 `data/backtest-validation.db`（主库为根目录 `/opt/AI-SUM/select-sum.db`，非 `data/` 下 `80KB` 旧空壳）。

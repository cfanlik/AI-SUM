#!/usr/bin/env python3
"""
test_post_slim_fixes.py — 验证 60d 行情截断恢复、伪 +0.0% 拦截、w4 组合及 bigcoin 实时 S3 聚合
"""
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_ORIG_SYS_PATH = list(sys.path)
_ORIG_CONFIG = sys.modules.pop("config", None)
for _p in (str(REPO_ROOT), str(REPO_ROOT / "meta-verdict"), str(REPO_ROOT / "bigcoin")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gecko_price_resolver import get_gecko_window_bounds, resolve_signal_backtest_prices
import history_report
import weekly_report
from bigcoin import db_loader as bc_db_loader, whale_verdict
from bigcoin.concentration_profiler import ConcentrationProfile
from bigcoin.drift_detector import DriftResult

# 立刻恢复 sys.modules['config'] 与 sys.path，避免污染同进程后续测试子模块导入
sys.modules.pop("config", None)
if _ORIG_CONFIG is not None:
    sys.modules["config"] = _ORIG_CONFIG
sys.path[:] = _ORIG_SYS_PATH


class TestPostSlimFixes(unittest.TestCase):
    def _build_dbs(self, tmpdir: str):
        src_path = str(Path(tmpdir) / "src.db")
        sum_path = str(Path(tmpdir) / "sum.db")

        src = sqlite3.connect(src_path)
        src.row_factory = sqlite3.Row
        src.execute("CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, price_usd REAL)")

        sumdb = sqlite3.connect(sum_path)
        sumdb.row_factory = sqlite3.Row
        sumdb.execute("CREATE TABLE watchlist (token_address TEXT, token_symbol TEXT, signal_level TEXT, last_updated TEXT)")
        sumdb.execute("CREATE TABLE meta_snapshots (token_symbol TEXT, token_address TEXT, scan_time TEXT, meta_verdict TEXT, meta_score REAL)")
        sumdb.execute("CREATE TABLE unified_results (token_address TEXT, scan_time TEXT, verdict TEXT)")
        sumdb.execute(
            "CREATE TABLE token_history (computed_date TEXT, token_address TEXT, token_symbol TEXT, "
            "signal_first_seen TEXT, signal_level TEXT, entry_price REAL, price_7d_ret REAL, price_14d_ret REAL, mdd REAL)"
        )

        # Case 1: 远期早于 60d 窗口信号 (2026-05-01)，有早期 token_history (0.50 -> 7d +20%, mdd -8%)
        # 而 gecko 仅存最近 60d (2026-10-05 ~ 12-04)，价格 0.10 -> 0.25
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xold_hist', '2026-10-05 10:00:00', 0.10)")
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xold_hist', '2026-12-04 08:00:00', 0.25)")
        sumdb.execute("INSERT INTO watchlist VALUES ('0xold_hist', 'OLDH', 'DIAMOND', '2026-12-04')")
        sumdb.execute("INSERT INTO meta_snapshots VALUES ('OLDH', '0xold_hist', '2026-05-01 09:00:00', 'ACC', 4.0)")
        sumdb.execute("INSERT INTO token_history VALUES ('2026-05-10', '0xold_hist', 'OLDH', '2026-05-01', 'DIAMOND', 0.50, 20.0, 15.0, -8.0)")
        # 模拟后期已开始漂移的数据不应污染锚定
        sumdb.execute("INSERT INTO token_history VALUES ('2026-12-03', '0xold_hist', 'OLDH', '2026-05-01', 'DIAMOND', 0.10, 0.0, 0.0, 0.0)")

        # Case 2: 远期早于 60d 且没有任何早期 token_history 记录的纯截断代币 (2026-06-01)
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xtrunc', '2026-10-05 10:00:00', 2.0)")
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xtrunc', '2026-12-04 08:00:00', 3.0)")
        sumdb.execute("INSERT INTO watchlist VALUES ('0xtrunc', 'TRNC', 'RED', '2026-12-04')")
        sumdb.execute("INSERT INTO meta_snapshots VALUES ('TRNC', '0xtrunc', '2026-06-01 09:00:00', 'ACC', 3.5)")

        # Case 3: 近 60d 窗口内完整信号 (2026-11-20 09:00:00)
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xactive', '2026-11-20 09:30:00', 1.00)")
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xactive', '2026-11-21 10:00:00', 1.15)")
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xactive', '2026-11-23 10:00:00', 1.30)")
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xactive', '2026-11-27 10:00:00', 1.50)")
        src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xactive', '2026-12-04 08:00:00', 1.40)")
        sumdb.execute("INSERT INTO watchlist VALUES ('0xactive', 'ACTV', 'DIAMOND', '2026-12-04')")
        sumdb.execute("INSERT INTO meta_snapshots VALUES ('ACTV', '0xactive', '2026-11-20 09:00:00', 'ACC', 5.0)")

        src.commit()
        sumdb.commit()
        return src, sumdb

    def test_backtest_recovers_archived_entry_and_eliminates_fake_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, sumdb = self._build_dbs(tmp)
            try:
                md, results = history_report.backtest_watchlist(src, sumdb)
                by_sym = {r["symbol"]: r for r in results}

                # 纯截断无早期入场价标的不得进入结果集伪造胜率
                self.assertNotIn("TRNC", by_sym)
                self.assertIn("OLDH", by_sym)
                self.assertIn("ACTV", by_sym)

                oldh = by_sym["OLDH"]
                self.assertEqual(oldh["entry_source"], "token_history_archived")
                self.assertAlmostEqual(oldh["entry"], 0.50, places=6)
                # 1d/3d 超出窗口不得伪造 +0.0%
                self.assertIsNone(oldh["ret_1d"])
                self.assertIsNone(oldh["ret_3d"])
                # 7d/14d/mdd 由历史未漂移表还原，ret_now 按当前 0.25 vs 0.50 = -50%
                self.assertAlmostEqual(oldh["ret_7d"], 20.0, places=2)
                self.assertAlmostEqual(oldh["ret_now"], -50.0, places=2)

                actv = by_sym["ACTV"]
                self.assertEqual(actv["entry_source"], "gecko_exact")
                self.assertAlmostEqual(actv["ret_1d"], 15.0, places=2)
                self.assertAlmostEqual(actv["ret_3d"], 30.0, places=2)
                self.assertAlmostEqual(actv["ret_7d"], 50.0, places=2)
                self.assertAlmostEqual(actv["ret_now"], 40.0, places=2)
                self.assertIn("近窗口完整样本汇总", md)
            finally:
                src.close()
                sumdb.close()

    def test_w4_portfolio_skips_truncated_and_uses_archived(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, sumdb = self._build_dbs(tmp)
            try:
                out = weekly_report.w4_portfolio(sumdb, src, "2026-11-27 00:00:00", "2026-12-04 23:59:59")
                self.assertIn("持仓数: **2** (缺历史行情跳过 1)", out)
                self.assertIn("ACTV", out)
                self.assertIn("OLDH", out)
                self.assertNotIn("TRNC", out)
            finally:
                src.close()
                sumdb.close()

    def test_bigcoin_live_s3_aggregation(self):
        holders = [
            {"is_cex": 0, "is_dex": 0, "is_contract": 0, "is_supernode": 0, "is_accumulating": 1, "acc_score": 30.0, "dex_ratio": 0.2, "buy_amt_usd": 100.0, "sell_amt_usd": 0.0, "acc_signals": ""},
        ] + [
            {"is_cex": 0, "is_dex": 0, "is_contract": 0, "is_supernode": 0, "is_accumulating": 0, "acc_score": 0.0, "dex_ratio": 0.8, "buy_amt_usd": 0.0, "sell_amt_usd": 0.0, "acc_signals": ""}
            for _ in range(9)
        ]
        scores = bc_db_loader.compute_live_scores_from_holders(holders)
        self.assertEqual(scores["acc_pct_real"], 10.0)
        self.assertEqual(scores["direct_dex_acc_pct"], 0.0)
        self.assertLess(scores["composite"], 40.0)

        cp = ConcentrationProfile(top2_hold=60.0, top5_hold=85.0, top10_hold=92.0, top20_hold=96.0, top2_avg_dex=0.01, top2_all_wallet=True)
        dr = DriftResult()
        v = whale_verdict.evaluate("bsc", "0xtest", "TST", cp, dr, scores, None, holders)
        s3_hits = {s["name"]: s["hit"] for s in v.signals if s["dim"] == "S3"}
        self.assertTrue(s3_hits["low_acc_pct"])
        self.assertTrue(s3_hits["low_composite"])
        self.assertTrue(s3_hits["low_dex_purity"])


if __name__ == "__main__":
    unittest.main()

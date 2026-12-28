import sqlite3
import tempfile
import unittest
import sys
import os
from datetime import datetime, timedelta
from pathlib import Path

# 测试在不同 sys.path 条件下的导入稳健性
REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from alpha_oi_scan import run_alpha_scan, evaluate_alpha_token
from alpha_oi_scan.alpha_filter import get_db_connections

class TestScreen10AlphaOI(unittest.TestCase):
    def test_evaluate_alpha_token_logic(self):
        sample = {
            "symbol": "TEST_ALPHA",
            "token_address": "0x1234567890abcdef1234567890abcdef12345678",
            "chain": "BSC",
            "total_oi_usd": 6_000_000.0,
            "market_cap_usd": 30_000_000.0,
            "oi_change_24h": 0.05,
            "top20_ratio": 0.92,
            "gain_90d_ratio": 2.1,
            "price_now": 1.5,
            "primary_exchange": "BINANCE"
        }
        res = evaluate_alpha_token(sample)
        self.assertEqual(res["symbol"], "TEST_ALPHA")
        self.assertEqual(res["stage"], "🚀 L1-Alpha-OI")
        self.assertAlmostEqual(res["oi_mcap_ratio"], 0.2, places=3)
        self.assertEqual(res["verdict"], "黄金潜伏建仓期")

    def test_alpha_scan_execution(self):
        results = run_alpha_scan()
        self.assertIsInstance(results, list)
        self.assertGreater(len(results), 0)
        first = results[0]
        self.assertIn("symbol", first)
        self.assertIn("stage", first)
        self.assertIn("total_oi_usd", first)
        self.assertIn("oi_mcap_ratio", first)

    def _build_isolated_dbs(self, tmpdir):
        src_db = os.path.join(tmpdir, "select.db")
        sum_db = os.path.join(tmpdir, "sum.db")
        sc = sqlite3.connect(src_db)
        sc.execute(
            """CREATE TABLE multi_cex_futures_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_time TEXT, symbol TEXT, token_address TEXT,
                total_oi_usd REAL, oi_change_24h REAL, oi_change_48h REAL,
                primary_exchange TEXT, mark_price REAL, is_partial INTEGER DEFAULT 0
            )"""
        )
        sc.execute(
            """CREATE TABLE alpha_tokens_daily (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_date TEXT, token_symbol TEXT, contract_address TEXT,
                chain TEXT, is_offline INTEGER DEFAULT 0
            )"""
        )
        sc.execute("CREATE TABLE token_names (chain TEXT, token_address TEXT, symbol TEXT, market_cap_usd REAL)")
        sc.execute(
            """CREATE TABLE gecko_market_data (
                chain TEXT, token_address TEXT, market_cap_usd REAL,
                fdv_usd REAL, price_usd REAL, reserve_usd REAL, scan_time TEXT
            )"""
        )
        sc.execute("CREATE TABLE bubblemap_holders (chain TEXT, token_address TEXT, snapshot_time TEXT, rank INTEGER, hold_percentage REAL)")
        sc.execute("CREATE TABLE futures_snapshots (symbol TEXT, mark_price REAL)")
        return sc, src_db, sum_db

    def test_run_alpha_scan_prefers_recent_liquid_snapshot_over_peak_lp(self):
        with tempfile.TemporaryDirectory() as td:
            sc, src_db, sum_db = self._build_isolated_dbs(td)
            now = datetime.now()
            now_s = now.strftime("%Y-%m-%d %H:%M:%S")
            old_s = (now - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
            recent_s = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
            dust_s = (now - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

            addr_btw = "0x444045b0ee1ee319a660a5e3d604ca0ffa35acaa"
            addr_dust = "0x2222222222222222222222222222222222222222"
            addr_zec = "0x1ba42e5193dfa8b03d15dd1b86a3113bbbef8eeb"
            addr_towns = "0x00000000bca93b25a6694ca3d2109d545988b13b"

            # Alpha 登记：BTWSIM 昨日 is_offline=0、今日毕业 is_offline=1；DUSTTOK 在榜
            sc.execute("INSERT INTO alpha_tokens_daily (snapshot_date, token_symbol, contract_address, chain, is_offline) VALUES (?, 'BTWSIM', ?, 'BSC', 0)", ((now - timedelta(days=1)).strftime("%Y-%m-%d"), addr_btw))
            sc.execute("INSERT INTO alpha_tokens_daily (snapshot_date, token_symbol, contract_address, chain, is_offline) VALUES (?, 'BTWSIM', ?, 'BSC', 1)", (now.strftime("%Y-%m-%d"), addr_btw))
            sc.execute("INSERT INTO alpha_tokens_daily (snapshot_date, token_symbol, contract_address, chain, is_offline) VALUES (?, 'DUSTTOK', ?, 'BSC', 0)", (now.strftime("%Y-%m-%d"), addr_dust))
            sc.execute("INSERT INTO alpha_tokens_daily (snapshot_date, token_symbol, contract_address, chain, is_offline) VALUES (?, 'TOWNSSIM', ?, 'BSC', 1)", (now.strftime("%Y-%m-%d"), addr_towns))

            # LP 缩水回归：60 天前峰池 $4.69M 价 $2.52 vs 最新池 $155K 价 $1.12（perp $1.1159）
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 3800000000, 25000000000, 2.52, 4691282.0, ?)", (addr_btw, old_s))
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 805000000, 11200000000, 1.12, 154966.0, ?)", (addr_btw, recent_s))
            # 幽灵低流动池 (<10K) 隔离：最新 $500 池不应压过次新 $120K 有效池
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 10000000, 10000000, 1.0, 120000.0, ?)", (addr_dust, recent_s))
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 1000000, 1000000, 0.1, 500.0, ?)", (addr_dust, dust_s))
            # 跨链未登记币 ZECSIM & mcap>fdv 冲突币 TOWNSSIM
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 132923597, 132923570, 604.0, 1259888.0, ?)", (addr_zec, recent_s))
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 1156210, 58411, 0.00055, 49645.0, ?)", (addr_towns, recent_s))

            sc.executemany(
                """INSERT INTO multi_cex_futures_snapshots
                   (scan_time, symbol, token_address, total_oi_usd, oi_change_24h, oi_change_48h, primary_exchange, mark_price, is_partial)
                   VALUES (?, ?, ?, ?, ?, ?, 'BINANCE', ?, 0)""",
                [
                    (now_s, "BTWSIM", addr_btw, 46_773_709.0, 0.05, 0.05, 1.1159),
                    (now_s, "DUSTTOK", addr_dust, 6_000_000.0, 0.05, 0.05, 1.02),
                    (now_s, "ZECSIM", addr_zec, 864_130_762.0, 0.40, 0.40, 604.0),
                    (now_s, "TOWNSSIM", addr_towns, 2_819_082.0, 0.10, 0.10, 0.00056),
                ],
            )
            sc.commit()
            sc.close()

            conn = get_db_connections(sum_db_path=sum_db, src_db_path=src_db)
            try:
                res = {r["symbol"]: r for r in run_alpha_scan(conn=conn)}
            finally:
                conn.close()

            # BTWSIM 选中最新 $155K 有效快照，不被旧峰池误杀
            self.assertAlmostEqual(res["BTWSIM"]["market_cap_usd"], 805_000_000.0, delta=1.0)
            self.assertGreater(res["BTWSIM"]["oi_mcap_ratio"], 0.0)
            self.assertNotIn("MCAP_PRICE_MISMATCH", res["BTWSIM"]["risk_flags"])
            # DUSTTOK 跳过最新 $500 幽灵池，选用 $120K 有效池
            self.assertAlmostEqual(res["DUSTTOK"]["market_cap_usd"], 10_000_000.0, delta=1.0)
            self.assertAlmostEqual(res["DUSTTOK"]["oi_mcap_ratio"], 0.6, places=4)
            # ZECSIM 依然被跨链门禁拦截，TOWNSSIM 依然被倒挂门禁拦截
            self.assertEqual(res["ZECSIM"]["oi_mcap_ratio"], 0.0)
            self.assertIn("NON_ALPHA_CROSSCHAIN_UNVERIFIED", res["ZECSIM"]["risk_flags"])
            self.assertEqual(res["TOWNSSIM"]["oi_mcap_ratio"], 0.0)
            self.assertIn("MCAP_DATA_CONFLICT", res["TOWNSSIM"]["risk_flags"])

    def test_run_alpha_scan_alpha_daily_latest_row_and_chain_priority(self):
        with tempfile.TemporaryDirectory() as td:
            sc, src_db, sum_db = self._build_isolated_dbs(td)
            now = datetime.now()
            now_s = now.strftime("%Y-%m-%d %H:%M:%S")
            old_d = (now - timedelta(days=5)).strftime("%Y-%m-%d")
            new_d = now.strftime("%Y-%m-%d")
            old_addr = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            new_addr = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            eth_addr = "0xcccccccccccccccccccccccccccccccccccccccc"

            # 先插入旧日期 BSC，再插入新日期 Ethereum，验证不被老行覆盖
            sc.execute("INSERT INTO alpha_tokens_daily (snapshot_date, token_symbol, contract_address, chain, is_offline) VALUES (?, 'MIGTOK', ?, 'BSC', 0)", (old_d, old_addr))
            sc.execute("INSERT INTO alpha_tokens_daily (snapshot_date, token_symbol, contract_address, chain, is_offline) VALUES (?, 'MIGTOK', ?, 'Ethereum', 0)", (new_d, new_addr))
            # 同地址多链碰撞场景：优先同链 Ethereum->eth
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 999999999, 999999999, 1.0, 500000.0, ?)", (new_addr, now_s))
            sc.execute("INSERT INTO gecko_market_data VALUES ('eth', ?, 20000000, 20000000, 1.0, 50000.0, ?)", (new_addr, (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")))
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', ?, 10000000, 10000000, 1.0, 500000.0, ?)", (old_addr, now_s))
            # 无 addr 走 token_names LEFT JOIN gecko_market_data 兜底
            sc.execute("INSERT INTO alpha_tokens_daily (snapshot_date, token_symbol, contract_address, chain, is_offline) VALUES (?, 'TNTOK', '', 'Ethereum', 0)", (new_d,))
            sc.execute("INSERT INTO token_names VALUES ('bsc', ?, 'TNTOK', 88000000)", (old_addr,))
            sc.execute("INSERT INTO token_names VALUES ('eth', ?, 'TNTOK', 30000000)", (eth_addr,))
            sc.execute("INSERT INTO gecko_market_data VALUES ('eth', ?, 30000000, 30000000, 2.0, 50000.0, ?)", (eth_addr, (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")))
            sc.execute("INSERT INTO gecko_market_data VALUES ('eth', ?, 99000000, 99000000, 9.0, 900000.0, ?)", (eth_addr, (now - timedelta(days=50)).strftime("%Y-%m-%d %H:%M:%S")))
            sc.executemany(
                """INSERT INTO multi_cex_futures_snapshots
                   (scan_time, symbol, token_address, total_oi_usd, oi_change_24h, oi_change_48h, primary_exchange, mark_price, is_partial)
                   VALUES (?, ?, '', ?, 0.05, 0.05, 'BINANCE', ?, 0)""",
                [
                    (now_s, "MIGTOK", 6_000_000.0, 1.0),
                    (now_s, "TNTOK", 6_000_000.0, 2.0),
                ],
            )
            sc.commit()
            sc.close()

            conn = get_db_connections(sum_db_path=sum_db, src_db_path=src_db)
            try:
                res = {r["symbol"]: r for r in run_alpha_scan(conn=conn)}
            finally:
                conn.close()

            self.assertEqual(res["MIGTOK"]["token_address"], new_addr)
            self.assertEqual(res["MIGTOK"]["chain"], "ETHEREUM")
            self.assertAlmostEqual(res["MIGTOK"]["market_cap_usd"], 20_000_000.0, delta=1.0)
            self.assertAlmostEqual(res["MIGTOK"]["oi_mcap_ratio"], 0.3, places=4)

            self.assertEqual(res["TNTOK"]["token_address"], eth_addr)
            self.assertAlmostEqual(res["TNTOK"]["market_cap_usd"], 30_000_000.0, delta=1.0)
            self.assertAlmostEqual(res["TNTOK"]["oi_mcap_ratio"], 0.2, places=4)

if __name__ == '__main__':
    unittest.main()

import sqlite3, tempfile, unittest
from datetime import datetime
from pathlib import Path
import sys
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "meta-verdict"))
from gecko_price_resolver import resolve_signal_backtest_prices

class TestGeckoDirtyPoolResolver(unittest.TestCase):
    def test_isolates_ace_style_multi_pool_dust_spike(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = sqlite3.connect(str(Path(tmp) / "src.db"))
            sumdb = sqlite3.connect(str(Path(tmp) / "sum.db"))
            src.execute("CREATE TABLE IF NOT EXISTS gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, pool_address TEXT, dex_id TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL)")
            # 12 real v3 rows ~ $0.317 before 11-22
            for d in range(10, 22):
                src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xace', ?, '0xv3', 'pancakeswap-v3-bsc', 0.317, 53000, 95)", (f"2026-11-{d:02d} 08:00:00",))
            # phantom v2 & dust v4 rows
            src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xace', '2026-11-24 20:00:00', '0xv2', 'pancakeswap_v2', 5e-18, 2.1e9, 37)")
            src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xace', '2026-11-25 10:00:00', '0xv4a', 'uniswap-v4-bsc', 2.36e-18, 14000, 150000)")
            src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xace', '2026-12-07 07:30:00', '0xv4b', 'uniswap-v4-bsc', 3.16e-12, 1437170, 97)")
            sumdb.execute("CREATE TABLE IF NOT EXISTS token_history (computed_date TEXT, token_address TEXT, token_symbol TEXT, entry_price REAL, price_7d_ret REAL, price_14d_ret REAL, mdd REAL)")
            sumdb.execute("INSERT INTO token_history VALUES ('2026-11-26', '0xace', 'ACE', 2.36e-18, 0, 0, 0)")
            src.commit(); sumdb.commit()

            res = resolve_signal_backtest_prices(src, sumdb, '0xace', 'ACE', datetime(2026, 11, 25, 8, 30), gecko_min_time='2026-10-05 00:00:00', now_dt=datetime(2026, 12, 7, 12, 0))
            self.assertIsNone(res["entry"])
            self.assertEqual(res["entry_source"], "truncated_no_entry")
            self.assertAlmostEqual(res["pnow"], 0.317, places=4)
            src.close(); sumdb.close()

    def test_preserves_legit_single_pool_rally_and_rejects_v4_zero_vol_pump(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = sqlite3.connect(str(Path(tmp) / "src.db"))
            sumdb = sqlite3.connect(str(Path(tmp) / "sum.db"))
            src.execute("CREATE TABLE IF NOT EXISTS gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, pool_address TEXT, dex_id TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL)")
            for d, px in [(1, 0.004), (3, 0.005), (7, 0.006)]:
                src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xhemi', ?, '0xv3', 'pancakeswap-v3-bsc', ?, 359000, 300000)", (f"2026-12-{d:02d} 08:00:00", px))
            # v4 dead pump row with 0 vol
            src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xhemi', '2026-12-07 10:00:00', '0xv4', 'uniswap-v4-bsc', 0.1324, 3059, 0.0)")
            sumdb.execute("CREATE TABLE IF NOT EXISTS token_history (computed_date TEXT, token_address TEXT, token_symbol TEXT, entry_price REAL, price_7d_ret REAL, price_14d_ret REAL, mdd REAL)")
            src.commit(); sumdb.commit()

            res = resolve_signal_backtest_prices(src, sumdb, '0xhemi', 'HEMI', datetime(2026, 12, 1, 7, 0), gecko_min_time='2026-10-05 00:00:00', now_dt=datetime(2026, 12, 7, 12, 0))
            self.assertAlmostEqual(res["entry"], 0.004, places=6)
            self.assertAlmostEqual(res["pnow"], 0.006, places=6)
            self.assertAlmostEqual(res["ret_now"], 50.0, places=2)
            src.close(); sumdb.close()

    def test_minor_noisy_pool_does_not_override_major_main_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = sqlite3.connect(str(Path(tmp) / "src.db"))
            sumdb = sqlite3.connect(str(Path(tmp) / "sum.db"))
            src.execute("CREATE TABLE IF NOT EXISTS gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, pool_address TEXT, dex_id TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL)")
            for d in range(1, 15):
                src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xcudis', ?, '0xmain', 'pancakeswap-v3-bsc', 0.0065, 245000, 0.0)", (f"2026-12-{d:02d} 08:00:00",))
            # only 2 low-vol stray rows on another pool
            src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xcudis', '2026-12-03 10:00:00', '0xstray', 'clmm', 0.0009, 56000, 85.0)")
            src.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xcudis', '2026-12-04 10:00:00', '0xstray', 'clmm', 0.0009, 56000, 85.0)")
            sumdb.execute("CREATE TABLE IF NOT EXISTS token_history (computed_date TEXT, token_address TEXT, token_symbol TEXT, entry_price REAL, price_7d_ret REAL, price_14d_ret REAL, mdd REAL)")
            src.commit(); sumdb.commit()
            res = resolve_signal_backtest_prices(src, sumdb, '0xcudis', 'CUDIS', datetime(2026, 12, 1, 7, 0), gecko_min_time='2026-10-05 00:00:00', now_dt=datetime(2026, 12, 14, 12, 0))
            self.assertAlmostEqual(res["pnow"], 0.0065, places=6)
            src.close(); sumdb.close()

if __name__ == "__main__":
    unittest.main()

class TestCollectorVwapFallback(unittest.TestCase):
    def test_collector_fills_cb_vwap_median_and_skips_phantom_market_row(self):
        import os
        from datetime import datetime, timezone
        sys.path.insert(0, str(REPO / "meta-verdict"))
        import collector
        with tempfile.TemporaryDirectory() as tmp:
            src_p = str(Path(tmp) / "src.db")
            sum_p = str(Path(tmp) / "sum.db")
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            now_old = "2026-12-01 00:00:00"

            sconn = sqlite3.connect(src_p)
            sconn.execute("CREATE TABLE IF NOT EXISTS gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL, vl_ratio REAL, market_cap_usd REAL, fdv_usd REAL)")
            sconn.execute("CREATE TABLE IF NOT EXISTS bubblemap_holders (chain TEXT, token_address TEXT, wallet_address TEXT, snapshot_time TEXT, first_activity_date TEXT, hold_amount REAL, hold_percentage REAL, is_accumulating INTEGER, acc_score REAL, is_cex INTEGER, is_dex INTEGER, is_contract INTEGER, gmgn_avg_price REAL)")
            # 最新一条是虚假巨池，第二新才是真池 ($0.50)
            sconn.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xtok', ?, 999.0, 2.0e9, 10.0, 0.0, 0.0, 0.0)", (now_s,))
            sconn.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xtok', ?, 0.50, 100000.0, 50000.0, 0.5, 1e6, 2e6)", (now_old,))
            # 3 个持仓地址的 gmgn_avg_price: 0.20, 0.25, 0.40 -> median = 0.25
            for idx, gp in enumerate([0.20, 0.40, 0.25, 0.0]):
                sconn.execute(
                    "INSERT INTO bubblemap_holders VALUES ('bsc', '0xtok', ?, ?, '', 100, 1.0, 1, 50, 0, 0, 0, ?)",
                    (f"0xw{idx}", now_s, gp),
                )
            sconn.commit(); sconn.close()

            conn = sqlite3.connect(sum_p)
            conn.row_factory = sqlite3.Row
            collector.ensure_tables(conn)
            conn.execute("CREATE TABLE IF NOT EXISTS watchlist (chain TEXT, token_address TEXT, token_symbol TEXT, trigger_pattern TEXT, signal_level TEXT, status TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS opus_snapshots (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, verdict TEXT, acc_confidence REAL, dist_confidence REAL)")
            conn.execute("CREATE TABLE IF NOT EXISTS unified_results (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, verdict TEXT, acc_score REAL, cex_hold_pct REAL, cex_delta_pct REAL, institutional_hold REAL, top10_hold REAL, top2_hold REAL)")
            conn.execute("CREATE TABLE IF NOT EXISTS whale_snapshots (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, level TEXT, confidence REAL, top2_hold REAL, top5_hold REAL)")
            conn.execute("CREATE TABLE IF NOT EXISTS cost_basis_snapshots (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, verdict TEXT, acc_pct REAL, dist_pct REAL, vwap REAL, gecko_price REAL, windfall_pct REAL, triggered_signals TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS token_history (computed_date TEXT, token_address TEXT, token_symbol TEXT, price_now_ret REAL, retention_7d REAL, resilience_index REAL)")
            conn.execute("INSERT INTO watchlist VALUES ('bsc', '0xtok', 'TOK', 'P1', 'RED', 'ACTIVE')")
            conn.commit()

            orig_env = os.environ.get("SRC_DB_PATH")
            os.environ["SRC_DB_PATH"] = src_p
            try:
                toks = collector.collect_all_tokens(conn)
                self.assertEqual(len(toks), 1)
                t = toks[0]
                self.assertAlmostEqual(t.price_usd, 0.50, places=6)
                self.assertAlmostEqual(t.cb_gecko_price, 0.50, places=6)
                self.assertAlmostEqual(t.cb_vwap, 0.25, places=6)
                self.assertAlmostEqual(t.cb_windfall_pct, 100.0, places=2)
            finally:
                if orig_env is None:
                    os.environ.pop("SRC_DB_PATH", None)
                else:
                    os.environ["SRC_DB_PATH"] = orig_env
                conn.close()

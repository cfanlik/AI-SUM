import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
META_DIR = ROOT / "meta-verdict"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(META_DIR))

import collector


class TestScreen6And7Consistency(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sum_db = os.path.join(self.tmp.name, "select-sum.db")
        self.src_db = os.path.join(self.tmp.name, "select.db")
        os.environ["SRC_DB_PATH"] = self.src_db

        # 构建 Mock select.db
        sconn = sqlite3.connect(self.src_db)
        sconn.execute("CREATE TABLE token_names (chain TEXT, token_address TEXT, bm_last_snapshot TEXT)")
        sconn.execute("CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL, vl_ratio REAL, market_cap_usd REAL, fdv_usd REAL)")
        sconn.execute("""
            CREATE TABLE bubblemap_holders (
                chain TEXT, token_address TEXT, wallet_address TEXT, snapshot_time TEXT,
                first_activity_date TEXT, hold_percentage REAL, is_accumulating INTEGER,
                dex_ratio_hop2 REAL, entity_id TEXT, is_cex INTEGER DEFAULT 0,
                is_dex INTEGER DEFAULT 0, is_contract INTEGER DEFAULT 0
            )
        """)
        sconn.execute("INSERT INTO token_names VALUES ('bsc', '0xabc', '2026-11-30 12:00:00')")
        sconn.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xabc', '2026-11-30 12:00:00', 1.5, 100000, 50000, 0.5, 5000000, 10000000)")
        # 2个真实7天新号（合计 3.5%）+ 2个系统/DEX/CEX 7天新号（合计 15.0%，必须被剔除）
        rows = [
            ('bsc', '0xabc', '0xw1', '2026-11-30 12:00:00', '2026-11-28 00:00:00', 2.0, 1, 0.8, 'e1', 0, 0, 0),
            ('bsc', '0xabc', '0xw2', '2026-11-30 12:00:00', '2026-11-29 00:00:00', 1.5, 1, 0.7, 'e2', 0, 0, 0),
            ('bsc', '0xabc', '0xcex', '2026-11-30 12:00:00', '2026-11-29 00:00:00', 10.0, 1, 0.9, 'e_cex', 1, 0, 0),
            ('bsc', '0xabc', '0xdex', '2026-11-30 12:00:00', '2026-11-29 00:00:00', 5.0, 0, 0.6, 'e_dex', 0, 1, 0),
            ('bsc', '0xabc', '0xold', '2026-11-30 12:00:00', '2026-10-01 00:00:00', 8.0, 1, 0.8, 'e3', 0, 0, 0),
        ]
        sconn.executemany("INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        sconn.commit()
        sconn.close()

        # 构建 Mock select-sum.db
        conn = sqlite3.connect(self.sum_db)
        conn.row_factory = sqlite3.Row
        collector.ensure_tables(conn)
        collector.ensure_hop2_tracking_table(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS watchlist (chain TEXT, token_address TEXT, token_symbol TEXT, trigger_pattern TEXT, signal_level TEXT, status TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS opus_snapshots (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, verdict TEXT, acc_confidence REAL, dist_confidence REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS unified_results (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, verdict TEXT, acc_score REAL, cex_hold_pct REAL, cex_delta_pct REAL, institutional_hold REAL, top10_hold REAL, top2_hold REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS whale_snapshots (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, level TEXT, confidence REAL, top2_hold REAL, top5_hold REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS cost_basis_snapshots (chain TEXT, token_address TEXT, token_symbol TEXT, scan_time TEXT, verdict TEXT, acc_pct REAL, dist_pct REAL, vwap REAL, gecko_price REAL, windfall_pct REAL, triggered_signals TEXT)")
        conn.execute("INSERT INTO opus_snapshots (chain, token_address, token_symbol, scan_time, verdict, acc_confidence, dist_confidence) VALUES ('bsc', '0xabc', 'TESTH', '2026-11-30 12:00:00', 'ACC', 80, 10)")
        conn.commit()
        self.conn = conn

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_screen6_filters_infra_and_screen7_persists(self):
        tokens = {f"{x.chain}_{x.token_address}": x for x in collector.collect_all_tokens(self.conn)}
        k = "bsc_0xabc"
        self.assertIn(k, tokens)
        t = tokens[k]
        # 验证第六屏统计剔除了 is_cex=1 (10%) 与 is_dex=1 (5%)，仅剩2个真实新号合计 3.5%
        self.assertEqual(t.fresh_1_7d_count, 2)
        self.assertAlmostEqual(t.fresh_1_7d_hold_pct, 3.5, places=2)

        # 验证 hop2_tracking 剔除 CEX，保留 0xw1, 0xw2, 0xold (3个真实吸筹Hop2，总真实吸筹 3 户，占比 1.0)
        collector.collect_hop2_tracking(
            self.conn, "2026-11-30 12:00:00",
            tokens_to_track=[{"chain": "bsc", "token_address": "0xabc", "token_symbol": "TESTH"}],
        )
        # 再验证第七屏真金>=$10K与接力持久化落库（包含不在 watchlist 的额外代币 0xxyz）
        s7_data = [
            {
                "symbol": "TESTH", "chain": "bsc", "token_address": "0xabc",
                "whales": [{"rank": 1}, {"rank": 2}], "total_usd": 45000.0, "total_pct": 12.5,
                "handover": {"span_days": 21, "effective_usd": 30000.0},
            },
            {
                "symbol": "EXT7", "chain": "bsc", "token_address": "0xxyz",
                "whales": [{"rank": 1}], "total_usd": 18000.0, "total_pct": 4.2,
                "handover": None,
            },
        ]
        updated = collector.update_hop2_screen7_metrics(self.conn, "2026-11-30 12:00:00", s7_data)
        self.assertEqual(updated, 2)
        r1 = self.conn.execute("SELECT hop2_acc_count, hop2_acc_pct, whale_10k_count, whale_10k_total_usd, handover_span_days FROM hop2_tracking WHERE token_address='0xabc'").fetchone()
        self.assertEqual(r1["hop2_acc_count"], 3)
        self.assertEqual(r1["whale_10k_count"], 2)
        self.assertEqual(r1["whale_10k_total_usd"], 45000.0)
        self.assertEqual(r1["handover_span_days"], 21)

        r2 = self.conn.execute("SELECT token_symbol, whale_10k_count, whale_10k_total_usd FROM hop2_tracking WHERE token_address='0xxyz'").fetchone()
        self.assertEqual(r2["token_symbol"], "EXT7")
        self.assertEqual(r2["whale_10k_count"], 1)


if __name__ == "__main__":
    unittest.main()

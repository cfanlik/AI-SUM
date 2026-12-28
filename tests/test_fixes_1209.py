import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "meta-verdict") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "meta-verdict"))

from alpha_oi_scan.alpha_filter import evaluate_alpha_token, get_db_connections, run_alpha_scan
from alpha_oi_scan.leverage_crash_radar import classify_state_and_risk
import report_generator


class TestFixes1209(unittest.TestCase):
    def test_alpha_filter_oi_chg_min_rejects_sharp_outflow(self):
        base = {
            "symbol": "TEST",
            "token_address": "0xabc",
            "chain": "BSC",
            "total_oi_usd": 10_000_000.0,
            "market_cap_usd": 50_000_000.0,
            "oi_change_24h": -0.15,
            "top20_ratio": 0.95,
            "gain_90d_ratio": 1.2,
            "price_now": 1.0,
        }
        rejected = evaluate_alpha_token(base)
        self.assertEqual(rejected["stage"], "─ L4-观察/未达标")
        self.assertIn("合约持仓大幅流失", rejected["risk_flags"])

        accepted_meta = dict(base, oi_change_24h=-0.05)
        accepted = evaluate_alpha_token(accepted_meta)
        self.assertEqual(accepted["stage"], "🚀 L1-Alpha-OI")

    def test_run_alpha_scan_skips_partial_multi_cex_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_db = os.path.join(tmp, "src.db")
            sum_db = os.path.join(tmp, "sum.db")
            sconn = sqlite3.connect(src_db)
            sconn.execute(
                """CREATE TABLE multi_cex_futures_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scan_time TEXT,
                    symbol TEXT,
                    token_address TEXT,
                    total_oi_usd REAL,
                    oi_binance_usd REAL,
                    oi_bybit_usd REAL,
                    oi_gate_usd REAL,
                    oi_change_24h REAL,
                    oi_change_48h REAL,
                    primary_exchange TEXT,
                    mark_price REAL,
                    data_source TEXT,
                    is_partial INTEGER DEFAULT 0
                )"""
            )
            sconn.execute("CREATE TABLE alpha_tokens_daily (token_symbol TEXT, contract_address TEXT, chain TEXT)")
            sconn.execute("CREATE TABLE token_names (chain TEXT, token_address TEXT, symbol TEXT, market_cap_usd REAL)")
            sconn.execute("CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, market_cap_usd REAL, fdv_usd REAL, price_usd REAL, reserve_usd REAL, scan_time TEXT)")
            sconn.execute("CREATE TABLE bubblemap_holders (chain TEXT, token_address TEXT, snapshot_time TEXT, rank INTEGER, hold_percentage REAL)")
            sconn.execute("CREATE TABLE futures_snapshots (symbol TEXT, mark_price REAL)")
            sconn.execute(
                """INSERT INTO multi_cex_futures_snapshots
                   (scan_time, symbol, token_address, total_oi_usd, oi_change_24h, oi_change_48h, primary_exchange, mark_price, is_partial)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("2026-12-09 10:00:00", "TAKE", "0xtake", 12_000_000.0, 0.05, 0.08, "BINANCE", 0.5, 0),
            )
            sconn.execute(
                """INSERT INTO multi_cex_futures_snapshots
                   (scan_time, symbol, token_address, total_oi_usd, oi_change_24h, oi_change_48h, primary_exchange, mark_price, is_partial)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("2026-12-09 11:00:00", "PARTIALTOK", "0xpart", 8_000_000.0, 0.0, 0.0, "GATE", 1.0, 1),
            )
            sconn.commit()
            sconn.close()

            conn = get_db_connections(sum_db_path=sum_db, src_db_path=src_db)
            try:
                res = run_alpha_scan(conn=conn)
            finally:
                conn.close()

            syms = [r["symbol"] for r in res]
            self.assertEqual(syms, ["TAKE"])

    def test_leverage_crash_radar_guards_tiny_and_dirty_mcap(self):
        dirty = classify_state_and_risk(
            symbol="DIRTY",
            total_oi_usd=5_000_000.0,
            market_cap_usd=1.0,
            oi_change_24h=0.05,
            oi_change_1h=0.01,
            funding_rate=0.0001,
            long_short_ratio=1.0,
            mark_price=1.0,
        )
        self.assertEqual(dirty["oi_mcap_ratio"], 0.0)
        self.assertFalse(dirty["is_overheat"])
        self.assertNotIn("OVERHEAT", dirty["stage"])

        normal = classify_state_and_risk(
            symbol="REALHIGH",
            total_oi_usd=5_000_000.0,
            market_cap_usd=2_000_000.0,
            oi_change_24h=0.05,
            oi_change_1h=0.01,
            funding_rate=0.0001,
            long_short_ratio=1.0,
            mark_price=1.0,
        )
        self.assertEqual(normal["oi_mcap_ratio"], 2.5)
        self.assertTrue(normal["is_overheat"])

    def test_report_generator_panel_d_header_rendered_once(self):
        mock_crash = {
            "overheat_top": [],
            "crash_top": [],
            "squeeze_top": [
                {
                    "symbol": "SQUEEZE1",
                    "stage": "🚀 SQUEEZE-EXPANSION",
                    "total_oi_usd": 15_000_000.0,
                    "oi_change_24h": 0.45,
                    "funding_rate": -0.0005,
                    "long_short_ratio": 0.55,
                    "decision_verdict": "强逼空",
                    "strategy": "顺势",
                },
                {
                    "symbol": "SQUEEZE2",
                    "stage": "🚀 SQUEEZE-EXPANSION",
                    "total_oi_usd": 12_000_000.0,
                    "oi_change_24h": 0.90,
                    "funding_rate": -0.0002,
                    "long_short_ratio": 0.65,
                    "decision_verdict": "扩张",
                    "strategy": "顺势",
                },
            ],
            "trajectory_top": [
                {
                    "symbol": "SQUEEZE1",
                    "trajectory_str": "10M->12M->15M",
                    "init_oi": 10.0,
                    "curr_oi": 15.0,
                    "delta_oi": 5.0,
                    "pct_oi": 50.0,
                    "std_oi": 2.0,
                    "sigma_norm": 0.15,
                    "thesis": "稳定攀升",
                }
            ],
        }
        with (
            patch.dict(os.environ, {"SRC_DB_PATH": "/tmp/nonexistent_src_db_for_test.db"}),
            patch("arbitrator.load_cex_flow_data", return_value=({}, {}, "OK")),
            patch("cex_divergence_analyzer.analyze_cex_flow_divergence", return_value={}),
            patch("alpha_oi_scan.alpha_filter.run_alpha_scan", return_value=[]),
            patch("alpha_oi_scan.leverage_crash_radar.run_leverage_crash_scan", return_value=mock_crash),
        ):
            md = report_generator.generate_report(
                acc_list=[],
                dist_list=[],
                all_count=0,
                scan_time="2026-12-09 20:20:00",
                write_files=False,
            )

        self.assertEqual(md.count("### ⏳ 看板 D：连续 5 轮高杠杆多快照时序演进轨迹与波动度"), 1)
        self.assertIn("**SQUEEZE1**", md)
        self.assertIn("**SQUEEZE2**", md)

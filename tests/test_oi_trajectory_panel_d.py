#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

from alpha_oi_scan.oi_dex_weight_calibrator import (
    LONG_FEATURES,
    SHORT_FEATURES,
    compute_composite_scores,
    load_latest_calibration,
    normalize_features_for_scoring,
    run_oi_dex_calibration,
)
from alpha_oi_scan.leverage_crash_radar import (
    get_5_snapshot_trajectories,
    get_db_connections,
    run_leverage_crash_scan,
)


def _seed_isolated_dbs(sum_db: str, src_db: str):
    cs = sqlite3.connect(src_db)
    cs.execute(
        """
        CREATE TABLE futures_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time TEXT, symbol TEXT, token_address TEXT,
            open_interest REAL, oi_value_usd REAL,
            oi_change_1h REAL, oi_change_4h REAL, oi_change_24h REAL,
            funding_rate REAL, funding_rate_8h_avg REAL,
            mark_price REAL, long_short_ratio REAL, is_partial INTEGER DEFAULT 0
        )
        """
    )
    cs.execute(
        """
        CREATE TABLE token_names (
            chain TEXT, token_address TEXT, name TEXT, symbol TEXT, market_cap_usd REAL
        )
        """
    )
    cs.execute(
        """
        CREATE TABLE gecko_market_data (
            chain TEXT, token_address TEXT, scan_time TEXT, reserve_usd REAL,
            market_cap_usd REAL, fdv_usd REAL
        )
        """
    )
    t0 = datetime(2026, 12, 20, 0, 0, 0)
    # 1) L1_STEALTH_ACC: 4 consecutive positive steps, pct5=+20%, px5=+2%, FR=+0.0001
    for i in range(5):
        ts = (t0 + timedelta(hours=2 * i)).strftime("%Y-%m-%d %H:%M:%S")
        cs.execute(
            "INSERT INTO futures_snapshots (scan_time,symbol,token_address,oi_value_usd,oi_change_1h,oi_change_24h,funding_rate,mark_price,long_short_ratio,is_partial) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (ts, "ACC1", "0xacc1", 5_000_000 * (1 + 0.05 * i), 0.02, 0.20, 0.0001, 1.0 * (1 + 0.005 * i), 1.3),
        )
    # 2) L2_LOW_LSR_SQUEEZE: pct5=+25%, LSR=0.65, FR=+0.0001, px5=+3%
    for i in range(5):
        ts = (t0 + timedelta(hours=2 * i)).strftime("%Y-%m-%d %H:%M:%S")
        cs.execute(
            "INSERT INTO futures_snapshots (scan_time,symbol,token_address,oi_value_usd,oi_change_1h,oi_change_24h,funding_rate,mark_price,long_short_ratio,is_partial) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (ts, "SQZ1", "0xsqz1", 8_000_000 * (1 + 0.0625 * i), 0.03, 0.25, 0.0001, 2.0 * (1 + 0.0075 * i), 0.65),
        )
    # 3) S1_TOP_DIV: pct3=-15%, px3=+4%, FR=+0.0001
    ois_s1 = [10e6, 10e6, 10e6, 9.2e6, 8.5e6]
    pxs_s1 = [1.0, 1.0, 1.0, 1.02, 1.04]
    for i in range(5):
        ts = (t0 + timedelta(hours=2 * i)).strftime("%Y-%m-%d %H:%M:%S")
        cs.execute(
            "INSERT INTO futures_snapshots (scan_time,symbol,token_address,oi_value_usd,oi_change_1h,oi_change_24h,funding_rate,mark_price,long_short_ratio,is_partial) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (ts, "DIV1", "0xdiv1", ois_s1[i], -0.04, -0.15, 0.0001, pxs_s1[i], 1.5),
        )
    # 4) S2_NEGFR_DELEV: pct5=-20%, FR=-0.0005 (above -0.0025 halt)
    for i in range(5):
        ts = (t0 + timedelta(hours=2 * i)).strftime("%Y-%m-%d %H:%M:%S")
        cs.execute(
            "INSERT INTO futures_snapshots (scan_time,symbol,token_address,oi_value_usd,oi_change_1h,oi_change_24h,funding_rate,mark_price,long_short_ratio,is_partial) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (ts, "DEL1", "0xdel1", 10_000_000 * (1 - 0.05 * i), -0.03, -0.20, -0.0005, 1.0 * (1 - 0.02 * i), 0.9),
        )
    # 5) Partial batch row that MUST be ignored (fake crash -99%)
    ts_bad = (t0 + timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S")
    cs.execute(
        "INSERT INTO futures_snapshots (scan_time,symbol,token_address,oi_value_usd,oi_change_1h,oi_change_24h,funding_rate,mark_price,long_short_ratio,is_partial) VALUES (?,?,?,?,?,?,?,?,?,1)",
        (ts_bad, "ACC1", "0xacc1", 100.0, -0.99, -0.99, 0.0, 0.1, 1.0),
    )
    # 6) Gap > 12h row that MUST be filtered out
    for i, h_off in enumerate([0, 2, 4, 20, 22]):
        ts = (t0 + timedelta(hours=h_off - 14)).strftime("%Y-%m-%d %H:%M:%S")
        cs.execute(
            "INSERT INTO futures_snapshots (scan_time,symbol,token_address,oi_value_usd,oi_change_1h,oi_change_24h,funding_rate,mark_price,long_short_ratio,is_partial) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (ts, "GAP1", "0xgap1", 6_000_000 * (1 + 0.1 * i), 0.05, 0.4, 0.0001, 1.0, 1.0),
        )
    # 7) Extreme negative FR (< -0.25%) MUST NOT trigger S2_NEGFR_DELEV
    for i in range(5):
        ts = (t0 + timedelta(hours=2 * i)).strftime("%Y-%m-%d %H:%M:%S")
        cs.execute(
            "INSERT INTO futures_snapshots (scan_time,symbol,token_address,oi_value_usd,oi_change_1h,oi_change_24h,funding_rate,mark_price,long_short_ratio,is_partial) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (ts, "EXT1", "0xext1", 10_000_000 * (1 - 0.05 * i), -0.03, -0.20, -0.0030, 1.0, 0.8),
        )
    cs.executemany(
        "INSERT INTO token_names VALUES (?,?,?,?,?)",
        [("bsc", "0xacc1", "Acc1", "ACC1", 20e6), ("bsc", "0xsqz1", "Sqz1", "SQZ1", 30e6), ("bsc", "0xdiv1", "Div1", "DIV1", 25e6), ("bsc", "0xdel1", "Del1", "DEL1", 15e6)],
    )
    cs.commit()
    cs.close()

    ca = sqlite3.connect(sum_db)
    ca.execute("CREATE TABLE alpha_oi_daily_tracking (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, market_cap_usd REAL)")
    ca.execute("CREATE TABLE meta_snapshots (scan_time TEXT, chain TEXT, token_address TEXT, meta_score REAL, meta_verdict TEXT)")
    ca.execute("CREATE TABLE opus_snapshots (scan_time TEXT, chain TEXT, token_address TEXT, acc_confidence REAL, dist_confidence REAL, dex_verified_pct REAL, phase TEXT)")
    ca.execute("CREATE TABLE hop2_tracking (scan_time TEXT, chain TEXT, token_address TEXT, hop2_acc_count INTEGER)")
    ca.execute("CREATE TABLE token_history (computed_date TEXT, token_address TEXT, acc_delta REAL, retention_72h REAL)")
    ca.execute("CREATE TABLE impulse_accumulation_snapshots (generated_at TEXT, token_address TEXT, rho_60d REAL, quality_status TEXT)")
    ca.executemany(
        "INSERT INTO impulse_accumulation_snapshots VALUES (?,?,?,?)",
        [
            ("2026-12-19 12:00:00", "0xdel1", 0.96, "PASS"),
            ("2026-12-19 12:00:00", "0xacc1", 0.75, "PASS"),
            ("2026-12-19 12:00:00", "0xother1", 0.85, "PASS"),
            ("2026-12-19 12:00:00", "0xfail1", 0.20, "FAIL"),
        ],
    )
    ca.execute("INSERT INTO token_history VALUES ('2026-12-19','0xacc1',8.0,85.0)")
    ca.execute("INSERT INTO opus_snapshots VALUES ('2026-12-19 12:00:00','bsc','0xacc1',80.0,10.0,35.0,'accumulation')")
    ca.execute("INSERT INTO meta_snapshots VALUES ('2026-12-19 12:00:00','bsc','0xdiv1',1.0,'DIST')")
    ca.commit()
    ca.close()


class TestOiTrajectoryPanelD(unittest.TestCase):
    def test_signals_partial_gap_calibration_fallback_and_lock_guard(self):
        with tempfile.TemporaryDirectory() as td:
            sum_db = os.path.join(td, "sum.db")
            src_db = os.path.join(td, "src.db")
            _seed_isolated_dbs(sum_db, src_db)

            # Calibration on tiny sample must fallback cleanly to equal weights & dynamic P50 from PASS rows (0.85)
            cal_res = run_oi_dex_calibration(sum_db_path=sum_db, src_db_path=src_db, persist=True, min_sample_n=200)
            self.assertTrue(cal_res["ok"])
            r_long = [r for r in cal_res["records"] if r["horizon_hours"] == 24 and r["side"] == "LONG"][0]
            self.assertEqual(r_long["status"], "CALIBRATION_INSUFFICIENT_SAMPLE")
            self.assertAlmostEqual(sum(r_long["weights_icir"].values()), 1.0, places=5)
            self.assertEqual(len(r_long["weights_icir"]), len(LONG_FEATURES))
            r_short = [r for r in cal_res["records"] if r["horizon_hours"] == 24 and r["side"] == "SHORT"][0]
            self.assertEqual(len(r_short["weights_icir"]), len(SHORT_FEATURES))
            # PASS values: [0.75, 0.85, 0.96] -> P50 = 0.85
            self.assertAlmostEqual(r_short["whale_lock_rho_threshold"], 0.85, places=4)

            # Run scan with persistence
            scan = run_leverage_crash_scan(sum_db_path=sum_db, src_db_path=src_db, persist_trajectories=True, run_calibration=False)
            by_sym = {t["symbol"]: t for t in scan["trajectory_top"]}
            self.assertIn("ACC1", by_sym)
            self.assertIn("SQZ1", by_sym)
            self.assertIn("DIV1", by_sym)
            self.assertIn("DEL1", by_sym)
            self.assertNotIn("GAP1", by_sym)  # >12h step gap excluded

            # Verify partial batch row was ignored on ACC1 (oi_usd stays 6M, not 100)
            self.assertGreater(by_sym["ACC1"]["oi_usd"], 5_500_000)
            self.assertEqual(by_sym["ACC1"]["up_steps"], 4)
            self.assertIn("L1_STEALTH_ACC", by_sym["ACC1"]["matched_signals"])
            self.assertEqual(by_sym["ACC1"]["whale_lock_guard"], 0)  # 0.75 < 0.85

            self.assertIn("L2_LOW_LSR_SQUEEZE", by_sym["SQZ1"]["matched_signals"])
            self.assertIn("S1_TOP_DIV", by_sym["DIV1"]["matched_signals"])
            self.assertIn("S2_NEGFR_DELEV", by_sym["DEL1"]["matched_signals"])
            self.assertEqual(by_sym["DEL1"]["whale_lock_guard"], 1)  # 0.96 >= 0.85
            self.assertNotIn("S2_NEGFR_DELEV", by_sym["EXT1"]["matched_signals"])  # extreme neg FR halted

            # Verify SQLite persistence
            conn = sqlite3.connect(sum_db)
            cnt = conn.execute("SELECT COUNT(*) FROM oi_trajectory_snapshots").fetchone()[0]
            self.assertGreaterEqual(cnt, 5)
            cal_cnt = conn.execute("SELECT COUNT(*) FROM oi_dex_weight_calibration").fetchone()[0]
            self.assertEqual(cal_cnt, 4)  # 2 horizons x 2 sides
            conn.close()

    def test_composite_scoring_normalization_bounds(self):
        nf = normalize_features_for_scoring(
            pct5=100.0, pct3=50.0, px_pct5=0.0,
            acc_delta=50.0, ret72=100.0, opus_acc_conf=120.0,
            opus_dist_conf=0.0, dex_verified_pct=80.0, hop2_acc_count=20.0, dist_flag=0.0,
        )
        self.assertEqual(nf["oi_pct5"], 1.0)
        self.assertEqual(nf["dex_acc_delta"], 1.0)
        self.assertEqual(nf["dex_opus_acc"], 1.0)
        scored = compute_composite_scores(nf, {})
        self.assertGreater(scored["long_composite_score"], 50.0)
        self.assertLessEqual(scored["long_composite_score"], 100.0)


if __name__ == "__main__":
    unittest.main()

import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from bj_time import BJ_TZ


def _load_isolated(mod_name: str, rel_path: str):
    """隔离加载子模块，保存并恢复 sys.modules['config'] 及冲突模块名。"""
    target = ROOT / rel_path
    parent = str(target.parent)
    saved_modules = {}
    conflict_names = ("config", "db_loader", "time_series_aligner", "pattern_detector",
                      "collector", "arbitrator", "report_generator", "verdict_engine")
    for k in conflict_names:
        if k in sys.modules:
            saved_modules[k] = sys.modules.pop(k)
    added = False
    if parent not in sys.path:
        sys.path.insert(0, parent)
        added = True
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(target))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if added and parent in sys.path:
            sys.path.remove(parent)
        for k in conflict_names:
            sys.modules.pop(k, None)
        sys.modules.update(saved_modules)


def _make_holders(real_n: int, buy_pos_n: int, acc_n: int, include_buy_key: bool = True,
                  dex_ratio: float = 0.95, inst_pct: float = 92.0):
    holders = [
        {
            "wallet_address": "0xcex",
            "hold_percentage": inst_pct,
            "is_cex": 1, "is_dex": 0, "is_contract": 0, "is_supernode": 0,
            "is_accumulating": 0, "acc_score": 0.0,
            "dex_ratio": 0.0, "dex_ratio_hop2": 0.0, "entity_id": "",
        }
    ]
    if include_buy_key:
        holders[0]["buy_amt_usd"] = 0.0
        holders[0]["sell_amt_usd"] = 0.0
    rem_pct = max(0.0, 100.0 - inst_pct)
    per_pct = rem_pct / max(real_n, 1)
    for i in range(real_n):
        h = {
            "wallet_address": f"0xw{i}",
            "hold_percentage": per_pct,
            "is_cex": 0, "is_dex": 0, "is_contract": 0, "is_supernode": 0,
            "is_accumulating": 1 if i < acc_n else 0,
            "acc_score": 85.0 if i < acc_n else 40.0,
            "dex_ratio": dex_ratio,
            "dex_ratio_hop2": dex_ratio,
            "entity_id": f"e{i}",
        }
        if include_buy_key:
            h["buy_amt_usd"] = 100.0 if i < buy_pos_n else 0.0
            h["sell_amt_usd"] = 0.0
        holders.append(h)
    return holders


class TestP0P1Fixes1227(unittest.TestCase):
    def test_01_flow_coverage_and_acc_gate_master_unified(self):
        # Load master-scan aligner & pattern_detector
        ms_dir = str(ROOT / "master-scan")
        saved = {k: sys.modules.pop(k) for k in ("config", "db_loader", "time_series_aligner", "pattern_detector") if k in sys.modules}
        sys.path.insert(0, ms_dir)
        try:
            import config as ms_cfg
            import time_series_aligner as tsa
            import pattern_detector as pd_mod

            # 1) Low flow_coverage (2/10 = 0.20 < 0.50) blocked for DIAMOND and A/B/C
            low_holders = _make_holders(real_n=10, buy_pos_n=2, acc_n=9, include_buy_key=True)
            diff_low = tsa.compute_snapshot_diff(
                holders_new=low_holders, holders_old=low_holders[:5],
                t_new="2026-12-26 19:00:00", t_old="2026-12-26 03:00:00",
                chain="bsc", token_address="0xnew", token_symbol="NEWP",
                historical_hold_series=[("2026-12-25 19:00:00", 0.5)],
            )
            self.assertAlmostEqual(diff_low.flow_coverage, 0.20, places=2)
            self.assertTrue(diff_low.has_flow_field)
            ts_low = tsa.TokenTimeSeries("bsc", "0xnew", "NEWP", 2, "2026-12-26 19:00:00", [diff_low])
            res_low = pd_mod.detect(ts_low)
            self.assertIsNone(res_low.composite_level)
            self.assertEqual(res_low.sample_gate, "INSUFFICIENT_FLOW_COVERAGE")
            self.assertIsNone(pd_mod.detect_pattern_e(diff_low)[0])
            self.assertIsNone(pd_mod.detect_pattern_a(diff_low)[0])
            self.assertIsNone(pd_mod.detect_pattern_b(diff_low)[0])
            self.assertIsNone(pd_mod.detect_pattern_c(diff_low)[0])

            # 2) High coverage (8/10 = 0.80) but acc_n=3 < 8 blocked for DIAMOND
            small_acc = _make_holders(real_n=10, buy_pos_n=8, acc_n=3, include_buy_key=True)
            diff_small = tsa.compute_snapshot_diff(
                holders_new=small_acc, holders_old=small_acc,
                t_new="2026-12-26 19:00:00", t_old="2026-12-26 03:00:00",
                chain="bsc", token_address="0xsm", token_symbol="SML",
                historical_hold_series=[],
            )
            self.assertAlmostEqual(diff_small.flow_coverage, 0.80, places=2)
            e_lv, e_det = pd_mod.detect_pattern_e(diff_small)
            self.assertIsNone(e_lv)
            self.assertEqual(e_det.get("sample_gate"), "INSUFFICIENT_ACC_SAMPLE")

            # 3) Mature pool (8/10 = 0.80, acc_n=9 >= 8) passes DIAMOND
            ok_holders = _make_holders(real_n=10, buy_pos_n=8, acc_n=9, include_buy_key=True)
            diff_ok = tsa.compute_snapshot_diff(
                holders_new=ok_holders, holders_old=ok_holders,
                t_new="2026-12-26 19:00:00", t_old="2026-12-26 03:00:00",
                chain="bsc", token_address="0xok", token_symbol="MAT",
                historical_hold_series=[],
            )
            e_lv_ok, _ = pd_mod.detect_pattern_e(diff_ok)
            self.assertEqual(e_lv_ok, "DIAMOND")

            # 4) Backward compatibility: mock without buy_amt_usd defaults flow_coverage=1.0
            mock_holders = _make_holders(real_n=3, buy_pos_n=0, acc_n=3, include_buy_key=False)
            diff_mock = tsa.compute_snapshot_diff(
                holders_new=mock_holders, holders_old=mock_holders,
                t_new="2026-12-26 19:00:00", t_old="2026-12-26 03:00:00",
                chain="bsc", token_address="0xm", token_symbol="MCK",
                historical_hold_series=[],
            )
            self.assertEqual(diff_mock.flow_coverage, 1.0)
            self.assertFalse(diff_mock.has_flow_field)
            self.assertEqual(pd_mod.detect_pattern_e(diff_mock)[0], "DIAMOND")
        finally:
            sys.path.remove(ms_dir)
            for k in ("config", "db_loader", "time_series_aligner", "pattern_detector"):
                sys.modules.pop(k, None)
            sys.modules.update(saved)

        # Load unified-scan diamond_checker & verdict_engine
        us_dir = str(ROOT / "unified-scan")
        saved = {k: sys.modules.pop(k) for k in ("config", "analyzers.diamond_checker", "verdict_engine") if k in sys.modules}
        sys.path.insert(0, us_dir)
        try:
            import config as us_cfg
            from analyzers.diamond_checker import check_diamond
            import verdict_engine as ve

            d_low = check_diamond(_make_holders(real_n=10, buy_pos_n=1, acc_n=9, include_buy_key=True))
            self.assertFalse(d_low["triggered"])
            self.assertEqual(d_low["sample_gate"], "INSUFFICIENT_FLOW_COVERAGE")
            self.assertAlmostEqual(d_low["flow_coverage"], 0.10, places=2)

            v_low = ve.evaluate(
                diamond=d_low,
                a2={"triggered": True, "level": "RED"},
                a3={"triggered": True, "level": "RED"},
                cex={"a4": {"triggered": True}, "d1": {"triggered": False}},
                profiler={"triggered": False},
                drift={"triggered": False},
                concentration={"triggered": False},
                market={"pool_lp_usd": 100000, "vl_ratio": 1.0},
                token_info={"chain": "bsc", "token_address": "0xnew", "token_symbol": "NEWP", "snap_count": 3},
            )
            self.assertEqual(v_low.acc_score, 0.0)
            self.assertEqual(v_low.verdict, "NEUTRAL")
            self.assertEqual(v_low.sample_gate, "INSUFFICIENT_FLOW_COVERAGE")

            d_sm = check_diamond(_make_holders(real_n=10, buy_pos_n=9, acc_n=4, include_buy_key=True))
            self.assertFalse(d_sm["triggered"])
            self.assertEqual(d_sm["sample_gate"], "INSUFFICIENT_ACC_SAMPLE")

            d_ok = check_diamond(_make_holders(real_n=10, buy_pos_n=9, acc_n=9, include_buy_key=True))
            self.assertTrue(d_ok["triggered"])
            self.assertEqual(d_ok["sample_gate"], "PASS")
            v_ok = ve.evaluate(
                diamond=d_ok, a2={}, a3={}, cex={}, profiler={}, drift={}, concentration={},
                market={"pool_lp_usd": 100000, "vl_ratio": 1.0},
                token_info={"chain": "bsc", "token_address": "0xok", "token_symbol": "OKT", "snap_count": 5},
            )
            self.assertEqual(v_ok.verdict, "DIAMOND")

            d_mock = check_diamond(_make_holders(real_n=3, buy_pos_n=0, acc_n=3, include_buy_key=False))
            self.assertTrue(d_mock["triggered"])
            self.assertEqual(d_mock["flow_coverage"], 1.0)
        finally:
            sys.path.remove(us_dir)
            for k in ("config", "analyzers.diamond_checker", "verdict_engine"):
                sys.modules.pop(k, None)
            sys.modules.update(saved)

    def test_02_meta_verdict_gate_report_header_and_observation_zone(self):
        mv_dir = str(ROOT / "meta-verdict")
        saved = {k: sys.modules.pop(k) for k in ("config", "collector", "arbitrator", "report_generator") if k in sys.modules}
        sys.path.insert(0, mv_dir)
        try:
            with tempfile.TemporaryDirectory() as td:
                src_db = str(Path(td) / "select.db")
                sum_db = str(Path(td) / "sum.db")
                sconn = sqlite3.connect(src_db)
                sconn.executescript("""
                    CREATE TABLE bubblemap_holders (
                        chain TEXT, token_address TEXT, snapshot_time TEXT, wallet_address TEXT,
                        hold_amount REAL, hold_percentage REAL, buy_amt_usd REAL,
                        is_cex INTEGER, is_dex INTEGER, is_contract INTEGER, is_supernode INTEGER,
                        is_accumulating INTEGER, acc_score REAL, gmgn_avg_price REAL,
                        first_activity_date TEXT, gecko_gate_reason TEXT
                    );
                    CREATE TABLE gecko_market_data (
                        chain TEXT, token_address TEXT, scan_time TEXT,
                        price_usd REAL, reserve_usd REAL, volume_24h REAL, vl_ratio REAL,
                        market_cap_usd REAL, fdv_usd REAL
                    );
                """)
                now_bj = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
                old_cb = (datetime.now(BJ_TZ) - timedelta(days=44)).strftime("%Y-%m-%d %H:%M:%S")
                # New pool: 1/10 real users with buy_amt_usd > 0 (10%)
                for i in range(10):
                    sconn.execute(
                        "INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("bsc", "0xnewpool", now_bj, f"0xn{i}", 100.0, 1.0,
                         100.0 if i == 0 else 0.0, 0, 0, 0, 0, 1 if i < 2 else 0, 80.0,
                         0.0, now_bj, "ok"),
                    )
                # Mature pool: 8/10 real users with buy_amt_usd > 0 (80%), with gmgn_avg_price
                for i in range(10):
                    sconn.execute(
                        "INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("bsc", "0xmature", now_bj, f"0xm{i}", 100.0, 1.0,
                         100.0 if i < 8 else 0.0, 0, 0, 0, 0, 1 if i < 8 else 0, 85.0,
                         0.50 if i < 6 else 0.0, now_bj, "ok"),
                    )
                # Poisoned snapshot after now_bj (should be filtered out)
                sconn.execute(
                    "INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("bsc", "0xmature", "2099-01-01 00:00:00", "0xpoison", 999.0, 50.0,
                     0.0, 0, 0, 0, 0, 0, 0.0, 999.0, now_bj, "s3_blocked=1,http_429"),
                )
                sconn.execute(
                    "INSERT INTO gecko_market_data VALUES (?,?,?,?,?,?,?,?,?)",
                    ("bsc", "0xnewpool", now_bj, 0.25, 100000, 50000, 0.5, 1000000, 1000000),
                )
                for _d_ago, _px in ((28, 0.55), (7, 0.58), (1, 0.59), (0, 0.60)):
                    _ts = (datetime.now(BJ_TZ) - timedelta(days=_d_ago)).strftime("%Y-%m-%d %H:%M:%S")
                    sconn.execute(
                        "INSERT INTO gecko_market_data VALUES (?,?,?,?,?,?,?,?,?)",
                        ("bsc", "0xmature", _ts, _px, 200000, 80000, 0.4, 2000000, 2000000),
                    )
                sconn.commit()
                sconn.close()

                mconn = sqlite3.connect(sum_db)
                mconn.row_factory = sqlite3.Row
                mconn.executescript("""
                    CREATE TABLE watchlist (
                        chain TEXT, token_address TEXT, token_symbol TEXT,
                        signal_level TEXT, trigger_pattern TEXT, status TEXT
                    );
                    CREATE TABLE opus_snapshots (
                        scan_time TEXT, chain TEXT, token_address TEXT, token_symbol TEXT,
                        acc_confidence REAL, dist_confidence REAL, verdict TEXT
                    );
                    CREATE TABLE unified_results (
                        scan_time TEXT, chain TEXT, token_address TEXT, token_symbol TEXT,
                        verdict TEXT, acc_score REAL, cex_hold_pct REAL, cex_delta_pct REAL,
                        institutional_hold REAL, top10_hold REAL, top2_hold REAL
                    );
                    CREATE TABLE whale_snapshots (
                        scan_time TEXT, chain TEXT, token_address TEXT, token_symbol TEXT,
                        level TEXT, confidence REAL, top2_hold REAL, top5_hold REAL
                    );
                    CREATE TABLE cost_basis_snapshots (
                        chain TEXT, token_address TEXT, scan_time TEXT, token_symbol TEXT,
                        verdict TEXT, acc_pct REAL, dist_pct REAL, vwap REAL,
                        gecko_price REAL, windfall_pct REAL, triggered_signals TEXT,
                        cost_holders_count INTEGER
                    );
                    CREATE TABLE token_history (
                        token_address TEXT, computed_date TEXT, price_now_ret REAL,
                        retention_7d REAL, resilience_index REAL
                    );
                """)
                mconn.execute("INSERT INTO watchlist VALUES ('bsc','0xnewpool','NEWP','DIAMOND','E','ACTIVE')")
                mconn.execute("INSERT INTO watchlist VALUES ('bsc','0xmature','MAT','DIAMOND','E','ACTIVE')")
                mconn.execute("INSERT INTO unified_results VALUES (?,'bsc','0xnewpool','NEWP','DIAMOND',90,0,0,90,90,50)", (now_bj,))
                mconn.execute("INSERT INTO unified_results VALUES (?,'bsc','0xmature','MAT','DIAMOND',90,0,0,90,90,50)", (now_bj,))
                mconn.execute("INSERT INTO cost_basis_snapshots VALUES ('bsc','0xmature',?,'MAT','STRONG_ACC',80,5,0.1,0.2,100,'C1',10)", (old_cb,))
                mconn.commit()

                old_src = os.environ.get("SRC_DB_PATH")
                old_sum = os.environ.get("SUM_DB_PATH")
                os.environ["SRC_DB_PATH"] = src_db
                os.environ["SUM_DB_PATH"] = sum_db
                import collector
                import arbitrator
                import report_generator as rg
                tokens = collector.collect_all_tokens(mconn)

                by_sym = {t.token_symbol: t for t in tokens}
                self.assertAlmostEqual(by_sym["NEWP"].flow_coverage, 0.10, places=2)
                self.assertEqual(by_sym["NEWP"].coverage_gate, "INSUFFICIENT_FLOW_COVERAGE")
                self.assertEqual(by_sym["NEWP"].master_signal, "")
                self.assertEqual(by_sym["NEWP"].unified_signal, "")
                self.assertEqual(by_sym["NEWP"].raw_master_signal, "DIAMOND")
                self.assertEqual(by_sym["NEWP"].cb_sample_n, 0)
                self.assertFalse(by_sym["NEWP"].cb_engine_online)

                self.assertAlmostEqual(by_sym["MAT"].flow_coverage, 0.80, places=2)
                self.assertEqual(by_sym["MAT"].master_signal, "DIAMOND")
                self.assertEqual(by_sym["MAT"].cb_sample_n, 6)
                self.assertAlmostEqual(by_sym["MAT"].cb_vwap, 0.50, places=4)

                arbs = [arbitrator.arbitrate(t) for t in tokens]
                acc_list = [r for r in arbs if r.meta_verdict == "ACC"]
                self.assertEqual([r.token_symbol for r in acc_list], ["MAT"])

                md = rg.generate_report(
                    acc_list=acc_list, dist_list=[], all_count=len(arbs),
                    scan_time=now_bj, all_arbitrated=arbs, write_files=False,
                    health=[{"engine": "cost_basis", "status": "⚠", "detail": "1056h前"}],
                )
                self.assertIn("4/5 引擎在线 (cost-basis 停用, C2 均价补位)", md)
                self.assertIn("$0.5000 / $0.6000 (n=6)", md)
                self.assertIn("新入池流水覆盖不足观察区 (INSUFFICIENT_FLOW_COVERAGE, flow_coverage < 50%)", md)
                self.assertIn("**NEWP**", md)
                self.assertIn("master:DIAMOND", md)
                # Ensure NOT_EVALUATED renders when cb_vwap <= 0 in Screen 2
                no_cost = arbitrator.arbitrate(by_sym["MAT"])
                no_cost.cb_vwap = 0.0
                no_cost.cb_sample_n = 0
                md2 = rg.generate_report(
                    acc_list=[no_cost], dist_list=[], all_count=1, scan_time=now_bj,
                    all_arbitrated=[no_cost], write_files=False,
                    health=[{"engine": "cost_basis", "status": "✅", "detail": "1h前"}],
                )
                self.assertIn("5/5 引擎在线", md2)
                self.assertIn("NOT_EVALUATED / $0.6000", md2)
                if old_src is None:
                    os.environ.pop("SRC_DB_PATH", None)
                else:
                    os.environ["SRC_DB_PATH"] = old_src
                if old_sum is None:
                    os.environ.pop("SUM_DB_PATH", None)
                else:
                    os.environ["SUM_DB_PATH"] = old_sum
                mconn.close()
        finally:
            sys.path.remove(mv_dir)
            for k in ("config", "collector", "arbitrator", "report_generator"):
                sys.modules.pop(k, None)
            sys.modules.update(saved)

    def test_03_dex_penetration_batch_resolution_random_hex(self):
        dpa = _load_isolated("dpa_test_1227", "anomaly_watch/dex_penetration_analyzer.py")
        with tempfile.TemporaryDirectory() as td:
            src_db = str(Path(td) / "sel.db")
            sum_db = str(Path(td) / "sum.db")
            sc = sqlite3.connect(src_db)
            sc.executescript("""
                CREATE TABLE bm_schedule_config (id INTEGER PRIMARY KEY, last_completed_task_id TEXT);
                CREATE TABLE bubblemap_holders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chain TEXT, token_address TEXT, snapshot_time TEXT, batch_id TEXT,
                    swap_in_value REAL, gmgn_buy_cost_usd REAL, gmgn_buy_amount REAL,
                    inbound_sources TEXT, is_accumulating INTEGER,
                    is_cex INTEGER, is_dex INTEGER, is_contract INTEGER, gecko_gate_reason TEXT
                );
                CREATE TABLE gecko_market_data (
                    chain TEXT, token_address TEXT, pool_address TEXT,
                    price_usd REAL, reserve_usd REAL, volume_24h REAL, scan_time TEXT
                );
            """)
            # Old batch with lexically LARGER random hex "ffff0000aaaa"
            sc.execute("INSERT INTO bm_schedule_config VALUES (1, '001122aabbcc')")
            sc.execute("INSERT INTO bubblemap_holders (chain,token_address,snapshot_time,batch_id,swap_in_value,gmgn_buy_cost_usd,gmgn_buy_amount,inbound_sources,is_accumulating,is_cex,is_dex,is_contract,gecko_gate_reason) VALUES ('bsc','0xtok','2026-12-20 03:00:00','ffff0000aaaa',9999,9999,1,'',1,0,0,0,'ok')")
            sc.execute("INSERT INTO bubblemap_holders (chain,token_address,snapshot_time,batch_id,swap_in_value,gmgn_buy_cost_usd,gmgn_buy_amount,inbound_sources,is_accumulating,is_cex,is_dex,is_contract,gecko_gate_reason) VALUES ('bsc','0xtok','2026-12-26 19:00:00','001122aabbcc',50,100,10,'',1,0,0,0,'ok')")
            # Phantom huge pool with zero volume on eth + valid pool on bsc
            sc.execute("INSERT INTO gecko_market_data VALUES ('eth','0xtok','0xp_eth',999.0,1e9,0.0,'2026-12-26 19:00:00')")
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xtok','0xp_fake',888.0,1e8,0.0,'2026-12-26 19:01:00')")
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xtok','0xp_ok',2.0,500000,10000,'2026-12-26 19:00:00')")
            sc.commit()
            sc.close()

            mc = sqlite3.connect(sum_db)
            mc.execute("CREATE TABLE watchlist (chain TEXT, token_address TEXT, token_symbol TEXT, last_updated TEXT)")
            mc.execute("INSERT INTO watchlist VALUES ('bsc','0xtok','TOK','2026-12-26 19:00:00')")
            mc.commit()
            mc.close()

            old_dir = os.environ.get("PENETRATION_REPORT_DIR")
            os.environ["PENETRATION_REPORT_DIR"] = td
            try:
                res = dpa.run_penetration_analysis(sum_db_path=sum_db, src_db_path=src_db, scan_time="2026-12-26 19:30:00")
            finally:
                if old_dir is None:
                    os.environ.pop("PENETRATION_REPORT_DIR", None)
                else:
                    os.environ["PENETRATION_REPORT_DIR"] = old_dir

            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["swap_token_units"], 50.0)
            self.assertEqual(res[0]["price_usd"], 2.0)
            self.assertEqual(res[0]["swap_usd_real"], 100.0)
            self.assertEqual(res[0]["avg_cost_usd"], 10.0)

    def test_04_position_handover_no_buy_amt_usd_fallback(self):
        ph = _load_isolated("ph_test_1227", "meta-verdict/position_handover.py")
        conn = sqlite3.connect(":memory:")
        conn.executescript("""
            CREATE TABLE bubblemap_holders (
                chain TEXT, token_address TEXT, snapshot_time TEXT,
                wallet_address TEXT, hold_amount REAL, hold_percentage REAL,
                buy_amt_usd REAL, is_cex INTEGER, is_contract INTEGER,
                gmgn_buy_cost_usd REAL, gecko_gate_reason TEXT
            );
            CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, price_usd REAL, scan_time TEXT);
        """)
        conn.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xabc',1.0,'2026-12-26 08:00:00')")
        conn.execute("INSERT INTO gecko_market_data VALUES ('eth','0xabc',99.0,'2026-12-26 09:00:00')")
        conn.execute("INSERT INTO bubblemap_holders VALUES ('bsc','0xabc','2026-11-10 08:00:00','0xold',20000,5.0,9999999,0,0,NULL,'ok')")
        conn.execute("INSERT INTO bubblemap_holders VALUES ('bsc','0xabc','2026-12-26 08:00:00','0xnew',20000,5.0,8888888,0,0,NULL,'ok')")
        conn.execute("INSERT INTO bubblemap_holders VALUES ('bsc','0xabc','2026-12-27 08:00:00','0xpoison',20000,5.0,7777777,0,0,50000,'s3_blocked=1')")
        res = ph.scan_position_handovers(conn, [{"chain": "bsc", "token_address": "0xabc", "token_symbol": "TKN"}])
        self.assertIn("bsc_0xabc", res)
        ho = res["bsc_0xabc"]["handover"]
        self.assertEqual(ho["cost_usd"], 0.0)  # Never fallback to buy_amt_usd qty
        self.assertEqual(ho["val_usd"], 20000.0)  # Uses bsc price 1.0, not eth price 99.0
        self.assertEqual(ho["target_address"], "0xnew")  # Skips s3_blocked=1
        conn.close()

    def test_05_history_and_weekly_block_44d_dead_cb_snapshots(self):
        hr = _load_isolated("hr_test_1227", "meta-verdict/history_report.py")
        wr = _load_isolated("wr_test_1227", "meta-verdict/weekly_report.py")
        now_bj = datetime.now(BJ_TZ)
        old_ts = (now_bj - timedelta(days=44)).strftime("%Y-%m-%d %H:%M:%S")
        fresh_ts = (now_bj - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        start_s = (now_bj - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        end_s = (now_bj + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")

        sumdb = sqlite3.connect(":memory:")
        sumdb.row_factory = sqlite3.Row
        srcdb = sqlite3.connect(":memory:")
        srcdb.row_factory = sqlite3.Row
        sumdb.executescript("""
            CREATE TABLE cost_basis_snapshots (
                chain TEXT, token_address TEXT, scan_time TEXT, token_symbol TEXT,
                vwap REAL, gecko_price REAL, underwater_pct REAL, cost_cv REAL, dist_pct REAL
            );
            CREATE TABLE meta_snapshots (
                chain TEXT, token_symbol TEXT, token_address TEXT,
                meta_verdict TEXT, meta_score REAL, scan_time TEXT
            );
            CREATE TABLE token_history (
                token_symbol TEXT, retention_7d REAL, computed_date TEXT
            );
        """)
        srcdb.executescript("""
            CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, volume_24h REAL, scan_time TEXT);
        """)
        sumdb.execute("INSERT INTO cost_basis_snapshots VALUES ('bsc','0xdead',?,'DEAD',1.0,2.0,95.0,0.9,80.0)", (old_ts,))
        sumdb.execute("INSERT INTO meta_snapshots VALUES ('bsc','DEAD','0xdead','ACC',5.0,?)", (fresh_ts,))
        sumdb.execute("INSERT INTO token_history VALUES ('DEAD',50.0,?)", (fresh_ts[:10],))
        srcdb.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xdead',50000,?)", (fresh_ts,))
        srcdb.execute("INSERT INTO gecko_market_data VALUES ('eth','0xdead',10,?)", (fresh_ts,))
        self.assertIsNone(hr.calc_pnl_ratio(sumdb, "0xdead", chain="bsc"))
        w8_md = wr.w8_risk(sumdb, srcdb, start_s, end_s)
        self.assertNotIn("CV=0.90", w8_md)
        self.assertNotIn("量=$10", w8_md)

        # Fresh snapshot works
        sumdb.execute("INSERT INTO cost_basis_snapshots VALUES ('bsc','0xdead',?,'DEAD',1.0,2.0,95.0,0.9,80.0)", (fresh_ts,))
        self.assertAlmostEqual(hr.calc_pnl_ratio(sumdb, "0xdead", chain="bsc"), 100.0, places=2)
        w8_fresh = wr.w8_risk(sumdb, srcdb, start_s, end_s)
        self.assertIn("CV=0.90", w8_fresh)
        sumdb.close()
        srcdb.close()

    def test_06_pump_detector_control_level_and_underwater_none(self):
        pd_mv = _load_isolated("pd_mv_test_1227", "meta-verdict/pump_detector.py")
        src = sqlite3.connect(":memory:")
        src.row_factory = sqlite3.Row
        sumdb = sqlite3.connect(":memory:")
        sumdb.row_factory = sqlite3.Row
        src.executescript("""
            CREATE TABLE gecko_market_data (
                chain TEXT, token_address TEXT, scan_time TEXT, pool_address TEXT, dex_id TEXT,
                reserve_usd REAL, volume_24h REAL, price_usd REAL, price_change_24h REAL,
                buys_24h INTEGER, sells_24h INTEGER
            );
            CREATE TABLE bubblemap_holders (
                chain TEXT, token_address TEXT, snapshot_time TEXT, wallet_address TEXT,
                is_cex INTEGER, is_dex INTEGER, is_contract INTEGER, is_accumulating INTEGER,
                acc_score REAL, control_level TEXT, associated_addresses INTEGER,
                associated_ratio REAL, gecko_gate_reason TEXT
            );
            CREATE TABLE futures_snapshots (
                scan_time TEXT, symbol TEXT, token_address TEXT,
                oi_value_usd REAL, oi_change_24h REAL, funding_rate REAL, long_short_ratio REAL
            );
            CREATE TABLE pool_volatility_snapshots (
                token_address TEXT, scan_time TEXT, lp_chg_8h REAL, lp_chg_24h REAL,
                lp_chg_48h REAL, lp_chg_72h REAL, add_ratio_24h REAL, whale_share_24h REAL,
                a5_triggered INTEGER, s5_triggered INTEGER, reason TEXT
            );
        """)
        sumdb.executescript("""
            CREATE TABLE meta_snapshots (token_symbol TEXT, scan_time TEXT, meta_score REAL, meta_verdict TEXT);
            CREATE TABLE token_history (token_symbol TEXT, computed_date TEXT, consec_acc INTEGER, retention_7d REAL);
        """)
        # 'A' vs 'None' vs 'C' — lexicographical MAX gives 'None', ordinal CASE gives 'A'
        for w, cl in (("0xw1", "A"), ("0xw2", "None"), ("0xw3", "C")):
            src.execute(
                "INSERT INTO bubblemap_holders VALUES ('bsc','0xctrl','2026-12-26 19:00:00',?,0,0,0,1,80.0,?,5,10.0,'ok')",
                (w, cl),
            )
        src.execute(
            "INSERT INTO bubblemap_holders VALUES ('bsc','0xctrl','2026-12-26 20:00:00','0xp',0,0,0,0,0.0,'None',0,0.0,'s3_blocked=1')"
        )
        res = pd_mv.calc_pump_readiness(src, sumdb, "0xctrl", "CTRL", "2026-12-26 21:00:00")
        self.assertEqual(res["control_level"], "A")
        self.assertIsNone(res["underwater_ratio"])
        self.assertEqual(res["d3"], 15)
        pd_mv.ensure_pump_alerts_table(sumdb)
        self.assertEqual(pd_mv.save_pump_alerts(sumdb, "2026-12-26 21:00:00", [res]), 1 if res["level"] != "NONE" else 0)
        res["stealth_pump"] = True
        md = pd_mv.generate_report("2026-12-26 21:00:00", [res])
        self.assertIn("NOT_EVALUATED", md)
        src.close()
        sumdb.close()


if __name__ == "__main__":
    unittest.main()

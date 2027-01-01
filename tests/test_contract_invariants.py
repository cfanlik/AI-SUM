#!/usr/bin/env python3
"""
test_contract_invariants.py — P0/P1 通用契约不变量纯离线测试 (INV-1 ~ INV-7)
零真实币名、零宿主生产库依赖、全部使用临时 SQLite。
"""
import json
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

MV_DIR = str(ROOT / "meta-verdict")


def _with_mv_modules():
    conflict = (
        "config", "collector", "arbitrator", "price_fit_radar",
        "report_generator", "cex_divergence_analyzer",
        "defillama_resonator", "history_report", "gecko_price_resolver",
        "asof_price_metrics", "trend_analyzer",
    )
    saved = {k: sys.modules.pop(k) for k in conflict if k in sys.modules}
    old_path = list(sys.path)
    while MV_DIR in sys.path:
        sys.path.remove(MV_DIR)
    sys.path.insert(0, MV_DIR)
    return saved, old_path, conflict


def _restore_mv_modules(saved, old_path, conflict):
    sys.path[:] = old_path
    for k in conflict:
        sys.modules.pop(k, None)
    sys.modules.update(saved)


class TestContractInvariants(unittest.TestCase):
    def setUp(self):
        self._saved, self._added, self._conflict = _with_mv_modules()
        self._old_src = os.environ.get("SRC_DB_PATH")
        self._old_sum = os.environ.get("SUM_DB_PATH")

    def tearDown(self):
        if self._old_src is None:
            os.environ.pop("SRC_DB_PATH", None)
        else:
            os.environ["SRC_DB_PATH"] = self._old_src
        if self._old_sum is None:
            os.environ.pop("SUM_DB_PATH", None)
        else:
            os.environ["SUM_DB_PATH"] = self._old_sum
        _restore_mv_modules(self._saved, self._added, self._conflict)

    def test_inv1_src_db_readonly_enforced_negative(self):
        """INV-1: 源库连接强制只读，负向 CREATE TABLE 必须抛 OperationalError。"""
        import defillama_resonator as dr
        import cex_divergence_analyzer as cda
        import arbitrator as arb

        with tempfile.TemporaryDirectory() as td:
            src_p = str(Path(td) / "src.db")
            c = sqlite3.connect(src_p)
            c.execute("CREATE TABLE cex_flow_snapshots (id INTEGER PRIMARY KEY, batch_date TEXT, category TEXT, item_name TEXT, inflow_usd REAL, outflow_usd REAL, net_flow_usd REAL, tx_count INTEGER, ticket_avg_usd REAL)")
            c.commit()
            c.close()

            ro_dr = dr._open_src_ro(src_p)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    ro_dr.execute("CREATE TABLE illegal_write (id INT)")
            finally:
                ro_dr.close()

            os.environ["SRC_DB_PATH"] = src_p
            ro_cda = cda.get_cex_flow_conn()
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    ro_cda.execute("CREATE TABLE illegal_write2 (id INT)")
            finally:
                ro_cda.close()

            _, _, st = arb.load_cex_flow_data(src_p)
            self.assertEqual(st, "SOURCE_EMPTY")

    def test_inv2_asof_strict_window_and_dirty_pool_isolation(self):
        """INV-2: 6h/3d 样本 rolling_7d_ret_strict=None; 未来点严格隔离; 幻象巨池过滤; 32d 精确计算。"""
        from asof_price_metrics import compute_asof_price_metrics

        with tempfile.TemporaryDirectory() as td:
            src_p = str(Path(td) / "src.db")
            sc = sqlite3.connect(src_p)
            sc.execute("CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, pool_address TEXT, dex_id TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL)")
            base = datetime(2026, 12, 1, 0, 0, 0)

            for h in range(0, 73, 6):
                ts = (base + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")
                sc.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xshort',?,'0xp1','v3',1.0,200000,50000)", (ts,))
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xtiny','2026-12-01 00:00:00','0xp1','v3',2.0,200000,50000)")
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xtiny','2026-12-01 06:00:00','0xp1','v3',1.5,200000,50000)")

            for d in range(0, 33):
                ts = (base + timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
                px = 1.0 if d < 25 else (2.0 if d == 25 else (1.2 if d == 32 else 1.5))
                sc.execute("INSERT INTO gecko_market_data VALUES ('eth','0xfull',?,'0xmain','v3',?,500000,100000)", (ts, px))
            sc.execute("INSERT INTO gecko_market_data VALUES ('eth','0xfull','2026-12-25 12:00:00','0xphantom','v2',999.0,1e9,10.0)")
            sc.execute("INSERT INTO gecko_market_data VALUES ('eth','0xfull','2026-12-30 12:00:00','0xdead','v4',0.0001,1000,0.0)")
            sc.execute("INSERT INTO gecko_market_data VALUES ('eth','0xfull','2027-01-05 00:00:00','0xmain','v3',50.0,500000,100000)")
            sc.commit()

            m_tiny = compute_asof_price_metrics(sc, "bsc", "0xtiny", "2026-12-01 12:00:00")
            self.assertIsNone(m_tiny["ret_24h_asof"])
            self.assertIsNone(m_tiny["rolling_7d_ret_strict"])
            self.assertIsNone(m_tiny["drawdown_30d_pct"])

            m_short = compute_asof_price_metrics(sc, "bsc", "0xshort", "2026-12-04 00:00:00")
            self.assertIsNone(m_short["rolling_7d_ret_strict"])
            self.assertIsNone(m_short["drawdown_30d_pct"])
            self.assertAlmostEqual(m_short["ret_24h_asof"], 0.0, places=2)

            m_full = compute_asof_price_metrics(sc, "eth", "0xfull", "2027-01-02 12:00:00")
            self.assertEqual(m_full["price_as_of_ts"], "2027-01-02 00:00:00")
            self.assertAlmostEqual(m_full["price_as_of"], 1.2, places=6)
            self.assertAlmostEqual(m_full["ret_24h_asof"], -20.0, places=2)
            self.assertAlmostEqual(m_full["rolling_7d_ret_strict"], -40.0, places=2)
            self.assertAlmostEqual(m_full["drawdown_30d_pct"], -40.0, places=2)
            self.assertGreaterEqual(m_full["coverage_days"], 32.0)
            sc.close()

    def test_inv3_physical_keys_prevent_cross_chain_collision(self):
        """INV-3: 跨链同名代币在 find_first_signal、gecko_price_resolver 与 defillama_resonator 严格物理隔离。"""
        import history_report as hr
        import gecko_price_resolver as gpr
        import defillama_resonator as dr

        with tempfile.TemporaryDirectory() as td:
            sum_p = str(Path(td) / "sum.db")
            src_p = str(Path(td) / "src.db")
            sumdb = sqlite3.connect(sum_p)
            sumdb.row_factory = sqlite3.Row
            sumdb.executescript("""
                CREATE TABLE meta_snapshots (
                    scan_time TEXT, chain TEXT, token_address TEXT, token_symbol TEXT,
                    meta_score REAL, meta_verdict TEXT, stage TEXT,
                    master_score REAL, opus_score REAL, unified_score REAL,
                    whale_score REAL, cb_score REAL, hop2_score REAL,
                    master_signal TEXT, whale_level TEXT, cb_verdict TEXT
                );
                CREATE TABLE unified_results (chain TEXT, token_address TEXT, scan_time TEXT, verdict TEXT);
                CREATE TABLE token_history (computed_date TEXT, chain TEXT, token_address TEXT, token_symbol TEXT, entry_price REAL, price_7d_ret REAL, price_14d_ret REAL, mdd REAL);
            """)
            sumdb.execute("INSERT INTO meta_snapshots VALUES ('2026-11-01 08:00:00','eth','0xaaa1','DUPX',4.0,'ACC','ACCUMULATING',2,1,1,0,0,0,'RED','LOW','')")
            sumdb.execute("INSERT INTO meta_snapshots VALUES ('2026-12-20 08:00:00','bsc','0xbbb2','DUPX',4.0,'ACC','ACCUMULATING',2,1,1,0,0,0,'RED','LOW','')")
            sumdb.execute("INSERT INTO token_history VALUES ('2026-10-01','eth','0xaaa1','DUPX',10.0,5.0,8.0,-2.0)")
            sumdb.commit()

            self.assertEqual(hr.find_first_signal(sumdb, "DUPX", "0xaaa1", chain="eth"), "2026-11-01 08:00:00")
            self.assertEqual(hr.find_first_signal(sumdb, "DUPX", "0xbbb2", chain="bsc"), "2026-12-20 08:00:00")
            self.assertIsNone(hr.find_first_signal(sumdb, "DUPX", "0xccc3", chain="base"))
            self.assertIsNone(gpr.resolve_archived_entry_from_history(sumdb, "0xbbb2", "DUPX", "2026-12-01 00:00:00", chain="bsc"))
            hit = gpr.resolve_archived_entry_from_history(sumdb, "0xaaa1", "DUPX", "2026-12-01 00:00:00", chain="eth")
            self.assertIsNotNone(hit)
            self.assertAlmostEqual(hit["entry"], 10.0, places=4)
            sumdb.close()

            src = sqlite3.connect(src_p)
            src.executescript("""
                CREATE TABLE token_names (chain TEXT, token_address TEXT, symbol TEXT);
                CREATE TABLE defillama_metrics (chain TEXT, contract_address TEXT, scan_time TEXT, tvl REAL, apy REAL, daily_fees REAL);
                CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, fdv_usd REAL, market_cap_usd REAL);
            """)
            src.execute("INSERT INTO token_names VALUES ('eth','0xaaa1','DUPX')")
            src.execute("INSERT INTO token_names VALUES ('bsc','0xbbb2','DUPX')")
            src.execute("INSERT INTO defillama_metrics VALUES ('eth','0xaaa1','2026-12-20 08:00:00',600000,10.0,1000.0)")
            src.execute("INSERT INTO gecko_market_data VALUES ('eth','0xaaa1','2026-12-20 08:00:00',1000000,1000000)")
            src.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xbbb2','2026-12-20 08:00:00',1000000,1000000)")
            src.commit()
            src.close()

            sum2 = sqlite3.connect(sum_p)
            sum2.execute("INSERT INTO meta_snapshots VALUES ('2026-12-20 08:00:00','eth','0xaaa1','DUPX',4.0,'ACC','ACCUMULATING',2,1,1,0,0,0,'RED','LOW','')")
            sum2.commit()
            sum2.close()

            dr.SUM_DB_PATH = sum_p
            dr.SRC_DB_PATH = src_p
            dr.run_resonator("2026-12-20 08:00:00")

            chk = sqlite3.connect(sum_p)
            row_eth = chk.execute("SELECT meta_score, stage FROM meta_snapshots WHERE chain='eth' AND token_address='0xaaa1' AND scan_time='2026-12-20 08:00:00'").fetchone()
            row_bsc = chk.execute("SELECT meta_score, stage FROM meta_snapshots WHERE chain='bsc' AND token_address='0xbbb2' AND scan_time='2026-12-20 08:00:00'").fetchone()
            chk.close()
            self.assertGreater(row_eth[0], 4.0)
            self.assertEqual(row_eth[1], "ACCUMULATING")
            self.assertNotIn("(", row_eth[1])
            self.assertAlmostEqual(row_bsc[0], 4.0, places=2)

    def test_inv4_atomic_attribution_no_false_cex_deposit_accusation(self):
        """INV-4: V1 回退模式下未命中 CEX_INFLOW_DUMP 时，dump_reasons 及第一/五屏严禁含 CEX充值/充值抛压/充值套现。"""
        import config
        from collector import TokenEngineData
        import arbitrator as arb
        import price_fit_radar as pfr
        import report_generator as rg
        _old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        config.DRAWDOWN_GATE_V2_ENABLED = False
        self.addCleanup(setattr, config, "DRAWDOWN_GATE_V2_ENABLED", _old_v2)

        with tempfile.TemporaryDirectory() as td:
            empty_src = str(Path(td) / "empty_src.db")
            sqlite3.connect(empty_src).close()
            os.environ["SRC_DB_PATH"] = empty_src

            t1 = TokenEngineData(
                chain="bsc", token_address="0xinv4a", token_symbol="SYMA",
                master_signal="RED", price_now_ret=-60.0, price_ref_date="2026-10-15",
                price_ref_age_days=75, vl_ratio=1.2, price_usd=0.5,
            )
            r1 = arb.arbitrate(t1, scan_time="2026-12-30 12:00:00")
            codes1 = [a["code"] for a in r1.gate_atoms]
            self.assertIn("CUM_PRICE_DROP_50", codes1)
            self.assertNotIn("CEX_INFLOW_DUMP", codes1)
            for banned in ("CEX充值", "充值抛压", "充值套现"):
                self.assertNotIn(banned, r1.dump_reasons)
            self.assertIn("NOT_EVALUATED", r1.cex_flow_desc)
            self.assertNotIn("— (平稳)", r1.cex_flow_desc)

            t2 = TokenEngineData(
                chain="bsc", token_address="0xinv4b", token_symbol="SYMB",
                master_signal="DIAMOND", price_now_ret=-25.0, price_ref_date="2026-11-01",
                price_ref_age_days=50, vl_ratio=1.0, price_usd=0.8,
            )
            r2 = arb.arbitrate(t2, scan_time="2026-12-30 12:00:00")
            calib = pfr.calculate_fit_calibration(r2, t2)
            r2.fit_score_delta = calib.fit_delta
            r2.calibrated_score = calib.calibrated_score
            r2.lifecycle_status = calib.lifecycle_status
            self.assertIn("GATE_0.5_CUM_DROP", [a["code"] for a in r2.gate_atoms])
            self.assertTrue(bool(r2.dump_reasons))
            for banned in ("CEX充值", "充值抛压", "充值套现"):
                self.assertNotIn(banned, r2.dump_reasons)

            md = rg.generate_report(
                acc_list=[], dist_list=[r1, r2], all_count=2,
                scan_time="2026-12-30 12:00:00", all_arbitrated=[r1, r2], write_files=False,
            )
            for banned in ("CEX充值", "充值抛压", "充值套现"):
                self.assertNotIn(banned, md)
            self.assertIn("NOT_EVALUATED (无CEX映射)", md)

            cex_src = str(Path(td) / "cex_src.db")
            cc = sqlite3.connect(cex_src)
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cc.execute("CREATE TABLE cex_flow_snapshots (id INTEGER PRIMARY KEY, batch_date TEXT, category TEXT, item_name TEXT, inflow_usd REAL, outflow_usd REAL, net_flow_usd REAL, tx_count INTEGER, ticket_avg_usd REAL, qty_net_flow_usd REAL, flow_basis TEXT)")
            cc.execute("INSERT INTO cex_flow_snapshots (batch_date, category, item_name, inflow_usd, outflow_usd, net_flow_usd, tx_count, ticket_avg_usd, qty_net_flow_usd, flow_basis) VALUES (?,?,?,?,?,?,?,?,?,?)", (now_s, "TOKEN", "SYMC", 2_000_000.0, 0.0, 2_000_000.0, 0, 0.0, -500_000.0, "VALUATION_DIFF_PROXY"))
            cc.commit()
            cc.close()
            os.environ["SRC_DB_PATH"] = cex_src
            t3 = TokenEngineData(chain="bsc", token_address="0xinv4c", token_symbol="SYMC", master_signal="RED", price_now_ret=-22.0, vl_ratio=1.0)
            r3 = arb.arbitrate(t3, scan_time=now_s)
            self.assertEqual(r3.cex_flow_status, "INFLOW_DUMP")
            cex_atoms = [a for a in r3.gate_atoms if a["code"] == "CEX_INFLOW_DUMP"]
            self.assertEqual(len(cex_atoms), 1)
            self.assertEqual(cex_atoms[0]["basis"], "VALUATION_DIFF_PROXY")
            self.assertIn("币量流与估值差反向", r3.cex_flow_desc)
            self.assertIn("币量流与估值差反向", r3.dump_reasons)

    def test_inv4b_ultra_acc_without_outflow_no_cex_withdraw_claim(self):
        """INV-4b: ULTRA_ACC 且无 CEX 映射/非 OUTFLOW_ACC 时，第一屏严禁宣称 CEX 净提现流出。"""
        from collector import TokenEngineData
        import arbitrator as arb
        import report_generator as rg
        t = TokenEngineData(
            chain="base", token_address="0xnocex", token_symbol="TKNOCEX",
            master_signal="DIAMOND", opus_verdict="ACCUMULATING", opus_acc_conf=80.0,
            unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="STRONG_ACC",
            price_now_ret=-5.0, price_usd=0.5,
        )
        r = arb.arbitrate(t, hop2_pct=0.0)
        self.assertEqual(r.lifecycle_status, "ULTRA_ACC")
        self.assertNotEqual(r.cex_flow_status, "OUTFLOW_ACC")
        md = rg.generate_report([r], [], 1, "2026-12-31 05:22:12", all_arbitrated=[r], write_files=False)
        self.assertNotIn("CEX 净提现", md)
        self.assertNotIn("CEX净提现", md)
        self.assertIn("NOT_EVALUATED (无CEX映射)", md)

    def test_inv5_por_no_tx_screen9_honest_not_evaluated(self):
        """INV-5: tx_count=0 时第九屏返回 NOT_EVALUATED 且无 ChainAlert / 均衡换手 / 看板 B。"""
        import cex_divergence_analyzer as cda
        import report_generator as rg

        with tempfile.TemporaryDirectory() as td:
            src_p = str(Path(td) / "por.db")
            c = sqlite3.connect(src_p)
            c.execute("CREATE TABLE cex_flow_snapshots (id INTEGER PRIMARY KEY, batch_date TEXT, category TEXT, item_name TEXT, inflow_usd REAL, outflow_usd REAL, net_flow_usd REAL, tx_count INTEGER, ticket_avg_usd REAL, window_min_h REAL, window_max_h REAL, flow_basis TEXT)")
            t_prev = (datetime.now() - timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S")
            t_cur = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
            c.execute("INSERT INTO cex_flow_snapshots (batch_date, category, item_name, inflow_usd, outflow_usd, net_flow_usd, tx_count, ticket_avg_usd, window_min_h, window_max_h, flow_basis) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (t_prev, "TOKEN", "TKA", 50000.0, 20000.0, 30000.0, 0, 0.0, 18.0, 30.0, "VALUATION_DIFF_PROXY"))
            c.execute("INSERT INTO cex_flow_snapshots (batch_date, category, item_name, inflow_usd, outflow_usd, net_flow_usd, tx_count, ticket_avg_usd, window_min_h, window_max_h, flow_basis) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (t_cur, "TOKEN", "TKA", 200000.0, 10000.0, 190000.0, 0, 0.0, 18.0, 30.0, "VALUATION_DIFF_PROXY"))
            c.commit()
            c.close()

            os.environ["SRC_DB_PATH"] = src_p
            cda.SRC_DB_PATH = src_p
            res = cda.analyze_cex_flow_divergence([])
            self.assertEqual(len(res["top_alerts"]), 1)
            self.assertEqual(res["top_alerts"][0]["crowd_type"], "NOT_EVALUATED")
            self.assertIsNone(res["top_alerts"][0]["tx_delta_pct"])
            self.assertEqual(res["micro_matrix"], [])

            md = rg.generate_report([], [], 0, t_cur, all_arbitrated=[], write_files=False)
            self.assertIn("DefiLlama CEX Proof-of-Reserves", md)
            self.assertIn("NOT_EVALUATED", md)
            self.assertNotIn("ChainAlert", md)
            self.assertNotIn("均衡换手", md)
            self.assertNotIn("看板 B：筹码微观结构", md)

    def test_inv6_shadow_drawdown_gate_v2_bidirectional(self):
        """INV-6: evaluate_drawdown_gate_v2 双向正确且零硬编码币名。"""
        from asof_price_metrics import evaluate_drawdown_gate_v2

        s0 = evaluate_drawdown_gate_v2({"rolling_7d_ret_strict": None, "drawdown_30d_pct": None})
        self.assertEqual(s0["shadow_gate_status"], "NOT_EVALUATED")
        self.assertEqual(s0["shadow_verdict_v2"], "NOT_EVALUATED")

        s1 = evaluate_drawdown_gate_v2({"rolling_7d_ret_strict": -15.5, "drawdown_30d_pct": -10.0})
        self.assertEqual(s1["shadow_gate_status"], "BREAKDOWN_V2")
        self.assertEqual(s1["shadow_verdict_v2"], "DIST")
        self.assertIn("ROLLING_7D_DROP", s1["shadow_atoms"])

        s2 = evaluate_drawdown_gate_v2({"rolling_7d_ret_strict": -2.0, "drawdown_30d_pct": -31.0})
        self.assertEqual(s2["shadow_gate_status"], "BREAKDOWN_V2")
        self.assertIn("DRAWDOWN_30D_BREACH", s2["shadow_atoms"])

        s3 = evaluate_drawdown_gate_v2({"rolling_7d_ret_strict": -9.0, "drawdown_30d_pct": -10.0}, cex_qty_net_flow_usd=1_200_000.0)
        self.assertEqual(s3["shadow_gate_status"], "BREAKDOWN_CEX_QTY_V2")
        self.assertEqual(s3["shadow_verdict_v2"], "DIST")

        s4 = evaluate_drawdown_gate_v2({"rolling_7d_ret_strict": 2.5, "drawdown_30d_pct": -8.0}, cum_ret=-60.0, acc_hold_pct=2.0)
        self.assertEqual(s4["shadow_gate_status"], "PASS")
        self.assertEqual(s4["shadow_verdict_v2"], "PASS")
        self.assertIn("LOW_ACC_STAKE", s4["shadow_atoms"])

    def test_inv7_save_meta_result_compat_and_reclassification_split(self):
        """INV-7: meta_snapshots 增列兼容旧表写穿；token_history 精确识别零余额变动重分类户数。"""
        import collector as col
        import history_report as hr

        with tempfile.TemporaryDirectory() as td:
            sum_p = str(Path(td) / "sum.db")
            src_p = str(Path(td) / "src.db")

            sumc = sqlite3.connect(sum_p)
            sumc.row_factory = sqlite3.Row
            sumc.execute("""
                CREATE TABLE meta_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scan_time TEXT NOT NULL, chain TEXT NOT NULL, token_address TEXT NOT NULL,
                    token_symbol TEXT, meta_score REAL DEFAULT 0, meta_score_smooth REAL DEFAULT 0,
                    meta_verdict TEXT DEFAULT 'NEUTRAL', engine_hits INTEGER DEFAULT 0,
                    master_signal TEXT DEFAULT '', opus_verdict TEXT DEFAULT '',
                    unified_signal TEXT DEFAULT '', whale_level TEXT DEFAULT '',
                    cb_verdict TEXT DEFAULT '', stage TEXT DEFAULT '',
                    confidence_tier TEXT DEFAULT 'L3-Watch', resilience_index REAL DEFAULT 0,
                    resilience_norm REAL DEFAULT 0.5, master_score REAL DEFAULT 0,
                    opus_score REAL DEFAULT 0, unified_score REAL DEFAULT 0,
                    whale_score REAL DEFAULT 0, cb_score REAL DEFAULT 0, hop2_score REAL DEFAULT 0,
                    UNIQUE(chain, token_address, scan_time)
                )
            """)
            col.save_meta_result(sumc, {
                "scan_time": "2026-12-30 12:00:00", "chain": "bsc", "token_address": "0xinv7",
                "token_symbol": "SYNTH", "meta_score": 3.5, "meta_verdict": "ACC",
                "gate_atoms_json": json.dumps([{"code": "TEST_ATOM"}]),
                "price_as_of_ts": "2026-12-30 11:55:00", "ret_24h_asof": 1.5,
                "rolling_7d_ret_strict": 4.2, "drawdown_30d_pct": -6.1,
                "shadow_gate_status": "PASS", "shadow_verdict_v2": "PASS",
                "cex_qty_net_flow_usd": -100000.0, "cex_val_drift_usd": 5000.0,
                "cex_flow_basis": "QTY_DELTA_MIDPRICE",
            })
            row = sumc.execute("SELECT gate_atoms_json, shadow_gate_status, cex_flow_basis FROM meta_snapshots WHERE token_address='0xinv7'").fetchone()
            self.assertEqual(row["shadow_gate_status"], "PASS")
            self.assertEqual(row["cex_flow_basis"], "QTY_DELTA_MIDPRICE")
            self.assertIn("TEST_ATOM", row["gate_atoms_json"])

            sumc.execute("CREATE TABLE watchlist (token_address TEXT, token_symbol TEXT)")
            sumc.execute("INSERT INTO watchlist VALUES ('0xrecls', 'RCLS')")
            sumc.commit()
            hr.ensure_token_history_table(sumc)

            sc = sqlite3.connect(src_p)
            sc.row_factory = sqlite3.Row
            sc.execute("CREATE TABLE bubblemap_holders (chain TEXT, token_address TEXT, snapshot_time TEXT, rank INTEGER, wallet_address TEXT, hold_amount REAL, hold_percentage REAL, is_cex INTEGER, is_dex INTEGER, is_contract INTEGER, is_accumulating INTEGER, gecko_gate_reason TEXT)")
            t_old = (datetime.now() - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")
            t_prev = (datetime.now() - timedelta(hours=16)).strftime("%Y-%m-%d %H:%M:%S")
            t_cur = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
            for ts, wallets in [
                (t_old, [(1, "0xw1", 100.0, 1.0, 0), (2, "0xw2", 100.0, 1.0, 0), (3, "0xw3", 100.0, 1.0, 0), (4, "0xw4", 100.0, 1.0, 0)]),
                (t_prev, [(1, "0xw1", 100.0, 1.0, 0), (2, "0xw2", 100.0, 1.0, 0), (3, "0xw3", 100.0, 1.0, 0), (4, "0xw4", 100.0, 1.0, 0)]),
                (t_cur, [(1, "0xw1", 100.0, 1.0, 1), (2, "0xw2", 100.0, 1.0, 1), (3, "0xw3", 100.0, 1.0, 1), (4, "0xw4", 120.0, 1.2, 1), (150, "0xw150", 50.0, 0.5, 1)]),
            ]:
                for rk, w, amt, pct, acc in wallets:
                    sc.execute("INSERT INTO bubblemap_holders VALUES ('bsc','0xrecls',?,?,?,?,?,0,0,0,?,'')", (ts, rk, w, amt, pct, acc))
            sc.commit()

            _, mig_data = hr.migration_analysis(sc, sumc)
            self.assertEqual(len(mig_data), 1)
            self.assertEqual(mig_data[0]["acc_now"], 4)
            self.assertEqual(mig_data[0]["acc_count_full"], 5)
            self.assertAlmostEqual(mig_data[0]["acc_hold_pct_full"], 4.7, places=3)
            self.assertEqual(mig_data[0]["reclassified_acc_cnt"], 3)

            hr.SRC_DB = src_p
            hr.save_token_history(sumc, bt_data=[], mig_data=mig_data, ts_data=[])
            th = sumc.execute("SELECT acc_count, acc_count_full, acc_hold_pct_full, reclassified_acc_cnt FROM token_history WHERE token_address='0xrecls'").fetchone()
            self.assertEqual(th["acc_count"], 4)
            self.assertEqual(th["acc_count_full"], 5)
            self.assertAlmostEqual(th["acc_hold_pct_full"], 4.7, places=3)
            self.assertEqual(th["reclassified_acc_cnt"], 3)

            from signal_validation.run_holder_structure_sync import classify_cex_layer
            self.assertEqual(classify_cex_layer("Bitget Wallet", 1), "SELF_CUSTODY_EXCLUDED")
            self.assertEqual(classify_cex_layer("Binance Deposit Wallet", 0), "CEX_DEPOSIT_RELAY")
            self.assertEqual(classify_cex_layer("Gate.io: Hot Wallet", 1), "VERIFIED_CEX_CUSTODY")

            sc.close()
            sumc.close()


    def test_inv8_p2_gate_v2_active_and_single_penalty(self):
        """INV-8: P2 V2 正式门禁下释放远古深跌平稳、拦截远古大涨急跌且无双重扣分、剥离 CEX 估值漂移假充值。"""
        import config
        from collector import TokenEngineData
        import arbitrator as arb
        import price_fit_radar as pfr

        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        old_stake = config.LOW_ACC_STAKE_GATE_ENABLED
        config.DRAWDOWN_GATE_V2_ENABLED = True
        config.LOW_ACC_STAKE_GATE_ENABLED = True
        try:
            with tempfile.TemporaryDirectory() as td:
                cex_db = str(Path(td) / "cex_drift.db")
                cc = sqlite3.connect(cex_db)
                now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cc.execute("CREATE TABLE cex_flow_snapshots (id INTEGER PRIMARY KEY, batch_date TEXT, category TEXT, item_name TEXT, inflow_usd REAL, outflow_usd REAL, net_flow_usd REAL, tx_count INTEGER, ticket_avg_usd REAL, qty_net_flow_usd REAL, valuation_drift_usd REAL, flow_basis TEXT)")
                # 估值差 +$2.0M（涨价漂移），但原生币量流 -$0.3M（实际净流出）
                cc.execute("INSERT INTO cex_flow_snapshots (batch_date, category, item_name, inflow_usd, outflow_usd, net_flow_usd, tx_count, ticket_avg_usd, qty_net_flow_usd, valuation_drift_usd, flow_basis) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (now_s, "TOKEN", "SYMDRIFT", 2_000_000.0, 0.0, 2_000_000.0, 0, 0.0, -300_000.0, 2_300_000.0, "QTY_DELTA_MIDPRICE"))
                cc.commit()
                cc.close()
                os.environ["SRC_DB_PATH"] = cex_db
                arb._cex_flow_cache = None
                arb._cex_flow_cache_path = None

                # 1. 远古深跌 (-60%, 220d) 但近期平稳 (+4%, dd30=-5%) + 伪充值(币量流负) → 释放为 ACC，零假充值
                t_old_drop = TokenEngineData(
                    chain="bsc", token_address="0xinv8a", token_symbol="SYMDRIFT",
                    master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                    price_now_ret=-60.0, price_ref_age_days=220,
                    ret_24h_asof=0.8, rolling_7d_ret_strict=4.0, drawdown_30d_pct=-5.0,
                    acc_hold_pct=6.5, price_usd=0.1,
                )
                r_rel = arb.arbitrate(t_old_drop, scan_time=now_s)
                c_rel = pfr.calculate_fit_calibration(r_rel, t_old_drop)
                self.assertEqual(r_rel.meta_verdict, "ACC")
                self.assertNotEqual(r_rel.lifecycle_status, "DECAY_BREAKDOWN")
                self.assertNotEqual(c_rel.lifecycle_status, "DECAY_BREAKDOWN")
                self.assertNotIn("CEX_QTY_INFLOW_PRESSURE", [a["code"] for a in r_rel.gate_atoms])
                for banned in ("CEX充值", "充值抛压", "充值套现"):
                    self.assertNotIn(banned, r_rel.dump_reasons)

                # 2. 远古大涨 (+500%) 但近期急跌 (r7=-25%, dd30=-28%) → 强制 DIST/DECAY_BREAKDOWN 且 fit_delta == 0.0 (零双重扣分)
                t_fresh_crash = TokenEngineData(
                    chain="bsc", token_address="0xinv8b", token_symbol="SYMCRASH",
                    master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                    price_now_ret=500.0, price_ref_age_days=220,
                    ret_24h_asof=-8.0, rolling_7d_ret_strict=-25.0, drawdown_30d_pct=-28.0,
                    acc_hold_pct=6.5, price_usd=1.2,
                )
                r_brk = arb.arbitrate(t_fresh_crash, scan_time=now_s)
                c_brk = pfr.calculate_fit_calibration(r_brk, t_fresh_crash)
                self.assertEqual(r_brk.meta_verdict, "DIST")
                self.assertEqual(r_brk.lifecycle_status, "DECAY_BREAKDOWN")
                self.assertEqual(r_brk.gate_source, "GATE_V2")
                self.assertEqual(c_brk.lifecycle_status, "DECAY_BREAKDOWN")
                self.assertEqual(c_brk.fit_delta, 0.0)
                self.assertAlmostEqual(c_brk.calibrated_score, max(0.0, r_brk.meta_score), places=2)
                self.assertIn("ROLLING_7D_DROP", [a["code"] for a in r_brk.gate_atoms])

                # 3. 估值差 +$2M 但原生币量流 -$0.3M 且 r7=-9% → 仍不触发伪 CEX 充值破位
                t_no_fake = TokenEngineData(
                    chain="bsc", token_address="0xinv8c", token_symbol="SYMDRIFT",
                    master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                    ret_24h_asof=-2.0, rolling_7d_ret_strict=-9.0, drawdown_30d_pct=-10.0,
                    acc_hold_pct=6.5, price_usd=0.1,
                )
                r_nf = arb.arbitrate(t_no_fake, scan_time=now_s)
                self.assertEqual(r_nf.meta_verdict, "ACC")
                self.assertNotIn("CEX_QTY_INFLOW_PRESSURE", [a["code"] for a in r_nf.gate_atoms])
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2
            config.LOW_ACC_STAKE_GATE_ENABLED = old_stake

    def test_inv9_low_acc_stake_gate_and_unified_g4(self):
        """INV-9: 微仓占比 <1.0% 抑制 ACC->WATCH；[1.0%,2.5%) 封顶 L2-Bet 与阻止 DIAMOND；>=2.5% 放行。"""
        import config
        from collector import TokenEngineData
        import arbitrator as arb
        import price_fit_radar as pfr

        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        old_stake = config.LOW_ACC_STAKE_GATE_ENABLED
        config.DRAWDOWN_GATE_V2_ENABLED = True
        config.LOW_ACC_STAKE_GATE_ENABLED = True
        try:
            with tempfile.TemporaryDirectory() as td:
                empty_src = str(Path(td) / "empty.db")
                sqlite3.connect(empty_src).close()
                os.environ["SRC_DB_PATH"] = empty_src
                arb._cex_flow_cache = None
                arb._cex_flow_cache_path = None

                # 0.6% 粉尘微仓 → NEUTRAL / WATCHLIST / WATCH
                t_micro = TokenEngineData(
                    chain="bsc", token_address="0xinv9a", token_symbol="SYMMICRO",
                    master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                    rolling_7d_ret_strict=5.0, drawdown_30d_pct=-4.0, acc_hold_pct=0.6,
                )
                r_m = arb.arbitrate(t_micro)
                c_m = pfr.calculate_fit_calibration(r_m, t_micro)
                self.assertEqual(r_m.meta_verdict, "NEUTRAL")
                self.assertEqual(r_m.stage, "WATCHLIST")
                self.assertEqual(r_m.confidence_tier, "WATCH")
                self.assertEqual(c_m.lifecycle_status, "NORMAL")

                # 2.1% 偏低占比 → 折价 0.80 且封顶 L2-Bet，禁止 ULTRA_ACC / ACCELERATING
                t_low = TokenEngineData(
                    chain="bsc", token_address="0xinv9b", token_symbol="SYMLOW",
                    master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                    rolling_7d_ret_strict=5.0, drawdown_30d_pct=-4.0, acc_hold_pct=2.1,
                )
                r_l = arb.arbitrate(t_low)
                r_l.consec_acc = 10
                t_low.retention_7d = 85.0
                c_l = pfr.calculate_fit_calibration(r_l, t_low)
                self.assertEqual(r_l.meta_verdict, "ACC")
                self.assertEqual(r_l.confidence_tier, "L2-Bet")
                self.assertNotEqual(r_l.lifecycle_status, "ULTRA_ACC")
                self.assertNotEqual(c_l.lifecycle_status, "ACCELERATING")
                self.assertLessEqual(c_l.fit_delta, 0.0)
                self.assertIn("LOW_ACC_STAKE_CAP", [a["code"] for a in r_l.gate_atoms])

                # 6.0% 正常占比 → 晋升 L1-Alpha / ULTRA_ACC
                t_ok = TokenEngineData(
                    chain="bsc", token_address="0xinv9c", token_symbol="SYMOK",
                    master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                    rolling_7d_ret_strict=5.0, drawdown_30d_pct=-4.0, acc_hold_pct=6.0,
                )
                r_o = arb.arbitrate(t_ok)
                self.assertEqual(r_o.meta_verdict, "ACC")
                self.assertEqual(r_o.confidence_tier, "L1-Alpha")
                self.assertEqual(r_o.lifecycle_status, "ULTRA_ACC")
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2
            config.LOW_ACC_STAKE_GATE_ENABLED = old_stake

        # unified-scan G4 验证（独立模块加载避免 config 冲突）
        import importlib.util
        us_dir = str(ROOT / "unified-scan")
        saved_cfg = sys.modules.pop("config", None)
        sys.path.insert(0, us_dir)
        try:
            spec = importlib.util.spec_from_file_location("us_ve_inv9", str(ROOT / "unified-scan" / "verdict_engine.py"))
            ve = importlib.util.module_from_spec(spec)
            sys.modules["us_ve_inv9"] = ve
            spec.loader.exec_module(ve)
            base_args = dict(
                diamond={"triggered": True, "acc_count": 61, "dex_verified_pct": 95.0, "flow_coverage": 1.0},
                a2={"triggered": False}, a3={"triggered": False}, cex={"a4": {}, "d1": {}},
                profiler={"triggered": False}, drift={"triggered": False},
                concentration={"triggered": False}, market={"pool_lp_usd": 500000.0, "vl_ratio": 0.5, "pool_volume_24h": 50000.0},
                token_info={"chain": "bsc", "token_address": "0xus1", "token_symbol": "SYMUNIF", "snap_count": 5},
            )
            r_low_u = ve.evaluate(**base_args, acc_hold_pct=2.14)
            self.assertEqual(r_low_u.verdict, "MODERATE_ACC")
            self.assertTrue(any("G4(LOW_ACC_STAKE=" in s for s in r_low_u.triggered))

            r_ok_u = ve.evaluate(**base_args, acc_hold_pct=6.5)
            self.assertEqual(r_ok_u.verdict, "DIAMOND")
        finally:
            if us_dir in sys.path:
                sys.path.remove(us_dir)
            sys.modules.pop("config", None)
            sys.modules.pop("us_ve_inv9", None)
            if saved_cfg is not None:
                sys.modules["config"] = saved_cfg

    def test_inv10_token_history_v2_dual_write_and_fallback(self):
        """INV-10: token_history_v2 跨链同址双写互不覆盖，旧 chain='' 归档无损迁入且兼容回退读取。"""
        import history_report as hr
        from asof_price_metrics import fetch_latest_token_history_row

        with tempfile.TemporaryDirectory() as td:
            sum_p = str(Path(td) / "sum_v2.db")
            src_p = str(Path(td) / "src_v2.db")
            sqlite3.connect(src_p).close()

            sumc = sqlite3.connect(sum_p)
            sumc.row_factory = sqlite3.Row
            hr.ensure_token_history_table(sumc)
            # 写入一条旧 chain='' 归档记录（验证无损迁入且旧表零丢失）
            sumc.execute(
                "INSERT INTO token_history (computed_date, chain, token_address, token_symbol, price_now_ret, entry_price) "
                "VALUES ('2026-12-01', '', '0xlegacy', 'SYMLG', -12.5, 0.5)"
            )
            sumc.commit()

            hr.SRC_DB = src_p
            bt_data = [
                {"addr": "0xsame", "symbol": "SYMDUP", "chain": "bsc", "date": "2026-10-01", "signal": "DIAMOND", "entry": 1.0, "ret_now": 10.0},
                {"addr": "0xsame", "symbol": "SYMDUP", "chain": "eth", "date": "2026-10-02", "signal": "RED", "entry": 2.0, "ret_now": -5.0},
            ]
            hr.save_token_history(sumc, bt_data=bt_data, mig_data=[], ts_data=[])

            # 旧表旧归档记录零丢失
            leg_old = sumc.execute("SELECT price_now_ret FROM token_history WHERE token_address='0xlegacy'").fetchone()
            self.assertIsNotNone(leg_old)
            self.assertAlmostEqual(leg_old["price_now_ret"], -12.5, places=2)

            # v2 表同时保留 bsc 与 eth 两条同址记录且互不覆盖
            v2_rows = sumc.execute(
                "SELECT chain, token_address, price_now_ret FROM token_history_v2 WHERE token_address='0xsame' ORDER BY chain"
            ).fetchall()
            self.assertEqual(len(v2_rows), 2)
            self.assertEqual(v2_rows[0]["chain"], "bsc")
            self.assertAlmostEqual(v2_rows[0]["price_now_ret"], 10.0, places=2)
            self.assertEqual(v2_rows[1]["chain"], "eth")
            self.assertAlmostEqual(v2_rows[1]["price_now_ret"], -5.0, places=2)

            # 读取隔离：查 bsc 得 +10.0，查 eth 得 -5.0，查旧空链归档得 -12.5
            rb = fetch_latest_token_history_row(sumc, "bsc", "0xsame", "chain, price_now_ret", prefer_v2=True)
            re = fetch_latest_token_history_row(sumc, "eth", "0xsame", "chain, price_now_ret", prefer_v2=True)
            rl = fetch_latest_token_history_row(sumc, "sol", "0xlegacy", "chain, price_now_ret", prefer_v2=True)
            self.assertAlmostEqual(rb["price_now_ret"], 10.0, places=2)
            self.assertAlmostEqual(re["price_now_ret"], -5.0, places=2)
            self.assertAlmostEqual(rl["price_now_ret"], -12.5, places=2)
            sumc.close()

    def test_inv11_readonly_src_write_denied(self):
        """INV-11: 只读源库句柄尝试写操作必须触发 OperationalError 失败（负向门禁验证）。"""
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "ro_src.db"
            c0 = sqlite3.connect(str(dbp))
            c0.execute("CREATE TABLE t (x INTEGER)")
            c0.commit()
            c0.close()
            ro = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            ro.execute("PRAGMA query_only=ON")
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("INSERT INTO t VALUES (1)")
            ro.close()

    def test_inv12_trend_same_score_no_skip(self):
        """INV-12: 相邻两轮同分 (8.7 -> 8.7) 必须完整保留两轮，严禁同分吞批。"""
        import trend_analyzer as ta
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "sum.db"
            c = sqlite3.connect(str(dbp))
            c.row_factory = sqlite3.Row
            c.execute("CREATE TABLE meta_snapshots (scan_time TEXT, chain TEXT, token_address TEXT, meta_score REAL, gate_source TEXT, rule_version TEXT)")
            c.execute("INSERT INTO meta_snapshots VALUES ('2026-12-31 19:38:17', 'base', '0xph', 8.7, 'NONE', 'V2.0')")
            c.commit()
            sm = ta.compute_token_series(c, "base", "0xph", "2027-01-01 05:25:28", 8.7, "SYMP", 1.0, version_family="V2")
            self.assertEqual(sm.scores_trajectory, [8.7, 8.7])
            self.assertIn("8.7 → 8.7 (n=2/5)", sm.trajectory_str)
            c.close()

    def test_inv13_version_switch_first_round_no_false_burst(self):
        """INV-13: V1 -> V2 版本切换首轮绝不混算跨版本分差，禁输出加速上攻爆发。"""
        import trend_analyzer as ta
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "sum.db"
            c = sqlite3.connect(str(dbp))
            c.row_factory = sqlite3.Row
            c.execute("CREATE TABLE meta_snapshots (scan_time TEXT, chain TEXT, token_address TEXT, meta_score REAL, gate_source TEXT, rule_version TEXT)")
            c.execute("INSERT INTO meta_snapshots VALUES ('2026-12-31 05:22:12', 'bsc', '0xsw', -4.0, 'GATE_0.5', 'V1_LEGACY')")
            c.commit()
            sm = ta.compute_token_series(c, "bsc", "0xsw", "2026-12-31 19:38:17", 1.0, "SYMSW", 0.5, version_family="V2")
            self.assertEqual(sm.scores_trajectory, [1.0])
            self.assertIn("Δ=NOT_EVALUATED", sm.summary_thesis)
            self.assertNotIn("加速上攻爆发", sm.summary_thesis)
            c.close()

    def test_inv14_primary_pool_isolates_dust_pool_peak_and_latest(self):
        """INV-14: 粉尘池旧高点 ($379) 或粉尘池末点 ($72) 绝不污染主池 30dDD 与现价。"""
        from asof_price_metrics import compute_asof_price_metrics
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "src.db"
            c = sqlite3.connect(str(dbp))
            c.execute("CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, pool_address TEXT, scan_time TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL, vl_ratio REAL)")
            base_dt = datetime(2027, 1, 1, 5, 0, 0)
            for d_ago in (29, 20, 7, 1, 0):
                ts = (base_dt - timedelta(days=d_ago)).strftime("%Y-%m-%d %H:%M:%S")
                c.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xmp','0xmainpool',?,0.10,220000,80000,0.36)", (ts,))
            c.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xmp','0xdustold',?,0.25,379,5,0.01)", ((base_dt - timedelta(days=15)).strftime("%Y-%m-%d %H:%M:%S"),))
            c.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xmp','0xdustnew',?,0.02,72,3,0.04)", ((base_dt + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),))
            c.commit()
            m = compute_asof_price_metrics(c, "bsc", "0xmp", "2027-01-01 05:30:00")
            self.assertEqual(m["primary_pool"], "0xmainpool")
            self.assertAlmostEqual(m["price_as_of"], 0.10, places=6)
            self.assertAlmostEqual(m["drawdown_30d_pct"], 0.0, places=2)
            self.assertEqual(m["price_staleness"], "FRESH")
            self.assertEqual(m["price_completeness"], "COMPLETE")
            c.close()

    def test_inv15_stale_quote_blocks_acc_and_ultra_acc(self):
        """INV-15: 末点报价滞后 >24h 必标 STALE_24H，并阻断 ACC / ULTRA_ACC 晋级。"""
        from asof_price_metrics import compute_asof_price_metrics
        from collector import TokenEngineData
        import arbitrator as arb
        import config
        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        config.DRAWDOWN_GATE_V2_ENABLED = True
        try:
            with tempfile.TemporaryDirectory() as td:
                dbp = Path(td) / "src.db"
                c = sqlite3.connect(str(dbp))
                c.execute("CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, pool_address TEXT, scan_time TEXT, price_usd REAL, reserve_usd REAL, volume_24h REAL, vl_ratio REAL)")
                end_dt = datetime(2026, 12, 31, 5, 0, 0)
                for d_ago in (29, 7, 1, 0):
                    ts = (end_dt - timedelta(days=d_ago)).strftime("%Y-%m-%d %H:%M:%S")
                    c.execute("INSERT INTO gecko_market_data VALUES ('bsc','0xst','0xp',?,1.0,200000,50000,0.25)", (ts,))
                c.commit()
                m = compute_asof_price_metrics(c, "bsc", "0xst", "2027-01-01 05:25:28")
                self.assertEqual(m["price_staleness"], "STALE_24H")
                self.assertIsNone(m["ret_24h_asof"])
                t = TokenEngineData(
                    chain="bsc", token_address="0xst", token_symbol="SYMST",
                    master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                    acc_hold_pct=8.0, asof_evaluated=True,
                    ret_24h_asof=m["ret_24h_asof"], rolling_7d_ret_strict=m["rolling_7d_ret_strict"],
                    drawdown_30d_pct=m["drawdown_30d_pct"], price_staleness=m["price_staleness"],
                    price_completeness=m["price_completeness"],
                )
                r = arb.arbitrate(t)
                self.assertEqual(r.meta_verdict, "NEUTRAL")
                self.assertEqual(r.stage, "WATCHLIST")
                self.assertNotEqual(r.lifecycle_status, "ULTRA_ACC")
                self.assertIn("QUOTE_STALE_24H", [a["code"] for a in r.gate_atoms])
                c.close()
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2

    def test_inv16_avail_peak_dd_and_missing_window_cap(self):
        """INV-16: 同池 23.7d -33% 必命中 AVAIL_PEAK_DD_BREACH 拦截；双缺窗必封顶 WATCHLIST。"""
        from collector import TokenEngineData
        import arbitrator as arb
        import config
        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        config.DRAWDOWN_GATE_V2_ENABLED = True
        try:
            t_m = TokenEngineData(
                chain="bsc", token_address="0xm1", token_symbol="SYMM",
                master_signal="DIAMOND", unified_signal="DIAMOND", acc_hold_pct=5.0,
                asof_evaluated=True, ret_24h_asof=-2.0, rolling_7d_ret_strict=-5.0,
                drawdown_30d_pct=None, avail_peak_dd_pct=-33.09, avail_span_days=23.73,
                price_staleness="FRESH", price_completeness="PARTIAL",
            )
            rm = arb.arbitrate(t_m)
            self.assertEqual(rm.lifecycle_status, "DECAY_BREAKDOWN")
            self.assertEqual(rm.meta_verdict, "DIST")
            self.assertIn("AVAIL_PEAK_DD_BREACH", [a["code"] for a in rm.gate_atoms])

            t_aio = TokenEngineData(
                chain="bsc", token_address="0xaio1", token_symbol="SYMAIO",
                master_signal="DIAMOND", unified_signal="DIAMOND", whale_level="HIGH",
                acc_hold_pct=8.0, asof_evaluated=True, ret_24h_asof=None,
                rolling_7d_ret_strict=30.68, drawdown_30d_pct=None,
                avail_peak_dd_pct=-4.01, avail_span_days=24.17,
                price_staleness="FRESH", price_completeness="PARTIAL",
            )
            ra = arb.arbitrate(t_aio)
            self.assertEqual(ra.meta_verdict, "NEUTRAL")
            self.assertEqual(ra.stage, "WATCHLIST")
            self.assertNotEqual(ra.lifecycle_status, "ULTRA_ACC")
            self.assertIn("PENDING_PRICE_EVIDENCE", [a["code"] for a in ra.gate_atoms])
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2

    def test_inv17_cex_short_window_and_cross_chain_no_hard_block(self):
        """INV-17: 12.2h 短窗或跨链同名 XRP(bsc) 绝不单独触发 DECAY_BREAKDOWN 且不写 18-30h。"""
        from collector import TokenEngineData
        import arbitrator as arb
        import config
        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        old_cache = (arb._cex_flow_cache, arb._cex_flow_cache_time, arb._cex_flow_cache_path, arb._cex_flow_status)
        config.DRAWDOWN_GATE_V2_ENABLED = True
        try:
            with tempfile.TemporaryDirectory() as td:
                src_p = Path(td) / "select.db"
                c = sqlite3.connect(str(src_p))
                now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                c.execute("CREATE TABLE cex_flow_snapshots (batch_date TEXT, category TEXT, item_name TEXT, inflow_usd REAL, outflow_usd REAL, net_flow_usd REAL, tx_count INTEGER, ticket_avg_usd REAL, qty_net_flow_usd REAL, valuation_drift_usd REAL, window_min_h REAL, window_max_h REAL, exchange_count INTEGER, flow_basis TEXT)")
                c.execute("INSERT INTO cex_flow_snapshots VALUES (?,'TOKEN','XRP',6000000,400000,5600000,0,0,5590000,10000,12.15,12.68,4,'QTY_DELTA_MIDPRICE')", (now_s,))
                c.commit()
                c.close()
                arb._cex_flow_cache = None
                old_env = os.environ.get("SRC_DB_PATH")
                os.environ["SRC_DB_PATH"] = str(src_p)
                try:
                    t = TokenEngineData(
                        chain="bsc", token_address="0xxrp", token_symbol="XRP",
                        master_signal="RED", asof_evaluated=True,
                        ret_24h_asof=0.59, rolling_7d_ret_strict=-3.93, drawdown_30d_pct=-20.39,
                        price_staleness="FRESH", price_completeness="COMPLETE", acc_hold_pct=5.0,
                    )
                    r = arb.arbitrate(t)
                    self.assertNotEqual(r.lifecycle_status, "DECAY_BREAKDOWN")
                    self.assertEqual(r.cex_flow_status, "NEUTRAL")
                    self.assertEqual(r.cex_mapping_status, "UNVERIFIED_CROSS_CHAIN")
                    for a in r.gate_atoms:
                        if "CEX_" in a.get("code", ""):
                            self.assertNotEqual(a.get("window"), "18-30h")
                            self.assertEqual(a.get("window"), "12.2-12.7h")
                finally:
                    if old_env is None:
                        os.environ.pop("SRC_DB_PATH", None)
                    else:
                        os.environ["SRC_DB_PATH"] = old_env
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2
            arb._cex_flow_cache, arb._cex_flow_cache_time, arb._cex_flow_cache_path, arb._cex_flow_status = old_cache

    def test_inv18_cex_qty_vs_val_drift_honest_display(self):
        """INV-18: qty=+245K, drift=+810K (total=+1.06M) 绝不在展示列印出 充值抛压。"""
        from collector import TokenEngineData
        import arbitrator as arb
        import config
        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        old_cache = (arb._cex_flow_cache, arb._cex_flow_cache_time, arb._cex_flow_cache_path, arb._cex_flow_status)
        config.DRAWDOWN_GATE_V2_ENABLED = True
        try:
            with tempfile.TemporaryDirectory() as td:
                src_p = Path(td) / "select.db"
                c = sqlite3.connect(str(src_p))
                now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                c.execute("CREATE TABLE cex_flow_snapshots (batch_date TEXT, category TEXT, item_name TEXT, inflow_usd REAL, outflow_usd REAL, net_flow_usd REAL, tx_count INTEGER, ticket_avg_usd REAL, qty_net_flow_usd REAL, valuation_drift_usd REAL, window_min_h REAL, window_max_h REAL, exchange_count INTEGER, flow_basis TEXT)")
                c.execute("INSERT INTO cex_flow_snapshots VALUES (?,'TOKEN','SYMQV',1056058,0,1056058,0,0,245630,810428,23.1,23.7,3,'QTY_DELTA_MIDPRICE')", (now_s,))
                c.commit()
                c.close()
                arb._cex_flow_cache = None
                old_env = os.environ.get("SRC_DB_PATH")
                os.environ["SRC_DB_PATH"] = str(src_p)
                try:
                    t = TokenEngineData(chain="bsc", token_address="0xqv", token_symbol="SYMQV", master_signal="RED")
                    r = arb.arbitrate(t)
                    self.assertEqual(r.cex_flow_status, "NEUTRAL")
                    self.assertIn("币量流 +$245.6K", r.cex_flow_disp)
                    self.assertIn("估值漂移 +$810.4K", r.cex_flow_disp)
                    self.assertNotIn("充值抛压", r.cex_flow_disp)
                finally:
                    if old_env is None:
                        os.environ.pop("SRC_DB_PATH", None)
                    else:
                        os.environ["SRC_DB_PATH"] = old_env
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2
            arb._cex_flow_cache, arb._cex_flow_cache_time, arb._cex_flow_cache_path, arb._cex_flow_status = old_cache

    def test_inv19_markdown_escape_pipe_preserves_8_cols(self):
        """INV-19: 单元格含裸 | 必须被 escape_md_cell 安全替换，保持严格 8 列（9 个分隔符）。"""
        import report_generator as rg
        from arbitrator import MetaResult
        self.assertEqual(rg.escape_md_cell("a|b|c\nd"), "a·b·c d")
        r = MetaResult(
            chain="eth", token_address="0xpipe", token_symbol="SYMP",
            meta_score=-2.4, calibrated_score=0.0, meta_verdict="DIST",
            confidence_tier="DENIED", lifecycle_status="DENIED",
            cex_flow_desc="+6K (币量流|SYMBOL_AGG_UNMAPPED|反向)",
            dump_reasons="原因A|原因B",
        )
        md = rg.generate_report([], [r], 1, "2027-01-01 05:25:28", all_arbitrated=[r], write_files=False)
        in_s1 = False
        found_s1 = False
        for ln in md.splitlines():
            if "第一屏：全局红绿灯" in ln:
                in_s1 = True
                continue
            if in_s1 and ln.startswith("---"):
                in_s1 = False
            if in_s1 and "SYMP [ETH]" in ln and ln.startswith("|"):
                found_s1 = True
                self.assertEqual(ln.replace("\\|", "").count("|"), 9, f"Broken S1 cols: {ln}")
                self.assertNotIn("|SYMBOL_AGG_UNMAPPED|", ln)
        self.assertTrue(found_s1, "SYMP [ETH] missing in S1")

    def test_inv20_single_snap_ahp_and_no_underwater_overheating(self):
        """INV-20: 无正涨幅水下币绝不判 OVERHEATING 且不与 HIGH_DIVERGENCE 叠扣；单快照聚合 acc_hold_pct。"""
        from collector import TokenEngineData
        import arbitrator as arb
        import price_fit_radar as pfr
        import config
        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        config.DRAWDOWN_GATE_V2_ENABLED = True
        try:
            t = TokenEngineData(
                chain="bsc", token_address="0xuw", token_symbol="SYMUNW",
                master_signal="DIAMOND", asof_evaluated=True,
                ret_24h_asof=-0.5, rolling_7d_ret_strict=-2.0, drawdown_30d_pct=-10.0,
                price_now_ret=-53.9, price_staleness="FRESH", price_completeness="COMPLETE",
                series_std=3.13, acc_hold_pct=5.0,
            )
            r = arb.arbitrate(t)
            r.consec_acc = 1
            r.series_std = 3.13
            c = pfr.calculate_fit_calibration(r, t)
            self.assertNotEqual(c.lifecycle_status, "OVERHEATING")
            self.assertEqual(c.lifecycle_status, "HIGH_DIVERGENCE")
            self.assertAlmostEqual(c.fit_delta, -0.92, places=2)
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2

        us_run_src = (ROOT / "unified-scan" / "run.py").read_text(encoding="utf-8")
        self.assertIn("elif latest_holders:", us_run_src)
        self.assertNotIn("acc_hold_pct = 0.0\n    if len(snap_times) >= 2:", us_run_src)

if __name__ == "__main__":
    unittest.main()

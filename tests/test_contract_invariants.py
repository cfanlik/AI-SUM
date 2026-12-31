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
        "asof_price_metrics",
    )
    saved = {k: sys.modules.pop(k) for k in conflict if k in sys.modules}
    added = False
    if MV_DIR not in sys.path:
        sys.path.insert(0, MV_DIR)
        added = True
    return saved, added, conflict


def _restore_mv_modules(saved, added, conflict):
    if added and MV_DIR in sys.path:
        sys.path.remove(MV_DIR)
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
        """INV-4: 未命中 CEX_INFLOW_DUMP 时，dump_reasons 及第一/五屏严禁含 CEX充值/充值抛压/充值套现。"""
        from collector import TokenEngineData
        import arbitrator as arb
        import price_fit_radar as pfr
        import report_generator as rg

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


if __name__ == "__main__":
    unittest.main()

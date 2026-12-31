#!/usr/bin/env python3
"""
test_cex_flow_meta_convergence.py — CEX 资金流拟合与仲裁驾驶舱第一屏 SSOT 收敛纯离线单元测试
全部使用临时 SQLite 夹具，零依赖宿主生产库。
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MV_DIR = str(ROOT / "meta-verdict")


class TestCexFlowMetaConvergence(unittest.TestCase):

    def setUp(self):
        self._conflict = ("config", "collector", "arbitrator", "price_fit_radar", "report_generator", "cex_divergence_analyzer", "asof_price_metrics")
        self._saved = {k: sys.modules.pop(k) for k in self._conflict if k in sys.modules}
        self._old_path = list(sys.path)
        while MV_DIR in sys.path:
            sys.path.remove(MV_DIR)
        sys.path.insert(0, MV_DIR)
        self._old_src = os.environ.get("SRC_DB_PATH")

        self._td = tempfile.TemporaryDirectory()
        self.src_db = str(Path(self._td.name) / "select.db")
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c = sqlite3.connect(self.src_db)
        c.execute("""
            CREATE TABLE cex_flow_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_date TEXT NOT NULL,
                category TEXT NOT NULL,
                item_name TEXT NOT NULL,
                inflow_usd REAL NOT NULL,
                outflow_usd REAL NOT NULL,
                net_flow_usd REAL NOT NULL,
                tx_count INTEGER DEFAULT 0,
                ticket_avg_usd REAL DEFAULT 0,
                flow_basis TEXT DEFAULT 'QTY_DELTA_MIDPRICE'
            )
        """)
        c.execute("INSERT INTO cex_flow_snapshots (batch_date, category, item_name, inflow_usd, outflow_usd, net_flow_usd) VALUES (?,?,?,?,?,?)", (now_s, "MACRO", "USDT", 0.0, 2_000_000.0, -2_000_000.0))
        c.execute("INSERT INTO cex_flow_snapshots (batch_date, category, item_name, inflow_usd, outflow_usd, net_flow_usd) VALUES (?,?,?,?,?,?)", (now_s, "TOKEN", "TKALPHA", 100_000.0, 900_000.0, -800_000.0))
        c.execute("INSERT INTO cex_flow_snapshots (batch_date, category, item_name, inflow_usd, outflow_usd, net_flow_usd) VALUES (?,?,?,?,?,?)", (now_s, "TOKEN", "TKBREAK", 2_500_000.0, 100_000.0, 2_400_000.0))
        c.commit()
        c.close()
        os.environ["SRC_DB_PATH"] = self.src_db

        import arbitrator as arb
        arb._cex_flow_cache = None
        arb._cex_flow_cache_path = None

    def tearDown(self):
        self._td.cleanup()
        if self._old_src is None:
            os.environ.pop("SRC_DB_PATH", None)
        else:
            os.environ["SRC_DB_PATH"] = self._old_src
        sys.path[:] = self._old_path
        for k in self._conflict:
            sys.modules.pop(k, None)
        sys.modules.update(self._saved)

    def test_01_cex_flow_reading_and_macro(self):
        import arbitrator as arb
        token_flows, macro_data, status = arb.load_cex_flow_data(self.src_db)
        self.assertEqual(status, "OK")
        self.assertIn("TKALPHA", token_flows)
        self.assertAlmostEqual(macro_data["stablecoin_tide"], -2_000_000.0, places=2)

    def test_02_ultra_acc_retention(self):
        from collector import TokenEngineData
        import arbitrator as arb
        t = TokenEngineData(
            chain="eth", token_address="0xalpha", token_symbol="TKALPHA",
            master_signal="DIAMOND", opus_verdict="ACCUMULATING", opus_acc_conf=80.0,
            unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="STRONG_ACC",
            price_now_ret=30.0, price_usd=0.25,
        )
        res = arb.arbitrate(t, hop2_pct=0.15)
        self.assertEqual(res.confidence_tier, "L1-Alpha")
        self.assertEqual(res.lifecycle_status, "ULTRA_ACC")
        self.assertEqual(res.fit_action_guide, "现货分批建仓 / 中长线持有")
        self.assertEqual(res.fit_score_delta, 1.10)
        self.assertEqual(res.cex_flow_status, "OUTFLOW_ACC")

    def test_03_overheating_correction(self):
        from collector import TokenEngineData
        import arbitrator as arb
        t = TokenEngineData(
            chain="base", token_address="0xheat", token_symbol="TKHEAT",
            master_signal="DIAMOND", opus_verdict="ACCUMULATING", opus_acc_conf=70.0,
            unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="STRONG_ACC",
            price_now_ret=58.5, price_usd=0.68, series_std=1.5,
        )
        res = arb.arbitrate(t, hop2_pct=0.15)
        self.assertNotEqual(res.confidence_tier, "L1-Alpha")
        self.assertEqual(res.lifecycle_status, "OVERHEATING")
        self.assertEqual(res.fit_action_guide, "现货高位止盈 / 规避追高")
        self.assertEqual(res.fit_score_delta, -0.50)

    def test_04_breakdown_interception_and_atoms(self):
        import config
        from collector import TokenEngineData
        import arbitrator as arb
        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        try:
            # V1 兼容回退断言（保留全部旧断言）
            config.DRAWDOWN_GATE_V2_ENABLED = False
            t_in = TokenEngineData(
                chain="eth", token_address="0xbrk1", token_symbol="TKBREAK",
                master_signal="DIAMOND", opus_verdict="ACCUMULATING", opus_acc_conf=60.0,
                unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="ACC",
                price_now_ret=-35.0, vl_ratio=1.2,
            )
            r_in = arb.arbitrate(t_in, hop2_pct=0.0)
            self.assertEqual(r_in.confidence_tier, "DENIED")
            self.assertEqual(r_in.lifecycle_status, "DECAY_BREAKDOWN")
            self.assertIn("CEX_INFLOW_DUMP", [a["code"] for a in r_in.gate_atoms])

            t_vl = TokenEngineData(
                chain="eth", token_address="0xbrk2", token_symbol="TKVL",
                master_signal="DIAMOND", opus_verdict="ACCUMULATING", opus_acc_conf=60.0,
                unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="ACC",
                price_now_ret=-35.0, vl_ratio=15.0,
            )
            r_vl = arb.arbitrate(t_vl, hop2_pct=0.0)
            self.assertEqual(r_vl.confidence_tier, "DENIED")
            self.assertEqual(r_vl.lifecycle_status, "DECAY_BREAKDOWN")
            self.assertIn("VL_RATIO_HIGH", [a["code"] for a in r_vl.gate_atoms])
            self.assertNotIn("CEX_INFLOW_DUMP", [a["code"] for a in r_vl.gate_atoms])
            self.assertNotIn("CEX充值", r_vl.dump_reasons)

            # V2 正式门禁断言（严格 7d 滚动窗口 + 高换手破位）
            config.DRAWDOWN_GATE_V2_ENABLED = True
            t_in_v2 = TokenEngineData(
                chain="eth", token_address="0xbrk1v2", token_symbol="TKBREAK",
                master_signal="DIAMOND", opus_verdict="ACCUMULATING", opus_acc_conf=60.0,
                unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="ACC",
                rolling_7d_ret_strict=-35.0, vl_ratio=1.2,
            )
            r_in_v2 = arb.arbitrate(t_in_v2, hop2_pct=0.0)
            self.assertEqual(r_in_v2.confidence_tier, "DENIED")
            self.assertEqual(r_in_v2.lifecycle_status, "DECAY_BREAKDOWN")
            self.assertIn("ROLLING_7D_DROP", [a["code"] for a in r_in_v2.gate_atoms])
            self.assertIn("CEX_QTY_INFLOW_PRESSURE", [a["code"] for a in r_in_v2.gate_atoms])

            t_vl_v2 = TokenEngineData(
                chain="eth", token_address="0xbrk2v2", token_symbol="TKVL",
                master_signal="DIAMOND", opus_verdict="ACCUMULATING", opus_acc_conf=60.0,
                unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="ACC",
                rolling_7d_ret_strict=-12.0, vl_ratio=15.0,
            )
            r_vl_v2 = arb.arbitrate(t_vl_v2, hop2_pct=0.0)
            self.assertEqual(r_vl_v2.confidence_tier, "DENIED")
            self.assertEqual(r_vl_v2.lifecycle_status, "DECAY_BREAKDOWN")
            self.assertIn("HIGH_TURNOVER_BREAKDOWN", [a["code"] for a in r_vl_v2.gate_atoms])
            self.assertNotIn("CEX_QTY_INFLOW_PRESSURE", [a["code"] for a in r_vl_v2.gate_atoms])
            self.assertNotIn("CEX充值", r_vl_v2.dump_reasons)
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2

    def test_05_screen1_report_rendering(self):
        import config
        from collector import TokenEngineData
        import arbitrator as arb
        import report_generator as rg
        old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
        try:
            config.DRAWDOWN_GATE_V2_ENABLED = True
            t1 = TokenEngineData(chain="eth", token_address="0xalpha", token_symbol="TKALPHA", master_signal="DIAMOND", opus_verdict="ACCUMULATING", unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="STRONG_ACC", price_now_ret=26.1, rolling_7d_ret_strict=12.0, price_usd=0.1259)
            t2 = TokenEngineData(chain="base", token_address="0xheat", token_symbol="TKHEAT", master_signal="DIAMOND", opus_verdict="ACCUMULATING", unified_signal="DIAMOND", whale_level="HIGH", cb_verdict="STRONG_ACC", price_now_ret=58.5, rolling_7d_ret_strict=45.0, price_usd=0.6851, series_std=1.5)
            t3 = TokenEngineData(chain="eth", token_address="0xbrk", token_symbol="TKBRK", master_signal="RED", price_now_ret=-25.0, rolling_7d_ret_strict=-25.0, vl_ratio=18.0)
            r1, r2, r3 = arb.arbitrate(t1), arb.arbitrate(t2), arb.arbitrate(t3)
            md = rg.generate_report([r1, r2], [r3], 3, "2026-12-30 12:00:00", all_arbitrated=[r1, r2, r3], write_files=False)
            self.assertIn("ULTRA_ACC", r1.lifecycle_status)
            self.assertIn("OVERHEATING", r2.lifecycle_status)
            self.assertIn("DECAY_BREAKDOWN", r3.lifecycle_status)
            self.assertIn("命中原子条件", md)
        finally:
            config.DRAWDOWN_GATE_V2_ENABLED = old_v2


if __name__ == "__main__":
    unittest.main()

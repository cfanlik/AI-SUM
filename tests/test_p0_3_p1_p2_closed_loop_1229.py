"""P0-3 行情回退物理键与字段适配、shadow_cost 隔离零改双轨评分、P1-1/P1-2/P2-1 闭环单元测试."""
import importlib.util
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from signal_validation import monitor_feedback_loop as mfl


def _load_mv_module(name: str, rel_path: str):
    mv_dir = str(ROOT / "meta-verdict")
    saved_cfg = sys.modules.get("config")
    added = False
    if mv_dir not in sys.path:
        sys.path.insert(0, mv_dir)
        added = True
    try:
        spec = importlib.util.spec_from_file_location(name, str(ROOT / rel_path))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if added and mv_dir in sys.path:
            sys.path.remove(mv_dir)
        if saved_cfg is not None:
            sys.modules["config"] = saved_cfg
        elif "config" in sys.modules:
            del sys.modules["config"]


class TestP03P1P2AiSumClosedLoop1229(unittest.TestCase):
    def test_01_history_report_physical_key_field_mapping_and_missing_semantics(self):
        hr = _load_mv_module("hr_p03_test", "meta-verdict/history_report.py")
        with tempfile.TemporaryDirectory() as td:
            src_db = Path(td) / "select.db"
            sum_db = Path(td) / "select-sum.db"

            sc = sqlite3.connect(str(src_db))
            sc.execute("CREATE TABLE token_names (chain TEXT, token_address TEXT, symbol TEXT)")
            sc.execute("INSERT INTO token_names VALUES ('bsc', '0xprl001', 'PRL')")
            sc.execute("INSERT INTO token_names VALUES ('bsc', '0xmiss02', 'MISS')")
            sc.execute("CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, reserve_usd REAL, volume_24h REAL, buy_tx_pct REAL, scan_time TEXT)")
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # 毒化假巨池应被过滤，真实 Infinity 池 ($281k) 应命中并映射到 volume_24h / reserve_usd
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xprl001', 90000000.0, 100.0, 50.0, ?)", (now_s,))
            sc.execute("INSERT INTO gecko_market_data VALUES ('bsc', '0xprl001', 281021.78, 95432.10, 54.2, ?)", (now_s,))
            sc.commit()
            sc.close()

            sumc = sqlite3.connect(str(sum_db))
            sumc.row_factory = sqlite3.Row
            sumc.execute("""
                CREATE TABLE token_history (
                    computed_date TEXT, token_address TEXT, token_symbol TEXT, signal_first_seen TEXT,
                    signal_level TEXT, entry_price REAL, price_7d_ret REAL, price_14d_ret REAL, price_now_ret REAL,
                    retention_7d REAL, retention_14d REAL, whale_entered INTEGER, whale_exited INTEGER,
                    top10_pct REAL, top10_delta REAL, acc_count INTEGER, acc_delta INTEGER,
                    score_slope REAL, score_sigma REAL, consec_acc INTEGER,
                    chain TEXT,
                    UNIQUE(computed_date, token_address)
                )
            """)
            sumc.execute("CREATE TABLE meta_snapshots (scan_time TEXT, token_symbol TEXT, token_address TEXT, chain TEXT, meta_verdict TEXT)")

            old_src = hr.SRC_DB
            hr.SRC_DB = str(src_db)
            try:
                hr.save_token_history(
                    sumc,
                    bt_data=[
                        {"addr": "0xprl001", "symbol": "PRL", "chain": "bsc", "entry": 0.1, "signal": "NONE"},
                        {"addr": "0xmiss02", "symbol": "MISS", "chain": "bsc", "entry": 0.2, "signal": "NONE"},
                    ],
                    mig_data=[],
                    ts_data=[],
                    liq_data=[],
                )
            finally:
                hr.SRC_DB = old_src

            rows = {r["token_address"]: dict(r) for r in sumc.execute("SELECT * FROM token_history").fetchall()}
            sumc.close()

            self.assertAlmostEqual(rows["0xprl001"]["volume_24h"], 95432.10, places=2)
            self.assertAlmostEqual(rows["0xprl001"]["reserve_usd"], 281021.78, places=2)
            self.assertEqual(rows["0xprl001"]["liq_status"], "OK")
            self.assertEqual(rows["0xprl001"]["liq_source"], "gecko_market_data_fallback")
            # 缺失行情不得伪造填 0
            self.assertIsNone(rows["0xmiss02"]["volume_24h"])
            self.assertIsNone(rows["0xmiss02"]["reserve_usd"])
            self.assertEqual(rows["0xmiss02"]["liq_status"], "MISSING_MARKET_DATA")

    def test_02_shadow_cost_does_not_alter_cb_score_meta_score_or_chain_flow_score(self):
        col = _load_mv_module("col_p03_test", "meta-verdict/collector.py")
        arb = _load_mv_module("arb_p03_test", "meta-verdict/arbitrator.py")
        t1 = col.TokenEngineData(chain="bsc", token_address="0x1", token_symbol="TEST", master_signal="RED", opus_verdict="ACC")
        t2 = col.TokenEngineData(
            chain="bsc", token_address="0x1", token_symbol="TEST", master_signal="RED", opus_verdict="ACC",
            shadow_cost_weighted_est=0.5, shadow_cost_sample_n=12, shadow_cost_supply_cov_pct=5.2, shadow_cost_status="OK_SHADOW",
        )
        r1 = arb.arbitrate(t1)
        r2 = arb.arbitrate(t2)
        self.assertEqual(r1.cb_score, 0.0)
        self.assertEqual(r2.cb_score, 0.0)
        self.assertEqual(r1.meta_score, r2.meta_score)
        self.assertEqual(r1.engine_hits, r2.engine_hits)
        self.assertEqual(r1.chain_flow_score, r2.chain_flow_score)

    def test_03_whaleradar_overlay_ro_reader_and_holder_structure_atomic_write(self):
        with tempfile.TemporaryDirectory() as td:
            wdb = Path(td) / "whaleradar.db"
            wc = sqlite3.connect(str(wdb))
            wc.execute("""
                CREATE TABLE realtime_signal_overlay (
                    chain TEXT, token_address TEXT, event_id TEXT, overlay_tag TEXT,
                    direction TEXT, status TEXT, updated_at_ms INTEGER, expires_at_ms INTEGER,
                    updated_at TEXT, expires_at TEXT
                )
            """)
            now_ms = int(time.time() * 1000)
            wc.execute("INSERT INTO realtime_signal_overlay VALUES ('BSC','0xAAA','e1','RT_DUMP_OBS','BEARISH','ACTIVE',?,?,?,?)", (now_ms - 5000, now_ms + 3600_000, "t1", "t2"))
            wc.execute("INSERT INTO realtime_signal_overlay VALUES ('bsc','0xbbb','e2','RT_DUMP_OBS','BEARISH','ACTIVE',?,?,?,?)", (now_ms - 90_000_000, now_ms - 1000, "t0", "t0"))
            wc.commit()
            wc.close()

            ov = mfl.load_whaleradar_overlay_map(str(wdb), now_ms=now_ms)
            self.assertEqual(ov["status"], "OK")
            self.assertEqual(ov["active_count"], 1)
            self.assertEqual(ov["expired_count"], 1)
            self.assertTrue(ov["by_key"][("bsc", "0xaaa")]["active"])
            self.assertTrue(ov["by_key"][("bsc", "0xbbb")]["expired"])

            sdb = Path(td) / "sum.db"
            sc = sqlite3.connect(str(sdb))
            n = mfl.upsert_holder_structure_atomic(sc, [{
                "snap_date": "2026-12-29", "chain": "BSC", "token_address": "0xAAA", "token_symbol": "AAA",
                "top10_clean_pct": 42.1, "mid11_60_clean_pct": 18.2, "verified_cex_pct": 12.0,
                "dex_pool_pct": 4.5, "active_float_scen_a_pct": 31.0, "active_float_scen_b_pct": 45.0,
                "float_status": "OK", "l1_shadow_bucket": "L1_ACC_CANDIDATE",
            }])
            self.assertEqual(n, 1)
            self.assertEqual(sc.execute("SELECT COUNT(*) FROM holder_structure_daily").fetchone()[0], 1)
            self.assertEqual(sc.execute("SELECT signal_mode FROM holder_structure_latest WHERE chain='bsc' AND token_address='0xaaa'").fetchone()[0], "OBSERVATION_ONLY")
            sc.close()

    def test_04_execution_feedback_isolated_db_pm_split_and_cross_batch_visibility(self):
        with tempfile.TemporaryDirectory() as td:
            # 物理禁止写向 signal-validation.db
            with self.assertRaises(ValueError):
                mfl.sync_execution_feedback_from_autojob("/tmp/a.db", "/tmp/signal-validation.db")

            adb = Path(td) / "auto.db"
            ac = sqlite3.connect(str(adb))
            ac.execute("""
                CREATE TABLE short_trades (
                    id INTEGER PRIMARY KEY, environment TEXT, account_id INTEGER,
                    paper_mode INTEGER, shadow_mode INTEGER, side TEXT, status TEXT,
                    pnl REAL, realized_pnl REAL, closed_at TEXT
                )
            """)
            ac.execute("""
                CREATE TABLE monitor_internal_signals (
                    id INTEGER PRIMARY KEY, signal_type TEXT, source_tag TEXT, symbol TEXT,
                    token TEXT, chain TEXT, matched_strategy TEXT, decision TEXT,
                    reject_reason TEXT, trade_id INTEGER, raw_json TEXT, created_at TEXT
                )
            """)
            now_iso = datetime.now(mfl.TZ_CST).isoformat()
            ac.execute("INSERT INTO short_trades VALUES (1,'demo',14,0,0,'Sell','CLOSED',-10.0,-10.0,?)", (now_iso,))
            ac.execute("INSERT INTO short_trades VALUES (2,'demo',14,1,0,'Sell','CLOSED',90.0,90.0,?)", (now_iso,))
            ac.execute("INSERT INTO monitor_internal_signals VALUES (10,'WHALE_CHAIN_FLOW','job_linked','FOOUSDT','FOO','bsc','S1','EXECUTED_FILLED','',1,'{\"address\":\"0x1\"}',?)", (now_iso,))
            ac.execute("INSERT INTO monitor_internal_signals VALUES (11,'WHALE_CHAIN_FLOW','job_linked','FOOUSDT','FOO','bsc','S1','EXECUTED_PAPER','',2,'{\"address\":\"0x1\"}',?)", (now_iso,))
            ac.execute("INSERT INTO monitor_internal_signals VALUES (12,'MOVER_WATCHLIST_SNAPSHOT','monitor_60s_sync','BARUSDT','BAR','bsc','','NO_MATCH','',NULL,'{}',?)", (now_iso,))
            ac.commit()
            ac.close()

            fdb = Path(td) / "execution-feedback.db"
            res = mfl.sync_execution_feedback_from_autojob(str(adb), str(fdb), days=7)
            self.assertTrue(res["ok"])
            self.assertEqual(res["upserted_rows"], 3)

            # 当批 (as_of < batch_visible_after) 不可见，防自回流
            same_batch = mfl.query_source_health_proposals(str(fdb), as_of_iso=(datetime.now(mfl.TZ_CST) - timedelta(seconds=5)).isoformat())
            self.assertEqual(len(same_batch["buckets"]), 0)

            # 下一批可见且 pm=0 与 pm=1 硬拆表
            next_batch = mfl.query_source_health_proposals(str(fdb), as_of_iso=(datetime.now(mfl.TZ_CST) + timedelta(seconds=5)).isoformat())
            pm0 = [b for b in next_batch["buckets"] if b["paper_mode"] == 0 and b["closed_cnt"] > 0]
            pm1 = [b for b in next_batch["buckets"] if b["paper_mode"] == 1 and b["closed_cnt"] > 0]
            self.assertEqual(pm0[0]["closed_pnl_usd"], -10.0)
            self.assertEqual(pm1[0]["closed_pnl_usd"], 90.0)


if __name__ == "__main__":
    unittest.main()

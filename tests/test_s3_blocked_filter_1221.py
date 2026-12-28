import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_mod(name: str, rel_path: str):
    parent = str((ROOT / rel_path).parent)
    added = False
    if parent not in sys.path:
        sys.path.insert(0, parent)
        added = True
    try:
        spec = importlib.util.spec_from_file_location(name, str(ROOT / rel_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if added and parent in sys.path:
            sys.path.remove(parent)


def _init_src_db(path: str, with_gate_col: bool = True):
    conn = sqlite3.connect(path)
    gate_col = ", gecko_gate_reason TEXT" if with_gate_col else ""
    conn.execute(f"""
        CREATE TABLE bubblemap_holders (
            chain TEXT, token_address TEXT, snapshot_time TEXT,
            wallet_address TEXT, rank INTEGER, hold_percentage REAL,
            hold_amount REAL, acc_score REAL, is_accumulating INTEGER,
            is_cex INTEGER, is_dex INTEGER, is_contract INTEGER, is_supernode INTEGER,
            buy_cnt INTEGER, sell_cnt INTEGER, buy_amt_usd REAL, sell_amt_usd REAL,
            net_inflow REAL, dex_ratio REAL, dex_ratio_hop2 REAL, entity_id TEXT,
            recent_48h_in REAL, recent_48h_out REAL, surge_ratio REAL,
            gmgn_avg_price REAL, first_activity_date TEXT{gate_col}
        )
    """)
    snaps = [
        ("2026-12-17 03:00:00", 1, 50.0, 10.0, "ok"),
        ("2026-12-18 03:00:00", 1, 50.0, 10.0, "ok"),
        ("2026-12-19 03:00:00", 0, 0.0, 0.0, "s3_blocked=1,http_429"),
        ("2026-12-20 03:00:00", 1, 50.0, 10.0, "flow_src=onchain_full_diff"),
    ]
    for ts, acc, score, pct, reason in snaps:
        if with_gate_col:
            conn.execute(
                "INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("bsc", "0xabc", ts, "0xw1", 1, pct, 100.0, score, acc, 0, 0, 0, 0, 1, 0, 10.0, 0.0, 10.0, 0.8, 0.7, "e1", 0, 0, 0, 1.0, "2026-12-16 00:00:00", reason),
            )
        else:
            conn.execute(
                "INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("bsc", "0xabc", ts, "0xw1", 1, pct, 100.0, score, acc, 0, 0, 0, 0, 1, 0, 10.0, 0.0, 10.0, 0.8, 0.7, "e1", 0, 0, 0, 1.0, "2026-12-16 00:00:00"),
            )
    conn.commit()
    conn.close()


class TestS3BlockedFilter1221(unittest.TestCase):
    def test_loaders_filter_s3_blocked_and_keep_valid(self):
        with tempfile.TemporaryDirectory() as td:
            src_db = str(Path(td) / "select.db")
            _init_src_db(src_db, with_gate_col=True)
            conn = sqlite3.connect(str(Path(td) / "sum.db"))
            conn.row_factory = sqlite3.Row
            conn.execute(f"ATTACH DATABASE '{src_db}' AS src_db")

            opus_loader = _load_mod("opus_db_loader_t", "opus-scan/db_loader.py")
            series = opus_loader.load_snapshot_stats_series(conn, "bsc", "0xabc", limit=10)
            self.assertEqual([r["snapshot_time"] for r in series], [
                "2026-12-17 03:00:00", "2026-12-18 03:00:00", "2026-12-20 03:00:00"
            ])
            self.assertEqual(opus_loader.load_top_holders(conn, "bsc", "0xabc", "2026-12-19 03:00:00"), [])

            uni_loader = _load_mod("uni_db_loader_t", "unified-scan/db_loader.py")
            times = uni_loader.load_snapshot_times(conn, "bsc", "0xabc")
            self.assertNotIn("2026-12-19 03:00:00", times)
            self.assertEqual(len(times), 3)
            self.assertEqual(uni_loader.load_snapshot_holders(conn, "bsc", "0xabc", "2026-12-19 03:00:00"), [])
            self.assertNotIn("2026-12-19 03:00:00", [x[0] for x in uni_loader.load_acc_hold_history(conn, "bsc", "0xabc")])

            mst_loader = _load_mod("mst_db_loader_t", "master-scan/db_loader.py")
            self.assertNotIn("2026-12-19 03:00:00", mst_loader.load_snapshot_times(conn, "bsc", "0xabc"))
            self.assertEqual(mst_loader.load_snapshot_detail(conn, "bsc", "0xabc", "2026-12-19 03:00:00"), [])
            self.assertNotIn("2026-12-19 03:00:00", [x[0] for x in mst_loader.load_acc_hold_history(conn, "bsc", "0xabc")])

            hr = _load_mod("hr_t", "meta-verdict/history_report.py")
            src_conn = sqlite3.connect(src_db)
            src_conn.row_factory = sqlite3.Row
            dt = hr.load_double_track_metrics(src_conn, ["0xabc"])
            self.assertIn("0xabc", dt)
            self.assertEqual(dt["0xabc"]["concentration"], 100.0)
            self.assertEqual(dt["0xabc"]["micro_score"], 50.0)
            src_conn.close()
            conn.close()

    def test_legacy_schema_without_gecko_gate_reason_column(self):
        with tempfile.TemporaryDirectory() as td:
            src_db = str(Path(td) / "legacy.db")
            _init_src_db(src_db, with_gate_col=False)
            conn = sqlite3.connect(str(Path(td) / "sum.db"))
            conn.row_factory = sqlite3.Row
            conn.execute(f"ATTACH DATABASE '{src_db}' AS src_db")

            opus_loader = _load_mod("opus_db_loader_l", "opus-scan/db_loader.py")
            series = opus_loader.load_snapshot_stats_series(conn, "bsc", "0xabc", limit=10)
            self.assertEqual(len(series), 4)

            hr = _load_mod("hr_l", "meta-verdict/history_report.py")
            src_conn = sqlite3.connect(src_db)
            src_conn.row_factory = sqlite3.Row
            self.assertEqual(hr._hr_s3_valid_clause(src_conn), "")
            src_conn.close()
            conn.close()


if __name__ == "__main__":
    unittest.main()

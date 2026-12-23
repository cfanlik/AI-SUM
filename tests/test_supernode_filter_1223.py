"""验证 AI-SUM 第七屏与 hop2_tracking 动态排除 is_supernode=1 且兼容无列旧库。"""
import importlib.util
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MV_DIR = str(ROOT / "meta-verdict")
if MV_DIR not in sys.path:
    sys.path.insert(0, MV_DIR)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hws = _load("hop2_whale_scanner_1223", ROOT / "meta-verdict" / "hop2_whale_scanner.py")


class TestSupernodeExclusion(unittest.TestCase):
    def _make_db(self, with_supernode: bool):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        sn_col = ", is_supernode INTEGER DEFAULT 0" if with_supernode else ""
        conn.execute(f"""
            CREATE TABLE bubblemap_holders (
                chain TEXT, token_address TEXT, snapshot_time TEXT,
                rank INTEGER, wallet_address TEXT, hold_amount REAL,
                hold_percentage REAL, buy_amt_usd REAL,
                dex_ratio REAL, dex_ratio_hop2 REAL,
                acc_score REAL, is_accumulating INTEGER,
                is_cex INTEGER DEFAULT 0, is_contract INTEGER DEFAULT 0{sn_col}
            )
        """)
        conn.execute("CREATE TABLE gecko_market_data (token_address TEXT, price_usd REAL, scan_time TEXT)")
        conn.execute("INSERT INTO gecko_market_data VALUES ('0xt1', 1.0, '2026-12-23 03:00:00')")
        if with_supernode:
            conn.executemany(
                "INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    ("bsc", "0xt1", "2026-12-23 03:00:00", 1, "0xsn", 50000.0, 5.0, 0.0, 0.0, 0.9, 0.0, 0, 0, 0, 1),
                    ("bsc", "0xt1", "2026-12-23 03:00:00", 2, "0xreal", 20000.0, 2.0, 0.0, 0.0, 0.8, 10.0, 1, 0, 0, 0),
                ],
            )
        else:
            conn.executemany(
                "INSERT INTO bubblemap_holders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    ("bsc", "0xt1", "2026-12-23 03:00:00", 1, "0xreal", 20000.0, 2.0, 0.0, 0.0, 0.8, 10.0, 1, 0, 0),
                ],
            )
        conn.commit()
        return conn

    def test_whale_scanner_excludes_supernode_when_col_exists(self):
        c = self._make_db(with_supernode=True)
        res = hws.scan_hop2_whales(c, [{"chain": "bsc", "token_address": "0xt1", "token_symbol": "T1"}], min_usd=10000.0)
        entry = res["bsc_0xt1"]
        self.assertEqual(entry["whales_count"], 1)
        self.assertEqual([w["address"] for w in entry["whales"]], ["0xreal"])
        c.close()

    def test_whale_scanner_compatible_without_supernode_col(self):
        c = self._make_db(with_supernode=False)
        res = hws.scan_hop2_whales(c, [{"chain": "bsc", "token_address": "0xt1", "token_symbol": "T1"}], min_usd=10000.0)
        self.assertEqual(res["bsc_0xt1"]["whales_count"], 1)
        c.close()

    def test_collector_hop2_sql_contains_is_supernode(self):
        txt = (ROOT / "meta-verdict" / "collector.py").read_text(encoding="utf-8")
        self.assertIn('("is_cex", "is_contract", "is_supernode")', txt)


if __name__ == "__main__":
    unittest.main()

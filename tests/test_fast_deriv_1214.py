import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestFastDeriv1214(unittest.TestCase):
    def test_fast_deriv_isolated_db(self):
        with tempfile.TemporaryDirectory() as td:
            sum_db = os.path.join(td, "sum.db")
            src_db = os.path.join(td, "select.db")
            c_src = sqlite3.connect(src_db)
            c_src.execute(
                "CREATE TABLE token_names (chain TEXT, token_address TEXT, symbol TEXT, market_cap_usd REAL)"
            )
            c_src.execute(
                "CREATE TABLE alpha_tokens_daily (snapshot_date TEXT, chain TEXT, contract_address TEXT, token_symbol TEXT, cex_futures INTEGER)"
            )
            c_src.execute(
                "CREATE TABLE futures_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, scan_time TEXT, symbol TEXT, token_address TEXT, exchange TEXT, oi_value_usd REAL, oi_change_24h REAL, mark_price REAL, is_partial INTEGER DEFAULT 0)"
            )
            c_src.execute(
                "CREATE TABLE multi_cex_futures_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, scan_time TEXT, symbol TEXT, token_address TEXT, total_oi_usd REAL, oi_change_24h REAL, oi_change_48h REAL, mark_price REAL, primary_exchange TEXT, is_partial INTEGER DEFAULT 0)"
            )
            c_src.execute(
                "CREATE TABLE gecko_market_data (chain TEXT, token_address TEXT, scan_time TEXT, price_usd REAL, market_cap_usd REAL, fdv_usd REAL, reserve_usd REAL)"
            )
            c_src.execute(
                "CREATE TABLE bubblemap_holders (id INTEGER PRIMARY KEY AUTOINCREMENT, chain TEXT, token_address TEXT, snapshot_time TEXT, holder_address TEXT, hold_percentage REAL, rank INTEGER)"
            )
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            today_s = now_s[:10]
            addr = "0x1111111111111111111111111111111111111111"
            c_src.execute("INSERT INTO token_names VALUES ('bsc', ?, 'ALPHAT', 20000000.0)", (addr,))
            c_src.execute("INSERT INTO alpha_tokens_daily VALUES (?, 'bsc', ?, 'ALPHAT', 1)", (today_s, addr))
            c_src.execute(
                "INSERT INTO futures_snapshots (scan_time, symbol, token_address, exchange, oi_value_usd, oi_change_24h, mark_price, is_partial) VALUES (?, 'ALPHATUSDT', ?, 'BINANCE', 9000000.0, 0.12, 1.5, 0)",
                (now_s, addr),
            )
            c_src.execute(
                "INSERT INTO multi_cex_futures_snapshots (scan_time, symbol, token_address, total_oi_usd, oi_change_24h, oi_change_48h, mark_price, primary_exchange, is_partial) VALUES (?, 'ALPHATUSDT', ?, 9000000.0, 0.12, 0.25, 1.5, 'BINANCE', 0)",
                (now_s, addr),
            )
            c_src.execute(
                "INSERT INTO gecko_market_data VALUES ('bsc', ?, ?, 1.5, 20000000.0, 25000000.0, 500000.0)",
                (addr, now_s),
            )
            c_src.execute(
                "INSERT INTO bubblemap_holders (chain, token_address, snapshot_time, holder_address, hold_percentage, rank) VALUES ('bsc', ?, ?, '0xholder1', 85.0, 1)",
                (addr, now_s),
            )
            c_src.commit()
            c_src.close()

            env = os.environ.copy()
            env["SUM_DB_PATH"] = sum_db
            env["SRC_DB_PATH"] = src_db
            res = subprocess.run(
                [sys.executable, "run_pipeline.py", "--fast-deriv", "--source", "unit-test"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
            c_sum = sqlite3.connect(sum_db)
            cnt = c_sum.execute("SELECT COUNT(*) FROM alpha_oi_daily_tracking").fetchone()[0]
            c_sum.close()
            self.assertGreaterEqual(cnt, 1)


if __name__ == "__main__":
    unittest.main()

import importlib.util
import sqlite3
import unittest
from pathlib import Path

_PD_PATH = Path(__file__).resolve().parent.parent / "meta-verdict" / "pump_detector.py"
_SPEC = importlib.util.spec_from_file_location("pump_detector_p0_test", str(_PD_PATH))
pump_detector = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pump_detector)


def _create_mock_src():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE gecko_market_data (
            chain TEXT, token_address TEXT, scan_time TEXT, pool_address TEXT, dex_id TEXT,
            reserve_usd REAL, volume_24h REAL, volume_6h REAL, volume_1h REAL,
            buys_24h INTEGER, sells_24h INTEGER, buyers_24h INTEGER, sellers_24h INTEGER,
            price_usd REAL, price_change_24h REAL, fdv_usd REAL, market_cap_usd REAL,
            vl_ratio REAL, mcap_liq_ratio REAL, buy_tx_pct REAL
        );
        CREATE TABLE bubblemap_holders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chain TEXT, token_address TEXT, snapshot_time TEXT, rank INTEGER,
            wallet_address TEXT, hold_amount REAL, hold_percentage REAL,
            buy_amt_usd REAL, sell_amt_usd REAL, buy_cnt INTEGER, sell_cnt INTEGER,
            net_inflow REAL, is_cex INTEGER, is_dex INTEGER, is_contract INTEGER, is_supernode INTEGER,
            entity_id TEXT, address_label TEXT, inbound_addresses INTEGER, outbound_addresses INTEGER,
            acc_score REAL, acc_signals TEXT, is_accumulating INTEGER, address_tags TEXT,
            control_level TEXT, associated_addresses INTEGER, associated_ratio REAL,
            gmgn_avg_price REAL, gmgn_buy_amount REAL, gmgn_buy_cost_usd REAL
        );
        CREATE INDEX idx_bm_token_time ON bubblemap_holders(token_address, snapshot_time DESC);
        CREATE TABLE futures_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time TEXT, symbol TEXT, token_address TEXT,
            oi_value_usd REAL, oi_change_24h REAL, funding_rate REAL, long_short_ratio REAL
        );
        CREATE INDEX idx_ft_time ON futures_snapshots(scan_time);
        CREATE TABLE pool_volatility_snapshots (
        token_address TEXT,
        scan_time TEXT,
        lp_chg_8h REAL,
        lp_chg_24h REAL,
        lp_chg_48h REAL,
        lp_chg_72h REAL,
        add_ratio_24h REAL,
        whale_share_24h REAL,
        a5_triggered INTEGER,
        s5_triggered INTEGER,
        reason TEXT,
        PRIMARY KEY(token_address, scan_time)
    );
    """)
    return conn


def _create_mock_sum():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE meta_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scan_time TEXT, chain TEXT,
            token_address TEXT, token_symbol TEXT, meta_score REAL, meta_verdict TEXT
        );
        CREATE TABLE token_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, computed_date TEXT, chain TEXT,
            token_address TEXT, token_symbol TEXT, signal_first_seen TEXT,
            signal_level TEXT, entry_price REAL, retention_7d REAL, retention_14d REAL
        );
    """)
    return conn


class TestPumpDetectorIndexP0(unittest.TestCase):
    def test_normalize_query_address(self):
        self.assertEqual(
            pump_detector._normalize_query_address("0xAbCdEf123456"),
            "0xabcdef123456",
        )
        sol = "74SBV4zDXxTRgv1pEMoECskKBkZHc2yGPnc7GYVepump"
        self.assertEqual(pump_detector._normalize_query_address(sol), sol)

    def test_eqp_uses_bm_token_time_index_no_scan(self):
        src = _create_mock_src()
        q1 = [tuple(r) for r in src.execute(
            "EXPLAIN QUERY PLAN SELECT DISTINCT snapshot_time FROM bubblemap_holders WHERE token_address = ? AND snapshot_time <= ? ORDER BY snapshot_time DESC LIMIT 4",
            ("0xabc", "2026-12-24 12:00:00"),
        ).fetchall()]
        q2 = [tuple(r) for r in src.execute(
            "EXPLAIN QUERY PLAN SELECT AVG(CASE WHEN is_accumulating=1 THEN acc_score END) as avg_score FROM bubblemap_holders WHERE token_address = ? AND snapshot_time IN (?,?) GROUP BY snapshot_time ORDER BY snapshot_time DESC",
            ("0xabc", "2026-12-24 12:00:00", "2026-12-24 10:00:00"),
        ).fetchall()]
        txt1 = " ".join(str(x) for x in q1)
        txt2 = " ".join(str(x) for x in q2)
        self.assertIn("idx_bm_token_time", txt1)
        self.assertNotIn("SCAN bubblemap_holders", txt1)
        self.assertIn("idx_bm_token_time", txt2)
        self.assertNotIn("SCAN bubblemap_holders", txt2)

    def test_evm_mixed_case_solana_case_and_no_lookahead(self):
        src = _create_mock_src()
        sumdb = _create_mock_sum()
        evm_low = "0xabcdef0000000000000000000000000000000001"
        evm_mix = "0xAbCdEf0000000000000000000000000000000001"
        sol_addr = "74SBV4zDXxTRgv1pEMoECskKBkZHc2yGPnc7GYVepump"
        scan_t = "2026-12-24 12:00:00"

        for ts, oi, fr in [
            ("2026-12-24 08:00:00", 100.0, -0.001),
            ("2026-12-24 10:00:00", 150.0, -0.001),
            ("2026-12-24 12:00:00", 200.0, -0.002),
            ("2026-12-24 14:00:00", 10.0, 0.05),
        ]:
            src.execute(
                "INSERT INTO futures_snapshots (scan_time, symbol, token_address, oi_value_usd, oi_change_24h, funding_rate, long_short_ratio) VALUES (?,?,?,?,?,?,?)",
                (ts, "EVMX", evm_low, oi, 5.0, fr, 1.0),
            )
        for ts, sc in [
            ("2026-12-24 08:00:00", 40.0),
            ("2026-12-24 10:00:00", 60.0),
            ("2026-12-24 12:00:00", 80.0),
            ("2026-12-24 14:00:00", 1.0),
        ]:
            src.execute(
                "INSERT INTO bubblemap_holders (chain, token_address, snapshot_time, rank, wallet_address, acc_score, is_accumulating) VALUES (?,?,?,?,?,?,?)",
                ("bsc", evm_low, ts, 1, "0xw1", sc, 1),
            )

        res_evm = pump_detector.calc_pump_readiness(src, sumdb, evm_mix, "EVMX", scan_t)
        self.assertTrue(res_evm["silent_acc"], f"expected silent_acc=True for mixed-case EVM without lookahead, got {res_evm}")

        for ts, oi, fr in [
            ("2026-12-24 08:00:00", 100.0, -0.001),
            ("2026-12-24 10:00:00", 120.0, -0.001),
            ("2026-12-24 12:00:00", 140.0, -0.003),
        ]:
            src.execute(
                "INSERT INTO futures_snapshots (scan_time, symbol, token_address, oi_value_usd, oi_change_24h, funding_rate, long_short_ratio) VALUES (?,?,?,?,?,?,?)",
                (ts, "SOLX", sol_addr, oi, 5.0, fr, 1.0),
            )
        for ts, sc in [
            ("2026-12-24 08:00:00", 30.0),
            ("2026-12-24 12:00:00", 70.0),
        ]:
            src.execute(
                "INSERT INTO bubblemap_holders (chain, token_address, snapshot_time, rank, wallet_address, acc_score, is_accumulating) VALUES (?,?,?,?,?,?,?)",
                ("sol", sol_addr, ts, 1, "SolWallet1", sc, 1),
            )
        res_sol = pump_detector.calc_pump_readiness(src, sumdb, sol_addr, "SOLX", scan_t)
        self.assertTrue(res_sol["silent_acc"], f"expected silent_acc=True for case-sensitive Solana addr, got {res_sol}")


if __name__ == "__main__":
    unittest.main()

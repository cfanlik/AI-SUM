import datetime
import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, str(_ROOT / rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cal = _load("oi_dex_weight_calibrator_p1", "alpha_oi_scan/oi_dex_weight_calibrator.py")
lcr = _load("leverage_crash_radar_p1", "alpha_oi_scan/leverage_crash_radar.py")


class TestP11224CalibratorBjTime(unittest.TestCase):
    def test_calibrator_bj_now_str_and_ddl_no_current_timestamp(self):
        bj_tz = datetime.timezone(datetime.timedelta(hours=8))
        now_bj = datetime.datetime.now(bj_tz)
        got = datetime.datetime.strptime(cal._bj_now_str(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=bj_tz)
        self.assertLess(abs((now_bj - got).total_seconds()), 60.0)

        cal_src = (_ROOT / "alpha_oi_scan/oi_dex_weight_calibrator.py").read_text(encoding="utf-8")
        self.assertNotIn("DEFAULT CURRENT_TIMESTAMP", cal_src)
        self.assertIn("_bj_now_str()", cal_src)

        lcr_src = (_ROOT / "alpha_oi_scan/leverage_crash_radar.py").read_text(encoding="utf-8")
        self.assertNotIn("DEFAULT CURRENT_TIMESTAMP", lcr_src)
        self.assertIn("created_at", lcr_src)

        with tempfile.TemporaryDirectory() as td:
            dbp = str(Path(td) / "sum.db")
            conn = sqlite3.connect(dbp)
            cal.ensure_calibration_tables(conn)
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='oi_dex_weight_calibration'"
            ).fetchone()[0]
            self.assertNotIn("CURRENT_TIMESTAMP", ddl)
            conn.close()


if __name__ == "__main__":
    unittest.main()

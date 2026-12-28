import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scheduler


class TestAiSumScheduler(unittest.TestCase):
    def test_real_config_loads_and_validates(self):
        cfg = scheduler.load_config(ROOT / "config" / "schedules.json", ROOT)
        self.assertEqual(len(cfg["tasks"]), 5)
        ids = {t["id"] for t in cfg["tasks"]}
        self.assertEqual(
            ids,
            {"report_cleaner", "anomaly_watch", "weekly_report", "monthly_report", "fast_deriv"},
        )

    def test_invalid_path_escape_rejected(self):
        bad = {
            "tasks": [
                {"id": "x", "mode": "daily", "times": ["01:00"], "script": "../../etc/passwd"}
            ]
        }
        with self.assertRaises(ValueError):
            scheduler.validate_config(bad, ROOT)

    def test_due_slots_and_next_run(self):
        cfg = scheduler.load_config(ROOT / "config" / "schedules.json", ROOT)
        by_id = {t["id"]: t for t in cfg["tasks"]}

        # Sunday 2026-12-27 01:30 triggers weekly_report
        sun = datetime(2026, 12, 27, 1, 30)
        self.assertEqual(scheduler.current_due_slot(by_id["weekly_report"], sun), "2026-12-27 01:30")
        self.assertIsNone(scheduler.current_due_slot(by_id["weekly_report"], datetime(2026, 12, 28, 1, 30)))

        # Monthly 1st 02:00
        m1 = datetime(2027, 1, 1, 2, 0)
        self.assertEqual(scheduler.current_due_slot(by_id["monthly_report"], m1), "2027-01-01 02:00")
        self.assertIsNone(scheduler.current_due_slot(by_id["monthly_report"], datetime(2027, 1, 2, 2, 0)))

        # hourly_at every 2h at :25
        self.assertEqual(scheduler.current_due_slot(by_id["fast_deriv"], datetime(2026, 12, 28, 16, 25)), "2026-12-28 16:25")
        self.assertIsNone(scheduler.current_due_slot(by_id["fast_deriv"], datetime(2026, 12, 28, 17, 25)))
        self.assertEqual(scheduler.compute_next_run(by_id["fast_deriv"], datetime(2026, 12, 28, 16, 26)), "2026-12-28 18:25:00")

        # daily anomaly_watch
        self.assertEqual(scheduler.compute_next_run(by_id["anomaly_watch"], datetime(2026, 12, 28, 18, 46)), "2026-12-29 00:45:00")

    def test_dedup_disabled_catchup_and_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ok.py").write_text("print('ok')\n", encoding="utf-8")
            calls = []

            def fake_runner(task, cmd, env, log_path):
                calls.append((task["id"], cmd, env.get("AI_SUM_SINGLE_NODE")))
                return 0, 0.25

            cfg = {
                "default_env": {"AI_SUM_SINGLE_NODE": "1"},
                "state_file": "data/state.json",
                "tasks": [
                    {
                        "id": "job_a",
                        "enabled": True,
                        "mode": "daily",
                        "times": ["10:00"],
                        "script": "ok.py",
                        "args": ["--flag"],
                        "stale_hours": 6,
                    },
                    {
                        "id": "job_off",
                        "enabled": False,
                        "mode": "daily",
                        "times": ["10:00"],
                        "script": "ok.py",
                    },
                ],
            }
            sched = scheduler.AiSumScheduler(cfg, root_dir=root, runner=fake_runner, clock=lambda: datetime(2026, 12, 28, 10, 0))
            # No history -> startup catchup must NOT fire burst
            self.assertEqual(sched.check_startup_staleness(datetime(2026, 12, 28, 10, 0)), [])
            # First tick triggers job_a only; second tick same minute deduplicates
            self.assertEqual(sched.evaluate_tick(datetime(2026, 12, 28, 10, 0)), ["job_a"])
            self.assertEqual(sched.evaluate_tick(datetime(2026, 12, 28, 10, 0)), [])
            rc = sched.run_task_now("job_a", source="test", slot="2026-12-28 10:00")
            self.assertEqual(rc, 0)
            self.assertEqual(calls[0][1][0], sys.executable)
            self.assertEqual(calls[0][2], "1")
            saved = json.loads((root / "data" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["tasks"]["job_a"]["last_exit"], 0)
            # With stale history (>6h), startup catchup DOES queue
            saved["tasks"]["job_a"]["last_run_at"] = "2026-12-28 01:00:00"
            (root / "data" / "state.json").write_text(json.dumps(saved), encoding="utf-8")
            sched2 = scheduler.AiSumScheduler(cfg, root_dir=root, runner=fake_runner, clock=lambda: datetime(2026, 12, 28, 12, 0))
            self.assertEqual(sched2.check_startup_staleness(datetime(2026, 12, 28, 12, 0)), ["job_a"])


if __name__ == "__main__":
    unittest.main()

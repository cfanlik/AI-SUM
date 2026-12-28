#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI-SUM 项目级声明式任务调度守护进程（纯标准库，替代系统 crontab）。

特性:
- 全部定时规则版本化管理于 config/schedules.json；
- 进程级 fcntl 排他锁 + 串行执行队列，避免并发重算引发内存共振；
- 子进程统一使用 sys.executable 并注入 default_env (AI_SUM_SINGLE_NODE=1)；
- 状态原子落盘 data/scheduler_state.json，支持 --dry-run / --run-once / --status；
- 仅在已有 last_run_at 且逾期超过 stale_hours 时执行启动补偿，避免首次部署突发并发。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bj_time import ensure_beijing_tz, now_bj

ensure_beijing_tz()

TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
VALID_MODES = {"daily", "weekly", "monthly", "hourly_at", "interval"}
STATE_TIME_FMT = "%Y-%m-%d %H:%M:%S"


def _parse_hhmm(val: str) -> tuple[int, int]:
    m = TIME_RE.match(val.strip())
    if not m:
        raise ValueError(f"Invalid HH:MM time expression: {val!r}")
    return int(m.group(1)), int(m.group(2))


def _resolve_repo_path(root: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    if p.is_absolute():
        return p
    resolved = (root / p).resolve()
    root_resolved = root.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Path escapes repository root: {raw_path!r}") from exc
    return resolved


def load_config(config_path: str | Path | None = None, root_dir: Path | None = None) -> dict[str, Any]:
    root = (root_dir or ROOT_DIR).resolve()
    cfg_path = Path(config_path) if config_path else root / "config" / "schedules.json"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    validate_config(cfg, root)
    return cfg


def validate_config(cfg: dict[str, Any], root_dir: Path | None = None) -> None:
    root = (root_dir or ROOT_DIR).resolve()
    if not isinstance(cfg, dict) or not isinstance(cfg.get("tasks"), list):
        raise ValueError("Schedule config must contain a 'tasks' list")
    seen_ids: set[str] = set()
    for task in cfg["tasks"]:
        tid = str(task.get("id", "")).strip()
        if not tid or tid in seen_ids:
            raise ValueError(f"Duplicate or empty task id: {tid!r}")
        seen_ids.add(tid)
        mode = task.get("mode")
        if mode not in VALID_MODES:
            raise ValueError(f"Task {tid!r} has unsupported mode: {mode!r}")
        script = str(task.get("script", "")).strip()
        if not script:
            raise ValueError(f"Task {tid!r} missing script")
        sp = _resolve_repo_path(root, script)
        if not sp.is_file():
            raise ValueError(f"Task {tid!r} script not found: {sp}")
        if not isinstance(task.get("args", []), list):
            raise ValueError(f"Task {tid!r} args must be a list")
        if mode in {"daily", "weekly", "monthly"}:
            times = task.get("times")
            if not isinstance(times, list) or not times:
                raise ValueError(f"Task {tid!r} requires non-empty 'times' list")
            for t in times:
                _parse_hhmm(str(t))
        if mode == "weekly":
            wd = task.get("weekday")
            if not isinstance(wd, int) or not (0 <= wd <= 6):
                raise ValueError(f"Task {tid!r} weekday must be int 0..6 (Mon..Sun)")
        if mode == "monthly":
            day = task.get("day")
            if not isinstance(day, int) or not (1 <= day <= 28):
                raise ValueError(f"Task {tid!r} monthly day must be int 1..28")
        if mode == "hourly_at":
            every_h = task.get("every_hours")
            minute = task.get("minute")
            if not isinstance(every_h, int) or every_h < 1 or 24 % every_h != 0:
                raise ValueError(f"Task {tid!r} every_hours must divide 24 evenly")
            if not isinstance(minute, int) or not (0 <= minute <= 59):
                raise ValueError(f"Task {tid!r} minute must be int 0..59")
        if mode == "interval":
            iv = task.get("interval_sec")
            if not isinstance(iv, (int, float)) or iv <= 0:
                raise ValueError(f"Task {tid!r} interval_sec must be > 0")


def current_due_slot(task: dict[str, Any], now: datetime) -> str | None:
    """Return slot identifier string when `now` matches the scheduled minute, else None."""
    if not task.get("enabled", True):
        return None
    mode = task["mode"]
    hhmm = now.strftime("%H:%M")
    if mode == "daily":
        if hhmm in task["times"]:
            return f"{now.strftime('%Y-%m-%d')} {hhmm}"
        return None
    if mode == "weekly":
        if now.weekday() == task["weekday"] and hhmm in task["times"]:
            return f"{now.strftime('%Y-%m-%d')} {hhmm}"
        return None
    if mode == "monthly":
        if now.day == task["day"] and hhmm in task["times"]:
            return f"{now.strftime('%Y-%m-%d')} {hhmm}"
        return None
    if mode == "hourly_at":
        if now.hour % task["every_hours"] == 0 and now.minute == task["minute"]:
            return f"{now.strftime('%Y-%m-%d %H')}:{task['minute']:02d}"
        return None
    return None


def compute_next_run(task: dict[str, Any], now: datetime, last_run_at: datetime | None = None) -> str | None:
    if not task.get("enabled", True):
        return None
    mode = task["mode"]
    base = now.replace(second=0, microsecond=0)
    if mode == "interval":
        iv = int(task["interval_sec"])
        nxt = (last_run_at + timedelta(seconds=iv)) if last_run_at else (now + timedelta(seconds=iv))
        return nxt.strftime(STATE_TIME_FMT)
    if mode == "daily":
        for d in (0, 1):
            day_dt = base + timedelta(days=d)
            for t in sorted(task["times"]):
                hh, mm = _parse_hhmm(t)
                cand = day_dt.replace(hour=hh, minute=mm)
                if cand > now:
                    return cand.strftime(STATE_TIME_FMT)
    if mode == "weekly":
        wd = task["weekday"]
        for d in range(8):
            day_dt = base + timedelta(days=d)
            if day_dt.weekday() != wd:
                continue
            for t in sorted(task["times"]):
                hh, mm = _parse_hhmm(t)
                cand = day_dt.replace(hour=hh, minute=mm)
                if cand > now:
                    return cand.strftime(STATE_TIME_FMT)
    if mode == "monthly":
        day_num = task["day"]
        for offset in (0, 1):
            y = base.year + (base.month - 1 + offset) // 12
            m = (base.month - 1 + offset) % 12 + 1
            for t in sorted(task["times"]):
                hh, mm = _parse_hhmm(t)
                cand = datetime(y, m, day_num, hh, mm)
                if cand > now:
                    return cand.strftime(STATE_TIME_FMT)
    if mode == "hourly_at":
        every_h = task["every_hours"]
        minute = task["minute"]
        for dh in range(0, every_h + 2):
            cand = (base + timedelta(hours=dh)).replace(minute=minute)
            if cand.hour % every_h == 0 and cand > now:
                return cand.strftime(STATE_TIME_FMT)
    return None


def _parse_state_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw, STATE_TIME_FMT)
    except ValueError:
        return None


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


class AiSumScheduler:
    """Thread-safe serial scheduler for AI-SUM declarative jobs."""

    def __init__(
        self,
        config: dict[str, Any],
        root_dir: Path | None = None,
        runner: Callable[[dict[str, Any], list[str], dict[str, str], Path], tuple[int, float]] | None = None,
        clock: Callable[[], datetime] = now_bj,
    ):
        self.root_dir = (root_dir or ROOT_DIR).resolve()
        validate_config(config, self.root_dir)
        self.config = config
        self.runner = runner
        self.clock = clock
        self.tick_seconds = max(1, int(config.get("tick_seconds", 15)))
        self.default_env = {str(k): str(v) for k, v in config.get("default_env", {}).items()}
        self.state_path = _resolve_repo_path(self.root_dir, config.get("state_file", "data/scheduler_state.json"))
        self.tasks: dict[str, dict[str, Any]] = {t["id"]: t for t in config["tasks"]}
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[str, str, str | None]] = queue.Queue()
        self._inflight: set[str] = set()
        self._stop_event = threading.Event()
        self.state: dict[str, Any] = self._load_state()
        self._refresh_next_runs(self.clock())

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
                    return data
            except Exception as exc:
                print(f"[AI-SUM-SCHED] WARN: failed to read state {self.state_path}: {exc}", flush=True)
        return {"updated_at": None, "pid": os.getpid(), "tasks": {}}

    def _save_state(self) -> None:
        self.state["updated_at"] = self.clock().strftime(STATE_TIME_FMT)
        self.state["pid"] = os.getpid()
        _atomic_write_json(self.state_path, self.state)

    def _task_state(self, tid: str) -> dict[str, Any]:
        return self.state["tasks"].setdefault(tid, {})

    def _refresh_next_runs(self, now: datetime) -> None:
        for tid, task in self.tasks.items():
            ts = self._task_state(tid)
            last_dt = _parse_state_dt(ts.get("last_run_at"))
            ts["next_run"] = compute_next_run(task, now, last_dt)
            ts["enabled"] = bool(task.get("enabled", True))
            ts["mode"] = task["mode"]

    def build_cmd(self, task: dict[str, Any]) -> list[str]:
        script_path = _resolve_repo_path(self.root_dir, task["script"])
        return [sys.executable, str(script_path), *[str(a) for a in task.get("args", [])]]

    def build_env(self, task: dict[str, Any]) -> dict[str, str]:
        env = dict(os.environ)
        env.update(self.default_env)
        for k, v in task.get("env", {}).items():
            env[str(k)] = str(v)
        return env

    def _default_run(self, task: dict[str, Any], cmd: list[str], env: dict[str, str], log_path: Path) -> tuple[int, float]:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        timeout = int(task.get("timeout_sec", 600))
        t0 = time.monotonic()
        start_str = self.clock().strftime(STATE_TIME_FMT)
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n[{start_str}] [AI-SUM-SCHED] start task={task['id']} cmd={' '.join(cmd)}\n")
            lf.flush()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(self.root_dir),
                    env=env,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                    check=False,
                )
                rc = int(proc.returncode)
            except subprocess.TimeoutExpired:
                rc = -9
                lf.write(f"[{self.clock().strftime(STATE_TIME_FMT)}] [AI-SUM-SCHED] TIMEOUT after {timeout}s\n")
            elapsed = time.monotonic() - t0
            lf.write(f"[{self.clock().strftime(STATE_TIME_FMT)}] [AI-SUM-SCHED] end task={task['id']} exit={rc} elapsed={elapsed:.2f}s\n")
            return rc, elapsed

    def run_task_now(self, task_id: str, source: str = "manual", slot: str | None = None) -> int:
        task = self.tasks[task_id]
        cmd = self.build_cmd(task)
        env = self.build_env(task)
        log_path = _resolve_repo_path(self.root_dir, task.get("log_file", f"log/{task_id}.log"))
        now_start = self.clock()
        with self._lock:
            ts = self._task_state(task_id)
            ts["running"] = True
            ts["last_source"] = source
            if slot:
                ts["last_slot"] = slot
            self._save_state()

        print(f"[AI-SUM-SCHED] start task={task_id} source={source} slot={slot}", flush=True)
        try:
            exec_fn = self.runner or self._default_run
            rc, elapsed = exec_fn(task, cmd, env, log_path)
        except Exception as exc:
            rc, elapsed = 1, 0.0
            print(f"[AI-SUM-SCHED] exception task={task_id}: {exc}", flush=True)

        now_end = self.clock()
        with self._lock:
            ts = self._task_state(task_id)
            ts["running"] = False
            ts["last_run_at"] = now_end.strftime(STATE_TIME_FMT)
            ts["last_exit"] = rc
            ts["last_elapsed_sec"] = round(elapsed, 2)
            ts["next_run"] = compute_next_run(task, now_end, now_end)
            self._save_state()
        print(f"[AI-SUM-SCHED] done task={task_id} exit={rc} elapsed={elapsed:.2f}s next={ts['next_run']}", flush=True)
        return rc

    def enqueue(self, task_id: str, source: str, slot: str | None = None) -> bool:
        with self._lock:
            if task_id in self._inflight:
                return False
            self._inflight.add(task_id)
        self._queue.put((task_id, source, slot))
        return True

    def check_startup_staleness(self, now: datetime | None = None) -> list[str]:
        cur = now or self.clock()
        queued: list[str] = []
        for tid, task in self.tasks.items():
            if not task.get("enabled", True):
                continue
            stale_h = float(task.get("stale_hours", 0) or 0)
            if stale_h <= 0:
                continue
            last_dt = _parse_state_dt(self._task_state(tid).get("last_run_at"))
            if last_dt is None:
                continue
            age_h = (cur - last_dt).total_seconds() / 3600.0
            if age_h >= stale_h:
                if self.enqueue(tid, source="startup_catchup"):
                    queued.append(tid)
                    print(f"[AI-SUM-SCHED] catchup queued task={tid} age_h={age_h:.2f} >= {stale_h}", flush=True)
        return queued

    def evaluate_tick(self, now: datetime | None = None) -> list[str]:
        cur = now or self.clock()
        queued: list[str] = []
        for tid, task in self.tasks.items():
            if not task.get("enabled", True):
                continue
            ts = self._task_state(tid)
            if task["mode"] == "interval":
                last_dt = _parse_state_dt(ts.get("last_run_at"))
                if last_dt is None or (cur - last_dt).total_seconds() >= float(task["interval_sec"]):
                    slot = cur.strftime("%Y-%m-%d %H:%M")
                    if ts.get("last_slot") != slot and self.enqueue(tid, source="schedule", slot=slot):
                        queued.append(tid)
                continue
            slot = current_due_slot(task, cur)
            if slot and ts.get("last_slot") != slot:
                if self.enqueue(tid, source="schedule", slot=slot):
                    with self._lock:
                        self._task_state(tid)["last_slot"] = slot
                        self._save_state()
                    queued.append(tid)
        return queued

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                task_id, source, slot = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self.run_task_now(task_id, source=source, slot=slot)
            finally:
                with self._lock:
                    self._inflight.discard(task_id)
                self._queue.task_done()

    def serve_forever(self) -> None:
        lock_file = self.config.get("lock_file", "/tmp/ai_sum_scheduler.lock")
        lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"[AI-SUM-SCHED] another instance holds {lock_file}; exiting", flush=True)
            os.close(lock_fd)
            return

        def _handle_sig(signum: int, _frame: Any) -> None:
            print(f"[AI-SUM-SCHED] received signal {signum}, stopping...", flush=True)
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

        self._save_state()
        worker = threading.Thread(target=self._worker_loop, name="ai_sum_sched_worker", daemon=True)
        worker.start()
        self.check_startup_staleness()
        print(f"[AI-SUM-SCHED] daemon started with {len(self.tasks)} tasks (py={sys.executable})", flush=True)
        try:
            while not self._stop_event.is_set():
                self.evaluate_tick()
                self._stop_event.wait(self.tick_seconds)
        finally:
            self._stop_event.set()
            worker.join(timeout=5.0)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except OSError:
                pass
            print("[AI-SUM-SCHED] daemon stopped", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI-SUM declarative scheduler")
    parser.add_argument("--config", default=None, help="Path to schedules.json")
    parser.add_argument("--dry-run", action="store_true", help="Validate config and print resolved schedule")
    parser.add_argument("--run-once", default=None, help="Execute one task id immediately and exit")
    parser.add_argument("--status", action="store_true", help="Print scheduler state JSON")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    sched = AiSumScheduler(cfg)

    if args.dry_run:
        now = now_bj()
        out = {
            "ok": True,
            "python": sys.executable,
            "timezone": cfg.get("timezone", "Asia/Shanghai"),
            "tasks": [
                {
                    "id": t["id"],
                    "enabled": bool(t.get("enabled", True)),
                    "mode": t["mode"],
                    "cmd": sched.build_cmd(t),
                    "log_file": t.get("log_file"),
                    "next_run": compute_next_run(t, now),
                }
                for t in cfg["tasks"]
            ],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.status:
        print(json.dumps(sched.state, ensure_ascii=False, indent=2))
        return 0

    if args.run_once:
        if args.run_once not in sched.tasks:
            print(f"Unknown task id: {args.run_once}", file=sys.stderr)
            return 2
        return sched.run_task_now(args.run_once, source="run_once")

    sched.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
oi_dex_weight_calibrator — 60天滚动严格 as_of <= event_time 的 OI × DEX 非对称动态权重校准器。
原则：
  1. 零硬编码权重常数与锁仓阈值：全部由最近 60 天样本的周度 RankIC / ICIR 与分位数动态计算；
  2. 样本不足 (n < min_sample_n 或正权重和 <= 0) 标记 CALIBRATION_INSUFFICIENT_SAMPLE 并回退等权；
  3. 仅依赖 Python 标准库，确保无额外依赖且可单测隔离。
"""
from __future__ import annotations

import bisect
import collections
import datetime
import json
import math
import os
import sqlite3
import statistics
import time
from typing import Any, Optional

try:
    import sys as _sys
    _AS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _AS_ROOT not in _sys.path and os.path.exists(os.path.join(_AS_ROOT, "bj_time.py")):
        _sys.path.insert(0, _AS_ROOT)
    from bj_time import ensure_beijing_tz as _ensure_bj_tz
    _ensure_bj_tz()
except Exception:
    pass

_TZ_BJ = datetime.timezone(datetime.timedelta(hours=8))


def _bj_now_str() -> str:
    """返回显式北京时间 (UTC+8) 字符串，禁止使用 SQLite CURRENT_TIMESTAMP (UTC)。"""
    return datetime.datetime.now(_TZ_BJ).strftime("%Y-%m-%d %H:%M:%S")

LONG_FEATURES = [
    "oi_pct5",
    "oi_pct3",
    "dex_acc_delta",
    "dex_ret72",
    "dex_opus_acc",
    "dex_vpct",
    "dex_hop2",
]

SHORT_FEATURES = [
    "bear_oi_pct5",
    "bear_oi_pct3",
    "oi_px_div_short",
    "bear_acc_delta",
    "bear_ret72",
    "dex_opus_dist",
    "dex_dist_flag",
]

MIN_SAMPLE_N_DEFAULT = 200
MIN_DIST_COND_N_DEFAULT = 30
MIN_OI_USD_DEFAULT = 3_000_000.0
WINDOW_DAYS_DEFAULT = 60
DEDUP_HOURS_DEFAULT = 12.0


def _clip(v: float, lo: float, hi: float) -> float:
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def _parse_ts(s: Any) -> Optional[datetime.datetime]:
    if not s:
        return None
    txt = str(s)[:19].replace("T", " ")
    try:
        return datetime.datetime.strptime(txt, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _strip_usdt(sym: str) -> str:
    su = str(sym or "").upper().strip()
    for suf in ("USDT", "USDC", "BUSD"):
        if su.endswith(suf) and len(su) > len(suf):
            return su[: -len(suf)]
    return su


def spearman_rank_corr(xs: list[float], ys: list[float], min_n: int = 25) -> Optional[float]:
    n = len(xs)
    if n < min_n or len(ys) != n:
        return None

    def _rank(a: list[float]) -> list[float]:
        order = sorted(range(n), key=lambda i: a[i])
        r = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and a[order[j + 1]] == a[order[i]]:
                j += 1
            rv = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                r[order[k]] = rv
            i = j + 1
        return r

    rx = _rank(xs)
    ry = _rank(ys)
    m = (n + 1) / 2.0
    num = sum((rx[i] - m) * (ry[i] - m) for i in range(n))
    den_x = sum((rx[i] - m) ** 2 for i in range(n))
    den_y = sum((ry[i] - m) ** 2 for i in range(n))
    den = math.sqrt(den_x * den_y)
    return (num / den) if den > 1e-12 else 0.0


def _quantile(vals: list[float], q: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round(_clip(q, 0.0, 1.0) * (len(s) - 1)))))
    return float(s[idx])


def _table_exists(conn: sqlite3.Connection, table_name: str, schema: str = "main") -> bool:
    try:
        row = conn.execute(
            f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        ).fetchone()
        return row is not None
    except Exception:
        return False


def ensure_calibration_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS oi_dex_weight_calibration (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time TEXT NOT NULL,
            horizon_hours INTEGER NOT NULL,
            side TEXT NOT NULL,
            window_days INTEGER NOT NULL,
            sample_n INTEGER NOT NULL,
            weeks_n INTEGER NOT NULL,
            status TEXT NOT NULL,
            weight_mode TEXT NOT NULL,
            weights_icir_json TEXT NOT NULL,
            weights_ic_json TEXT NOT NULL,
            feature_stats_json TEXT NOT NULL,
            dist_cond_lift_24h REAL,
            dist_cond_n_dist1 INTEGER DEFAULT 0,
            dist_cond_n_dist0 INTEGER DEFAULT 0,
            dist_resonance_active INTEGER DEFAULT 0,
            whale_lock_rho_threshold REAL,
            whale_lock_quantile REAL DEFAULT 0.50,
            whale_lock_pass_n INTEGER DEFAULT 0,
            created_at TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_odwc_lookup ON oi_dex_weight_calibration(side, horizon_hours, scan_time DESC, id DESC)"
    )


def _equal_weights(features: list[str]) -> dict[str, float]:
    n = max(1, len(features))
    w = round(1.0 / n, 6)
    out = {f: w for f in features}
    # keep sum exact
    diff = round(1.0 - sum(out.values()), 6)
    if features:
        out[features[0]] = round(out[features[0]] + diff, 6)
    return out


def _normalize_positive(raw_map: dict[str, float], features: list[str]) -> tuple[dict[str, float], bool]:
    pos = {f: max(0.0, float(raw_map.get(f, 0.0) or 0.0)) for f in features}
    total = sum(pos.values())
    if total <= 1e-12:
        return _equal_weights(features), False
    out = {f: round(pos[f] / total, 6) for f in features}
    max_k = max(out, key=lambda k: out[k])
    diff = round(1.0 - sum(out.values()), 6)
    out[max_k] = round(out[max_k] + diff, 6)
    return out, True


def normalize_features_for_scoring(
    pct5: float,
    pct3: float,
    px_pct5: float,
    acc_delta: Optional[float] = None,
    ret72: Optional[float] = None,
    opus_acc_conf: Optional[float] = None,
    opus_dist_conf: Optional[float] = None,
    dex_verified_pct: Optional[float] = None,
    hop2_acc_count: Optional[float] = None,
    dist_flag: float = 0.0,
) -> dict[str, float]:
    """Fixed physical bounded mapping into [-1, 1] / [0, 1] (zero return-fitted constants)."""
    n_oi5 = _clip(float(pct5 or 0.0) / 50.0, -1.0, 1.0)
    n_oi3 = _clip(float(pct3 or 0.0) / 30.0, -1.0, 1.0)
    n_div = _clip(-float(pct5 or 0.0) / 30.0, 0.0, 1.0) if float(px_pct5 or 0.0) >= 0.0 else 0.0
    n_acc_d = _clip(float(acc_delta) / 20.0, -1.0, 1.0) if acc_delta is not None else 0.0
    n_ret72 = _clip((float(ret72) - 50.0) / 50.0, -1.0, 1.0) if ret72 is not None else 0.0
    n_oacc = _clip(float(opus_acc_conf) / 100.0, 0.0, 1.0) if opus_acc_conf is not None else 0.0
    n_odist = _clip(float(opus_dist_conf) / 100.0, 0.0, 1.0) if opus_dist_conf is not None else 0.0
    n_vpct = _clip(float(dex_verified_pct) / 100.0, 0.0, 1.0) if dex_verified_pct is not None else 0.0
    n_hop2 = _clip(float(hop2_acc_count) / 10.0, 0.0, 1.0) if hop2_acc_count is not None else 0.0
    n_dflag = 1.0 if float(dist_flag or 0.0) > 0.0 else 0.0
    return {
        "oi_pct5": n_oi5,
        "oi_pct3": n_oi3,
        "dex_acc_delta": n_acc_d,
        "dex_ret72": n_ret72,
        "dex_opus_acc": n_oacc,
        "dex_vpct": n_vpct,
        "dex_hop2": n_hop2,
        "bear_oi_pct5": -n_oi5,
        "bear_oi_pct3": -n_oi3,
        "oi_px_div_short": n_div,
        "bear_acc_delta": -n_acc_d,
        "bear_ret72": -n_ret72,
        "dex_opus_dist": n_odist,
        "dex_dist_flag": n_dflag,
    }


def _build_asof_index(
    conn: sqlite3.Connection, sql: str, params: tuple, tcol: str = "ts", kcol: str = "addr"
) -> tuple[dict[str, list[tuple[datetime.datetime, dict]]], dict[str, list[datetime.datetime]]]:
    idx: dict[str, list[tuple[datetime.datetime, dict]]] = collections.defaultdict(list)
    for r in conn.execute(sql, params).fetchall():
        rd = dict(r)
        ts = _parse_ts(rd.get(tcol))
        k = str(rd.get(kcol) or "").lower().strip()
        if ts and k:
            idx[k].append((ts, rd))
    for k in idx:
        idx[k].sort(key=lambda x: x[0])
    tidx = {k: [x[0] for x in v] for k, v in idx.items()}
    return idx, tidx


def _lookup_asof(
    idx: dict[str, list[tuple[datetime.datetime, dict]]],
    tidx: dict[str, list[datetime.datetime]],
    key: str,
    ts: datetime.datetime,
    max_age_h: float = 72.0,
) -> Optional[dict]:
    arr = tidx.get(key)
    if not arr:
        return None
    pos = bisect.bisect_right(arr, ts) - 1
    if pos < 0:
        return None
    tf, val = idx[key][pos]
    if (ts - tf).total_seconds() / 3600.0 > max_age_h:
        return None
    return val


def _fit_side_weights(
    samples: list[dict],
    features: list[str],
    target_key: str,
    sign: float,
    min_sample_n: int,
) -> tuple[str, dict[str, float], dict[str, float], dict[str, dict], int, int]:
    stats_out: dict[str, dict] = {}
    ic_raw: dict[str, float] = {}
    icir_raw: dict[str, float] = {}
    valid_n_list: list[int] = []
    weeks_max = 0

    for fk in features:
        pts = [(x[fk], sign * x[target_key]) for x in samples if x.get(fk) is not None and x.get(target_key) is not None]
        n = len(pts)
        valid_n_list.append(n)
        ic_all = spearman_rank_corr([a for a, _ in pts], [b for _, b in pts]) if n >= 25 else None

        by_wk: dict[tuple[int, int], list[tuple[float, float]]] = collections.defaultdict(list)
        for x in samples:
            if x.get(fk) is None or x.get(target_key) is None:
                continue
            wk = x["ts"].isocalendar()[:2]
            by_wk[wk].append((x[fk], sign * x[target_key]))
        w_ics = []
        for _, wpts in sorted(by_wk.items()):
            iv = spearman_rank_corr([a for a, _ in wpts], [b for _, b in wpts])
            if iv is not None:
                w_ics.append(iv)
        weeks_max = max(weeks_max, len(w_ics))
        wk_mean = (sum(w_ics) / len(w_ics)) if w_ics else 0.0
        wk_std = statistics.pstdev(w_ics) if len(w_ics) >= 2 else 0.0
        icir = (wk_mean / wk_std) if wk_std > 1e-6 else 0.0
        pos_wk = sum(1 for v in w_ics if v > 0.0)

        ic_val = float(ic_all) if ic_all is not None else 0.0
        ic_raw[fk] = ic_val
        icir_raw[fk] = icir
        stats_out[fk] = {
            "n": n,
            "ic": round(ic_val, 5),
            "wk_ic_mean": round(wk_mean, 5),
            "wk_ic_std": round(wk_std, 5),
            "icir": round(icir, 4),
            "pos_wk": pos_wk,
            "total_wk": len(w_ics),
        }

    eff_n = min(valid_n_list) if valid_n_list else 0
    if eff_n < min_sample_n:
        eq = _equal_weights(features)
        return "CALIBRATION_INSUFFICIENT_SAMPLE", eq, eq, stats_out, eff_n, weeks_max

    w_ic, ok_ic = _normalize_positive(ic_raw, features)
    w_icir, ok_icir = _normalize_positive(icir_raw, features)
    if not ok_icir and not ok_ic:
        eq = _equal_weights(features)
        return "CALIBRATION_INSUFFICIENT_SAMPLE", eq, eq, stats_out, eff_n, weeks_max
    if not ok_icir:
        w_icir = w_ic
    return "OK", w_icir, w_ic, stats_out, eff_n, weeks_max


def compute_whale_lock_threshold(
    sum_conn: sqlite3.Connection,
    cutoff_str: str,
    quantile: float = 0.50,
) -> tuple[Optional[float], int]:
    if not _table_exists(sum_conn, "impulse_accumulation_snapshots"):
        return None, 0
    rows = sum_conn.execute(
        """
        SELECT rho_60d FROM impulse_accumulation_snapshots
        WHERE quality_status = 'PASS' AND rho_60d IS NOT NULL AND generated_at >= ?
        """,
        (cutoff_str,),
    ).fetchall()
    vals = [float(r[0]) for r in rows if r[0] is not None]
    if not vals:
        # fallback to all PASS rows if window is empty
        rows = sum_conn.execute(
            "SELECT rho_60d FROM impulse_accumulation_snapshots WHERE quality_status = 'PASS' AND rho_60d IS NOT NULL"
        ).fetchall()
        vals = [float(r[0]) for r in rows if r[0] is not None]
    return _quantile(vals, quantile), len(vals)


def _run_write_with_retry(conn: sqlite3.Connection, fn, retries: int = 3) -> None:
    for attempt in range(retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
            fn()
            conn.execute("COMMIT")
            return
        except sqlite3.OperationalError as e:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            if "locked" in str(e).lower() and attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise


def run_oi_dex_calibration(
    sum_db_path: Optional[str] = None,
    src_db_path: Optional[str] = None,
    window_days: int = WINDOW_DAYS_DEFAULT,
    min_sample_n: int = MIN_SAMPLE_N_DEFAULT,
    min_oi_usd: float = MIN_OI_USD_DEFAULT,
    weight_mode: str = "ICIR",
    whale_lock_quantile: float = 0.50,
    persist: bool = True,
    as_of_time_str: Optional[str] = None,
) -> dict[str, Any]:
    sum_path = sum_db_path or os.environ.get("SUM_DB_PATH", "/opt/AI-SUM/select-sum.db")
    src_path = src_db_path or os.environ.get("SRC_DB_PATH", "/opt/select-coin/data/select.db")

    conn = sqlite3.connect(sum_path, timeout=25.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 25000")
    try:
        conn.execute(f"ATTACH DATABASE 'file:{src_path}?mode=ro' AS src_db")
    except sqlite3.OperationalError:
        try:
            conn.execute(f"ATTACH DATABASE '{src_path}' AS src_db")
        except sqlite3.OperationalError:
            pass

    try:
        if not _table_exists(conn, "futures_snapshots", schema="src_db"):
            return {"ok": False, "error": "missing src_db.futures_snapshots", "records": []}

        # Anchor clock to latest full futures batch (strict reproducible as_of)
        if as_of_time_str:
            anchor_ts = _parse_ts(as_of_time_str)
            scan_time = as_of_time_str[:19].replace("T", " ")
        else:
            row_max = conn.execute(
                "SELECT MAX(scan_time) FROM src_db.futures_snapshots WHERE COALESCE(is_partial,0)=0"
            ).fetchone()
            scan_time = str(row_max[0]) if row_max and row_max[0] else datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            anchor_ts = _parse_ts(scan_time) or datetime.datetime.now()

        cutoff_dt = anchor_ts - datetime.timedelta(days=int(window_days))
        cutoff_str = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
        dex_cutoff_str = (cutoff_dt - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

        meta_i, meta_t = (
            _build_asof_index(
                conn,
                "SELECT scan_time AS ts, LOWER(token_address) AS addr, meta_score, meta_verdict FROM meta_snapshots WHERE scan_time >= ? AND scan_time <= ?",
                (dex_cutoff_str, scan_time),
            )
            if _table_exists(conn, "meta_snapshots")
            else ({}, {})
        )
        opus_i, opus_t = (
            _build_asof_index(
                conn,
                "SELECT scan_time AS ts, LOWER(token_address) AS addr, acc_confidence, dist_confidence, dex_verified_pct, phase FROM opus_snapshots WHERE scan_time >= ? AND scan_time <= ?",
                (dex_cutoff_str, scan_time),
            )
            if _table_exists(conn, "opus_snapshots")
            else ({}, {})
        )
        hop2_i, hop2_t = (
            _build_asof_index(
                conn,
                "SELECT scan_time AS ts, LOWER(token_address) AS addr, hop2_acc_count FROM hop2_tracking WHERE scan_time >= ? AND scan_time <= ?",
                (dex_cutoff_str, scan_time),
            )
            if _table_exists(conn, "hop2_tracking")
            else ({}, {})
        )
        th_i: dict[str, list[tuple[datetime.datetime, dict]]] = collections.defaultdict(list)
        if _table_exists(conn, "token_history"):
            for r in conn.execute(
                "SELECT computed_date, LOWER(token_address) AS addr, acc_delta, retention_72h FROM token_history WHERE computed_date >= ?",
                (dex_cutoff_str[:10],),
            ).fetchall():
                ts = _parse_ts(str(r["computed_date"]) + " 23:59:59")
                addr = str(r["addr"] or "").lower().strip()
                if ts and addr and ts <= anchor_ts:
                    th_i[addr].append((ts, dict(r)))
            for k in th_i:
                th_i[k].sort(key=lambda x: x[0])
        th_t = {k: [x[0] for x in v] for k, v in th_i.items()}

        frows = conn.execute(
            """
            SELECT scan_time, symbol, LOWER(token_address) AS addr, oi_value_usd, mark_price, funding_rate, long_short_ratio
            FROM src_db.futures_snapshots
            WHERE COALESCE(is_partial,0)=0 AND oi_value_usd >= ? AND mark_price > 0
              AND scan_time >= ? AND scan_time <= ?
            ORDER BY symbol, scan_time
            """,
            (float(min_oi_usd), cutoff_str, scan_time),
        ).fetchall()

        fb: dict[str, list[tuple]] = collections.defaultdict(list)
        for r in frows:
            ts = _parse_ts(r["scan_time"])
            if not ts:
                continue
            fb[str(r["symbol"])].append(
                (
                    ts,
                    str(r["scan_time"]),
                    str(r["addr"] or "").lower().strip(),
                    float(r["oi_value_usd"]),
                    float(r["mark_price"]),
                    float(r["funding_rate"] or 0.0),
                    float(r["long_short_ratio"] or 1.0),
                )
            )

        raw_samples: list[dict] = []
        for sym, arr in fb.items():
            if len(arr) < 8:
                continue
            for i in range(4, len(arr) - 1):
                w = arr[i - 4 : i + 1]
                span_h = (w[-1][0] - w[0][0]).total_seconds() / 3600.0
                if span_h <= 0.0 or span_h > 36.0:
                    continue
                if max((w[k][0] - w[k - 1][0]).total_seconds() / 3600.0 for k in range(1, 5)) > 12.0:
                    continue
                t0 = w[4][0]
                f24 = None
                f48 = None
                for j in range(i + 1, min(len(arr), i + 35)):
                    dh = (arr[j][0] - t0).total_seconds() / 3600.0
                    if f24 is None and 17.0 <= dh <= 31.0:
                        f24 = arr[j]
                    if f48 is None and 36.0 <= dh <= 60.0:
                        f48 = arr[j]
                    if dh > 60.0:
                        break
                if f24 is None:
                    continue
                addr = w[4][2]
                if not addr:
                    continue
                m = _lookup_asof(meta_i, meta_t, addr, t0, 48.0)
                o = _lookup_asof(opus_i, opus_t, addr, t0, 48.0)
                h = _lookup_asof(hop2_i, hop2_t, addr, t0, 48.0)
                th = _lookup_asof(th_i, th_t, addr, t0, 72.0)
                if not o or not th:
                    continue
                pct5 = (w[4][3] - w[0][3]) / w[0][3] * 100.0
                pct3 = (w[4][3] - w[2][3]) / w[2][3] * 100.0
                px5 = (w[4][4] - w[0][4]) / w[0][4] * 100.0
                dist_flag = 1.0 if (
                    (m and "DIST" in str(m.get("meta_verdict") or "").upper())
                    or str(o.get("phase") or "").lower() in ("topping", "distribution", "markdown")
                ) else 0.0
                raw_samples.append(
                    {
                        "sym": sym,
                        "ts": t0,
                        "pct5_raw": pct5,
                        "r24": (f24[4] - w[4][4]) / w[4][4],
                        "r48": ((f48[4] - w[4][4]) / w[4][4]) if f48 is not None else None,
                        "oi_pct5": pct5,
                        "oi_pct3": pct3,
                        "bear_oi_pct5": -pct5,
                        "bear_oi_pct3": -pct3,
                        "oi_px_div_short": (-pct5 if px5 >= 0.0 else 0.0),
                        "dex_acc_delta": float(th.get("acc_delta") or 0.0),
                        "bear_acc_delta": -float(th.get("acc_delta") or 0.0),
                        "dex_ret72": float(th.get("retention_72h") or 0.0),
                        "bear_ret72": -float(th.get("retention_72h") or 0.0),
                        "dex_opus_acc": float(o.get("acc_confidence") or 0.0),
                        "dex_opus_dist": float(o.get("dist_confidence") or 0.0),
                        "dex_vpct": float(o.get("dex_verified_pct") or 0.0),
                        "dex_hop2": float(h.get("hop2_acc_count") or 0.0) if h else 0.0,
                        "dex_dist_flag": dist_flag,
                    }
                )

        # 12h per-symbol dedup
        raw_samples.sort(key=lambda x: (x["sym"], x["ts"]))
        samples: list[dict] = []
        last_seen: dict[str, datetime.datetime] = {}
        for s in raw_samples:
            lt = last_seen.get(s["sym"])
            if lt is None or (s["ts"] - lt).total_seconds() / 3600.0 >= DEDUP_HOURS_DEFAULT:
                samples.append(s)
                last_seen[s["sym"]] = s["ts"]

        # 口径说明:
        # 1) dex_dist_flag 在全样本 24h/48h 下若 ICIR < 0，已由 _normalize_positive(max(0, ICIR)) 自动归零；
        # 2) dist_cond_lift_24h / dist_resonance_active 衡量 OI 变动位于 [-30%,-10%] 时的 24h 条件提升，
        #    48h 行仅作镜像参考，实盘打分统一读取 horizon_hours=24。
        # Nonlinear conditional lift for DOUBLE_SHORT_RESONANCE (OI in [-30%,-10%])
        d1_rets = [-s["r24"] for s in samples if -30.0 <= s["pct5_raw"] <= -10.0 and s["dex_dist_flag"] > 0.0]
        d0_rets = [-s["r24"] for s in samples if -30.0 <= s["pct5_raw"] <= -10.0 and s["dex_dist_flag"] <= 0.0]
        n_d1, n_d0 = len(d1_rets), len(d0_rets)
        dist_lift = (sum(d1_rets) / n_d1 - sum(d0_rets) / n_d0) if (n_d1 > 0 and n_d0 > 0) else None
        dist_res_active = 1 if (n_d1 >= MIN_DIST_COND_N_DEFAULT and n_d0 >= MIN_DIST_COND_N_DEFAULT and (dist_lift or 0.0) > 0.0) else 0

        # Dynamic WHALE_LOCK_GUARD threshold (quantile from 60d PASS rows)
        lock_thr, lock_n = compute_whale_lock_threshold(conn, cutoff_str, quantile=whale_lock_quantile)

        eff_mode = "IC" if str(weight_mode or "ICIR").upper() == "IC" else "ICIR"
        records: list[dict[str, Any]] = []
        for h in (24, 48):
            tkey = "r24" if h == 24 else "r48"
            for side, feats, sgn in (
                ("LONG", LONG_FEATURES, +1.0),
                ("SHORT", SHORT_FEATURES, -1.0),
            ):
                status, w_icir, w_ic, fstats, eff_n, wks = _fit_side_weights(samples, feats, tkey, sgn, min_sample_n)
                records.append(
                    {
                        "scan_time": scan_time,
                        "horizon_hours": h,
                        "side": side,
                        "window_days": int(window_days),
                        "sample_n": int(eff_n),
                        "weeks_n": int(wks),
                        "status": status,
                        "weight_mode": eff_mode,
                        "weights_icir": w_icir,
                        "weights_ic": w_ic,
                        "feature_stats": fstats,
                        "dist_cond_lift_24h": round(float(dist_lift) * 100.0, 4) if (side == "SHORT" and dist_lift is not None) else None,
                        "dist_cond_n_dist1": n_d1 if side == "SHORT" else 0,
                        "dist_cond_n_dist0": n_d0 if side == "SHORT" else 0,
                        "dist_resonance_active": dist_res_active if side == "SHORT" else 0,
                        "whale_lock_rho_threshold": round(float(lock_thr), 5) if lock_thr is not None else None,
                        "whale_lock_quantile": float(whale_lock_quantile),
                        "whale_lock_pass_n": int(lock_n),
                    }
                )

        if persist:
            def _do_write() -> None:
                ensure_calibration_tables(conn)
                conn.execute("DELETE FROM oi_dex_weight_calibration WHERE scan_time = ?", (scan_time,))
                for rec in records:
                    conn.execute(
                        """
                        INSERT INTO oi_dex_weight_calibration (
                            scan_time, horizon_hours, side, window_days, sample_n, weeks_n,
                            status, weight_mode, weights_icir_json, weights_ic_json, feature_stats_json,
                            dist_cond_lift_24h, dist_cond_n_dist1, dist_cond_n_dist0, dist_resonance_active,
                            whale_lock_rho_threshold, whale_lock_quantile, whale_lock_pass_n, created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            rec["scan_time"],
                            rec["horizon_hours"],
                            rec["side"],
                            rec["window_days"],
                            rec["sample_n"],
                            rec["weeks_n"],
                            rec["status"],
                            rec["weight_mode"],
                            json.dumps(rec["weights_icir"], ensure_ascii=False),
                            json.dumps(rec["weights_ic"], ensure_ascii=False),
                            json.dumps(rec["feature_stats"], ensure_ascii=False),
                            rec["dist_cond_lift_24h"],
                            rec["dist_cond_n_dist1"],
                            rec["dist_cond_n_dist0"],
                            rec["dist_resonance_active"],
                            rec["whale_lock_rho_threshold"],
                            rec["whale_lock_quantile"],
                            rec["whale_lock_pass_n"],
                            _bj_now_str(),
                        ),
                    )
            _run_write_with_retry(conn, _do_write)

        return {"ok": True, "scan_time": scan_time, "sample_n_12h": len(samples), "records": records}
    finally:
        conn.close()


def load_latest_calibration(
    conn: sqlite3.Connection,
    horizon_hours: int = 24,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not _table_exists(conn, "oi_dex_weight_calibration"):
        return out
    for side in ("LONG", "SHORT"):
        row = conn.execute(
            """
            SELECT * FROM oi_dex_weight_calibration
            WHERE side = ? AND horizon_hours = ?
            ORDER BY scan_time DESC, id DESC LIMIT 1
            """,
            (side, int(horizon_hours)),
        ).fetchone()
        if row:
            rd = dict(row)
            rd["weights_icir"] = json.loads(rd.get("weights_icir_json") or "{}")
            rd["weights_ic"] = json.loads(rd.get("weights_ic_json") or "{}")
            rd["feature_stats"] = json.loads(rd.get("feature_stats_json") or "{}")
            out[side] = rd
    return out


def compute_composite_scores(
    norm_feats: dict[str, float],
    cal_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    def _calc(side: str, feats: list[str]) -> tuple[float, str, str]:
        cal = cal_map.get(side)
        if not cal:
            eq = _equal_weights(feats)
            score = sum(eq[f] * float(norm_feats.get(f, 0.0)) for f in feats) * 100.0
            return round(score, 2), "EQUAL_FALLBACK", "CALIBRATION_MISSING"
        mode = str(cal.get("weight_mode") or "ICIR").upper()
        wmap = cal.get("weights_ic") if mode == "IC" else cal.get("weights_icir")
        if not isinstance(wmap, dict) or not wmap:
            wmap = _equal_weights(feats)
            mode = "EQUAL_FALLBACK"
        score = sum(float(wmap.get(f, 0.0) or 0.0) * float(norm_feats.get(f, 0.0)) for f in feats) * 100.0
        return round(score, 2), mode, str(cal.get("status") or "UNKNOWN")

    long_s, mode_l, st_l = _calc("LONG", LONG_FEATURES)
    short_s, mode_s, st_s = _calc("SHORT", SHORT_FEATURES)
    cal_s = cal_map.get("SHORT") or {}
    return {
        "long_composite_score": long_s,
        "short_composite_score": short_s,
        "weight_mode": mode_l if mode_l != "EQUAL_FALLBACK" else mode_s,
        "calibration_status": st_l if st_l == st_s else f"{st_l}/{st_s}",
        "dist_resonance_active": int(cal_s.get("dist_resonance_active") or 0),
        "dist_cond_lift_24h": cal_s.get("dist_cond_lift_24h"),
        "whale_lock_rho_threshold": cal_s.get("whale_lock_rho_threshold"),
    }


if __name__ == "__main__":
    res = run_oi_dex_calibration(persist=True)
    print(f"[OI-DEX-CAL] ok={res.get('ok')} scan_time={res.get('scan_time')} aligned_12h_n={res.get('sample_n_12h')}")
    for rec in res.get("records", []):
        if rec["horizon_hours"] == 24:
            print(f"  {rec['side']} 24h status={rec['status']} n={rec['sample_n']} wks={rec['weeks_n']} mode={rec['weight_mode']}")
            print(f"    weights_icir={rec['weights_icir']}")
            print(f"    weights_ic={rec['weights_ic']}")
            if rec["side"] == "SHORT":
                print(f"    dist_lift_24h={rec['dist_cond_lift_24h']}% (d1={rec['dist_cond_n_dist1']}, d0={rec['dist_cond_n_dist0']}, active={rec['dist_resonance_active']}) lock_P{int(rec['whale_lock_quantile']*100)}={rec['whale_lock_rho_threshold']} (pass_n={rec['whale_lock_pass_n']})")

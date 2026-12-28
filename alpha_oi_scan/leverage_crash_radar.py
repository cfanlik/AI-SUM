#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
leverage_crash_radar — 全网高杠杆衍生品去杠杆与闪崩踩踏风控雷达引擎 (Screen 11 Core)
包含：
  1. 四态有限状态机 (FSM)、暴涨逼空/顶背离/踩踏判定；
  2. 连续 5 轮多快照时序演进轨迹 (Window = 5 Snapshots)：
     - 严格过滤 COALESCE(is_partial,0)=0、跨度 <=36h、单步间隔 <=12h；
     - 全量覆盖最新完整批全部合约，输出连续 3/4/5 轮变化、R² 线性度、ΔOI% 分桶；
     - 4 条实证策略信号标签 (L1_STEALTH_ACC / L2_LOW_LSR_SQUEEZE / S1_TOP_DIV / S2_NEGFR_DELEV)；
     - 接入 60d 滚动零硬编码动态权重校准器 (oi_dex_weight_calibration)，产出
       long/short_composite_score、DOUBLE_SHORT_RESONANCE 与 WHALE_LOCK_GUARD；
     - 原子写穿 select-sum.db.oi_trajectory_snapshots 供 auto-job 与 monitor 消费。
"""
from __future__ import annotations

import argparse
import collections
import datetime as _dt
import logging
import math
import os
import sqlite3
import sys
import time
from typing import Any, Optional

_AS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AS_ROOT not in sys.path:
    sys.path.insert(0, _AS_ROOT)
from futures_helper import get_full_futures_scan_time
from alpha_oi_scan.oi_dex_weight_calibrator import (
    compute_composite_scores,
    load_latest_calibration,
    normalize_features_for_scoring,
    run_oi_dex_calibration,
)

logger = logging.getLogger("leverage_crash_radar")

MAX_WINDOW_SPAN_HOURS = 36.0
MAX_STEP_GAP_HOURS = 12.0
MIN_SIGNAL_OI_USD = 3_000_000.0
EXTREME_NEG_FR_RAW = -0.0025  # -0.25%


def _strip_usdt(sym: str) -> str:
    su = str(sym or "").upper().strip()
    for suf in ("USDT", "USDC", "BUSD"):
        if su.endswith(suf) and len(su) > len(suf):
            return su[: -len(suf)]
    return su


def _parse_ts(s: Any) -> Optional[_dt.datetime]:
    if not s:
        return None
    try:
        return _dt.datetime.strptime(str(s)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _table_exists(conn: sqlite3.Connection, name: str, schema: str = "main") -> bool:
    try:
        return conn.execute(
            f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (name,),
        ).fetchone() is not None
    except Exception:
        return False


def _oi_delta_bucket(pct5: float) -> str:
    if pct5 < -50.0:
        return "<-50%"
    if pct5 < -30.0:
        return "[-50%,-30%)"
    if pct5 < -20.0:
        return "[-30%,-20%)"
    if pct5 < -15.0:
        return "[-20%,-15%)"
    if pct5 < -10.0:
        return "[-15%,-10%)"
    if pct5 < -5.0:
        return "[-10%,-5%)"
    if pct5 < 5.0:
        return "[-5%,5%)"
    if pct5 < 10.0:
        return "[5%,10%)"
    if pct5 < 15.0:
        return "[10%,15%)"
    if pct5 < 20.0:
        return "[15%,20%)"
    if pct5 < 30.0:
        return "[20%,30%)"
    if pct5 < 50.0:
        return "[30%,50%)"
    return "[50%,+inf)"


def get_db_connections(sum_db_path: str = None, src_db_path: str = None):
    if not sum_db_path:
        sum_db_path = os.environ.get("SUM_DB_PATH", "/opt/AI-SUM/select-sum.db")
    if not src_db_path:
        src_db_path = os.environ.get("SRC_DB_PATH", "/opt/select-coin/data/select.db")

    conn = sqlite3.connect(sum_db_path, timeout=25.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 25000")
    try:
        conn.execute(f"ATTACH DATABASE 'file:{src_db_path}?mode=ro' AS src_db")
    except sqlite3.OperationalError:
        try:
            conn.execute(f"ATTACH DATABASE '{src_db_path}' AS src_db")
        except sqlite3.OperationalError:
            pass
    return conn


def ensure_oi_trajectory_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS oi_trajectory_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time TEXT NOT NULL,
            symbol TEXT NOT NULL,
            contract_symbol TEXT,
            chain TEXT,
            token_address TEXT,
            oi_usd REAL,
            oi_init_usd REAL,
            pct3 REAL,
            pct4 REAL,
            pct5 REAL,
            up_steps INTEGER DEFAULT 0,
            dn_steps INTEGER DEFAULT 0,
            px_pct3 REAL,
            px_pct5 REAL,
            mark_price REAL,
            funding_rate REAL,
            long_short_ratio REAL,
            std_oi_m REAL,
            sigma_norm REAL,
            r2_linearity REAL,
            slope_pct REAL,
            span_hours REAL,
            oi_delta_bucket TEXT,
            matched_signals TEXT,
            signal_tag TEXT,
            long_composite_score REAL,
            short_composite_score REAL,
            double_short_resonance INTEGER DEFAULT 0,
            whale_lock_guard INTEGER DEFAULT 0,
            lock_rho REAL,
            lock_rho_threshold REAL,
            weight_mode TEXT,
            calibration_status TEXT,
            thesis TEXT,
            created_at TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_oit_sym_time ON oi_trajectory_snapshots(symbol, scan_time DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_oit_time_sig ON oi_trajectory_snapshots(scan_time DESC, signal_tag)"
    )


def classify_state_and_risk(
    symbol: str,
    total_oi_usd: float,
    market_cap_usd: float,
    oi_change_24h: float,
    oi_change_1h: float,
    funding_rate: float,
    long_short_ratio: float,
    mark_price: float,
    price_change_24h: float = 0.0,
    bid_depth_2pct: float = 0.0,
) -> dict:
    oi_mcap_ratio = (total_oi_usd / market_cap_usd) if market_cap_usd >= 100_000.0 else 0.0
    fragility_ratio = (bid_depth_2pct / total_oi_usd) if (bid_depth_2pct > 0 and total_oi_usd > 0) else 0.0

    stage = "─ DORMANT"
    verdict = "常规蓄水观察"
    strategy = "正常持有/观察"
    risk_level = "GREEN"
    is_squeeze = False
    is_divergence = False
    is_crash = False
    is_overheat = False

    if total_oi_usd >= 3000000 and (oi_change_24h <= -0.30 or (oi_change_24h <= -0.20 and price_change_24h <= -0.15)):
        stage = "💀 CASCADING-CRASH"
        verdict = f"单日去杠杆 {oi_change_24h*100:.1f}%，多杀多连环踩踏中"
        strategy = "🛑 严禁抄底接飞刀 / 物理阻断做多"
        risk_level = "BLACK"
        is_crash = True

    elif oi_mcap_ratio >= 2.0 or (total_oi_usd >= 10000000 and oi_mcap_ratio >= 1.0):
        is_overheat = True
        if price_change_24h >= -0.05 and oi_change_24h <= -0.15:
            stage = "🚨 FRAGILITY-DIVERGENCE"
            verdict = f"杠杆倍率 {oi_mcap_ratio:.1f}x 且出现顶背离 (ΔOI {oi_change_24h*100:.1f}%)"
            strategy = "🚨 极度高危 / 主力撤离 / 现货分批清仓"
            risk_level = "RED"
            is_divergence = True
        else:
            stage = "⚠️ FRAGILITY-OVERHEAT"
            verdict = f"OI/Mcap 达 {oi_mcap_ratio*100:.0f}%，衍生品极端拥挤火药桶"
            strategy = "⚠️ 警惕现货抽单闪崩 / 逢高止盈减仓"
            risk_level = "RED"

    elif total_oi_usd >= 5000000 and (oi_change_24h >= 0.80 or (oi_change_24h >= 0.35 and long_short_ratio <= 0.70)):
        stage = "🚀 SQUEEZE-EXPANSION"
        if long_short_ratio <= 0.60:
            verdict = f"OI激增 +{oi_change_24h*100:.1f}%，空头极度密集 (LSR {long_short_ratio:.2f}) 强逼空"
        else:
            verdict = f"OI单日翻倍扩张 (+{oi_change_24h*100:.1f}%)，多头资金强力推升"
        strategy = "⚡ 顺势紧跟多头 / 设定动态移动止盈"
        risk_level = "PURPLE"
        is_squeeze = True

    else:
        stage = "🌱 DORMANT-SETUP"
        verdict = "OI规模稳步运行，未见极端杠杆失衡"
        strategy = "👀 常规吸筹跟踪"
        risk_level = "GREEN"

    return {
        "symbol": symbol,
        "total_oi_usd": total_oi_usd,
        "market_cap_usd": market_cap_usd,
        "oi_mcap_ratio": oi_mcap_ratio,
        "oi_change_24h": oi_change_24h,
        "oi_change_1h": oi_change_1h,
        "funding_rate": funding_rate,
        "long_short_ratio": long_short_ratio,
        "mark_price": mark_price,
        "price_change_24h": price_change_24h,
        "bid_depth_2pct": bid_depth_2pct,
        "fragility_ratio": fragility_ratio,
        "stage": stage,
        "decision_verdict": verdict,
        "strategy": strategy,
        "risk_level": risk_level,
        "is_squeeze": is_squeeze,
        "is_divergence": is_divergence,
        "is_crash": is_crash,
        "is_overheat": is_overheat,
    }


def _load_latest_dex_maps(conn: sqlite3.Connection) -> dict[str, dict[str, dict]]:
    maps: dict[str, dict[str, dict]] = {
        "meta": {},
        "opus": {},
        "hop2": {},
        "th": {},
        "imp": {},
        "chain": {},
    }
    if _table_exists(conn, "meta_snapshots"):
        for r in conn.execute(
            """
            SELECT LOWER(token_address) AS addr, chain, meta_score, meta_verdict
            FROM meta_snapshots
            WHERE scan_time = (SELECT MAX(scan_time) FROM meta_snapshots)
            """
        ).fetchall():
            addr = str(r["addr"] or "").strip()
            if addr:
                maps["meta"][addr] = dict(r)
                if r["chain"]:
                    maps["chain"][addr] = str(r["chain"]).lower()
    if _table_exists(conn, "opus_snapshots"):
        for r in conn.execute(
            """
            SELECT LOWER(token_address) AS addr, chain, acc_confidence, dist_confidence, dex_verified_pct, phase
            FROM opus_snapshots
            WHERE scan_time = (SELECT MAX(scan_time) FROM opus_snapshots)
            """
        ).fetchall():
            addr = str(r["addr"] or "").strip()
            if addr:
                maps["opus"][addr] = dict(r)
                if addr not in maps["chain"] and r["chain"]:
                    maps["chain"][addr] = str(r["chain"]).lower()
    if _table_exists(conn, "hop2_tracking"):
        for r in conn.execute(
            """
            SELECT LOWER(token_address) AS addr, hop2_acc_count
            FROM hop2_tracking
            WHERE scan_time = (SELECT MAX(scan_time) FROM hop2_tracking)
            """
        ).fetchall():
            addr = str(r["addr"] or "").strip()
            if addr:
                maps["hop2"][addr] = dict(r)
    if _table_exists(conn, "token_history"):
        for r in conn.execute(
            """
            SELECT LOWER(token_address) AS addr, acc_delta, retention_72h
            FROM token_history
            WHERE computed_date = (SELECT MAX(computed_date) FROM token_history)
            """
        ).fetchall():
            addr = str(r["addr"] or "").strip()
            if addr:
                maps["th"][addr] = dict(r)
    if _table_exists(conn, "impulse_accumulation_snapshots"):
        for r in conn.execute(
            """
            SELECT LOWER(token_address) AS addr, rho_60d, quality_status, generated_at
            FROM impulse_accumulation_snapshots
            WHERE quality_status = 'PASS' AND rho_60d IS NOT NULL
            ORDER BY generated_at DESC
            """
        ).fetchall():
            addr = str(r["addr"] or "").strip()
            if addr and addr not in maps["imp"]:
                maps["imp"][addr] = dict(r)
    if _table_exists(conn, "token_names", schema="src_db"):
        for r in conn.execute(
            "SELECT LOWER(token_address) AS addr, LOWER(chain) AS ch FROM src_db.token_names WHERE token_address != ''"
        ).fetchall():
            addr = str(r["addr"] or "").strip()
            if addr and addr not in maps["chain"] and r["ch"]:
                maps["chain"][addr] = str(r["ch"])
    return maps


def get_5_snapshot_trajectories(
    conn: sqlite3.Connection,
    symbols: Optional[list[str]] = None,
    cal_map: Optional[dict[str, dict[str, Any]]] = None,
    latest_scan_time: Optional[str] = None,
    min_signal_oi_usd: float = MIN_SIGNAL_OI_USD,
) -> list[dict]:
    if not _table_exists(conn, "futures_snapshots", schema="src_db"):
        return []

    if cal_map is None:
        cal_map = load_latest_calibration(conn, horizon_hours=24)
    dex_maps = _load_latest_dex_maps(conn)

    # Fetch last 8 full batches once (O(1) batch query vs N per-symbol queries)
    batch_rows = conn.execute(
        """
        SELECT DISTINCT scan_time FROM src_db.futures_snapshots
        WHERE COALESCE(is_partial, 0) = 0
        ORDER BY scan_time DESC LIMIT 8
        """
    ).fetchall()
    scan_times = [str(r[0]) for r in batch_rows if r[0]]
    if len(scan_times) < 3:
        return []
    anchor_scan_time = latest_scan_time or scan_times[0]

    marks = ",".join("?" for _ in scan_times)
    sql = f"""
        SELECT scan_time, symbol, LOWER(COALESCE(token_address, '')) AS token_address,
               oi_value_usd, mark_price, funding_rate, long_short_ratio
        FROM src_db.futures_snapshots
        WHERE COALESCE(is_partial, 0) = 0
          AND oi_value_usd > 0 AND mark_price > 0
          AND scan_time IN ({marks})
    """
    params: list[Any] = list(scan_times)
    if symbols:
        sym_set = [str(s) for s in symbols if s]
        if not sym_set:
            return []
        sm = ",".join("?" for _ in sym_set)
        sql += f" AND symbol IN ({sm})"
        params.extend(sym_set)
    sql += " ORDER BY symbol, scan_time ASC"

    by_sym: dict[str, list[dict]] = collections.defaultdict(list)
    for r in conn.execute(sql, tuple(params)).fetchall():
        by_sym[str(r["symbol"])].append(dict(r))

    trajectories: list[dict] = []
    for raw_sym, arr in by_sym.items():
        if len(arr) < 3:
            continue
        w = arr[-5:]
        ts_list = [_parse_ts(x["scan_time"]) for x in w]
        if any(t is None for t in ts_list):
            continue
        span_h = (ts_list[-1] - ts_list[0]).total_seconds() / 3600.0
        if span_h <= 0.0 or span_h > MAX_WINDOW_SPAN_HOURS:
            continue
        step_gaps = [(ts_list[k] - ts_list[k - 1]).total_seconds() / 3600.0 for k in range(1, len(ts_list))]
        if step_gaps and max(step_gaps) > MAX_STEP_GAP_HOURS:
            continue

        ois_usd = [float(x["oi_value_usd"]) for x in w]
        ois_m = [o / 1e6 for o in ois_usd]
        pxs = [float(x["mark_price"]) for x in w]
        if any(o <= 0.0 for o in ois_usd) or any(p <= 0.0 for p in pxs):
            continue

        step_pct = [(ois_usd[k] - ois_usd[k - 1]) / ois_usd[k - 1] * 100.0 for k in range(1, len(ois_usd))]
        up_steps = 0
        for sp in reversed(step_pct):
            if sp > 0.0:
                up_steps += 1
            else:
                break
        dn_steps = 0
        for sp in reversed(step_pct):
            if sp < 0.0:
                dn_steps += 1
            else:
                break

        init_oi_m, curr_oi_m = ois_m[0], ois_m[-1]
        delta_oi_m = curr_oi_m - init_oi_m
        pct5 = (delta_oi_m / init_oi_m * 100.0) if init_oi_m > 0 else 0.0
        pct4 = ((ois_usd[-1] - ois_usd[-4]) / ois_usd[-4] * 100.0) if len(ois_usd) >= 4 else pct5
        pct3 = ((ois_usd[-1] - ois_usd[-3]) / ois_usd[-3] * 100.0) if len(ois_usd) >= 3 else pct5
        px_pct5 = (pxs[-1] - pxs[0]) / pxs[0] * 100.0
        px_pct3 = ((pxs[-1] - pxs[-3]) / pxs[-3] * 100.0) if len(pxs) >= 3 else px_pct5

        n_w = len(ois_m)
        mean_oi = sum(ois_m) / n_w
        variance = sum((x - mean_oi) ** 2 for x in ois_m) / n_w
        std_oi = math.sqrt(variance)
        sigma_norm = (std_oi / mean_oi) if mean_oi > 0 else 0.0

        # OLS linearity R^2 and normalized slope (% per step)
        xs = list(range(n_w))
        mx = (n_w - 1) / 2.0
        cov = sum((xs[k] - mx) * (ois_m[k] - mean_oi) for k in range(n_w))
        vx = sum((xs[k] - mx) ** 2 for k in range(n_w))
        vy = sum((ois_m[k] - mean_oi) ** 2 for k in range(n_w))
        r2 = (cov * cov) / (vx * vy) if (vx > 0 and vy > 0) else 0.0
        slope_pct = ((cov / vx) / mean_oi * 100.0) if (vx > 0 and mean_oi > 0) else 0.0

        curr_fr = float(w[-1]["funding_rate"] or 0.0)
        curr_lsr = float(w[-1]["long_short_ratio"] or 1.0)
        curr_oi_usd = ois_usd[-1]
        addr = str(w[-1]["token_address"] or "").lower().strip()
        bare_sym = _strip_usdt(raw_sym)
        chain = dex_maps["chain"].get(addr, "")

        # Match the 4 empirically validated OI trajectory signals (strict 5-snap & OI >= $3M)
        matched: list[str] = []
        if len(w) >= 5 and curr_oi_usd >= min_signal_oi_usd:
            if up_steps >= 3 and pct5 >= 10.0 and -8.0 <= px_pct5 <= 8.0 and curr_fr >= 0.0:
                matched.append("L1_STEALTH_ACC")
            if pct5 >= 15.0 and curr_lsr < 1.0 and curr_fr >= 0.0 and px_pct5 >= -5.0:
                matched.append("L2_LOW_LSR_SQUEEZE")
            if ((pct3 <= -10.0 and px_pct3 >= 0.0) or (pct5 <= -10.0 and px_pct5 >= 0.0)) and curr_fr > EXTREME_NEG_FR_RAW:
                matched.append("S1_TOP_DIV")
            if -30.0 <= pct5 <= -10.0 and EXTREME_NEG_FR_RAW < curr_fr < 0.0:
                matched.append("S2_NEGFR_DELEV")

        # Lookup aligned latest DEX features & compute zero-hardcode dynamic scores
        m_row = dex_maps["meta"].get(addr) or {}
        o_row = dex_maps["opus"].get(addr) or {}
        h_row = dex_maps["hop2"].get(addr) or {}
        th_row = dex_maps["th"].get(addr) or {}
        imp_row = dex_maps["imp"].get(addr) or {}
        dist_flag = 1.0 if (
            "DIST" in str(m_row.get("meta_verdict") or "").upper()
            or str(o_row.get("phase") or "").lower() in ("topping", "distribution", "markdown")
        ) else 0.0

        norm_feats = normalize_features_for_scoring(
            pct5=pct5,
            pct3=pct3,
            px_pct5=px_pct5,
            acc_delta=th_row.get("acc_delta"),
            ret72=th_row.get("retention_72h"),
            opus_acc_conf=o_row.get("acc_confidence"),
            opus_dist_conf=o_row.get("dist_confidence"),
            dex_verified_pct=o_row.get("dex_verified_pct"),
            hop2_acc_count=h_row.get("hop2_acc_count"),
            dist_flag=dist_flag,
        )
        scored = compute_composite_scores(norm_feats, cal_map)
        lock_rho = float(imp_row["rho_60d"]) if imp_row.get("rho_60d") is not None else None
        lock_thr = scored.get("whale_lock_rho_threshold")
        whale_lock_guard = 1 if (lock_rho is not None and lock_thr is not None and lock_rho >= float(lock_thr)) else 0
        double_short_res = 1 if (
            scored.get("dist_resonance_active")
            and dist_flag > 0.0
            and -30.0 <= pct5 <= -10.0
        ) else 0

        traj_str = " → ".join([f"${x:.1f}M" for x in ois_m])
        if "S1_TOP_DIV" in matched:
            thesis = "🚨 顶背离无量撤退 (价坚OI降)"
        elif "L2_LOW_LSR_SQUEEZE" in matched:
            thesis = "🚀 低多空比逼空点火"
        elif "L1_STEALTH_ACC" in matched:
            thesis = "🌱 潜伏吸筹连增 (横盘蓄势)"
        elif "S2_NEGFR_DELEV" in matched:
            thesis = "💀 负费率有序去杠杆"
        elif pct5 >= 40.0 and sigma_norm >= 0.15:
            thesis = "🚀 杠杆强力扩张逼空 (加速拉升)"
        elif pct5 <= -30.0:
            thesis = "💀 极端去杠杆 (谨防反抽陷阱)"
        elif pct5 <= -15.0 and sigma_norm >= 0.08:
            thesis = "🚨 高位持续拐头流失 (出货观察)"
        elif sigma_norm >= 0.30:
            thesis = "⚡ 多空激烈拉锯博弈 (洗盘剧烈)"
        else:
            thesis = "🌱 稳步沉淀蓄水 (低波动运行)"

        trajectories.append(
            {
                "scan_time": str(w[-1]["scan_time"] or anchor_scan_time),
                "symbol": bare_sym,
                "contract_symbol": raw_sym,
                "chain": chain,
                "token_address": addr,
                "trajectory_str": traj_str,
                "init_oi": init_oi_m,
                "curr_oi": curr_oi_m,
                "oi_usd": curr_oi_usd,
                "oi_init_usd": ois_usd[0],
                "delta_oi": delta_oi_m,
                "pct_oi": pct5,
                "pct3": round(pct3, 2),
                "pct4": round(pct4, 2),
                "pct5": round(pct5, 2),
                "up_steps": up_steps,
                "dn_steps": dn_steps,
                "px_pct3": round(px_pct3, 2),
                "px_pct5": round(px_pct5, 2),
                "mark_price": float(pxs[-1]),
                "funding_rate": curr_fr,
                "long_short_ratio": curr_lsr,
                "std_oi": std_oi,
                "sigma_norm": sigma_norm,
                "r2_linearity": round(r2, 3),
                "slope_pct": round(slope_pct, 2),
                "span_hours": round(span_h, 2),
                "oi_delta_bucket": _oi_delta_bucket(pct5),
                "matched_signals": ",".join(matched),
                "signal_tag": matched[0] if matched else "",
                "long_composite_score": scored["long_composite_score"],
                "short_composite_score": scored["short_composite_score"],
                "double_short_resonance": double_short_res,
                "whale_lock_guard": whale_lock_guard,
                "lock_rho": round(lock_rho, 4) if lock_rho is not None else None,
                "lock_rho_threshold": lock_thr,
                "weight_mode": scored["weight_mode"],
                "calibration_status": scored["calibration_status"],
                "thesis": thesis,
            }
        )

    # Prioritize rows matching validated signals, then by |pct5|
    trajectories.sort(key=lambda x: (1 if x["matched_signals"] else 0, abs(x["pct_oi"])), reverse=True)
    return trajectories


def persist_oi_trajectories(conn: sqlite3.Connection, trajectories: list[dict], scan_time: str) -> int:
    if not trajectories or not scan_time:
        return 0
    for attempt in range(3):
        try:
            conn.execute("BEGIN IMMEDIATE")
            ensure_oi_trajectory_tables(conn)
            conn.execute("DELETE FROM oi_trajectory_snapshots WHERE scan_time = ?", (scan_time,))
            conn.executemany(
                """
                INSERT INTO oi_trajectory_snapshots (
                    scan_time, symbol, contract_symbol, chain, token_address,
                    oi_usd, oi_init_usd, pct3, pct4, pct5,
                    up_steps, dn_steps, px_pct3, px_pct5, mark_price,
                    funding_rate, long_short_ratio, std_oi_m, sigma_norm, r2_linearity,
                    slope_pct, span_hours, oi_delta_bucket, matched_signals, signal_tag,
                    long_composite_score, short_composite_score, double_short_resonance,
                    whale_lock_guard, lock_rho, lock_rho_threshold,
                    weight_mode, calibration_status, thesis, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        scan_time,
                        t["symbol"],
                        t["contract_symbol"],
                        t["chain"],
                        t["token_address"],
                        t["oi_usd"],
                        t["oi_init_usd"],
                        t["pct3"],
                        t["pct4"],
                        t["pct5"],
                        t["up_steps"],
                        t["dn_steps"],
                        t["px_pct3"],
                        t["px_pct5"],
                        t["mark_price"],
                        t["funding_rate"],
                        t["long_short_ratio"],
                        t["std_oi"],
                        t["sigma_norm"],
                        t["r2_linearity"],
                        t["slope_pct"],
                        t["span_hours"],
                        t["oi_delta_bucket"],
                        t["matched_signals"],
                        t["signal_tag"],
                        t["long_composite_score"],
                        t["short_composite_score"],
                        t["double_short_resonance"],
                        t["whale_lock_guard"],
                        t["lock_rho"],
                        t["lock_rho_threshold"],
                        t["weight_mode"],
                        t["calibration_status"],
                        t["thesis"],
                        __import__("datetime").datetime.now(__import__("datetime").timezone(__import__("datetime").timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
                    )
                    for t in trajectories
                ],
            )
            conn.execute("COMMIT")
            return len(trajectories)
        except sqlite3.OperationalError as e:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            if "locked" in str(e).lower() and attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
    return 0


def run_leverage_crash_scan(
    sum_db_path: str = None,
    src_db_path: str = None,
    persist_trajectories: bool = False,
    run_calibration: bool = False,
) -> dict:
    if run_calibration:
        try:
            run_oi_dex_calibration(sum_db_path=sum_db_path, src_db_path=src_db_path, persist=True)
        except Exception as e:
            logger.warning(f"OI×DEX 60d 校准失败（继续使用既有/等权回退）: {e}")

    conn = get_db_connections(sum_db_path, src_db_path)
    try:
        latest_ft_time = get_full_futures_scan_time(conn, "src_db.futures_snapshots")
        if latest_ft_time:
            cur = conn.execute(
                """
                SELECT
                    f.symbol,
                    f.token_address,
                    f.oi_value_usd as total_oi_usd,
                    COALESCE(NULLIF(a.market_cap_usd, 0), tn.market_cap_usd, 0.0) as market_cap_usd,
                    f.oi_change_24h,
                    f.oi_change_1h,
                    f.funding_rate,
                    f.long_short_ratio,
                    f.mark_price,
                    f.scan_time
                FROM src_db.futures_snapshots f
                LEFT JOIN (
                    SELECT symbol, market_cap_usd
                    FROM alpha_oi_daily_tracking
                    GROUP BY symbol
                    HAVING id = MAX(id)
                ) a ON f.symbol = a.symbol
                LEFT JOIN (
                    SELECT UPPER(symbol) as usym, MAX(market_cap_usd) as market_cap_usd
                    FROM src_db.token_names
                    WHERE market_cap_usd > 0
                    GROUP BY UPPER(symbol)
                ) tn ON tn.usym = REPLACE(UPPER(f.symbol), 'USDT', '')
                WHERE f.scan_time = ? AND COALESCE(f.is_partial, 0) = 0
                """,
                (latest_ft_time,),
            )
            rows = cur.fetchall()
        else:
            rows = []
    except Exception as e:
        logger.error(f"查询 futures_snapshots 失败: {e}")
        rows = []
        latest_ft_time = None

    gecko_mcap_map: dict[str, float] = {}
    try:
        for gr in conn.execute(
            """
            SELECT LOWER(token_address) as addr, COALESCE(NULLIF(market_cap_usd, 0), fdv_usd, 0) as mc
            FROM src_db.gecko_market_data
            WHERE COALESCE(NULLIF(market_cap_usd, 0), fdv_usd, 0) > 0
            ORDER BY scan_time DESC
            """
        ).fetchall():
            if gr["addr"] and gr["addr"] not in gecko_mcap_map:
                gecko_mcap_map[gr["addr"]] = float(gr["mc"])
    except Exception:
        pass

    items = []
    for r in rows:
        row_dict = dict(r)
        if not (row_dict.get("market_cap_usd") or 0) and row_dict.get("token_address"):
            row_dict["market_cap_usd"] = gecko_mcap_map.get(str(row_dict["token_address"]).lower(), 0.0)
        classified = classify_state_and_risk(
            symbol=row_dict["symbol"],
            total_oi_usd=row_dict["total_oi_usd"] or 0.0,
            market_cap_usd=row_dict["market_cap_usd"] or 0.0,
            oi_change_24h=row_dict["oi_change_24h"] or 0.0,
            oi_change_1h=row_dict["oi_change_1h"] or 0.0,
            funding_rate=row_dict["funding_rate"] or 0.0,
            long_short_ratio=row_dict["long_short_ratio"] or 1.0,
            mark_price=row_dict["mark_price"] or 0.0,
        )
        items.append(classified)

    overheat_list = sorted(
        [x for x in items if x["is_overheat"] or x["total_oi_usd"] >= 10000000],
        key=lambda x: (x["oi_mcap_ratio"] if x["oi_mcap_ratio"] < 99 else 99, x["total_oi_usd"]),
        reverse=True,
    )
    divergence_list = sorted(
        [x for x in items if x["oi_change_24h"] <= -0.15 and x["total_oi_usd"] >= 2000000],
        key=lambda x: x["oi_change_24h"],
    )
    crash_list = sorted([x for x in items if x["is_crash"]], key=lambda x: x["oi_change_24h"])
    squeeze_list = sorted([x for x in items if x["is_squeeze"]], key=lambda x: x["oi_change_24h"], reverse=True)

    cal_map = load_latest_calibration(conn, horizon_hours=24)
    # Full-universe 5-snapshot trajectory evaluation (no hardcoded 9-coin cap)
    trajectory_all = get_5_snapshot_trajectories(
        conn, symbols=None, cal_map=cal_map, latest_scan_time=latest_ft_time
    )
    persisted_n = 0
    if persist_trajectories and latest_ft_time and trajectory_all:
        persisted_n = persist_oi_trajectories(conn, trajectory_all, latest_ft_time)

    cal_l = cal_map.get("LONG") or {}
    cal_s = cal_map.get("SHORT") or {}
    cal_summary = {
        "scan_time": cal_l.get("scan_time") or cal_s.get("scan_time") or "",
        "weight_mode": cal_l.get("weight_mode") or cal_s.get("weight_mode") or "EQUAL_FALLBACK",
        "status": cal_l.get("status") or cal_s.get("status") or "CALIBRATION_MISSING",
        "sample_n": cal_l.get("sample_n") or 0,
        "weeks_n": cal_l.get("weeks_n") or 0,
        "long_weights": cal_l.get("weights_icir") if (cal_l.get("weight_mode") != "IC") else cal_l.get("weights_ic"),
        "short_weights": cal_s.get("weights_icir") if (cal_s.get("weight_mode") != "IC") else cal_s.get("weights_ic"),
        "dist_cond_lift_24h": cal_s.get("dist_cond_lift_24h"),
        "dist_resonance_active": int(cal_s.get("dist_resonance_active") or 0),
        "whale_lock_rho_threshold": cal_s.get("whale_lock_rho_threshold"),
        "whale_lock_quantile": cal_s.get("whale_lock_quantile", 0.5),
    }

    trajectory_signals = [t for t in trajectory_all if t.get("matched_signals")]
    conn.close()
    return {
        "scan_time": latest_ft_time,
        "overheat_top": overheat_list[:15],
        "divergence_top": divergence_list[:15],
        "crash_top": crash_list[:15],
        "squeeze_top": squeeze_list[:15],
        "trajectory_top": trajectory_all[:20],
        "trajectory_signals": trajectory_signals,
        "trajectory_persisted": persisted_n,
        "calibration_summary": cal_summary,
        "total_scanned": len(items),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Screen 11 高杠杆与看板 D 5轮演进轨迹扫描")
    parser.add_argument("--calibrate", action="store_true", help="先执行 60d OI×DEX 动态权重校准")
    parser.add_argument("--persist", action="store_true", help="落盘 oi_trajectory_snapshots")
    args = parser.parse_args()
    res = run_leverage_crash_scan(persist_trajectories=args.persist, run_calibration=args.calibrate)
    print(f"扫描完成: scan_time={res.get('scan_time')} total={res['total_scanned']} traj_top={len(res['trajectory_top'])} sig_hits={len(res.get('trajectory_signals', []))} persisted={res.get('trajectory_persisted', 0)}")
    print(f"校准摘要: {res.get('calibration_summary')}")
    for t in res.get("trajectory_signals", [])[:10]:
        print(f"  [SIG] {t['symbol']}: {t['matched_signals']} | Δ5={t['pct5']:+.1f}% Δ3={t['pct3']:+.1f}% px5={t['px_pct5']:+.1f}% LSR={t['long_short_ratio']:.2f} FR={t['funding_rate']*100:+.4f}% | L={t['long_composite_score']} S={t['short_composite_score']} lock={t['whale_lock_guard']} res={t['double_short_resonance']}")

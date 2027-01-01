#!/usr/bin/env python3
"""
audit_p2_phase4_backtest.py — Phase 4 (P2/V2.1) 严格无穿越回放与新旧偏差白盒审计脚本

强制只读（file:...?mode=ro + PRAGMA query_only=ON），绝不修改任何生产库。
硬隔离 paper_mode=0 与 paper_mode=1，禁止混算。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
MV_DIR = str(ROOT / "meta-verdict")
if MV_DIR not in sys.path:
    sys.path.insert(0, MV_DIR)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import arbitrator as arb  # noqa: E402
import price_fit_radar as pfr  # noqa: E402
import trend_analyzer as ta  # noqa: E402
import report_generator as rg  # noqa: E402
from collector import TokenEngineData  # noqa: E402
from asof_price_metrics import compute_asof_price_metrics  # noqa: E402
from coverage_helper import compute_flow_coverage  # noqa: E402

DEFAULT_BATCHES = [
    "2026-12-29 18:22:32",
    "2026-12-31 05:22:12",
    "2026-12-31 19:38:17",
    "2027-01-01 05:25:28",
]


def _ro_conn(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30.0)
    c.execute("PRAGMA query_only=ON")
    c.row_factory = sqlite3.Row
    return c


def _load_cex_asof(src_c: sqlite3.Connection, as_of: str) -> tuple[str | None, dict[str, dict[str, Any]]]:
    cols = {r[1] for r in src_c.execute("PRAGMA table_info(cex_flow_snapshots)").fetchall()}
    has_created = "created_at" in cols
    if has_created:
        row = src_c.execute(
            "SELECT batch_date FROM cex_flow_snapshots "
            "WHERE COALESCE(NULLIF(created_at, ''), batch_date) <= ? "
            "ORDER BY COALESCE(NULLIF(created_at, ''), batch_date) DESC, batch_date DESC LIMIT 1",
            (as_of,),
        ).fetchone()
    else:
        row = src_c.execute(
            "SELECT MAX(batch_date) FROM cex_flow_snapshots WHERE batch_date <= ?",
            (as_of,),
        ).fetchone()
    bdate = row[0] if row and row[0] else None
    if not bdate:
        return None, {}
    opt = [
        c for c in (
            "qty_net_flow_usd", "valuation_drift_usd",
            "window_min_h", "window_max_h", "exchange_count", "flow_basis",
        )
        if c in cols
    ]
    sel = "item_name, inflow_usd, outflow_usd, net_flow_usd, tx_count, ticket_avg_usd"
    if opt:
        sel += ", " + ", ".join(opt)
    tmap: dict[str, dict[str, Any]] = {}
    for r in src_c.execute(
        f"SELECT {sel} FROM cex_flow_snapshots WHERE batch_date=? AND category='TOKEN'",
        (bdate,),
    ).fetchall():
        d = dict(r)
        if not d.get("flow_basis"):
            d["flow_basis"] = (
                "TX_OBSERVED"
                if ((d.get("tx_count") or 0) > 0 or (d.get("ticket_avg_usd") or 0) > 0)
                else "VALUATION_DIFF_PROXY"
            )
        tmap[str(r["item_name"]).upper()] = d
    return bdate, tmap


def _load_hist_map(sum_c: sqlite3.Connection, bts: str) -> dict[tuple[str, str], list[float]]:
    hist_rows = sum_c.execute(
        """SELECT chain, lower(token_address) AS addr, meta_score, scan_time
           FROM meta_snapshots
           WHERE scan_time < ?
           ORDER BY scan_time DESC LIMIT 2000""",
        (bts,),
    ).fetchall()
    hist_map: dict[tuple[str, str], list[float]] = {}
    for hr in hist_rows:
        k = (str(hr["chain"] or "").lower(), str(hr["addr"] or "").lower())
        lst = hist_map.setdefault(k, [])
        if len(lst) < 5 and hr["meta_score"] is not None:
            lst.append(float(hr["meta_score"]))
    return hist_map


def _load_th_maps(sum_c: sqlite3.Connection, bts: str) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, dict[str, Any]], str]:
    """严格优先 token_history_v2（带完整 batch_scan_time <= bts），无秒级时戳时显式标 LEGACY_DAILY_ONLY。"""
    b_date_only = bts[:10]
    has_v2 = sum_c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='token_history_v2'"
    ).fetchone() is not None
    tbl = "token_history_v2" if (has_v2 and getattr(config, "TOKEN_HISTORY_V2_READ_ENABLED", True)) else "token_history"
    cols = {r[1] for r in sum_c.execute(f"PRAGMA table_info({tbl})").fetchall()}
    has_bst = "batch_scan_time" in cols
    th_map: dict[tuple[str, str], dict[str, Any]] = {}
    th_addr_map: dict[str, dict[str, Any]] = {}
    precision = "EXACT_BATCH_TS"
    if has_bst:
        rows = sum_c.execute(
            f"SELECT chain, token_address, price_now_ret, retention_7d, resilience_index, "
            f"rolling_7d_ret, signal_first_seen, computed_date, batch_scan_time "
            f"FROM {tbl} "
            f"WHERE (LENGTH(COALESCE(batch_scan_time, '')) > 10 AND batch_scan_time <= ?) "
            f"   OR (LENGTH(COALESCE(batch_scan_time, '')) <= 10 AND computed_date <= ?) "
            f"ORDER BY computed_date ASC, (LENGTH(COALESCE(batch_scan_time, '')) > 0) ASC, COALESCE(batch_scan_time, '') ASC",
            (bts, b_date_only),
        ).fetchall()
        precision = "LEGACY_DAILY_ONLY"
        for tr in rows:
            d_tr = dict(tr)
            if len(str(d_tr.get("batch_scan_time") or "")) > 10:
                precision = "MIXED_WITH_BATCH_TS"
            ak = str(tr["token_address"] or "").lower()
            ck = str(tr["chain"] or "").lower()
            if ck:
                th_map[(ck, ak)] = d_tr
            else:
                th_addr_map[ak] = d_tr
    else:
        rows = sum_c.execute(
            f"SELECT chain, token_address, price_now_ret, retention_7d, resilience_index, "
            f"rolling_7d_ret, signal_first_seen, computed_date "
            f"FROM {tbl} WHERE computed_date <= ? ORDER BY computed_date ASC",
            (b_date_only,),
        ).fetchall()
        precision = "LEGACY_DAILY_ONLY"
        for tr in rows:
            d_tr = dict(tr)
            ak = str(tr["token_address"] or "").lower()
            ck = str(tr["chain"] or "").lower()
            if ck:
                th_map[(ck, ak)] = d_tr
            else:
                th_addr_map[ak] = d_tr
    return th_map, th_addr_map, precision


def _select_legacy_gecko_row(src_c: sqlite3.Connection, ch: str, addr: str, as_of: str) -> sqlite3.Row | None:
    mkt_rows = src_c.execute(
        "SELECT price_usd, reserve_usd, volume_24h, vl_ratio, market_cap_usd, fdv_usd "
        "FROM gecko_market_data "
        "WHERE chain=? AND token_address=? AND price_usd>0 AND scan_time<=? "
        "ORDER BY scan_time DESC LIMIT 20",
        (ch, addr, as_of),
    ).fetchall()
    if not mkt_rows:
        mkt_rows = src_c.execute(
            "SELECT price_usd, reserve_usd, volume_24h, vl_ratio, market_cap_usd, fdv_usd "
            "FROM gecko_market_data "
            "WHERE LOWER(chain)=? AND LOWER(token_address)=? AND price_usd>0 AND scan_time<=? "
            "ORDER BY scan_time DESC LIMIT 20",
            (ch.lower(), addr.lower(), as_of),
        ).fetchall()
    if not mkt_rows:
        return None
    for mr in mkt_rows:
        r_usd = float(mr["reserve_usd"] or 0.0)
        v_24h = float(mr["volume_24h"] or 0.0)
        if r_usd > 5e7 and v_24h < max(5000.0, r_usd * 1e-4):
            continue
        if v_24h <= 0 and any(float(x["volume_24h"] or 0.0) > 0 for x in mkt_rows):
            continue
        return mr
    return mkt_rows[0]


def _build_token_data(
    row: sqlite3.Row,
    th_row: dict[str, Any] | None,
    uni_row: dict[str, Any] | None,
    hop2_pct: float,
    hist_seq: list[float],
    src_c: sqlite3.Connection,
    bh_cols: set[str],
    as_of: str,
    asof_m: dict[str, Any],
    *,
    use_primary_pool_quote: bool = False,
    recompute_single_snap_ahp: bool = False,
    opus_row: dict[str, Any] | None = None,
    cb_row: dict[str, Any] | None = None,
    uni_full_row: dict[str, Any] | None = None,
) -> TokenEngineData:
    ch = str(row["chain"] or "")
    addr = str(row["token_address"] or "")
    sym = str(row["token_symbol"] or "?")
    ms_keys = set(row.keys())

    p_ret = None
    ref_date = None
    ref_age = None
    ret7 = 0.0
    r7_legacy = None
    resilience_idx = None
    if th_row:
        if th_row.get("price_now_ret") is not None:
            p_ret = round(float(th_row["price_now_ret"]), 2)
        if th_row.get("retention_7d") is not None:
            ret7 = round(float(th_row["retention_7d"]), 2)
        if th_row.get("resilience_index") is not None:
            resilience_idx = round(float(th_row["resilience_index"]), 2)
        if th_row.get("rolling_7d_ret") is not None:
            r7_legacy = round(float(th_row["rolling_7d_ret"]), 2)
        sfs = th_row.get("signal_first_seen")
        if sfs:
            ref_date = str(sfs)[:10]
            try:
                cd = str(th_row.get("computed_date") or as_of)[:10]
                ref_age = max(0, (datetime.strptime(cd, "%Y-%m-%d") - datetime.strptime(ref_date, "%Y-%m-%d")).days)
            except Exception:
                ref_age = None

    if "price_now_ret" in ms_keys and row["price_now_ret"] is not None:
        p_ret = round(float(row["price_now_ret"]), 2)
    elif "price_now_ret" in ms_keys and row["price_now_ret"] is None:
        p_ret = None
    if "price_ref_date" in ms_keys and row["price_ref_date"]:
        ref_date = str(row["price_ref_date"])[:10]
    if "price_ref_age_days" in ms_keys and row["price_ref_age_days"] is not None:
        ref_age = int(row["price_ref_age_days"])
    if "rolling_7d_ret" in ms_keys and row["rolling_7d_ret"] is not None:
        r7_legacy = round(float(row["rolling_7d_ret"]), 2)
    if "resilience_index" in ms_keys and row["resilience_index"] is not None:
        resilience_idx = round(float(row["resilience_index"]), 2)

    acc_hold_pct = None
    _has_first3 = bool(str(row["master_signal"] or "") or str(row["opus_verdict"] or "") or str(row["unified_signal"] or ""))
    if _has_first3 and uni_row and uni_row.get("acc_hold_pct") is not None:
        acc_hold_pct = round(float(uni_row["acc_hold_pct"]), 4)

    acc_cnt_latest = 0
    s3 = " AND COALESCE(gecko_gate_reason, '') NOT LIKE '%s3_blocked=1%'" if "gecko_gate_reason" in bh_cols else ""
    mx_r = src_c.execute(
        f"SELECT MAX(snapshot_time) FROM bubblemap_holders WHERE chain=? AND token_address=? AND snapshot_time<=?{s3}",
        (ch, addr, as_of),
    ).fetchone()
    if mx_r and mx_r[0]:
        ah = src_c.execute(
            f"SELECT SUM(CASE WHEN is_accumulating=1 THEN 1 ELSE 0 END), "
            f"SUM(CASE WHEN is_accumulating=1 THEN hold_percentage ELSE 0 END) "
            f"FROM bubblemap_holders WHERE chain=? AND token_address=? AND snapshot_time=?{s3}",
            (ch, addr, mx_r[0]),
        ).fetchone()
        if ah:
            acc_cnt_latest = int(ah[0] or 0)
            if (acc_hold_pct is None or (recompute_single_snap_ahp and acc_hold_pct == 0.0 and ah[1] is not None and float(ah[1]) > 0)) and ah[1] is not None:
                acc_hold_pct = round(float(ah[1]), 4)

    # 精确还原引擎原始信号与分项
    m_sig = str(row["master_signal"] or "")
    u_sig = str(row["unified_signal"] or "")
    w_lvl = str(row["whale_level"] or "")
    o_ver = str(row["opus_verdict"] or "")
    cb_ver = str(row["cb_verdict"] or "")
    o_sc = float(row["opus_score"] or 0.0)

    if opus_row:
        o_acc_c = float(opus_row.get("acc_confidence") or 0.0)
        o_dist_c = float(opus_row.get("dist_confidence") or 0.0)
    else:
        o_acc_c = round(o_sc * 50.0, 2) if o_sc > 0 else 0.0
        o_dist_c = round(abs(o_sc) * 50.0, 2) if o_sc < 0 else 0.0

    # 从快照还原 fresh_* 与 low_cov
    f_1_7 = int(row["fresh_1_7d_count"] or 0) if "fresh_1_7d_count" in ms_keys else 0
    f_1 = int(row["fresh_1d_count"] or 0) if "fresh_1d_count" in ms_keys else 0
    f_2 = int(row["fresh_2d_count"] or 0) if "fresh_2d_count" in ms_keys else 0
    f_3 = int(row["fresh_3d_count"] or 0) if "fresh_3d_count" in ms_keys else 0
    f_4_7 = int(row["fresh_4_7d_count"] or 0) if "fresh_4_7d_count" in ms_keys else 0
    f_hp = float(row["fresh_1_7d_hold_pct"] or 0.0) if "fresh_1_7d_hold_pct" in ms_keys else 0.0

    flow_cov = 1.0
    if mx_r and mx_r[0] and "buy_amt_usd" in bh_cols:
        h_cols = [c for c in ("is_cex", "is_dex", "is_contract", "is_supernode", "buy_amt_usd") if c in bh_cols]
        h_rows = [
            dict(hr) for hr in src_c.execute(
                f"SELECT {', '.join(h_cols)} FROM bubblemap_holders WHERE chain=? AND token_address=? AND snapshot_time=?{s3}",
                (ch, addr, mx_r[0]),
            ).fetchall()
        ]
        flow_cov = compute_flow_coverage(h_rows)
    low_cov = (
        flow_cov < 0.50
        or str(row["meta_verdict"] or "") == "INSUFFICIENT_FLOW_COVERAGE"
        or str(row["lifecycle_status"] or "") == "INSUFFICIENT_FLOW_COVERAGE"
    )
    cov_gate = "INSUFFICIENT_FLOW_COVERAGE" if low_cov else "PASS"

    # 若 hop2_tracking 无记录但线上快照有正 hop2_score，保留最小一致兜底
    h2_sc = float(row["hop2_score"] or 0.0)
    if hop2_pct <= 0.0 and h2_sc > 0:
        hop2_pct = 0.25 if h2_sc >= 1.4 else (0.15 if h2_sc >= 0.9 else 0.08)

    # 行情：旧基线 vs 主池唯一化
    g_last = _select_legacy_gecko_row(src_c, ch, addr, as_of)
    if use_primary_pool_quote and asof_m.get("price_as_of") is not None:
        px = float(asof_m.get("price_as_of") or 0.0)
        res_usd = float(asof_m.get("primary_reserve_usd") or 0.0)
        vol_24 = float(asof_m.get("primary_volume_24h") or 0.0)
        vl = float(asof_m.get("primary_vl_ratio") or 0.0)
    else:
        px = float((g_last["price_usd"] if g_last else 0.0) or asof_m.get("price_as_of") or 0.0)
        res_usd = float(g_last["reserve_usd"] or 0.0) if g_last else 0.0
        vol_24 = float(g_last["volume_24h"] or 0.0) if g_last else 0.0
        vl = float(g_last["vl_ratio"] or 0.0) if g_last else 0.0

    inst_hold = float(uni_full_row.get("institutional_hold") or 0.0) if uni_full_row else 0.0
    cex_hold = float(uni_full_row.get("cex_hold_pct") or 0.0) if uni_full_row else 0.0
    cex_delta = float(uni_full_row.get("cex_delta_pct") or 0.0) if uni_full_row else 0.0
    cb_windfall = float(cb_row.get("windfall_pct") or 0.0) if cb_row else 0.0
    cb_gecko = float(cb_row.get("gecko_price") or 0.0) if cb_row else 0.0
    cb_vwap = float(cb_row.get("vwap") or 0.0) if cb_row else 0.0

    t = TokenEngineData(
        chain=ch,
        token_address=addr,
        token_symbol=sym,
        master_signal=m_sig,
        opus_verdict=o_ver,
        opus_acc_conf=o_acc_c,
        opus_dist_conf=o_dist_c,
        unified_signal=u_sig,
        whale_level=w_lvl,
        cb_verdict=cb_ver,
        cb_gecko_price=cb_gecko,
        cb_vwap=cb_vwap,
        cb_windfall_pct=cb_windfall,
        cex_hold_pct=cex_hold,
        cex_delta_pct=cex_delta,
        institutional_hold=inst_hold,
        price_usd=px,
        reserve_usd=res_usd,
        volume_24h=vol_24,
        vl_ratio=vl,
        price_now_ret=p_ret,
        price_ref_date=ref_date,
        price_ref_age_days=ref_age,
        rolling_7d_ret=r7_legacy,
        retention_7d=ret7,
        resilience_index=resilience_idx,
        acc_count_latest=acc_cnt_latest,
        acc_hold_pct=acc_hold_pct,
        fresh_1_7d_count=f_1_7,
        fresh_1d_count=f_1,
        fresh_2d_count=f_2,
        fresh_3d_count=f_3,
        fresh_4_7d_count=f_4_7,
        fresh_1_7d_hold_pct=f_hp,
        hold_delta_72h_pct=float(row["hold_delta_72h_pct"]) if ("hold_delta_72h_pct" in ms_keys and row["hold_delta_72h_pct"] is not None) else None,
        hist_scores=list(hist_seq),
        series_std=round(float(np.std(hist_seq)), 2) if len(hist_seq) >= 2 else 0.0,
        flow_coverage=flow_cov,
        coverage_gate=cov_gate,
        price_as_of_ts=asof_m.get("price_as_of_ts"),
        ret_24h_asof=asof_m.get("ret_24h_asof"),
        rolling_7d_ret_strict=asof_m.get("rolling_7d_ret_strict"),
        drawdown_30d_pct=asof_m.get("drawdown_30d_pct"),
    )
    # Stage B 扩展字段兼容注入（若当前代码版本支持）
    for ext_k in ("avail_peak_dd_pct", "avail_span_days", "price_staleness", "price_completeness", "primary_pool"):
        if hasattr(t, ext_k):
            setattr(t, ext_k, asof_m.get(ext_k))
    if hasattr(t, "asof_evaluated"):
        t.asof_evaluated = True
    t._hop2_pct_replay = hop2_pct  # type: ignore[attr-defined]
    return t


def _run_one_mode(
    tokens: list[tuple[TokenEngineData, sqlite3.Row]],
    dup_syms: set[str],
    scan_time: str,
    v2_on: bool,
    sum_c: sqlite3.Connection | None = None,
    *,
    render_md: bool = False,
) -> tuple[dict[tuple[str, str], dict[str, Any]], str]:
    old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
    old_stake = config.LOW_ACC_STAKE_GATE_ENABLED
    config.DRAWDOWN_GATE_V2_ENABLED = v2_on
    config.LOW_ACC_STAKE_GATE_ENABLED = True
    out: dict[tuple[str, str], dict[str, Any]] = {}
    md_text = ""
    try:
        all_r = []
        tmap: dict[tuple[str, str], TokenEngineData] = {}
        raw_map: dict[tuple[str, str], sqlite3.Row] = {}
        for t, raw_row in tokens:
            h2_pct = float(getattr(t, "_hop2_pct_replay", 0.0))
            r = arb.arbitrate(t, hop2_pct=h2_pct, conn=sum_c, scan_time=scan_time, dup_symbols=dup_syms)
            all_r.append(r)
            k = (t.chain.lower(), t.token_address.lower())
            tmap[k] = t
            raw_map[k] = raw_row

        # 与 run.py:126 严格一致：构造排除当前待写批次的临时视图，精确还原当轮入库前的趋势与 σ
        trend = None
        if sum_c is not None:
            class _PreInsertConn:
                def __init__(self, real_conn, cutoff_ts):
                    self._c = real_conn
                    self._cut = cutoff_ts
                def execute(self, sql, params=()):
                    if "FROM meta_snapshots" in sql and "scan_time <=" in sql:
                        sql = sql.replace("scan_time <=", "scan_time <")
                    return self._c.execute(sql, params)
            trend = ta.analyze_trend(_PreInsertConn(sum_c, scan_time), all_r, scan_time, version_family=("V2" if v2_on else "V1"))

        for r in all_r:
            k = (r.chain.lower(), r.token_address.lower())
            t = tmap[k]
            raw_row = raw_map[k]
            # 与 run.py:143 一致
            if getattr(r, "series_std", 0.0) >= 1.8 and r.confidence_tier in ("L1-Alpha", "L1-Squeeze", "L1-Special"):
                r.confidence_tier = "L2-Bet"
            calib = pfr.calculate_fit_calibration(r, t, conn=sum_c)
            r.fit_score_delta = calib.fit_delta
            r.calibrated_score = calib.calibrated_score
            if getattr(r, "coverage_gate", "PASS") == "INSUFFICIENT_FLOW_COVERAGE" and r.meta_verdict != "DIST":
                r.lifecycle_status = "INSUFFICIENT_FLOW_COVERAGE"
                r.fit_action_guide = "新入池流水覆盖不足(<50%)，仅作观察等待补齐基线"
            else:
                r.lifecycle_status = calib.lifecycle_status
                r.fit_action_guide = calib.action_guide
                if calib.lifecycle_status == "OVERHEATING" and r.confidence_tier in ("L1-Alpha", "L1-Squeeze", "L1-Special"):
                    r.confidence_tier = "L2-Bet"
            r._calib_result = calib  # type: ignore[attr-defined]

            out[k] = {
                "chain": t.chain,
                "token_address": t.token_address,
                "symbol": t.token_symbol,
                "meta_verdict": r.meta_verdict,
                "stage": r.stage,
                "confidence_tier": r.confidence_tier,
                "lifecycle_status": r.lifecycle_status,
                "meta_score": round(float(r.meta_score), 2),
                "calibrated_score": round(float(r.calibrated_score), 2),
                "fit_delta": round(float(r.fit_score_delta), 2),
                "consec_acc": int(r.consec_acc or 0),
                "stake_tier": r.stake_tier,
                "gate_source": r.gate_source,
                "dump_reasons": r.dump_reasons,
                "atoms": [a.get("code", "") for a in (r.gate_atoms or [])],
                "gate_atoms": r.gate_atoms or [],
                "price_now_ret": t.price_now_ret,
                "price_ref_date": t.price_ref_date,
                "price_ref_age_days": t.price_ref_age_days,
                "ret_24h_asof": t.ret_24h_asof,
                "rolling_7d_ret_strict": t.rolling_7d_ret_strict,
                "drawdown_30d_pct": t.drawdown_30d_pct,
                "avail_peak_dd_pct": getattr(t, "avail_peak_dd_pct", None),
                "avail_span_days": getattr(t, "avail_span_days", None),
                "price_staleness": getattr(t, "price_staleness", None),
                "price_completeness": getattr(t, "price_completeness", None),
                "acc_hold_pct": t.acc_hold_pct,
                "cex_flow_status": r.cex_flow_status,
                "cex_flow_desc": r.cex_flow_desc,
                "cex_flow_disp": getattr(r, "cex_flow_disp", ""),
                "series_trajectory": getattr(r, "series_trajectory", ""),
                "series_desc": getattr(r, "series_desc", ""),
                "orig_prod_verdict": str(raw_row["meta_verdict"] or ""),
                "orig_prod_stage": str(raw_row["stage"] or ""),
                "orig_prod_tier": str(raw_row["confidence_tier"] or ""),
                "orig_prod_lifecycle": str(raw_row["lifecycle_status"] or ""),
                "orig_prod_score": round(float(raw_row["meta_score"] or 0.0), 2),
                "orig_prod_cal": round(float(raw_row["calibrated_score"] or 0.0), 2),
                "fit_action_guide": r.fit_action_guide,
            }

        if render_md:
            acc_list = sorted([r for r in all_r if r.meta_verdict == "ACC" and float(getattr(r, "flow_coverage", 1.0)) >= 0.50], key=lambda x: x.meta_score, reverse=True)
            dist_list = sorted([r for r in all_r if r.meta_verdict == "DIST"], key=lambda x: x.meta_score)
            s8 = pfr.build_screen8_radar_data(all_r, conn=sum_c)
            old_rep = rg.config.REPORT_DIR if hasattr(rg, "config") else None
            # 临时输出至 /var/tmp/agy-sandbox/0101 避免写生产目录
            tmp_dir = "/var/tmp/agy-sandbox/0101/replay_reports"
            os.makedirs(tmp_dir, exist_ok=True)
            old_env_rep = os.environ.get("META_REPORT_DIR")
            os.environ["META_REPORT_DIR"] = tmp_dir
            if hasattr(rg, "config"):
                rg.config.REPORT_DIR = tmp_dir
            try:
                rep_out = rg.generate_report(
                    acc_list, dist_list, len(all_r), scan_time,
                    trend=trend, screen8_data=s8, all_arbitrated=all_r,
                    output_dir=tmp_dir, write_files=True,
                )
                if isinstance(rep_out, str) and "\n" in rep_out:
                    md_text = rep_out
                elif isinstance(rep_out, str) and rep_out and os.path.exists(rep_out):
                    md_text = Path(rep_out).read_text(encoding="utf-8")
                else:
                    mds = sorted(Path(tmp_dir).glob("*.md"))
                    if mds:
                        md_text = mds[-1].read_text(encoding="utf-8")
            finally:
                if hasattr(rg, "config") and old_rep is not None:
                    rg.config.REPORT_DIR = old_rep
                if old_env_rep is None:
                    os.environ.pop("META_REPORT_DIR", None)
                else:
                    os.environ["META_REPORT_DIR"] = old_env_rep
    finally:
        config.DRAWDOWN_GATE_V2_ENABLED = old_v2
        config.LOW_ACC_STAKE_GATE_ENABLED = old_stake
    return out, md_text


def _audit_reason(old_r: dict[str, Any], new_r: dict[str, Any]) -> str:
    notes = []
    if old_r["lifecycle_status"] == "DECAY_BREAKDOWN" and new_r["lifecycle_status"] != "DECAY_BREAKDOWN":
        notes.append(
            f"解除破位(旧atoms={old_r['atoms']}, r7={new_r['rolling_7d_ret_strict']}%, dd30={new_r['drawdown_30d_pct']}%)"
        )
    elif old_r["lifecycle_status"] != "DECAY_BREAKDOWN" and new_r["lifecycle_status"] == "DECAY_BREAKDOWN":
        notes.append(f"新增破位({','.join(new_r['atoms'])})")
    for tag in ("AVAIL_PEAK_DD_BREACH", "PENDING_PRICE_EVIDENCE", "QUOTE_STALE_24H", "CEX_SHORT_WINDOW_OBS", "CEX_UNMAPPED_PROXY_OBS", "LOW_ACC_STAKE_CAP", "MICRO_ACC_STAKE_VETO", "MODERATE_DD30_WARN"):
        if tag in new_r["atoms"] and tag not in old_r["atoms"]:
            notes.append(tag)
    if old_r["lifecycle_status"] == "OVERHEATING" and new_r["lifecycle_status"] != "OVERHEATING":
        notes.append(f"修正伪过热->{new_r['lifecycle_status']}")
    if not notes:
        if old_r["meta_verdict"] != new_r["meta_verdict"] or old_r["confidence_tier"] != new_r["confidence_tier"]:
            notes.append(f"结构调整({old_r['meta_score']}->{new_r['meta_score']})")
        else:
            notes.append("标签/数值微调")
    return "; ".join(notes)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sum-db", default="/opt/AI-SUM/select-sum.db")
    ap.add_argument("--src-db", default="/opt/select-coin/data/select.db")
    ap.add_argument("--ef-db", default="/opt/AI-SUM/data/execution-feedback.db")
    ap.add_argument("--batches", default=",".join(DEFAULT_BATCHES))
    ap.add_argument("--verify-prod-batches", action="store_true")
    ap.add_argument("--use-primary-pool-quote", action="store_true")
    ap.add_argument("--recompute-single-snap-ahp", action="store_true")
    ap.add_argument("--render-md", action="store_true")
    ap.add_argument("--out-md", default="/var/tmp/agy-sandbox/0101/backtest_report.md")
    ap.add_argument("--out-json", default="/var/tmp/agy-sandbox/0101/backtest_summary.json")
    args = ap.parse_args()

    sum_c = _ro_conn(args.sum_db)
    src_c = _ro_conn(args.src_db)
    ef_c = _ro_conn(args.ef_db) if os.path.exists(args.ef_db) else None
    bh_cols = {r[1] for r in src_c.execute("PRAGMA table_info(bubblemap_holders)").fetchall()}
    batches = [b.strip() for b in args.batches.split(",") if b.strip()]

    batch_summaries = []
    latest_reversals = []
    verify_results = {}
    rendered_mds = {}
    latest_batch = batches[-1]

    for bts in batches:
        rows = sum_c.execute(
            "SELECT * FROM meta_snapshots WHERE scan_time=? ORDER BY chain, token_address",
            (bts,),
        ).fetchall()
        if not rows:
            continue

        th_map, th_addr_map, th_prec = _load_th_maps(sum_c, bts)
        hist_map = _load_hist_map(sum_c, bts)

        hop2_map: dict[tuple[str, str], float] = {}
        for hr in sum_c.execute(
            "SELECT chain, token_address, hop2_acc_pct FROM hop2_tracking WHERE scan_time=?",
            (bts,),
        ).fetchall():
            hop2_map[(str(hr["chain"] or "").lower(), str(hr["token_address"] or "").lower())] = float(hr["hop2_acc_pct"] or 0.0)

        uni_map: dict[tuple[str, str], dict[str, Any]] = {}
        for ur in sum_c.execute(
            "SELECT chain, token_address, acc_hold_pct, institutional_hold, cex_hold_pct, cex_delta_pct, scan_time "
            "FROM unified_results WHERE REPLACE(SUBSTR(scan_time, 1, 19), 'T', ' ') <= ? "
            "ORDER BY scan_time ASC",
            (bts,),
        ).fetchall():
            k = (str(ur["chain"] or "").lower(), str(ur["token_address"] or "").lower())
            uni_map[k] = dict(ur)

        opus_map: dict[tuple[str, str], dict[str, Any]] = {}
        for orow in sum_c.execute(
            "SELECT chain, token_address, acc_confidence, dist_confidence, scan_time "
            "FROM opus_snapshots WHERE scan_time <= ? ORDER BY scan_time ASC",
            (bts,),
        ).fetchall():
            opus_map[(str(orow["chain"] or "").lower(), str(orow["token_address"] or "").lower())] = dict(orow)

        cb_map: dict[tuple[str, str], dict[str, Any]] = {}
        for crow in sum_c.execute(
            "SELECT chain, token_address, gecko_price, vwap, windfall_pct, scan_time "
            "FROM cost_basis_snapshots WHERE scan_time <= ? ORDER BY scan_time ASC",
            (bts,),
        ).fetchall():
            cb_map[(str(crow["chain"] or "").lower(), str(crow["token_address"] or "").lower())] = dict(crow)

        cex_batch, cex_map = _load_cex_asof(src_c, bts)
        arb._cex_flow_cache = cex_map
        arb._cex_flow_cache_time = datetime.now().timestamp()
        arb._cex_flow_cache_path = os.environ.get("SRC_DB_PATH") or config.SRC_DB_PATH
        arb._cex_flow_status = "OK" if cex_map else "SOURCE_MISSING"
        arb._macro_info = {}

        sym_keys: dict[str, set[tuple[str, str]]] = {}
        for r in rows:
            su = str(r["token_symbol"] or "").upper()
            if su and su != "?":
                sym_keys.setdefault(su, set()).add((str(r["chain"] or "").lower(), str(r["token_address"] or "").lower()))
        dup_syms = {su for su, ks in sym_keys.items() if len(ks) > 1}

        tokens: list[tuple[TokenEngineData, sqlite3.Row]] = []
        for r in rows:
            ck = str(r["chain"] or "").lower()
            ak = str(r["token_address"] or "").lower()
            th_r = th_map.get((ck, ak)) or th_addr_map.get(ak)
            uni_r = uni_map.get((ck, ak))
            h2_pct = hop2_map.get((ck, ak), 0.0)
            hist_seq = list(reversed(hist_map.get((ck, ak), [])))
            asof_m = compute_asof_price_metrics(src_c, str(r["chain"] or ""), str(r["token_address"] or ""), bts)
            t = _build_token_data(
                r, th_r, uni_r, h2_pct, hist_seq, src_c, bh_cols, bts, asof_m,
                use_primary_pool_quote=args.use_primary_pool_quote,
                recompute_single_snap_ahp=args.recompute_single_snap_ahp,
                opus_row=opus_map.get((ck, ak)),
                cb_row=cb_map.get((ck, ak)),
                uni_full_row=uni_r,
            )
            tokens.append((t, r))

        v1_res, _ = _run_one_mode(tokens, dup_syms, bts, v2_on=False, sum_c=sum_c, render_md=False)
        v2_res, md_txt = _run_one_mode(tokens, dup_syms, bts, v2_on=True, sum_c=sum_c, render_md=args.render_md)
        if args.render_md and md_txt:
            rendered_mds[bts] = md_txt

        if args.verify_prod_batches:
            mismatches = []
            for k, n in sorted(v2_res.items()):
                diffs = {}
                for f_sim, f_prod in (
                    ("meta_score", "orig_prod_score"),
                    ("calibrated_score", "orig_prod_cal"),
                    ("meta_verdict", "orig_prod_verdict"),
                    ("stage", "orig_prod_stage"),
                    ("lifecycle_status", "orig_prod_lifecycle"),
                    ("confidence_tier", "orig_prod_tier"),
                ):
                    if n[f_sim] != n[f_prod]:
                        diffs[f_sim] = [n[f_prod], n[f_sim]]
                if diffs:
                    mismatches.append({
                        "key": f"{n['chain']}:{n['token_address']}",
                        "symbol": n["symbol"],
                        "diffs": diffs,
                        "atoms": n["atoms"],
                        "r24": n["ret_24h_asof"],
                        "r7": n["rolling_7d_ret_strict"],
                        "dd30": n["drawdown_30d_pct"],
                        "ahp": n["acc_hold_pct"],
                    })
            verify_results[bts] = {
                "total": len(v2_res),
                "exact_match": len(v2_res) - len(mismatches),
                "mismatch_count": len(mismatches),
                "cex_batch_asof": cex_batch,
                "th_precision": th_prec,
                "mismatches": mismatches[:30],
            }

        v1_verd = Counter(x["meta_verdict"] for x in v1_res.values())
        v2_verd = Counter(x["meta_verdict"] for x in v2_res.values())
        reversals_this = []
        for k in sorted(v1_res.keys()):
            o, n = v1_res[k], v2_res[k]
            if (
                o["meta_verdict"] != n["meta_verdict"]
                or o["lifecycle_status"] != n["lifecycle_status"]
                or o["confidence_tier"] != n["confidence_tier"]
            ):
                reversals_this.append({
                    "phys_key": f"{n['chain']}:{n['token_address']}",
                    "symbol": n["symbol"],
                    "old_verdict": o["meta_verdict"],
                    "old_tier": o["confidence_tier"],
                    "old_lifecycle": o["lifecycle_status"],
                    "old_score": o["meta_score"],
                    "old_cal": o["calibrated_score"],
                    "new_verdict": n["meta_verdict"],
                    "new_tier": n["confidence_tier"],
                    "new_lifecycle": n["lifecycle_status"],
                    "new_score": n["meta_score"],
                    "new_cal": n["calibrated_score"],
                    "delta_score": round(n["meta_score"] - o["meta_score"], 2),
                    "delta_cal": round(n["calibrated_score"] - o["calibrated_score"], 2),
                    "r24": n["ret_24h_asof"],
                    "r7": n["rolling_7d_ret_strict"],
                    "dd30": n["drawdown_30d_pct"],
                    "avail_dd": n["avail_peak_dd_pct"],
                    "avail_span": n["avail_span_days"],
                    "completeness": n["price_completeness"],
                    "staleness": n["price_staleness"],
                    "acc_hold_pct": n["acc_hold_pct"],
                    "atoms": n["atoms"],
                    "audit_reason": _audit_reason(o, n),
                })

        batch_summaries.append({
            "batch": bts,
            "cex_batch_asof": cex_batch,
            "th_precision": th_prec,
            "total": len(rows),
            "v1_acc": v1_verd["ACC"],
            "v2_acc": v2_verd["ACC"],
            "v1_dist": v1_verd["DIST"],
            "v2_dist": v2_verd["DIST"],
            "v1_neutral": v1_verd["NEUTRAL"],
            "v2_neutral": v2_verd["NEUTRAL"],
            "v1_decay_breakdown": sum(1 for x in v1_res.values() if x["lifecycle_status"] == "DECAY_BREAKDOWN"),
            "v2_decay_breakdown": sum(1 for x in v2_res.values() if x["lifecycle_status"] == "DECAY_BREAKDOWN"),
            "v2_overheating": sum(1 for x in v2_res.values() if x["lifecycle_status"] == "OVERHEATING"),
            "v2_ultra_acc": sum(1 for x in v2_res.values() if x["lifecycle_status"] == "ULTRA_ACC"),
            "any_state_flipped": len(reversals_this),
        })
        if bts == latest_batch:
            latest_reversals = reversals_this

    summary = {
        "batches": batch_summaries,
        "verify_prod": verify_results,
        "latest_batch": latest_batch,
        "latest_reversals_count": len(latest_reversals),
        "latest_reversals": latest_reversals,
    }
    Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_json).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # 保存各批次 V2 快照供 Stage A/B 对比
    if ef_c is not None:
        ef_c.close()
    sum_c.close()
    src_c.close()
    print(json.dumps({
        "batches": batch_summaries,
        "verify_prod": verify_results,
        "latest_reversals_count": len(latest_reversals),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

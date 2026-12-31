#!/usr/bin/env python3
"""
audit_p2_phase4_backtest.py — Phase 4 (P2) 四批次无穿越新旧回测偏差与白盒审计脚本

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

ROOT = Path(__file__).resolve().parent.parent
MV_DIR = str(ROOT / "meta-verdict")
if MV_DIR not in sys.path:
    sys.path.insert(0, MV_DIR)

import config  # noqa: E402
import arbitrator as arb  # noqa: E402
import price_fit_radar as pfr  # noqa: E402
from collector import TokenEngineData  # noqa: E402
from asof_price_metrics import compute_asof_price_metrics  # noqa: E402

DEFAULT_BATCHES = [
    "2026-12-27 19:20:43",
    "2026-12-28 21:38:32",
    "2026-12-29 18:22:32",
    "2026-12-31 05:22:12",
]


def _ro_conn(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30.0)
    c.execute("PRAGMA query_only=ON")
    c.row_factory = sqlite3.Row
    return c


def _load_cex_asof(src_c: sqlite3.Connection, as_of: str) -> tuple[str | None, dict[str, dict[str, Any]]]:
    row = src_c.execute(
        "SELECT MAX(batch_date) FROM cex_flow_snapshots WHERE batch_date <= ?",
        (as_of,),
    ).fetchone()
    bdate = row[0] if row and row[0] else None
    if not bdate:
        return None, {}
    cols = {r[1] for r in src_c.execute("PRAGMA table_info(cex_flow_snapshots)").fetchall()}
    opt = [c for c in ("qty_net_flow_usd", "valuation_drift_usd", "window_min_h", "window_max_h", "exchange_count", "flow_basis") if c in cols]
    sel = "item_name, inflow_usd, outflow_usd, net_flow_usd, tx_count, ticket_avg_usd"
    if opt:
        sel += ", " + ", ".join(opt)
    tmap: dict[str, dict[str, Any]] = {}
    for r in src_c.execute(f"SELECT {sel} FROM cex_flow_snapshots WHERE batch_date=? AND category='TOKEN'", (bdate,)).fetchall():
        d = dict(r)
        if not d.get("flow_basis"):
            d["flow_basis"] = "VALUATION_DIFF_PROXY"
        tmap[str(r["item_name"]).upper()] = d
    return bdate, tmap


def _build_token_data(
    row: sqlite3.Row,
    th_row: dict[str, Any] | None,
    uni_row: dict[str, Any] | None,
    src_c: sqlite3.Connection,
    as_of: str,
    asof_m: dict[str, Any],
) -> TokenEngineData:
    ch = str(row["chain"] or "")
    addr = str(row["token_address"] or "")
    sym = str(row["token_symbol"] or "?")

    p_ret = None
    ref_date = None
    ref_age = None
    ret7 = 0.0
    r7_legacy = None
    if th_row:
        if th_row.get("price_now_ret") is not None:
            p_ret = round(float(th_row["price_now_ret"]), 2)
        if th_row.get("retention_7d") is not None:
            ret7 = round(float(th_row["retention_7d"]), 2)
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

    # 若 meta_snapshots 自身存有历史字段，优先对齐当时快照实值
    ms_keys = set(row.keys())
    if "price_now_ret" in ms_keys and row["price_now_ret"] is not None:
        p_ret = round(float(row["price_now_ret"]), 2)
    if "price_ref_date" in ms_keys and row["price_ref_date"]:
        ref_date = str(row["price_ref_date"])[:10]
    if "price_ref_age_days" in ms_keys and row["price_ref_age_days"] is not None:
        ref_age = int(row["price_ref_age_days"])

    acc_hold_pct = None
    if uni_row and uni_row.get("acc_hold_pct") is not None:
        acc_hold_pct = round(float(uni_row["acc_hold_pct"]), 4)
    acc_cnt_latest = 0
    bh_cols = {r[1] for r in src_c.execute("PRAGMA table_info(bubblemap_holders)").fetchall()}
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
            if acc_hold_pct is None and ah[1] is not None:
                acc_hold_pct = round(float(ah[1]), 4)

    # 从 meta_snapshots 反推各引擎分项（精确还原当时输入状态）
    m_sc = float(row["master_score"] or 0.0)
    o_sc = float(row["opus_score"] or 0.0)
    u_sc = float(row["unified_score"] or 0.0)
    w_sc = float(row["whale_score"] or 0.0)
    cb_sc = float(row["cb_score"] or 0.0)
    h2_sc = float(row["hop2_score"] or 0.0)

    m_sig = str(row["master_signal"] or "")
    u_sig = str(row["unified_signal"] or "")
    w_lvl = str(row["whale_level"] or "")
    o_ver = str(row["opus_verdict"] or "")
    cb_ver = str(row["cb_verdict"] or "")

    # 精确还原 opus_acc_conf / opus_dist_conf（arbitrator.py:405-407 为 / 50.0）
    o_acc_c = round(o_sc * 50.0, 2) if o_sc > 0 else 0.0
    o_dist_c = round(abs(o_sc) * 50.0, 2) if o_sc < 0 else 0.0

    # 精确还原 hop2_acc_pct（arbitrator.py:423-431 为 0.20/0.10/0.05 且 acc_count >= 30）
    h2_pct = 0.25 if h2_sc >= 1.4 else (0.15 if h2_sc >= 0.9 else (0.08 if h2_sc >= 0.4 else 0.0))
    if h2_sc > 0 and acc_cnt_latest < 30:
        acc_cnt_latest = 30

    # 最新行情与 vl_ratio（严格 scan_time <= as_of）
    g_last = src_c.execute(
        "SELECT price_usd, reserve_usd, volume_24h, vl_ratio FROM gecko_market_data "
        "WHERE LOWER(chain)=? AND LOWER(token_address)=? AND price_usd>0 AND scan_time<=? "
        "ORDER BY scan_time DESC LIMIT 1",
        (ch.lower(), addr.lower(), as_of),
    ).fetchone()
    px = float(asof_m.get("price_as_of") or (g_last["price_usd"] if g_last else 0.0) or 0.0)
    res_usd = float(g_last["reserve_usd"] or 0.0) if g_last else 0.0
    vol_24 = float(g_last["volume_24h"] or 0.0) if g_last else 0.0
    vl = float(g_last["vl_ratio"] or 0.0) if g_last else 0.0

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
        price_usd=px,
        reserve_usd=res_usd,
        volume_24h=vol_24,
        vl_ratio=vl,
        price_now_ret=p_ret,
        price_ref_date=ref_date,
        price_ref_age_days=ref_age,
        rolling_7d_ret=r7_legacy,
        retention_7d=ret7,
        acc_count_latest=acc_cnt_latest,
        acc_hold_pct=acc_hold_pct,
        series_std=float(row["score_sigma"] or 0.0) if "score_sigma" in ms_keys else 0.0,
        flow_coverage=float(row["flow_coverage"]) if ("flow_coverage" in ms_keys and row["flow_coverage"] is not None) else 1.0,
        coverage_gate=str(row["coverage_gate"] or "PASS") if "coverage_gate" in ms_keys else "PASS",
        price_as_of_ts=asof_m.get("price_as_of_ts"),
        ret_24h_asof=asof_m.get("ret_24h_asof"),
        rolling_7d_ret_strict=asof_m.get("rolling_7d_ret_strict"),
        drawdown_30d_pct=asof_m.get("drawdown_30d_pct"),
    )
    t._hop2_pct_replay = h2_pct  # type: ignore[attr-defined]
    t._orig_scores = (m_sc, o_sc, u_sc, w_sc, cb_sc, h2_sc)  # type: ignore[attr-defined]
    return t


def _run_one_mode(tokens: list[tuple[TokenEngineData, sqlite3.Row]], dup_syms: set[str], scan_time: str, v2_on: bool, sum_c: sqlite3.Connection | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    old_v2 = config.DRAWDOWN_GATE_V2_ENABLED
    old_stake = config.LOW_ACC_STAKE_GATE_ENABLED
    config.DRAWDOWN_GATE_V2_ENABLED = v2_on
    config.LOW_ACC_STAKE_GATE_ENABLED = True
    out: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        for t, raw_row in tokens:
            h2_pct = float(getattr(t, "_hop2_pct_replay", 0.0))
            r = arb.arbitrate(t, hop2_pct=h2_pct, conn=sum_c, scan_time=scan_time, dup_symbols=dup_syms)
            # 校准时保留原始 retention_7d 与无未来函数特征
            calib = pfr.calculate_fit_calibration(r, t, conn=None)
            r.fit_score_delta = calib.fit_delta
            r.calibrated_score = calib.calibrated_score
            if getattr(r, "coverage_gate", "PASS") != "INSUFFICIENT_FLOW_COVERAGE" or r.meta_verdict == "DIST":
                r.lifecycle_status = calib.lifecycle_status
                r.fit_action_guide = calib.action_guide
                if calib.lifecycle_status == "OVERHEATING" and r.confidence_tier in ("L1-Alpha", "L1-Squeeze", "L1-Special"):
                    r.confidence_tier = "L2-Bet"
            key = (t.chain.lower(), t.token_address.lower())
            out[key] = {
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
                "price_now_ret": t.price_now_ret,
                "price_ref_date": t.price_ref_date,
                "price_ref_age_days": t.price_ref_age_days,
                "ret_24h_asof": t.ret_24h_asof,
                "rolling_7d_ret_strict": t.rolling_7d_ret_strict,
                "drawdown_30d_pct": t.drawdown_30d_pct,
                "acc_hold_pct": t.acc_hold_pct,
                "cex_flow_status": r.cex_flow_status,
                "orig_prod_verdict": str(raw_row["meta_verdict"] or ""),
                "orig_prod_lifecycle": str(raw_row["lifecycle_status"] or ""),
            }
    finally:
        config.DRAWDOWN_GATE_V2_ENABLED = old_v2
        config.LOW_ACC_STAKE_GATE_ENABLED = old_stake
    return out


def _audit_reason(old_r: dict[str, Any], new_r: dict[str, Any]) -> str:
    notes = []
    if old_r["lifecycle_status"] == "DECAY_BREAKDOWN" and new_r["lifecycle_status"] != "DECAY_BREAKDOWN":
        notes.append(
            f"释放远古累计锁死(旧cum={old_r['price_now_ret']}%@{old_r['price_ref_date']}/{old_r['price_ref_age_days']}d, "
            f"近7d={new_r['rolling_7d_ret_strict']}%, 30d回撤={new_r['drawdown_30d_pct']}%)"
        )
    elif old_r["lifecycle_status"] != "DECAY_BREAKDOWN" and new_r["lifecycle_status"] == "DECAY_BREAKDOWN":
        hit = [c for c in new_r["atoms"] if c in ("ROLLING_7D_DROP", "DRAWDOWN_30D_BREACH", "FLASH_24H_CRASH", "CEX_QTY_INFLOW_PRESSURE", "HIGH_TURNOVER_BREAKDOWN")]
        notes.append(f"V2新拦截真实近期破位({'+'.join(hit)})")
    if "LOW_ACC_STAKE_CAP" in new_r["atoms"]:
        notes.append(f"微仓封顶L2(<2.5%, 实占={new_r['acc_hold_pct']}%)")
    if "MICRO_ACC_STAKE_VETO" in new_r["atoms"]:
        notes.append(f"粉尘微仓抑制ACC(<1.0%, 实占={new_r['acc_hold_pct']}%)")
    if "MODERATE_DD30_WARN" in new_r["atoms"]:
        notes.append(f"30d回撤中度折价({new_r['drawdown_30d_pct']}%)")
    if not notes:
        if old_r["meta_verdict"] != new_r["meta_verdict"] or old_r["confidence_tier"] != new_r["confidence_tier"]:
            notes.append(f"评分/门禁结构调整({old_r['meta_score']}->{new_r['meta_score']})")
        else:
            notes.append("生命周期/标签微调")
    return "；".join(notes)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sum-db", default="/opt/AI-SUM/select-sum.db")
    ap.add_argument("--src-db", default="/opt/select-coin/data/select.db")
    ap.add_argument("--ef-db", default="/opt/AI-SUM/data/execution-feedback.db")
    ap.add_argument("--out-md", default="/var/tmp/agy-sandbox/1231/p2_backtest_report.md")
    ap.add_argument("--out-json", default="/var/tmp/agy-sandbox/1231/p2_backtest_summary.json")
    args = ap.parse_args()

    sum_c = _ro_conn(args.sum_db)
    src_c = _ro_conn(args.src_db)
    ef_c = _ro_conn(args.ef_db) if os.path.exists(args.ef_db) else None

    # 核实双轨样本门禁
    dt_row = sum_c.execute(
        "SELECT COUNT(DISTINCT scan_time), MIN(scan_time), MAX(scan_time) "
        "FROM meta_snapshots WHERE chain_flow_score IS NOT NULL"
    ).fetchone()
    dual_batches = int(dt_row[0] or 0)
    dual_min, dual_max = dt_row[1], dt_row[2]
    span_days = 0.0
    if dual_min and dual_max:
        span_days = round(
            (datetime.strptime(dual_max[:19], "%Y-%m-%d %H:%M:%S") - datetime.strptime(dual_min[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 86400.0,
            2,
        )
    sample_gate = "INSUFFICIENT_FORWARD_SAMPLE" if span_days < 14.0 else "SUFFICIENT_SAMPLE"

    # 预加载最新 unified_results <= 各批次的 acc_hold_pct（按批次查询）
    batch_summaries = []
    latest_reversals = []
    latest_v1_map = {}
    latest_v2_map = {}
    latest_batch = DEFAULT_BATCHES[-1]

    for bts in DEFAULT_BATCHES:
        rows = sum_c.execute("SELECT * FROM meta_snapshots WHERE scan_time=? ORDER BY chain, token_address", (bts,)).fetchall()
        if not rows:
            continue
        b_date_only = bts[:10]

        # 严格 as_of <= bts 取前一日/当日不晚于批次的 token_history（旧 T-1 对齐）
        th_map: dict[tuple[str, str], dict[str, Any]] = {}
        th_addr_map: dict[str, dict[str, Any]] = {}
        for tr in sum_c.execute(
            "SELECT chain, token_address, price_now_ret, retention_7d, rolling_7d_ret, signal_first_seen, computed_date "
            "FROM token_history WHERE computed_date < ? ORDER BY computed_date ASC",
            (b_date_only,),
        ).fetchall():
            d_tr = dict(tr)
            ak = str(tr["token_address"] or "").lower()
            ck = str(tr["chain"] or "").lower()
            if ck:
                th_map[(ck, ak)] = d_tr
            th_addr_map[ak] = d_tr

        uni_map: dict[tuple[str, str], dict[str, Any]] = {}
        for ur in sum_c.execute(
            "SELECT chain, token_address, acc_hold_pct, scan_time FROM unified_results "
            "WHERE REPLACE(SUBSTR(scan_time, 1, 19), 'T', ' ') <= ? AND acc_hold_pct IS NOT NULL ORDER BY scan_time ASC",
            (bts,),
        ).fetchall():
            uni_map[(str(ur["chain"] or "").lower(), str(ur["token_address"] or "").lower())] = dict(ur)

        # CEX 严格 as_of 注入缓存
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
            asof_m = compute_asof_price_metrics(src_c, str(r["chain"] or ""), str(r["token_address"] or ""), bts)
            t = _build_token_data(r, th_r, uni_r, src_c, bts, asof_m)
            tokens.append((t, r))

        v1_res = _run_one_mode(tokens, dup_syms, bts, v2_on=False, sum_c=sum_c)
        v2_res = _run_one_mode(tokens, dup_syms, bts, v2_on=True, sum_c=sum_c)

        v1_verd = Counter(x["meta_verdict"] for x in v1_res.values())
        v2_verd = Counter(x["meta_verdict"] for x in v2_res.values())
        v1_brk = sum(1 for x in v1_res.values() if x["lifecycle_status"] == "DECAY_BREAKDOWN")
        v2_brk = sum(1 for x in v2_res.values() if x["lifecycle_status"] == "DECAY_BREAKDOWN")

        released = 0
        newly_blocked = 0
        micro_veto = 0
        low_cap = 0
        verdict_flipped = 0
        false_cex_v2 = 0
        reversals_this = []

        for k in sorted(v1_res.keys()):
            o, n = v1_res[k], v2_res[k]
            if o["lifecycle_status"] == "DECAY_BREAKDOWN" and n["lifecycle_status"] != "DECAY_BREAKDOWN":
                released += 1
            if o["lifecycle_status"] != "DECAY_BREAKDOWN" and n["lifecycle_status"] == "DECAY_BREAKDOWN":
                newly_blocked += 1
            if "MICRO_ACC_STAKE_VETO" in n["atoms"]:
                micro_veto += 1
            if "LOW_ACC_STAKE_CAP" in n["atoms"]:
                low_cap += 1
            if o["meta_verdict"] != n["meta_verdict"]:
                verdict_flipped += 1
            if ("CEX_QTY_INFLOW_PRESSURE" not in n["atoms"]) and any(w in (n["dump_reasons"] or "") for w in ("CEX充值", "充值抛压", "充值套现")):
                false_cex_v2 += 1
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
                    "cum_ret": o["price_now_ret"],
                    "ref_date": o["price_ref_date"],
                    "ref_age": o["price_ref_age_days"],
                    "acc_hold_pct": n["acc_hold_pct"],
                    "audit_reason": _audit_reason(o, n),
                })

        batch_summaries.append({
            "batch": bts,
            "cex_batch_asof": cex_batch,
            "total": len(rows),
            "v1_acc": v1_verd["ACC"],
            "v2_acc": v2_verd["ACC"],
            "v1_dist": v1_verd["DIST"],
            "v2_dist": v2_verd["DIST"],
            "v1_neutral": v1_verd["NEUTRAL"],
            "v2_neutral": v2_verd["NEUTRAL"],
            "v1_decay_breakdown": v1_brk,
            "v2_decay_breakdown": v2_brk,
            "released_from_breakdown": released,
            "newly_blocked_v2": newly_blocked,
            "micro_veto_cnt": micro_veto,
            "low_cap_cnt": low_cap,
            "verdict_flipped": verdict_flipped,
            "any_state_flipped": len(reversals_this),
            "false_cex_v2_hits": false_cex_v2,
            "v2_missed_crash_acc": sum(
                1 for x in v2_res.values()
                if x["meta_verdict"] == "ACC" and (
                    (x["rolling_7d_ret_strict"] is not None and x["rolling_7d_ret_strict"] <= -15.0)
                    or (x["drawdown_30d_pct"] is not None and x["drawdown_30d_pct"] <= -30.0)
                )
            ),
        })
        if bts == latest_batch:
            latest_reversals = reversals_this
            latest_v1_map = v1_res
            latest_v2_map = v2_res

    # execution_feedback 硬隔离 pm=0 vs pm=1 统计（针对最新批逆转标的）
    ef_stats = {"pm0": {"total": 0, "trades": 0, "win": 0, "loss": 0, "pnl_sum": 0.0, "matched_rev_events": 0, "matched_rev_trades": 0, "matched_rev_pnl": 0.0},
                "pm1": {"total": 0, "trades": 0, "win": 0, "loss": 0, "pnl_sum": 0.0, "matched_rev_events": 0, "matched_rev_trades": 0, "matched_rev_pnl": 0.0}}
    if ef_c is not None:
        rev_keys = {r["phys_key"].lower() for r in latest_reversals}
        for er in ef_c.execute(
            "SELECT paper_mode, chain, token_address, trade_id, pnl_usd FROM execution_feedback"
        ).fetchall():
            pm_k = "pm0" if int(er["paper_mode"] or 0) == 0 else "pm1"
            st = ef_stats[pm_k]
            st["total"] += 1
            pk = f"{str(er['chain'] or '').lower()}:{str(er['token_address'] or '').lower()}"
            is_rev = pk in rev_keys
            if is_rev:
                st["matched_rev_events"] += 1
            if er["trade_id"] is not None:
                st["trades"] += 1
                pnl = float(er["pnl_usd"] or 0.0)
                st["pnl_sum"] = round(st["pnl_sum"] + pnl, 2)
                if pnl > 0:
                    st["win"] += 1
                elif pnl < 0:
                    st["loss"] += 1
                if is_rev:
                    st["matched_rev_trades"] += 1
                    st["matched_rev_pnl"] = round(st["matched_rev_pnl"] + pnl, 2)

    # 输出 JSON 与 Markdown
    summary = {
        "sample_gate": sample_gate,
        "dual_track_batches": dual_batches,
        "dual_track_min": dual_min,
        "dual_track_max": dual_max,
        "dual_track_span_days": span_days,
        "batches": batch_summaries,
        "latest_batch": latest_batch,
        "latest_reversals_count": len(latest_reversals),
        "latest_v2_missed_crash_acc": batch_summaries[-1]["v2_missed_crash_acc"] if batch_summaries else 0,
        "latest_false_cex_v2_hits": batch_summaries[-1]["false_cex_v2_hits"] if batch_summaries else 0,
        "execution_feedback_isolated": ef_stats,
        "latest_reversals": latest_reversals,
    }
    Path(args.out_json).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [
        f"# Phase 4 (P2) 四批次无穿越回测偏差与白盒审计报告",
        "",
        f"> **样本门禁状态**: `{sample_gate}`（双轨连续批次 `{dual_batches}`，覆盖 `{dual_min}` ~ `{dual_max}`，跨度 `{span_days}d` < `14.0d` 正式晋升下限）",
        "",
        "## 一、4 个时间有序批次新旧汇总对照表（V1=False vs V2=True）",
        "",
        "| 批次 (`scan_time`) | 总数 | `ACC` (V1→V2) | `DIST` (V1→V2) | `NEUTRAL` (V1→V2) | `DECAY_BREAKDOWN` (V1→V2) | 远古释放 | 近期新拦 | 微仓抑制(`<1%`) | 偏低封顶(`<2.5%`) | 近期暴跌漏放(`ACC`) | 假CEX文案 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for b in batch_summaries:
        md.append(
            f"| `{b['batch']}` | {b['total']} | {b['v1_acc']}→{b['v2_acc']} | {b['v1_dist']}→{b['v2_dist']} | "
            f"{b['v1_neutral']}→{b['v2_neutral']} | {b['v1_decay_breakdown']}→{b['v2_decay_breakdown']} | "
            f"{b['released_from_breakdown']} | {b['newly_blocked_v2']} | {b['micro_veto_cnt']} | {b['low_cap_cnt']} | "
            f"{b['v2_missed_crash_acc']} | {b['false_cex_v2_hits']} |"
        )
    md.extend([
        "",
        "## 二、`execution_feedback` 硬隔离对照表（`paper_mode=0` vs `paper_mode=1`）",
        "",
        "| 隔离池 | 总事件数 | 成交笔数 | 盈/亏笔数 | 累计 PnL (USD) | 命中逆转标的事件 | 命中逆转标的成交 | 逆转标的 PnL |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| `paper_mode=0` (实盘/主网仿真) | {ef_stats['pm0']['total']} | {ef_stats['pm0']['trades']} | {ef_stats['pm0']['win']}/{ef_stats['pm0']['loss']} | {ef_stats['pm0']['pnl_sum']:+.2f} | {ef_stats['pm0']['matched_rev_events']} | {ef_stats['pm0']['matched_rev_trades']} | {ef_stats['pm0']['matched_rev_pnl']:+.2f} |",
        f"| `paper_mode=1` (Demo 兜底池，禁混算) | {ef_stats['pm1']['total']} | {ef_stats['pm1']['trades']} | {ef_stats['pm1']['win']}/{ef_stats['pm1']['loss']} | {ef_stats['pm1']['pnl_sum']:+.2f} | {ef_stats['pm1']['matched_rev_events']} | {ef_stats['pm1']['matched_rev_trades']} | {ef_stats['pm1']['matched_rev_pnl']:+.2f} |",
        "",
        f"## 三、最新批次 `{latest_batch}` 全量状态/裁决逆转白盒审计表（共 `{len(latest_reversals)}` 条）",
        "",
        "| 物理键 (`chain:addr`) | 代币 | 原输出 (`verdict/tier/lifecycle/score/cal`) | 新输出 (`verdict/tier/lifecycle/score/cal`) | `Δscore / Δcal` | `r24 / r7 / dd30` | 旧 `cum@ref/age` | `acc_hold_pct` | 逻辑自洽说明 |",
        "| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
    ])
    for rv in latest_reversals:
        old_s = f"{rv['old_verdict']}/{rv['old_tier']}/{rv['old_lifecycle']}/{rv['old_score']:.2f}/{rv['old_cal']:.2f}"
        new_s = f"{rv['new_verdict']}/{rv['new_tier']}/{rv['new_lifecycle']}/{rv['new_score']:.2f}/{rv['new_cal']:.2f}"
        d_s = f"{rv['delta_score']:+.2f} / {rv['delta_cal']:+.2f}"
        r_s = f"{rv['r24'] if rv['r24'] is not None else 'N/A'} / {rv['r7'] if rv['r7'] is not None else 'N/A'} / {rv['dd30'] if rv['dd30'] is not None else 'N/A'}"
        c_s = f"{rv['cum_ret'] if rv['cum_ret'] is not None else 'N/A'}@{rv['ref_date'] or 'N/A'}/{rv['ref_age'] if rv['ref_age'] is not None else 'N/A'}d"
        ah_s = f"{rv['acc_hold_pct']:.2f}%" if rv["acc_hold_pct"] is not None else "N/A"
        short_pk = rv["phys_key"][:20] + ".." if len(rv["phys_key"]) > 22 else rv["phys_key"]
        md.append(f"| `{short_pk}` | `{rv['symbol']}` | `{old_s}` | `{new_s}` | {d_s} | {r_s} | {c_s} | {ah_s} | {rv['audit_reason']} |")

    Path(args.out_md).write_text("\n".join(md) + "\n", encoding="utf-8")
    sum_c.close()
    src_c.close()
    if ef_c is not None:
        ef_c.close()

    print(json.dumps({k: v for k, v in summary.items() if k != "latest_reversals"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

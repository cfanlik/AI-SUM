"""
asof_price_metrics.py — 同刻无穿越行情引擎、主池唯一化与回撤门禁 v2.1 (P0-2/P0-3)

纯只读计算模块：
1. compute_asof_price_metrics(src_conn, chain, token_address, as_of_time)
   严格按物理键 (chain, token_address) 与 scan_time <= as_of_time 走复合索引取数，
   过滤幻象巨池、粉尘池与零成交死池，锁定唯一 primary_pool 构建序列，
   确保现价、储备、成交量、24h/7d/30d 均来自同一主池同一终点，
   并输出 price_staleness / price_completeness / avail_peak_dd_pct / avail_span_days。
2. evaluate_drawdown_gate_v2(...)
   单一纯函数评估器（零硬编码币名）：支持同主池可用窗口回撤拦截、CEX 短窗与跨链未映射资格护栏。
"""
from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime, timedelta
from typing import Any


def _parse_ts(raw: str | datetime | None) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=None)
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace("T", " ").replace("Z", "")
    if "+" in s[10:]:
        s = s.split("+", 1)[0].strip()
    if "." in s:
        s = s.split(".", 1)[0].strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _norm_ts_str(raw: str | datetime | None) -> str | None:
    dt = _parse_ts(raw)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _is_phantom_giant_row(reserve_usd: float, volume_24h: float) -> bool:
    return reserve_usd > 5e7 and volume_24h < max(5000.0, reserve_usd * 1e-4)


def _get_gecko_columns(src_conn: sqlite3.Connection) -> set[str]:
    try:
        return {r[1] for r in src_conn.execute("PRAGMA table_info(gecko_market_data)").fetchall()}
    except Exception:
        return set()


def _empty_metrics() -> dict[str, Any]:
    return {
        "price_as_of_ts": None,
        "price_as_of": None,
        "ret_24h_asof": None,
        "rolling_7d_ret_strict": None,
        "drawdown_30d_pct": None,
        "coverage_days": 0.0,
        "primary_pool": "",
        "primary_reserve_usd": 0.0,
        "primary_volume_24h": 0.0,
        "primary_vl_ratio": 0.0,
        "avail_peak_dd_pct": None,
        "avail_span_days": None,
        "price_staleness": "MISSING",
        "price_completeness": "MISSING",
    }


def _query_gecko_rows(
    src_conn: sqlite3.Connection,
    sel_cols: str,
    has_chain: bool,
    chain: str,
    token_address: str,
    as_of_str: str,
):
    ch_norm = str(chain or "").strip().lower()
    addr_raw = str(token_address or "").strip()
    addr_low = addr_raw.lower()
    is_sol = ch_norm in ("sol", "solana")

    if has_chain and ch_norm:
        sql = (
            f"SELECT {sel_cols} FROM gecko_market_data "
            "WHERE chain = ? AND token_address = ? "
            "AND price_usd > 0 AND scan_time <= ? "
            "ORDER BY scan_time ASC"
        )
        if is_sol and addr_raw != addr_low:
            rows = src_conn.execute(sql, (ch_norm, addr_raw, as_of_str)).fetchall()
            if rows:
                return rows
        rows = src_conn.execute(sql, (ch_norm, addr_low, as_of_str)).fetchall()
        if rows:
            return rows
        # 兼容夹具中 chain/address 大写存储，仅精确命中为空时回退一次
        if addr_raw != addr_low and not is_sol:
            rows = src_conn.execute(sql, (ch_norm, addr_raw, as_of_str)).fetchall()
            if rows:
                return rows
        return []

    sql_nc = (
        f"SELECT {sel_cols} FROM gecko_market_data "
        "WHERE token_address = ? AND price_usd > 0 AND scan_time <= ? "
        "ORDER BY scan_time ASC"
    )
    rows = src_conn.execute(sql_nc, (addr_low, as_of_str)).fetchall()
    if not rows and addr_raw != addr_low:
        rows = src_conn.execute(sql_nc, (addr_raw, as_of_str)).fetchall()
    return rows


def compute_asof_price_metrics(
    src_conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    as_of_time: str | datetime | None,
) -> dict[str, Any]:
    """基于物理键 (chain, token_address) 与 scan_time <= as_of_time 计算同主池无穿越行情指标。"""
    if src_conn is None or not token_address:
        return _empty_metrics()
    as_of_str = _norm_ts_str(as_of_time)
    if not as_of_str:
        return _empty_metrics()
    as_of_dt = _parse_ts(as_of_str)

    cols = _get_gecko_columns(src_conn)
    if not {"scan_time", "price_usd"}.issubset(cols):
        return _empty_metrics()

    has_liq = {"reserve_usd", "volume_24h"}.issubset(cols)
    has_pool = "pool_address" in cols
    has_rich = has_liq and has_pool
    has_vl = "vl_ratio" in cols
    has_chain = "chain" in cols
    vl_expr = "vl_ratio" if has_vl else "0.0 AS vl_ratio"
    pool_expr = "pool_address" if has_pool else "'' AS pool_address"
    liq_expr = "reserve_usd, volume_24h" if has_liq else "0.0 AS reserve_usd, 0.0 AS volume_24h"
    sel_cols = f"scan_time, price_usd, {pool_expr}, {liq_expr}, {vl_expr}" 

    try:
        raw_rows = _query_gecko_rows(src_conn, sel_cols, has_chain, chain, token_address, as_of_str)
    except Exception:
        return _empty_metrics()

    if not raw_rows:
        return _empty_metrics()

    parsed_rows: list[tuple[str, datetime, float, str, float, float, float]] = []
    for r in raw_rows:
        dt = _parse_ts(r[0])
        if dt is None:
            continue
        p = float(r[1] or 0.0)
        if p <= 0:
            continue
        pool = str(r[2] or "").strip()
        res = float(r[3] or 0.0)
        vol = float(r[4] or 0.0)
        vl = float(r[5] or 0.0)
        parsed_rows.append((dt.strftime("%Y-%m-%d %H:%M:%S"), dt, p, pool, res, vol, vl))

    if not parsed_rows:
        return _empty_metrics()

    # 1. 过滤幻象巨池（只需具备 reserve_usd 与 volume_24h 即可过滤）
    if has_liq:
        non_phantom = [x for x in parsed_rows if not _is_phantom_giant_row(x[4], x[5])]
        if not non_phantom:
            non_phantom = parsed_rows
    else:
        non_phantom = parsed_rows

    # 2. 按 pool_address 聚合，剔除粉尘池与零成交死池，锁定唯一主池
    pools: dict[str, dict[str, Any]] = {}
    for st, dt, p, pool, res, vol, vl in non_phantom:
        b = pools.setdefault(pool, {"rows": [], "vols": [], "reserves": []})
        b["rows"].append((st, dt, p, res, vol, vl))
        b["vols"].append(vol)
        b["reserves"].append(res)

    all_blank_pool = all(not k for k in pools.keys())
    if len(pools) <= 1 or not has_rich or all_blank_pool:
        primary_pool = next(iter(pools.keys()))
        primary_rows = non_phantom if all_blank_pool else [x for x in non_phantom if x[3] == primary_pool]
    else:
        ref_7d_lo = as_of_dt - timedelta(days=7) if as_of_dt else None
        # 先剔除零成交死池（仅当存在活跃池）
        has_active_pool = any(
            max(info["vols"]) > 0.0 for k, info in pools.items() if k
        )
        cand_pools = {}
        for k, info in pools.items():
            if not k:
                continue
            if has_active_pool and max(info["vols"]) <= 0.0:
                continue
            cand_pools[k] = info
        if not cand_pools:
            cand_pools = pools

        # 若存在至少一个中位储备 >= $10,000 且有成交量的池，物理剔除粉尘池 (< max($1k, 5% * max_med_res))
        qual_med_res = [
            statistics.median(info["reserves"]) if info["reserves"] else 0.0
            for info in cand_pools.values()
            if (statistics.median(info["reserves"]) if info["reserves"] else 0.0) >= 10000.0
            and max(info["vols"]) > 0.0
        ]
        if qual_med_res:
            dust_floor = max(1000.0, 0.05 * max(qual_med_res))
            non_dust_pools = {
                k: info for k, info in cand_pools.items()
                if (statistics.median(info["reserves"]) if info["reserves"] else 0.0) >= dust_floor
            }
            if non_dust_pools:
                cand_pools = non_dust_pools

        def _pool_rank(item: tuple[str, dict[str, Any]]):
            k, info = item
            cnt = len(info["rows"])
            med_res = statistics.median(info["reserves"]) if info["reserves"] else 0.0
            med_p = statistics.median(x[2] for x in info["rows"])
            non_dust_p = 1 if med_p >= 1e-12 else 0
            active_pts = sum(1 for v in info["vols"] if v > 0.0)
            recent_7d_vol_pts = sum(
                1 for x in info["rows"]
                if x[4] > 0.0 and (ref_7d_lo is None or x[1] >= ref_7d_lo)
            )
            latest_ts = max(x[0] for x in info["rows"]) if info["rows"] else ""
            return (
                1 if k else 0,
                non_dust_p,
                1 if recent_7d_vol_pts > 0 else 0,
                1 if med_res >= 10000.0 else 0,
                1 if med_res >= 1000.0 else 0,
                round(min(med_res, 5e6), -2),
                active_pts,
                latest_ts,
                cnt,
            )

        primary_pool, _primary_info = max(cand_pools.items(), key=_pool_rank)
        # 严格唯一主池序列：禁止异池旧高点混入 win30，禁止粉尘池末点抢占 series[-1]
        primary_rows = [x for x in non_phantom if x[3] == primary_pool]

    # 同一主池同一时刻去重
    by_ts: dict[str, tuple[str, datetime, float, float, float, float]] = {}
    for st, dt, p, _pool, res, vol, vl in primary_rows:
        cand = (st, dt, p, res, vol, vl)
        prev = by_ts.get(st)
        if prev is None or cand[3] >= prev[3]:
            by_ts[st] = cand

    series = sorted(by_ts.values(), key=lambda x: x[1])
    if not series:
        return _empty_metrics()

    anchor_ts, anchor_dt, price_as_of, prim_res, prim_vol, prim_vl = series[-1]
    if prim_vl <= 0.0 and prim_res > 0.0 and prim_vol > 0.0:
        prim_vl = round(prim_vol / prim_res, 4)
    first_dt = series[0][1]
    coverage_days = round(max(0.0, (anchor_dt - first_dt).total_seconds() / 86400.0), 2)

    # 报价时效判定（相对 as_of_time）
    if as_of_dt is not None:
        lag_h = max(0.0, (as_of_dt - anchor_dt).total_seconds() / 3600.0)
        if lag_h > 24.0:
            price_staleness = "STALE_24H"
        elif lag_h > 18.0:
            price_staleness = "AGING_18_24H"
        else:
            price_staleness = "FRESH"
    else:
        price_staleness = "FRESH"

    def _find_nearest_price(target_h: float, lo_h: float, hi_h: float) -> float | None:
        lo_dt = anchor_dt - timedelta(hours=hi_h)
        hi_dt = anchor_dt - timedelta(hours=lo_h)
        target_dt = anchor_dt - timedelta(hours=target_h)
        best: tuple[float, float] | None = None
        for _st, dt, p, _rs, _vl, _vlr in series:
            if lo_dt <= dt <= hi_dt and p > 0:
                diff = abs((dt - target_dt).total_seconds())
                if best is None or diff < best[0]:
                    best = (diff, p)
        return best[1] if best is not None else None

    if price_staleness == "STALE_24H":
        ret_24h_asof = None
    else:
        p_24h = _find_nearest_price(24.0, 18.0, 30.0)
        ret_24h_asof = round((price_as_of / p_24h - 1.0) * 100.0, 2) if p_24h and p_24h > 0 else None

    p_7d = _find_nearest_price(168.0, 144.0, 192.0)
    rolling_7d_ret_strict = round((price_as_of / p_7d - 1.0) * 100.0, 2) if p_7d and p_7d > 0 else None

    win30_lo = anchor_dt - timedelta(days=30)
    win30 = [(dt, p, vol) for _st, dt, p, _rs, vol, _vlr in series if win30_lo <= dt <= anchor_dt and p > 0]
    drawdown_30d_pct = None
    avail_peak_dd_pct = None
    avail_span_days = None
    if win30:
        span_days = (anchor_dt - win30[0][0]).total_seconds() / 86400.0
        max_price_30d = max(p for _dt, p, _vol in win30)
        if span_days >= 27.0 and max_price_30d > 0:
            drawdown_30d_pct = round((price_as_of / max_price_30d - 1.0) * 100.0, 2)
        elif span_days >= 3.0 and max_price_30d > 0:
            # 对 <27d 但 >=3d 的同主池窗口计算可用峰值回撤（有富列时要求至少 2 个正成交量点）
            active_w_pts = sum(1 for _dt, _p, vol in win30 if vol > 0.0)
            if (not has_rich) or active_w_pts >= 2:
                avail_peak_dd_pct = round((price_as_of / max_price_30d - 1.0) * 100.0, 2)
                avail_span_days = round(span_days, 2)

    if ret_24h_asof is not None and rolling_7d_ret_strict is not None and drawdown_30d_pct is not None and price_staleness == "FRESH":
        price_completeness = "COMPLETE"
    elif ret_24h_asof is None and rolling_7d_ret_strict is None and drawdown_30d_pct is None:
        price_completeness = "MISSING"
    else:
        price_completeness = "PARTIAL"

    return {
        "price_as_of_ts": anchor_ts,
        "price_as_of": price_as_of,
        "ret_24h_asof": ret_24h_asof,
        "rolling_7d_ret_strict": rolling_7d_ret_strict,
        "drawdown_30d_pct": drawdown_30d_pct,
        "coverage_days": coverage_days,
        "primary_pool": primary_pool,
        "primary_reserve_usd": round(prim_res, 2),
        "primary_volume_24h": round(prim_vol, 2),
        "primary_vl_ratio": round(prim_vl, 4),
        "avail_peak_dd_pct": avail_peak_dd_pct,
        "avail_span_days": avail_span_days,
        "price_staleness": price_staleness,
        "price_completeness": price_completeness,
    }


def evaluate_drawdown_gate_v2(
    metrics_dict: dict[str, Any] | None,
    *,
    cex_qty_net_flow_usd: float | None = None,
    cex_val_net_flow_usd: float | None = None,
    cex_window_min_h: float | None = None,
    cex_window_max_h: float | None = None,
    cex_mapping_status: str = "SYMBOL_PROXY",
    vl_ratio: float = 0.0,
    cum_ret: float | None = None,
    acc_hold_pct: float | None = None,
    is_dup_sym: bool = False,
    as_of_ts: str | None = None,
    r7_breakdown_pct: float = -15.0,
    dd30_breakdown_pct: float = -30.0,
    dd30_warn_pct: float = -20.0,
    r24_crash_pct: float = -20.0,
    cex_qty_inflow_usd: float = 1_000_000.0,
    micro_acc_veto_pct: float = 1.0,
    low_acc_cap_pct: float = 2.5,
) -> dict[str, Any]:
    """
    单一真源回撤门禁 v2.1 评估器（零硬编码币名，零旧远古累计回退）。
    """
    m = metrics_dict or {}
    r24 = m.get("ret_24h_asof")
    r7 = m.get("rolling_7d_ret_strict")
    dd30 = m.get("drawdown_30d_pct")
    avail_dd = m.get("avail_peak_dd_pct")
    avail_span = m.get("avail_span_days")
    eff_as_of = as_of_ts or m.get("price_as_of_ts")

    # 微仓占比分档评估（acc_hold_pct 为 None 时严格标 NOT_EVALUATED）
    stake_atoms: list[str] = []
    if acc_hold_pct is None:
        stake_tier = "NOT_EVALUATED"
    else:
        _ahp = float(acc_hold_pct)
        if _ahp < micro_acc_veto_pct:
            stake_tier = "MICRO_ACC_STAKE_VETO"
            stake_atoms = ["LOW_ACC_STAKE", "MICRO_ACC_STAKE_VETO"]
        elif _ahp < low_acc_cap_pct:
            stake_tier = "LOW_ACC_STAKE_CAP"
            stake_atoms = ["LOW_ACC_STAKE"]
        else:
            stake_tier = "PASS"

    # CEX 流入资格与真实窗口串
    if cex_window_min_h is not None and cex_window_max_h is not None:
        cex_win_str = f"{float(cex_window_min_h):.1f}-{float(cex_window_max_h):.1f}h"
    elif cex_window_min_h is not None:
        cex_win_str = f"{float(cex_window_min_h):.1f}h"
    else:
        cex_win_str = "18-30h"

    cex_short_win = cex_window_min_h is not None and float(cex_window_min_h) < 18.0
    cex_unmapped = is_dup_sym or (cex_mapping_status != "SYMBOL_PROXY")

    cex_basis_used = "NOT_EVALUATED"
    cex_actual_used: float | None = None
    cex_amt_over = False
    if cex_qty_net_flow_usd is not None:
        cex_basis_used = "QTY_DELTA_MIDPRICE"
        cex_actual_used = float(cex_qty_net_flow_usd)
        cex_amt_over = cex_actual_used >= cex_qty_inflow_usd
    elif cex_val_net_flow_usd is not None:
        cex_basis_used = "VALUATION_DIFF_PROXY"
        cex_actual_used = float(cex_val_net_flow_usd)
        cex_amt_over = cex_actual_used >= cex_qty_inflow_usd

    hit_cex_inflow = bool(cex_amt_over and (not cex_unmapped) and (not cex_short_win))

    hit_avail_dd = (
        dd30 is None
        and avail_span is not None
        and float(avail_span) >= 3.0
        and avail_dd is not None
        and float(avail_dd) <= dd30_breakdown_pct
    )

    # 仅在三窗全空且也无可用回撤破位时返回 NOT_EVALUATED
    if r7 is None and dd30 is None and r24 is None and not hit_avail_dd:
        obs_atoms = []
        if cex_amt_over and cex_short_win:
            obs_atoms.append({
                "code": "CEX_SHORT_WINDOW_OBS",
                "actual": round(float(cex_actual_used or 0.0), 2),
                "threshold": cex_qty_inflow_usd,
                "window": cex_win_str,
                "as_of": eff_as_of,
                "penalty": 0.0,
                "basis": cex_basis_used,
            })
        elif cex_amt_over and cex_unmapped:
            obs_atoms.append({
                "code": "CEX_UNMAPPED_PROXY_OBS",
                "actual": round(float(cex_actual_used or 0.0), 2),
                "threshold": cex_qty_inflow_usd,
                "window": cex_win_str,
                "as_of": eff_as_of,
                "penalty": 0.0,
                "basis": cex_basis_used,
            })
        return {
            "shadow_gate_status": "NOT_EVALUATED",
            "shadow_verdict_v2": "NOT_EVALUATED",
            "shadow_atoms": ["MISSING_ASOF_WINDOW"] + stake_atoms,
            "is_breakdown": False,
            "price_penalty": 0.0,
            "price_drawdown_gate": "NOT_EVALUATED",
            "gate_atoms_v2": obs_atoms,
            "reasons_v2": [],
            "stake_tier": stake_tier,
        }

    atoms: list[str] = []
    gate_atoms_v2: list[dict[str, Any]] = []
    reasons_v2: list[str] = []

    hit_r7 = r7 is not None and float(r7) <= r7_breakdown_pct
    hit_dd30 = dd30 is not None and float(dd30) <= dd30_breakdown_pct
    hit_r24 = r24 is not None and float(r24) <= r24_crash_pct
    weak_ctx = (
        (r7 is not None and float(r7) <= -8.0)
        or (dd30 is not None and float(dd30) <= -18.0)
        or (dd30 is None and avail_dd is not None and avail_span is not None and float(avail_span) >= 3.0 and float(avail_dd) <= -18.0)
    )
    hit_cex_qty = hit_cex_inflow and weak_ctx
    hit_vl_brk = float(vl_ratio or 0.0) > 12.0 and (
        (r7 is not None and float(r7) <= -10.0) or (dd30 is not None and float(dd30) <= -20.0)
    )

    # 非破位观测原子（短窗 / 未确认映射）：仅记录，绝不触发硬破位
    if cex_amt_over and cex_short_win and cex_actual_used is not None:
        atoms.append("CEX_SHORT_WINDOW_OBS")
        gate_atoms_v2.append({
            "code": "CEX_SHORT_WINDOW_OBS",
            "actual": round(cex_actual_used, 2),
            "threshold": cex_qty_inflow_usd,
            "window": cex_win_str,
            "as_of": eff_as_of,
            "penalty": 0.0,
            "basis": cex_basis_used,
        })
    elif cex_amt_over and cex_unmapped and cex_actual_used is not None:
        atoms.append("CEX_UNMAPPED_PROXY_OBS")
        gate_atoms_v2.append({
            "code": "CEX_UNMAPPED_PROXY_OBS",
            "actual": round(cex_actual_used, 2),
            "threshold": cex_qty_inflow_usd,
            "window": cex_win_str,
            "as_of": eff_as_of,
            "penalty": 0.0,
            "basis": cex_basis_used,
        })

    is_breakdown = bool(hit_r7 or hit_dd30 or hit_avail_dd or hit_r24 or hit_cex_qty or hit_vl_brk)

    if is_breakdown:
        candidates = [float(x) for x in (r7, dd30, r24) if x is not None]
        if hit_avail_dd and avail_dd is not None:
            candidates.append(float(avail_dd))
        worst = min(candidates) if candidates else -15.0
        ratio = min(1.0, max(0.0, (abs(worst) - 15.0) / 35.0))
        price_penalty = round(2.50 + 1.50 * ratio, 2)
        pen_assigned = False

        if hit_r7:
            atoms.append("ROLLING_7D_DROP")
            gate_atoms_v2.append({
                "code": "ROLLING_7D_DROP",
                "actual": round(float(r7), 2),
                "threshold": r7_breakdown_pct,
                "window": "7d_strict[144-192h]",
                "as_of": eff_as_of,
                "penalty": price_penalty if not pen_assigned else 0.0,
            })
            pen_assigned = True
            reasons_v2.append(f"近7d严格滚动破位({float(r7):+.1f}%)")
        if hit_dd30:
            atoms.append("DRAWDOWN_30D_BREACH")
            gate_atoms_v2.append({
                "code": "DRAWDOWN_30D_BREACH",
                "actual": round(float(dd30), 2),
                "threshold": dd30_breakdown_pct,
                "window": "30d_peak_dd[>=27d]",
                "as_of": eff_as_of,
                "penalty": price_penalty if not pen_assigned else 0.0,
            })
            pen_assigned = True
            reasons_v2.append(f"30d滚动峰值回撤破位({float(dd30):+.1f}%)")
        if hit_avail_dd and avail_dd is not None and avail_span is not None:
            atoms.append("AVAIL_PEAK_DD_BREACH")
            gate_atoms_v2.append({
                "code": "AVAIL_PEAK_DD_BREACH",
                "actual": round(float(avail_dd), 2),
                "threshold": dd30_breakdown_pct,
                "window": f"avail_peak_dd[{float(avail_span):.1f}d]",
                "as_of": eff_as_of,
                "penalty": price_penalty if not pen_assigned else 0.0,
            })
            pen_assigned = True
            reasons_v2.append(f"同主池可用窗峰值回撤破位({float(avail_dd):+.1f}%/{float(avail_span):.1f}d)")
        if hit_r24:
            atoms.append("FLASH_24H_CRASH")
            gate_atoms_v2.append({
                "code": "FLASH_24H_CRASH",
                "actual": round(float(r24), 2),
                "threshold": r24_crash_pct,
                "window": "24h_asof[18-30h]",
                "as_of": eff_as_of,
                "penalty": price_penalty if not pen_assigned else 0.0,
            })
            pen_assigned = True
            reasons_v2.append(f"近24h闪崩({float(r24):+.1f}%)")
        if hit_cex_qty and cex_actual_used is not None:
            atoms.append("CEX_QTY_INFLOW_PRESSURE")
            gate_atoms_v2.append({
                "code": "CEX_QTY_INFLOW_PRESSURE",
                "actual": round(cex_actual_used, 2),
                "threshold": cex_qty_inflow_usd,
                "window": cex_win_str,
                "as_of": eff_as_of,
                "penalty": price_penalty if not pen_assigned else 0.0,
                "basis": cex_basis_used,
            })
            pen_assigned = True
            lbl = "CEX币量净流入" if cex_basis_used == "QTY_DELTA_MIDPRICE" else "CEX储备估值差净流入(代理)"
            reasons_v2.append(f"{lbl}(+${cex_actual_used/1e6:.2f}M, {cex_win_str})")
        if hit_vl_brk:
            atoms.append("HIGH_TURNOVER_BREAKDOWN")
            gate_atoms_v2.append({
                "code": "HIGH_TURNOVER_BREAKDOWN",
                "actual": round(float(vl_ratio), 2),
                "threshold": 12.0,
                "window": "24h",
                "as_of": eff_as_of,
                "penalty": price_penalty if not pen_assigned else 0.0,
            })
            pen_assigned = True
            reasons_v2.append(f"高换手破位(V/L={float(vl_ratio):.1f}x)")

        st = "BREAKDOWN_V2" if (hit_r7 or hit_dd30 or hit_avail_dd or hit_r24 or hit_vl_brk) else "BREAKDOWN_CEX_QTY_V2"
        return {
            "shadow_gate_status": st,
            "shadow_verdict_v2": "DIST",
            "shadow_atoms": atoms,
            "is_breakdown": True,
            "price_penalty": price_penalty,
            "price_drawdown_gate": "BREAKDOWN_V2",
            "gate_atoms_v2": gate_atoms_v2,
            "reasons_v2": reasons_v2,
            "stake_tier": stake_tier,
        }

    # 未破位：检查 30d 滚动回撤中度预警 (-30%, -20%]
    if dd30 is not None and float(dd30) <= dd30_warn_pct:
        price_penalty = 0.80
        atoms.append("MODERATE_DD30_WARN")
        gate_atoms_v2.append({
            "code": "MODERATE_DD30_WARN",
            "actual": round(float(dd30), 2),
            "threshold": dd30_warn_pct,
            "window": "30d_peak_dd[>=27d]",
            "as_of": eff_as_of,
            "penalty": price_penalty,
        })
        reasons_v2.append(f"30d滚动峰值回撤偏弱({float(dd30):+.1f}%)")
        return {
            "shadow_gate_status": "PASS",
            "shadow_verdict_v2": "PASS",
            "shadow_atoms": atoms + stake_atoms,
            "is_breakdown": False,
            "price_penalty": price_penalty,
            "price_drawdown_gate": "WARN_DD30_20",
            "gate_atoms_v2": gate_atoms_v2,
            "reasons_v2": reasons_v2,
            "stake_tier": stake_tier,
        }

    return {
        "shadow_gate_status": "PASS",
        "shadow_verdict_v2": "PASS",
        "shadow_atoms": atoms + stake_atoms,
        "is_breakdown": False,
        "price_penalty": 0.0,
        "price_drawdown_gate": "PASS",
        "gate_atoms_v2": gate_atoms_v2,
        "reasons_v2": reasons_v2,
        "stake_tier": stake_tier,
    }


def fetch_latest_token_history_row(
    conn: sqlite3.Connection | None,
    chain: str,
    token_address: str,
    select_cols: str = "price_now_ret, retention_7d, resilience_index, signal_first_seen, rolling_7d_ret, computed_date",
    prefer_v2: bool | None = None,
) -> sqlite3.Row | tuple | None:
    """
    物理复合键优先读取 token_history_v2（若启用且表存在），未命中回退 token_history。
    当 chain 非空时禁止匹配其他非空链，仅允许同链或历史 chain='' 归档行。
    """
    if conn is None or not token_address:
        return None
    if prefer_v2 is None:
        try:
            import config as _cfg
            prefer_v2 = bool(getattr(_cfg, "TOKEN_HISTORY_V2_READ_ENABLED", True))
        except Exception:
            prefer_v2 = True

    ch_norm = str(chain or "").strip().lower()
    addr_norm = str(token_address or "").strip().lower()
    tables_to_try = ("token_history_v2", "token_history") if prefer_v2 else ("token_history",)

    for tbl in tables_to_try:
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            if not exists:
                continue
            if ch_norm:
                row = conn.execute(
                    f"""SELECT {select_cols} FROM {tbl}
                        WHERE LOWER(token_address) = ?
                          AND (LOWER(COALESCE(chain, '')) = ? OR COALESCE(chain, '') = '')
                        ORDER BY (LOWER(COALESCE(chain, '')) = ?) DESC, computed_date DESC
                        LIMIT 1""",
                    (addr_norm, ch_norm, ch_norm),
                ).fetchone()
            else:
                row = conn.execute(
                    f"""SELECT {select_cols} FROM {tbl}
                        WHERE LOWER(token_address) = ?
                        ORDER BY (COALESCE(chain, '') != '') DESC, computed_date DESC
                        LIMIT 1""",
                    (addr_norm,),
                ).fetchone()
            if row is not None:
                return row
        except Exception:
            continue
    return None

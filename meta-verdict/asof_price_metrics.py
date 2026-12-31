"""
asof_price_metrics.py — 同刻无穿越行情引擎与影子回撤门禁 (P0-3)

纯只读计算模块：
1. compute_asof_price_metrics(src_conn, chain, token_address, as_of_time)
   严格按物理键 (chain, token_address) 与 scan_time <= as_of_time 取数，
   过滤幻象巨池与零成交死池，锚定主池并在 [1/50, 50] 中位范围内清洗序列，
   确保现价 (price_as_of) 与滚动收益使用同一终点 (price_as_of_ts)。
2. evaluate_drawdown_gate_v2(...)
   单一纯函数影子评估器（零硬编码币名），仅产出 shadow_gate_status / shadow_verdict_v2，
   绝不写回既有实盘消费列。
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
    }


def compute_asof_price_metrics(
    src_conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    as_of_time: str | datetime | None,
) -> dict[str, Any]:
    """基于物理键 (chain, token_address) 与 scan_time <= as_of_time 计算同刻无穿越行情指标。"""
    if src_conn is None or not token_address:
        return _empty_metrics()
    as_of_str = _norm_ts_str(as_of_time)
    if not as_of_str:
        return _empty_metrics()

    ch_norm = str(chain or "").strip().lower()
    addr_norm = str(token_address).strip().lower()
    cols = _get_gecko_columns(src_conn)
    if not {"scan_time", "price_usd"}.issubset(cols):
        return _empty_metrics()

    has_rich = {"pool_address", "reserve_usd", "volume_24h"}.issubset(cols)
    has_chain = "chain" in cols
    sel_cols = (
        "scan_time, price_usd, pool_address, reserve_usd, volume_24h"
        if has_rich
        else "scan_time, price_usd, '' AS pool_address, 0.0 AS reserve_usd, 0.0 AS volume_24h"
    )

    try:
        if has_chain and ch_norm:
            raw_rows = src_conn.execute(
                f"SELECT {sel_cols} FROM gecko_market_data "
                "WHERE LOWER(chain) = ? AND LOWER(token_address) = ? "
                "AND price_usd > 0 AND scan_time <= ? "
                "ORDER BY scan_time ASC",
                (ch_norm, addr_norm, as_of_str),
            ).fetchall()
        else:
            raw_rows = src_conn.execute(
                f"SELECT {sel_cols} FROM gecko_market_data "
                "WHERE LOWER(token_address) = ? "
                "AND price_usd > 0 AND scan_time <= ? "
                "ORDER BY scan_time ASC",
                (addr_norm, as_of_str),
            ).fetchall()
    except Exception:
        return _empty_metrics()

    if not raw_rows:
        return _empty_metrics()

    parsed_rows: list[tuple[str, datetime, float, str, float, float]] = []
    for r in raw_rows:
        dt = _parse_ts(r[0])
        if dt is None:
            continue
        p = float(r[1] or 0.0)
        if p <= 0:
            continue
        pool = str(r[2] or "")
        res = float(r[3] or 0.0)
        vol = float(r[4] or 0.0)
        parsed_rows.append((dt.strftime("%Y-%m-%d %H:%M:%S"), dt, p, pool, res, vol))

    if not parsed_rows:
        return _empty_metrics()

    # 1. 过滤幻象巨池
    if has_rich:
        non_phantom = [x for x in parsed_rows if not _is_phantom_giant_row(x[4], x[5])]
        if not non_phantom:
            non_phantom = parsed_rows
    else:
        non_phantom = parsed_rows

    # 2. 按 pool_address 聚合，剔除有活跃池时的零成交死池，锚定主池
    pools: dict[str, dict[str, Any]] = {}
    for st, dt, p, pool, res, vol in non_phantom:
        b = pools.setdefault(pool, {"rows": [], "vols": [], "reserves": []})
        b["rows"].append((st, dt, p, res, vol))
        b["vols"].append(vol)
        b["reserves"].append(res)

    if len(pools) <= 1 or not has_rich:
        primary_pool = next(iter(pools.keys()))
        cleaned_raw = non_phantom
    else:
        has_active_pool = any(
            max(info["vols"]) >= 1000.0 and (len(info["rows"]) >= 5 or len(info["rows"]) * 2 >= len(non_phantom))
            for k, info in pools.items()
            if k
        )
        cand_pools = {}
        for k, info in pools.items():
            if has_active_pool and k and max(info["vols"]) <= 0:
                continue
            cand_pools[k] = info
        if not cand_pools:
            cand_pools = pools

        def _pool_rank(item: tuple[str, dict[str, Any]]):
            k, info = item
            cnt = len(info["rows"])
            med_res = statistics.median(info["reserves"]) if info["reserves"] else 0.0
            med_p = statistics.median(x[2] for x in info["rows"])
            non_dust = 1 if med_p >= 1e-12 else 0
            return (
                1 if k else 0,
                non_dust,
                cnt,
                1 if med_res >= 10000.0 else 0,
                min(med_res, 5e6),
            )

        primary_pool, primary_info = max(cand_pools.items(), key=_pool_rank)
        anchor_prices = [x[2] for x in primary_info["rows"] if x[2] > 0]
        anchor_median = statistics.median(anchor_prices) if anchor_prices else 0.0

        cleaned_raw = []
        for row in non_phantom:
            st, dt, p, pool, res, vol = row
            if pool == primary_pool:
                cleaned_raw.append(row)
                continue
            if pool not in cand_pools:
                continue
            if anchor_median > 0 and (p < anchor_median / 50.0 or p > anchor_median * 50.0):
                continue
            cleaned_raw.append(row)
        if not cleaned_raw:
            cleaned_raw = [(st, dt, p, primary_pool, res, vol) for st, dt, p, res, vol in primary_info["rows"]]

    # 同一时刻去重：优先主池，其次最高 reserve_usd
    by_ts: dict[str, tuple[str, datetime, float, int, float]] = {}
    for st, dt, p, pool, res, _vol in cleaned_raw:
        is_prim = 1 if pool == primary_pool else 0
        cand = (st, dt, p, is_prim, res)
        prev = by_ts.get(st)
        if prev is None or (cand[3], cand[4]) >= (prev[3], prev[4]):
            by_ts[st] = cand

    series = sorted(by_ts.values(), key=lambda x: x[1])
    if not series:
        return _empty_metrics()

    anchor_ts, anchor_dt, price_as_of, _, _ = series[-1]
    first_dt = series[0][1]
    coverage_days = round(max(0.0, (anchor_dt - first_dt).total_seconds() / 86400.0), 2)

    def _find_nearest_price(target_h: float, lo_h: float, hi_h: float) -> float | None:
        lo_dt = anchor_dt - timedelta(hours=hi_h)
        hi_dt = anchor_dt - timedelta(hours=lo_h)
        target_dt = anchor_dt - timedelta(hours=target_h)
        best: tuple[float, float] | None = None
        for _st, dt, p, _ip, _rs in series:
            if lo_dt <= dt <= hi_dt and p > 0:
                diff = abs((dt - target_dt).total_seconds())
                if best is None or diff < best[0]:
                    best = (diff, p)
        return best[1] if best is not None else None

    p_24h = _find_nearest_price(24.0, 18.0, 30.0)
    ret_24h_asof = round((price_as_of / p_24h - 1.0) * 100.0, 2) if p_24h and p_24h > 0 else None

    p_7d = _find_nearest_price(168.0, 144.0, 192.0)
    rolling_7d_ret_strict = round((price_as_of / p_7d - 1.0) * 100.0, 2) if p_7d and p_7d > 0 else None

    win30_lo = anchor_dt - timedelta(days=30)
    win30 = [(dt, p) for _st, dt, p, _ip, _rs in series if win30_lo <= dt <= anchor_dt and p > 0]
    drawdown_30d_pct = None
    if win30:
        span_days = (anchor_dt - win30[0][0]).total_seconds() / 86400.0
        if span_days >= 27.0:
            max_price_30d = max(p for _dt, p in win30)
            if max_price_30d > 0:
                drawdown_30d_pct = round((price_as_of / max_price_30d - 1.0) * 100.0, 2)

    return {
        "price_as_of_ts": anchor_ts,
        "price_as_of": price_as_of,
        "ret_24h_asof": ret_24h_asof,
        "rolling_7d_ret_strict": rolling_7d_ret_strict,
        "drawdown_30d_pct": drawdown_30d_pct,
        "coverage_days": coverage_days,
    }


def evaluate_drawdown_gate_v2(
    metrics_dict: dict[str, Any] | None,
    *,
    cex_qty_net_flow_usd: float | None = None,
    cex_val_net_flow_usd: float | None = None,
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
    单一真源回撤门禁 v2 评估器（零硬编码币名）。
    同时兼容 P0/P1 影子列读取与 P2 正式门禁切换。
    """
    m = metrics_dict or {}
    r24 = m.get("ret_24h_asof")
    r7 = m.get("rolling_7d_ret_strict")
    dd30 = m.get("drawdown_30d_pct")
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

    # CEX 流入判定：优先使用真实原生币量流，绝不被涨价漂移假充值触发；重名未映射禁判
    hit_cex_inflow = False
    cex_basis_used = "NOT_EVALUATED"
    cex_actual_used: float | None = None
    if not is_dup_sym:
        if cex_qty_net_flow_usd is not None:
            cex_basis_used = "QTY_DELTA_MIDPRICE"
            cex_actual_used = float(cex_qty_net_flow_usd)
            hit_cex_inflow = cex_actual_used >= cex_qty_inflow_usd
        elif cex_val_net_flow_usd is not None:
            cex_basis_used = "VALUATION_DIFF_PROXY"
            cex_actual_used = float(cex_val_net_flow_usd)
            hit_cex_inflow = cex_actual_used >= cex_qty_inflow_usd

    if r7 is None and dd30 is None and r24 is None:
        return {
            "shadow_gate_status": "NOT_EVALUATED",
            "shadow_verdict_v2": "NOT_EVALUATED",
            "shadow_atoms": ["MISSING_ASOF_WINDOW"] + stake_atoms,
            "is_breakdown": False,
            "price_penalty": 0.0,
            "price_drawdown_gate": "NOT_EVALUATED",
            "gate_atoms_v2": [],
            "reasons_v2": [],
            "stake_tier": stake_tier,
        }

    atoms: list[str] = []
    gate_atoms_v2: list[dict[str, Any]] = []
    reasons_v2: list[str] = []

    hit_r7 = r7 is not None and float(r7) <= r7_breakdown_pct
    hit_dd30 = dd30 is not None and float(dd30) <= dd30_breakdown_pct
    hit_r24 = r24 is not None and float(r24) <= r24_crash_pct
    weak_ctx = (r7 is not None and float(r7) <= -8.0) or (dd30 is not None and float(dd30) <= -18.0)
    hit_cex_qty = hit_cex_inflow and weak_ctx
    hit_vl_brk = float(vl_ratio or 0.0) > 12.0 and (
        (r7 is not None and float(r7) <= -10.0) or (dd30 is not None and float(dd30) <= -20.0)
    )

    is_breakdown = bool(hit_r7 or hit_dd30 or hit_r24 or hit_cex_qty or hit_vl_brk)

    if is_breakdown:
        candidates = [float(x) for x in (r7, dd30, r24) if x is not None]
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
                "window": "18-30h",
                "as_of": eff_as_of,
                "penalty": price_penalty if not pen_assigned else 0.0,
                "basis": cex_basis_used,
            })
            pen_assigned = True
            lbl = "CEX币量净流入" if cex_basis_used == "QTY_DELTA_MIDPRICE" else "CEX储备估值差净流入(代理)"
            reasons_v2.append(f"{lbl}(+${cex_actual_used/1e6:.2f}M)")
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

        st = "BREAKDOWN_V2" if (hit_r7 or hit_dd30 or hit_r24 or hit_vl_brk) else "BREAKDOWN_CEX_QTY_V2"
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

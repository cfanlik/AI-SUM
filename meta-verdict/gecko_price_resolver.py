"""
gecko_price_resolver.py — 时序边界严格对齐的回测查价与历史基线还原工具

1. 解决 60d/365d gecko_market_data 窗口截断导致早期信号入场价漂移与伪 +0.0% 胜率的问题；
2. 解决旧选池脏数据导致跨池（零成交 v4 池 / 假流动性巨池）单点极端价格污染回测与 MDD 的问题。
"""
from __future__ import annotations

import math
import sqlite3
import statistics
from datetime import datetime, timedelta


def _get_gecko_columns(src: sqlite3.Connection) -> set[str]:
    try:
        return {r[1] for r in src.execute("PRAGMA table_info(gecko_market_data)").fetchall()}
    except Exception:
        return set()


def _is_phantom_giant_row(reserve_usd: float, volume_24h: float) -> bool:
    return reserve_usd > 5e7 and volume_24h < max(5000.0, reserve_usd * 1e-4)


def _fetch_clean_gecko_series(src: sqlite3.Connection, addr: str) -> list[tuple[str, float]]:
    """加载单个代币的合法平滑价格时序 [(scan_time, price_usd), ...]，隔离脏池跳变。"""
    cols = _get_gecko_columns(src)
    has_rich_cols = {"pool_address", "reserve_usd", "volume_24h"}.issubset(cols)
    if not has_rich_cols:
        rows = src.execute(
            "SELECT scan_time, price_usd FROM gecko_market_data "
            "WHERE token_address=? AND price_usd>0 ORDER BY scan_time ASC",
            (addr,),
        ).fetchall()
        return [(str(r[0]), float(r[1])) for r in rows if r[0] and r[1] and float(r[1]) > 0]

    raw_rows = src.execute(
        "SELECT scan_time, price_usd, pool_address, reserve_usd, volume_24h "
        "FROM gecko_market_data "
        "WHERE token_address=? AND price_usd>0 "
        "ORDER BY scan_time ASC",
        (addr,),
    ).fetchall()
    if not raw_rows:
        return []

    # 1. 过滤虚假高储备巨池行
    non_phantom = []
    for r in raw_rows:
        st, p, pool = str(r[0]), float(r[1]), str(r[2] or "")
        res = float(r[3] or 0.0)
        vol = float(r[4] or 0.0)
        if p <= 0:
            continue
        if _is_phantom_giant_row(res, vol):
            continue
        non_phantom.append((st, p, pool, res, vol))

    if not non_phantom:
        # 极端兜底：仅当全库记录都命中巨池条件时保留原序列避免完全丢盲
        non_phantom = [
            (str(r[0]), float(r[1]), str(r[2] or ""), float(r[3] or 0.0), float(r[4] or 0.0))
            for r in raw_rows if r[1] and float(r[1]) > 0
        ]

    # 2. 按 pool_address 聚合识别真实主池与价格量级锚点
    pools: dict[str, dict] = {}
    for st, p, pool, res, vol in non_phantom:
        bucket = pools.setdefault(pool, {"rows": [], "vols": [], "reserves": [], "prices": set()})
        bucket["rows"].append((st, p))
        bucket["vols"].append(vol)
        bucket["reserves"].append(res)
        bucket["prices"].add(round(p, 12))

    # 若只有单个池或无 pool_address，直接返回
    if len(pools) <= 1:
        return [(st, p) for st, p, _, _, _ in non_phantom]

    # 仅当存在实质活跃成交池 (cnt >= 5 且 max_vol >= $1000) 时，剔除完全零成交的纯死池，避免少量抓取噪点误杀主池
    has_active_pool = any(
        max(info["vols"]) >= 1000.0 and (len(info["rows"]) >= 5 or len(info["rows"]) * 2 >= len(non_phantom))
        for k, info in pools.items() if k
    )
    cand_pools = {}
    for k, info in pools.items():
        if has_active_pool and k and max(info["vols"]) <= 0:
            continue
        cand_pools[k] = info
    if not cand_pools:
        cand_pools = pools

    # 选择锚定主池: 优先非极微尘埃价位 + 覆盖连续点数最多 + 真实流动性稳健
    def _pool_rank(item):
        k, info = item
        cnt = len(info["rows"])
        med_res = statistics.median(info["reserves"]) if info["reserves"] else 0.0
        med_p = statistics.median(p for _, p in info["rows"])
        non_dust = 1 if med_p >= 1e-12 else 0
        return (
            1 if k else 0,
            non_dust,
            cnt,
            1 if med_res >= 10000.0 else 0,
            min(med_res, 5e6),
        )

    primary_pool, primary_info = max(cand_pools.items(), key=_pool_rank)
    anchor_prices = [p for _, p in primary_info["rows"] if p > 0]
    anchor_median = statistics.median(anchor_prices) if anchor_prices else 0.0

    # 保留主池全部记录；对于非主池且合格(非全0成交)的记录，仅保留价格在主池中位 [1/50, 50] 合理范围内的点，彻底隔离跨池小数位/错价跳变
    cleaned: list[tuple[str, float]] = []
    for st, p, pool, res, vol in non_phantom:
        if pool == primary_pool:
            cleaned.append((st, p))
            continue
        if pool not in cand_pools:
            continue
        if anchor_median > 0 and (p < anchor_median / 50.0 or p > anchor_median * 50.0):
            continue
        cleaned.append((st, p))

    return cleaned or [(st, p) for st, p in primary_info["rows"]]


def get_gecko_window_bounds(src: sqlite3.Connection) -> tuple[str | None, str | None]:
    """返回 gecko_market_data 中有效价格的全局 (min_scan_time, max_scan_time)。"""
    try:
        row = src.execute(
            "SELECT MIN(scan_time), MAX(scan_time) FROM gecko_market_data WHERE price_usd > 0"
        ).fetchone()
        if row:
            return row[0], row[1]
    except Exception:
        pass
    return None, None


def query_gecko_price_in_window(
    src: sqlite3.Connection,
    addr: str,
    target_dt: datetime,
    *,
    hours_before: int = 0,
    hours_after: int = 48,
    series: list[tuple[str, float]] | None = None,
) -> float | None:
    """严格限定在 [target_dt - hours_before, target_dt + hours_after] 内查询有效干净价格。"""
    t_str = target_dt.strftime("%Y-%m-%d %H:%M:%S")
    hi_str = (target_dt + timedelta(hours=hours_after)).strftime("%Y-%m-%d %H:%M:%S")
    lo_str = (target_dt - timedelta(hours=hours_before)).strftime("%Y-%m-%d %H:%M:%S")

    clean_series = series if series is not None else _fetch_clean_gecko_series(src, addr)
    if not clean_series:
        return None

    for st, p in clean_series:
        if t_str <= st <= hi_str and p > 0:
            return p

    if hours_before > 0:
        for st, p in reversed(clean_series):
            if lo_str <= st < t_str and p > 0:
                return p

    return None


def resolve_archived_entry_from_history(
    sumdb: sqlite3.Connection,
    addr: str,
    sym: str,
    gecko_min_time: str | None,
    anchor_price: float | None = None,
    chain: str = "",
) -> dict | None:
    """从 token_history 按物理地址找回 gecko 窗口截断前未漂移的历史入场价（严禁 OR token_symbol=? 串币）。"""
    min_date = gecko_min_time[:10] if gecko_min_time else "9999-12-31"
    if not addr:
        return None
    try:
        try:
            import config as _gcfg
            _prefer_v2 = bool(getattr(_gcfg, "TOKEN_HISTORY_V2_READ_ENABLED", True))
        except Exception:
            _prefer_v2 = True
        _has_v2 = bool(_prefer_v2 and sumdb.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='token_history_v2'"
        ).fetchone())
        ch_norm = str(chain or "").strip().lower()
        rows = []
        for _tbl in (("token_history_v2", "token_history") if _has_v2 else ("token_history",)):
            th_cols = {r[1] for r in sumdb.execute(f"PRAGMA table_info({_tbl})").fetchall()}
            if not th_cols:
                continue
            if "chain" in th_cols and ch_norm:
                rows = sumdb.execute(
                    f"""SELECT computed_date, entry_price, price_7d_ret, price_14d_ret, mdd
                       FROM {_tbl}
                       WHERE LOWER(token_address)=LOWER(?)
                         AND (LOWER(COALESCE(chain,''))=? OR COALESCE(chain,'')='')
                         AND entry_price > 0
                         AND computed_date < ?
                       ORDER BY (LOWER(COALESCE(chain,''))=?) DESC, computed_date ASC""",
                    (addr, ch_norm, min_date, ch_norm),
                ).fetchall()
            else:
                rows = sumdb.execute(
                    f"""SELECT computed_date, entry_price, price_7d_ret, price_14d_ret, mdd
                       FROM {_tbl}
                       WHERE LOWER(token_address)=LOWER(?)
                         AND entry_price > 0
                         AND computed_date < ?
                       ORDER BY computed_date ASC""",
                    (addr, min_date),
                ).fetchall()
            if rows:
                break
    except Exception:
        return None

    if not rows:
        return None

    first_row = rows[0]
    anchor_entry = float(first_row["entry_price"] or first_row[1])
    if anchor_entry <= 0:
        return None

    # 拦截明显跨池小数位污染写脏的极微尘埃历史价（例如 1e-18 vs 现价 >1e-4）
    if anchor_price and anchor_price > 0:
        ratio = max(anchor_price / anchor_entry, anchor_entry / anchor_price)
        if ratio > 1e6 and anchor_entry < 1e-11:
            return None

    tol = anchor_entry * 0.01
    best_7d = None
    best_14d = None
    best_mdd = None
    for r in rows:
        ep = float(r["entry_price"] or r[1] or 0)
        if abs(ep - anchor_entry) > tol:
            continue
        r7 = r["price_7d_ret"] if isinstance(r, sqlite3.Row) else r[2]
        r14 = r["price_14d_ret"] if isinstance(r, sqlite3.Row) else r[3]
        rmdd = r["mdd"] if isinstance(r, sqlite3.Row) else r[4]
        if best_7d is None and r7 is not None and abs(float(r7)) > 1e-12:
            best_7d = float(r7)
        if best_14d is None and r14 is not None and abs(float(r14)) > 1e-12:
            best_14d = float(r14)
        if best_mdd is None and rmdd is not None:
            best_mdd = float(rmdd)

    return {
        "entry": anchor_entry,
        "computed_date": first_row["computed_date"] if isinstance(first_row, sqlite3.Row) else first_row[0],
        "ret_7d": best_7d,
        "ret_14d": best_14d,
        "mdd": best_mdd,
    }


def resolve_signal_backtest_prices(
    src: sqlite3.Connection,
    sumdb: sqlite3.Connection,
    addr: str,
    sym: str,
    sd: datetime,
    *,
    gecko_min_time: str | None = None,
    now_dt: datetime | None = None,
    chain: str = "",
) -> dict:
    """统一解析信号入场价及 1d/3d/7d/14d/至今/滚动7d/MDD，严格区分精确窗口与历史固化样本并免疫多池脏点。"""
    now_ref = now_dt or datetime.now()
    sig_date = sd.strftime("%Y-%m-%d %H:%M:%S")
    days_held = (now_ref - sd).days

    clean_series = _fetch_clean_gecko_series(src, addr)
    pnow = clean_series[-1][1] if clean_series else None

    entry = query_gecko_price_in_window(
        src, addr, sd, hours_before=24, hours_after=48, series=clean_series
    )
    entry_source = "gecko_exact"
    archived = None

    if entry is None:
        archived = resolve_archived_entry_from_history(
            sumdb, addr, sym, gecko_min_time, anchor_price=pnow, chain=chain
        )
        if archived and archived["entry"] > 0:
            entry = archived["entry"]
            entry_source = "token_history_archived"
        else:
            entry_source = "truncated_no_entry"

    d_roll = (now_ref - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    p_roll = None
    for st, p in clean_series:
        if st >= d_roll and p > 0:
            p_roll = p
            break

    rolling_7d_ret = None
    if p_roll and p_roll > 0 and pnow:
        rolling_7d_ret = (pnow - p_roll) / p_roll * 100
    elif entry and entry > 0 and pnow and days_held < 7:
        rolling_7d_ret = (pnow - entry) / entry * 100

    if entry is None or entry <= 0:
        return {
            "entry": None,
            "entry_source": entry_source,
            "ret_1d": None,
            "ret_3d": None,
            "ret_7d": None,
            "ret_14d": None,
            "ret_now": None,
            "pnow": pnow or 0.0,
            "days_held": days_held,
            "mdd": None,
            "rolling_7d_ret": rolling_7d_ret,
            "peak_return": None,
        }

    p1 = query_gecko_price_in_window(src, addr, sd + timedelta(days=1), hours_before=0, hours_after=48, series=clean_series)
    p3 = query_gecko_price_in_window(src, addr, sd + timedelta(days=3), hours_before=0, hours_after=48, series=clean_series)
    p7 = query_gecko_price_in_window(src, addr, sd + timedelta(days=7), hours_before=0, hours_after=48, series=clean_series)
    p14 = query_gecko_price_in_window(src, addr, sd + timedelta(days=14), hours_before=0, hours_after=48, series=clean_series)

    ret_1d = ((p1 - entry) / entry * 100) if p1 else None
    ret_3d = ((p3 - entry) / entry * 100) if p3 else None
    ret_7d = ((p7 - entry) / entry * 100) if p7 else (archived["ret_7d"] if archived else None)
    ret_14d = ((p14 - entry) / entry * 100) if p14 else (archived["ret_14d"] if archived else None)
    ret_now = ((pnow - entry) / entry * 100) if pnow else None

    mdd = None
    peak_return = None
    if entry_source == "gecko_exact":
        all_prices = [p for st, p in clean_series if st >= sig_date and p > 0]
        if all_prices:
            min_price = min(all_prices)
            mdd = (min_price - entry) / entry * 100

        d7_str = (sd + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        p_peaks = [p for st, p in clean_series if sig_date <= st <= d7_str and p > 0]
        if p_peaks:
            max_p = max(p_peaks)
            peak_return = (max_p - entry) / entry * 100
        elif pnow:
            peak_return = max(0.0, (pnow - entry) / entry * 100)
    else:
        mdd = archived["mdd"] if archived else None

    return {
        "entry": entry,
        "entry_source": entry_source,
        "ret_1d": ret_1d,
        "ret_3d": ret_3d,
        "ret_7d": ret_7d,
        "ret_14d": ret_14d,
        "ret_now": ret_now,
        "pnow": pnow or 0.0,
        "days_held": days_held,
        "mdd": mdd,
        "rolling_7d_ret": rolling_7d_ret,
        "peak_return": peak_return,
    }

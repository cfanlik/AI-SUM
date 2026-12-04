"""
gecko_price_resolver.py — 时序边界严格对齐的回测查价与历史基线还原工具

解决 60d/365d gecko_market_data 窗口截断导致早期信号入场价漂移及 p1/p3/p7/p14
退化命中同一远期时间戳而算出伪 +0.0% 胜率的问题。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta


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
) -> float | None:
    """严格限定在 [target_dt - hours_before, target_dt + hours_after] 内查询有效价格。"""
    t_str = target_dt.strftime("%Y-%m-%d %H:%M:%S")
    hi_str = (target_dt + timedelta(hours=hours_after)).strftime("%Y-%m-%d %H:%M:%S")
    row = src.execute(
        "SELECT price_usd FROM gecko_market_data "
        "WHERE token_address=? AND scan_time>=? AND scan_time<=? AND price_usd>0 "
        "ORDER BY scan_time ASC LIMIT 1",
        (addr, t_str, hi_str),
    ).fetchone()
    if row and row[0] and row[0] > 0:
        return float(row[0])

    if hours_before > 0:
        lo_str = (target_dt - timedelta(hours=hours_before)).strftime("%Y-%m-%d %H:%M:%S")
        row2 = src.execute(
            "SELECT price_usd FROM gecko_market_data "
            "WHERE token_address=? AND scan_time>=? AND scan_time<? AND price_usd>0 "
            "ORDER BY scan_time DESC LIMIT 1",
            (addr, lo_str, t_str),
        ).fetchone()
        if row2 and row2[0] and row2[0] > 0:
            return float(row2[0])

    return None


def resolve_archived_entry_from_history(
    sumdb: sqlite3.Connection,
    addr: str,
    sym: str,
    gecko_min_time: str | None,
) -> dict | None:
    """从 token_history 找回 gecko 窗口截断前持久化过的未漂移历史入场价与 7d/14d/MDD。"""
    min_date = gecko_min_time[:10] if gecko_min_time else "9999-12-31"
    try:
        rows = sumdb.execute(
            """SELECT computed_date, entry_price, price_7d_ret, price_14d_ret, mdd
               FROM token_history
               WHERE (LOWER(token_address)=LOWER(?) OR token_symbol=?)
                 AND entry_price > 0
                 AND computed_date < ?
               ORDER BY computed_date ASC""",
            (addr, sym, min_date),
        ).fetchall()
    except Exception:
        return None

    if not rows:
        return None

    first_row = rows[0]
    anchor_entry = float(first_row["entry_price"] or first_row[1])
    if anchor_entry <= 0:
        return None

    # 在同一历史固化 entry_price（1% 容差以内，避免已被后面窗口截断漂移的记录混入）下恢复非空回测值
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
) -> dict:
    """统一解析信号入场价及 1d/3d/7d/14d/至今/滚动7d/MDD，严格区分精确窗口与历史固化样本。"""
    now_ref = now_dt or datetime.now()
    sig_date = sd.strftime("%Y-%m-%d %H:%M:%S")
    days_held = (now_ref - sd).days

    entry = query_gecko_price_in_window(src, addr, sd, hours_before=24, hours_after=48)
    entry_source = "gecko_exact"
    archived = None

    if entry is None:
        archived = resolve_archived_entry_from_history(sumdb, addr, sym, gecko_min_time)
        if archived and archived["entry"] > 0:
            entry = archived["entry"]
            entry_source = "token_history_archived"
        else:
            entry_source = "truncated_no_entry"

    pnow_row = src.execute(
        "SELECT price_usd FROM gecko_market_data "
        "WHERE token_address=? AND price_usd>0 ORDER BY scan_time DESC LIMIT 1",
        (addr,),
    ).fetchone()
    pnow = float(pnow_row[0]) if pnow_row and pnow_row[0] and pnow_row[0] > 0 else None

    d_roll = (now_ref - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    p_roll_row = src.execute(
        "SELECT price_usd FROM gecko_market_data "
        "WHERE token_address=? AND scan_time>=? AND price_usd>0 ORDER BY scan_time LIMIT 1",
        (addr, d_roll),
    ).fetchone()
    rolling_7d_ret = None
    if p_roll_row and p_roll_row[0] and p_roll_row[0] > 0 and pnow:
        rolling_7d_ret = (pnow - float(p_roll_row[0])) / float(p_roll_row[0]) * 100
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

    p1 = query_gecko_price_in_window(src, addr, sd + timedelta(days=1), hours_before=0, hours_after=48)
    p3 = query_gecko_price_in_window(src, addr, sd + timedelta(days=3), hours_before=0, hours_after=48)
    p7 = query_gecko_price_in_window(src, addr, sd + timedelta(days=7), hours_before=0, hours_after=48)
    p14 = query_gecko_price_in_window(src, addr, sd + timedelta(days=14), hours_before=0, hours_after=48)

    ret_1d = ((p1 - entry) / entry * 100) if p1 else None
    ret_3d = ((p3 - entry) / entry * 100) if p3 else None
    ret_7d = ((p7 - entry) / entry * 100) if p7 else (archived["ret_7d"] if archived else None)
    ret_14d = ((p14 - entry) / entry * 100) if p14 else (archived["ret_14d"] if archived else None)
    ret_now = ((pnow - entry) / entry * 100) if pnow else None

    mdd = None
    peak_return = None
    if entry_source == "gecko_exact":
        all_prices = src.execute(
            "SELECT price_usd FROM gecko_market_data "
            "WHERE token_address=? AND scan_time>=? AND price_usd>0",
            (addr, sig_date),
        ).fetchall()
        if all_prices:
            min_price = min(float(p[0]) for p in all_prices)
            mdd = (min_price - entry) / entry * 100

        d7_str = (sd + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        p_peaks = src.execute(
            "SELECT price_usd FROM gecko_market_data "
            "WHERE token_address=? AND scan_time>=? AND scan_time<=? AND price_usd>0",
            (addr, sig_date, d7_str),
        ).fetchall()
        if p_peaks:
            max_p = max(float(p[0]) for p in p_peaks)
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

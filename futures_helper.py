"""AI-SUM 共用合约快照批次查询工具：隔离 --symbol 单币残缺批次。"""
from __future__ import annotations
import sqlite3


def _futures_table_info_sql(table_ref: str) -> str:
    if "." in table_ref:
        schema, tbl = table_ref.split(".", 1)
        return f"PRAGMA {schema}.table_info({tbl})"
    return f"PRAGMA table_info({table_ref})"


def get_full_futures_scan_time(
    conn: sqlite3.Connection,
    table_ref: str = "futures_snapshots",
    order: str = "DESC",
    min_full_count: int = 100,
) -> str | None:
    """获取最新/最早完整 futures_snapshots 批次 scan_time（优先 COUNT(*)>=100 且 is_partial=0）。"""
    order_kw = "ASC" if str(order).upper() == "ASC" else "DESC"
    try:
        cols = {r[1] for r in conn.execute(_futures_table_info_sql(table_ref)).fetchall()}
    except Exception:
        cols = set()
    partial_where = "WHERE COALESCE(is_partial, 0) = 0" if "is_partial" in cols else ""
    agg_fn = "MIN" if order_kw == "ASC" else "MAX"
    try:
        row = conn.execute(
            f"""SELECT scan_time FROM {table_ref}
                {partial_where}
                GROUP BY scan_time
                HAVING COUNT(*) >= ?
                ORDER BY scan_time {order_kw}
                LIMIT 1""",
            (int(min_full_count),),
        ).fetchone()
        if row and row[0]:
            return row[0]
        row2 = conn.execute(
            f"SELECT {agg_fn}(scan_time) FROM {table_ref} {partial_where}"
        ).fetchone()
        return row2[0] if row2 and row2[0] else None
    except Exception:
        return None

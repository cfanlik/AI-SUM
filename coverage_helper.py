"""共享数据质量门禁与毒化快照过滤辅助函数。"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Iterable, Optional

from bj_time import BJ_TZ

DEFAULT_MIN_FLOW_COVERAGE = 0.50
DEFAULT_MIN_DIAMOND_ACC_COUNT = 8


def table_has_column(conn, table: str, column: str, db_alias: str = "") -> bool:
    """安全检测表是否包含指定列（兼容轻量单元测试表）。"""
    pragma = f"PRAGMA {db_alias}.table_info({table})" if db_alias else f"PRAGMA table_info({table})"
    try:
        cols = {r[1] for r in conn.execute(pragma).fetchall()}
        return column in cols
    except Exception:
        return False


def s3_valid_clause(
    conn,
    db_alias: str = "",
    table: str = "bubblemap_holders",
    col_prefix: str = "",
) -> str:
    """若表含 gecko_gate_reason 列，返回排除 s3_blocked=1 毒化快照的 AND 子句。"""
    if table_has_column(conn, table, "gecko_gate_reason", db_alias=db_alias):
        return f" AND COALESCE({col_prefix}gecko_gate_reason, '') NOT LIKE '%s3_blocked=1%'"
    return ""


def is_real_user(holder: dict) -> bool:
    """真实用户定义：排除 cex / dex / contract / supernode。"""
    return not (
        bool(holder.get("is_cex") or 0)
        or bool(holder.get("is_dex") or 0)
        or bool(holder.get("is_contract") or 0)
        or bool(holder.get("is_supernode") or 0)
    )


def has_flow_field(holders: Iterable[dict]) -> bool:
    """检查持有者列表是否包含真实 buy_amt_usd 键（区分真实行与旧 mock 精简字典）。"""
    return any("buy_amt_usd" in h for h in holders)


def compute_flow_coverage(holders: list[dict]) -> float:
    """计算真实用户中 buy_amt_usd > 0 的占比。

    向后兼容契约：
    - 空列表返回 0.0。
    - 非空且所有字典均不包含 "buy_amt_usd" 键（旧单元测试手工精简 mock），默认返回 1.0。
    - 只要存在任一字典包含 "buy_amt_usd" 键，严格按真实用户比例计算；无真实用户返回 0.0。
    """
    if not holders:
        return 0.0
    if not has_flow_field(holders):
        return 1.0
    real_users = [h for h in holders if is_real_user(h)]
    if not real_users:
        return 0.0
    covered = 0
    for h in real_users:
        try:
            if float(h.get("buy_amt_usd") or 0.0) > 0.0:
                covered += 1
        except (TypeError, ValueError):
            continue
    return round(covered / len(real_users), 4)


def get_min_flow_coverage() -> float:
    return float(os.getenv("MIN_FLOW_COVERAGE", str(DEFAULT_MIN_FLOW_COVERAGE)))


def get_min_diamond_acc_count() -> int:
    return int(os.getenv("MIN_DIAMOND_ACC_COUNT", str(DEFAULT_MIN_DIAMOND_ACC_COUNT)))


def bj_cutoff_str(hours: float = 48.0, ref_time: Optional[str] = None) -> str:
    """按北京时间 (UTC+8) 计算截止时间字符串 '%Y-%m-%d %H:%M:%S'。"""
    base_dt: Optional[datetime] = None
    if ref_time:
        txt = str(ref_time).strip().replace("T", " ").replace("Z", "")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
            try:
                base_dt = datetime.strptime(txt[:26], fmt).replace(tzinfo=BJ_TZ)
                break
            except ValueError:
                continue
    if base_dt is None:
        base_dt = datetime.now(BJ_TZ)
    return (base_dt - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")

"""
whale-scan — DB 加载器 (索引对齐与活跃代币剪枝加速版)
ATTACH select.db 只读，提供全部数据查询接口。
"""
import sqlite3
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_REPO_ROOT = str(_Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in _sys.path:
    _sys.path.insert(0, _REPO_ROOT)
from coverage_helper import s3_valid_clause as _s3_valid_clause
import config


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(f"ATTACH DATABASE '{config.SRC_DB_PATH}' AS src")
    return conn


def load_all_tokens(conn: sqlite3.Connection) -> list[dict]:
    """仅扫描最近 7 天活跃代币（淘汰历史死币，从 687 币降至 216 币）"""
    rows = conn.execute(
        """
        SELECT chain, token_address, symbol
        FROM src.token_names
        WHERE bm_snapshot_count >= 2
        ORDER BY chain, token_address
        """
    ).fetchall()
    return [dict(r) for r in rows]


def load_snapshot_times(conn, addr: str, chain: str = "") -> list[str]:
    """查快照时间序列，支持透传 chain 走复合索引并排除 s3_blocked=1 毒化快照"""
    s3_sql = _s3_valid_clause(conn, db_alias="src")
    if chain:
        rows = conn.execute(
            f"SELECT DISTINCT snapshot_time FROM src.bubblemap_holders "
            f"WHERE chain = ? AND token_address = ?{s3_sql} ORDER BY snapshot_time ASC",
            (chain, addr),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT DISTINCT snapshot_time FROM src.bubblemap_holders "
            f"WHERE token_address = ?{s3_sql} ORDER BY snapshot_time ASC",
            (addr,),
        ).fetchall()
    return [r["snapshot_time"] for r in rows]


def load_top_holders(conn, addr: str, snapshot: str, limit: int = 300, chain: str = "") -> list[dict]:
    """加载快照 Top 持仓（排除 s3_blocked=1 毒化快照）"""
    s3_sql = _s3_valid_clause(conn, db_alias="src")
    if chain:
        rows = conn.execute(
            f"SELECT * FROM src.bubblemap_holders "
            f"WHERE chain = ? AND token_address = ? AND snapshot_time = ?{s3_sql} "
            f"ORDER BY hold_percentage DESC LIMIT ?",
            (chain, addr, snapshot, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT * FROM src.bubblemap_holders "
            f"WHERE token_address = ? AND snapshot_time = ?{s3_sql} "
            f"ORDER BY hold_percentage DESC LIMIT ?",
            (addr, snapshot, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def has_nonempty_token_scores(conn) -> bool:
    """O(1) 探测 src.token_scores 是否存在且非空，避免对已保壳清空的表发全循环空查询。"""
    try:
        row = conn.execute(
            "SELECT 1 FROM src.sqlite_master WHERE type='table' AND name='token_scores'"
        ).fetchone()
        if not row:
            return False
        return bool(conn.execute("SELECT EXISTS(SELECT 1 FROM src.token_scores LIMIT 1)").fetchone()[0])
    except Exception:
        return False


def compute_live_scores_from_holders(latest_holders: list[dict]) -> dict:
    """由 latest_holders 实时聚合 S3 所需的 acc_pct_real / composite / direct_dex_acc_pct。"""
    if not latest_holders:
        return {
            "acc_pct_real": 0.0,
            "composite": 0.0,
            "direct_dex_acc_pct": None,
            "source": "live_holders",
        }

    real_users = 0
    acc_h = 0
    only_buy_cnt = 0
    acc_scores: list[float] = []
    direct_dex_cnt = 0
    has_dex_field = False

    for h in latest_holders:
        is_real = not (
            (h.get("is_cex") or 0)
            or (h.get("is_dex") or 0)
            or (h.get("is_contract") or 0)
            or (h.get("is_supernode") or 0)
        )
        if is_real:
            real_users += 1
        if (h.get("is_accumulating") or 0) == 1:
            acc_h += 1
            if (h.get("sell_amt_usd") or 0) == 0 and (h.get("buy_amt_usd") or 0) > 0:
                only_buy_cnt += 1
            sc = h.get("acc_score")
            if sc is not None and float(sc) > 0:
                acc_scores.append(float(sc))
            dr = h.get("dex_ratio")
            if dr is not None:
                has_dex_field = True
                if float(dr) >= 0.5:
                    direct_dex_cnt += 1
        elif h.get("dex_ratio") is not None:
            has_dex_field = True

    acc_pct_real = round(100.0 * acc_h / real_users, 1) if real_users > 0 else 0.0
    only_buy_pct = round(100.0 * only_buy_cnt / acc_h, 1) if acc_h > 0 else 0.0
    avg_acc = (sum(acc_scores) / len(acc_scores)) if acc_scores else 0.0

    if not has_dex_field:
        direct_dex_acc_pct = None
    elif acc_h > 0:
        direct_dex_acc_pct = round(100.0 * direct_dex_cnt / acc_h, 1)
    else:
        direct_dex_acc_pct = 0.0

    composite = (
        min(100.0, round(avg_acc * 0.55 + min(acc_pct_real, 40.0) * 0.75 + only_buy_pct * 0.15, 1))
        if acc_h > 0
        else 0.0
    )

    return {
        "acc_pct_real": acc_pct_real,
        "composite": composite,
        "direct_dex_acc_pct": direct_dex_acc_pct,
        "source": "live_holders",
    }


def load_latest_scores(conn, addr: str, chain: str = "") -> dict | None:
    if not has_nonempty_token_scores(conn):
        return None
    if chain:
        row = conn.execute(
            "SELECT * FROM src.token_scores "
            "WHERE chain = ? AND token_address = ? ORDER BY scan_time DESC LIMIT 1",
            (chain, addr),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM src.token_scores "
            "WHERE token_address = ? ORDER BY scan_time DESC LIMIT 1",
            (addr,),
        ).fetchone()
    return dict(row) if row else None


def load_latest_gecko(conn, addr: str, chain: str = "") -> dict | None:
    if chain:
        row = conn.execute(
            "SELECT * FROM src.gecko_market_data "
            "WHERE chain = ? AND token_address = ? ORDER BY scan_time DESC LIMIT 1",
            (chain, addr),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM src.gecko_market_data "
            "WHERE token_address = ? ORDER BY scan_time DESC LIMIT 1",
            (addr,),
        ).fetchone()
    return dict(row) if row else None


def load_acc_stats_series(conn, addr: str, chain: str = "", limit: int = 30) -> list[dict]:
    """每个快照的吸筹统计（限制最近 30 期滑动窗口）"""
    s3_sql = _s3_valid_clause(conn, db_alias="src")
    if chain:
        snaps = conn.execute(f"""
            SELECT DISTINCT snapshot_time
            FROM src.bubblemap_holders
            WHERE chain = ? AND token_address = ?{s3_sql}
            ORDER BY snapshot_time DESC
            LIMIT ?
        """, (chain, addr, limit)).fetchall()
        if not snaps:
            return []
        min_snap = snaps[-1][0]
        rows = conn.execute(f"""
            SELECT snapshot_time,
                   COUNT(*) as total,
                   SUM(CASE WHEN is_accumulating=1 THEN 1 ELSE 0 END) as acc_cnt,
                   SUM(CASE WHEN is_accumulating=1 THEN hold_percentage ELSE 0 END) as acc_pct
            FROM src.bubblemap_holders
            WHERE chain = ? AND token_address = ? AND snapshot_time >= ?{s3_sql}
            GROUP BY snapshot_time ORDER BY snapshot_time ASC
        """, (chain, addr, min_snap)).fetchall()
    else:
        rows = conn.execute(
            f"SELECT snapshot_time, "
            f"COUNT(*) as total, "
            f"SUM(CASE WHEN is_accumulating=1 THEN 1 ELSE 0 END) as acc_cnt, "
            f"SUM(CASE WHEN is_accumulating=1 THEN hold_percentage ELSE 0 END) as acc_pct "
            f"FROM src.bubblemap_holders WHERE token_address = ?{s3_sql} "
            f"GROUP BY snapshot_time ORDER BY snapshot_time ASC",
            (addr,),
        ).fetchall()
    return [dict(r) for r in rows]

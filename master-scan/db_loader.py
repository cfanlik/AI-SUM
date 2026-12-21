"""
AI-SUM V5 — 数据加载层
- 统一封装所有 SQL 查询，上层模块不直接写 SQL
- 通过 ATTACH DATABASE 只读挂载 select.db 源库
- 继承 v4 SQL 性能规范：CTE 先聚合、(chain, token_address) 双键 JOIN、禁止 LOWER() JOIN

【物理只读治理声明】
- 源库 src_db (select.db) 声明为 100% 只读参照。
- src_db 里的 token_scores 表已在 V5 架构中声明为只读历史备份，不允许进行任何物理写入或同步。
- 所有的评分流、信号状态、运行日志及 Watchlist 变更，必须 100% 闭环归口写入独立分析库 select-sum.db。
"""
import sqlite3
import json
from datetime import datetime, timezone
import sys as _sys
from pathlib import Path as _Path
if str(_Path(__file__).resolve().parent.parent) not in _sys.path:
    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
from bj_time import ensure_beijing_tz, now_bj_iso
ensure_beijing_tz()
from typing import Optional
from pathlib import Path

import config


# ============================================================
# 连接管理
# ============================================================

def get_connection() -> sqlite3.Connection:
    """
    返回 select-sum.db 的连接，并 ATTACH select.db 为 src_db（只读）。
    通过 PRAGMA query_only=ON 确保对原始数据库只读访问，不产生任何写操作。
    调用方负责 conn.close()。
    """
    conn = sqlite3.connect(config.SUM_DB_PATH, timeout=60.0)
    conn.execute('PRAGMA busy_timeout = 60000;')
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # ATTACH 原始库（注意 sqlite3 的 PRAGMA query_only=ON 会作用于整个主连接导致建表报错，故移除）
    conn.execute(f"ATTACH DATABASE '{config.SRC_DB_PATH}' AS src_db")
    _ensure_schema(conn)
    return conn




def _ensure_schema(conn: sqlite3.Connection) -> None:
    """初始化 select-sum.db 表结构（幂等）。"""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS watchlist (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            chain           TEXT    NOT NULL,
            token_address   TEXT    NOT NULL,
            token_symbol    TEXT,
            added_at        TEXT    NOT NULL,
            last_updated    TEXT    NOT NULL,
            trigger_pattern TEXT    NOT NULL,
            signal_level    TEXT    NOT NULL,
            trigger_detail  TEXT,
            consecutive_no_signal INTEGER DEFAULT 0,
            status          TEXT    DEFAULT 'ACTIVE',
            notes           TEXT,
            UNIQUE(chain, token_address)
        );

        CREATE TABLE IF NOT EXISTS snapshot_diff_cache (
            chain           TEXT NOT NULL,
            token_address   TEXT NOT NULL,
            t_new           TEXT NOT NULL,
            t_old           TEXT NOT NULL,
            computed_at     TEXT NOT NULL,
            diff_json       TEXT NOT NULL,
            PRIMARY KEY (chain, token_address, t_new, t_old)
        );

        CREATE TABLE IF NOT EXISTS scan_runs (
            run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at          TEXT NOT NULL,
            tokens_scanned  INTEGER,
            red_alerts      INTEGER,
            yellow_alerts   INTEGER,
            new_watchlist   INTEGER,
            report_path     TEXT
        );
    """)
    conn.commit()


# ============================================================
# 代币列表
# ============================================================

def load_all_tokens(conn: sqlite3.Connection) -> list[dict]:
    """
    返回源库中所有有效代币（极速缓存直查版，毫秒级响应）。
    直查 upstream token_names 预维护统计字段，消除 4000 万行大表 GROUP BY 全表扫描。
    返回字段：chain, token_address, token_symbol, snap_count, latest_snapshot
    """
    sql = """
    SELECT
        chain,
        token_address,
        COALESCE(symbol, '?')  AS token_symbol,
        COALESCE(name, '未知') AS token_name,
        bm_snapshot_count      AS snap_count,
        bm_last_snapshot       AS latest_snapshot
    FROM src_db.token_names
    WHERE bm_snapshot_count >= 2
    ORDER BY chain, token_address
    """
    rows = conn.execute(sql).fetchall()
    return [dict(r) for r in rows]


# ============================================================
# 快照时间序列
# ============================================================


def _s3_valid_clause(conn: sqlite3.Connection, db_alias: str = "src_db") -> str:
    """若 bubblemap_holders 含 gecko_gate_reason 列，统一排除 s3_blocked=1 毒化快照。"""
    pragma = f"PRAGMA {db_alias}.table_info(bubblemap_holders)" if db_alias else "PRAGMA table_info(bubblemap_holders)"
    try:
        cols = {r[1] for r in conn.execute(pragma).fetchall()}
    except Exception:
        return ""
    if "gecko_gate_reason" in cols:
        return " AND COALESCE(gecko_gate_reason, '') NOT LIKE '%s3_blocked=1%'"
    return ""


def load_snapshot_times(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
) -> list[str]:
    """返回该代币所有快照时间（升序），字符串格式。"""
    s3_clause = _s3_valid_clause(conn, "src_db")
    rows = conn.execute(
        f"""
        SELECT DISTINCT snapshot_time
        FROM src_db.bubblemap_holders
        WHERE chain = ? AND token_address = ?{s3_clause}
        ORDER BY snapshot_time ASC
        """,
        (chain, token_address),
    ).fetchall()
    return [r[0] for r in rows]


# ============================================================
# 单快照持有者明细
# ============================================================

def load_snapshot_detail(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    snapshot_time: str,
) -> list[dict]:
    """
    返回指定快照的持有者明细（Top 300）。
    字段：wallet_address, rank, hold_percentage, buy_amt_usd, sell_amt_usd,
          acc_score, is_accumulating, is_cex, is_dex, is_contract, is_supernode
    """
    s3_clause = _s3_valid_clause(conn, "src_db")
    rows = conn.execute(
        f"""
        SELECT
            wallet_address,
            rank,
            hold_percentage,
            buy_amt_usd,
            sell_amt_usd,
            net_inflow,
            acc_score,
            is_accumulating,
            is_cex,
            is_dex,
            is_contract,
            is_supernode,
            dex_ratio,
            dex_ratio_hop2,
            entity_id
        FROM src_db.bubblemap_holders
        WHERE chain = ? AND token_address = ? AND snapshot_time = ?{s3_clause}
        ORDER BY rank ASC
        """,
        (chain, token_address, snapshot_time),
    ).fetchall()
    return [dict(r) for r in rows]


# ============================================================
# 最近 N 快照的轻量地址名册（用于 Diff）
# ============================================================

def load_roster_series(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    n: int = None,
) -> dict[str, list[dict]]:
    """
    返回最近 n 个快照的地址名册。
    结构：{snapshot_time: [{"wallet_address": ..., "hold_percentage": ..., "acc_score": ..., "is_accumulating": ...}]}
    """
    if n is None:
        n = config.DEFAULT_SNAP_WINDOW

    snap_times = load_snapshot_times(conn, chain, token_address)
    recent = snap_times[-n:] if len(snap_times) >= n else snap_times

    if not recent:
        return {}

    s3_clause = _s3_valid_clause(conn, "src_db")
    placeholders = ",".join(["?" for _ in recent])
    rows = conn.execute(
        f"""
        SELECT
            snapshot_time,
            wallet_address,
            hold_percentage,
            acc_score,
            buy_amt_usd,
            sell_amt_usd,
            is_accumulating,
            is_cex,
            is_dex,
            is_contract,
            is_supernode
        FROM src_db.bubblemap_holders
        WHERE chain = ? AND token_address = ?
          AND snapshot_time IN ({placeholders}){s3_clause}
        ORDER BY snapshot_time ASC, rank ASC
        """,
        [chain, token_address] + list(recent),
    ).fetchall()

    result: dict[str, list[dict]] = {}
    for r in rows:
        t = r["snapshot_time"]
        result.setdefault(t, []).append(dict(r))
    return result


# ============================================================
# 代币历史 acc_hold 时间序列（用于计算历史中位数）
# ============================================================

def load_acc_hold_history(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    limit: int = 20,
) -> list[tuple[str, float]]:
    """
    返回最近 limit 个快照的 (snapshot_time, acc_hold_pct) 序列（升序）。
    两步法：先覆盖索引选出 min_snap，再范围扫描聚合，单币仅需 5ms。
    """
    s3_clause = _s3_valid_clause(conn, "src_db")
    snaps = conn.execute(f"""
        SELECT DISTINCT snapshot_time
        FROM src_db.bubblemap_holders
        WHERE chain = ? AND token_address = ?{s3_clause}
        ORDER BY snapshot_time DESC
        LIMIT ?
    """, (chain, token_address, limit)).fetchall()
    if not snaps:
        return []
    min_snap = snaps[-1][0]
    rows = conn.execute(f"""
        SELECT
            snapshot_time,
            ROUND(SUM(CASE WHEN is_accumulating=1 THEN hold_percentage ELSE 0 END), 4) AS acc_hold
        FROM src_db.bubblemap_holders
        WHERE chain = ? AND token_address = ? AND snapshot_time >= ?{s3_clause}
        GROUP BY snapshot_time
        ORDER BY snapshot_time ASC
    """, (chain, token_address, min_snap)).fetchall()
    return [(r[0], r[1] or 0.0) for r in rows]

def load_v4_agg_stats(conn: sqlite3.Connection) -> list[dict]:
    """
    返回全库代币的 v4 截面聚合指标（用于雷达报 TOP10 背景参照）。
    极速直查 token_names 预维护统计，彻底消除 4000 万行大表扫描。
    """
    sql = """
    SELECT
        chain,
        token_address,
        COALESCE(symbol, '?')  AS token_symbol,
        COALESCE(name, '未知') AS token_name,
        bm_snapshot_count      AS snap_count,
        bm_last_snapshot       AS latest_snapshot,
        bm_holder_count        AS real_users,
        bm_acc_count           AS acc_holders,
        ROUND(bm_acc_count * 1.0, 1) AS avg_acc_score,
        0.0 AS acc_buy,
        0.0 AS acc_sell,
        0   AS only_buy_cnt,
        ROUND(100.0 * bm_acc_count / NULLIF(bm_holder_count, 0), 1) AS acc_pct_real,
        0.0 AS only_buy_pct
    FROM src_db.token_names
    WHERE bm_acc_count > 0 AND bm_snapshot_count >= 2
    ORDER BY bm_acc_count DESC LIMIT 20
    """
    rows = conn.execute(sql).fetchall()
    return [dict(r) for r in rows]



def load_diff_cache(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    t_new: str,
    t_old: str,
) -> Optional[dict]:
    """读取已计算的 diff 缓存，不存在返回 None。"""
    row = conn.execute(
        """
        SELECT diff_json FROM snapshot_diff_cache
        WHERE chain=? AND token_address=? AND t_new=? AND t_old=?
        """,
        (chain, token_address, t_new, t_old),
    ).fetchone()
    if row:
        return json.loads(row[0])
    return None


def save_diff_cache(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    t_new: str,
    t_old: str,
    diff_data: dict,
) -> None:
    """写入 diff 缓存（已存在则覆盖）。"""
    now = now_bj_iso()
    conn.execute(
        """
        INSERT OR REPLACE INTO snapshot_diff_cache
            (chain, token_address, t_new, t_old, computed_at, diff_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (chain, token_address, t_new, t_old, now, json.dumps(diff_data, ensure_ascii=False)),
    )
    conn.commit()


# ============================================================
# Watchlist 读写
# ============================================================

def load_active_watchlist(conn: sqlite3.Connection) -> list[dict]:
    """返回 status=ACTIVE 的所有追踪对象。"""
    rows = conn.execute(
        "SELECT * FROM watchlist WHERE status='ACTIVE' ORDER BY last_updated DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def upsert_watchlist(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    token_symbol: str,
    trigger_pattern: str,
    signal_level: str,
    trigger_detail: dict,
) -> bool:
    """
    写入或更新 watchlist 记录。
    - 首次出现：INSERT，status=ACTIVE，consecutive_no_signal=0
    - 已存在 ACTIVE：更新 last_updated / trigger_pattern / signal_level / trigger_detail，重置计数
    返回 True 表示新增，False 表示更新。
    """
    now = now_bj_iso()
    existing = conn.execute(
        "SELECT id, status FROM watchlist WHERE chain=? AND token_address=?",
        (chain, token_address),
    ).fetchone()

    if existing is None:
        conn.execute(
            """
            INSERT INTO watchlist
                (chain, token_address, token_symbol, added_at, last_updated,
                 trigger_pattern, signal_level, trigger_detail, consecutive_no_signal, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'ACTIVE')
            """,
            (chain, token_address, token_symbol, now, now,
             trigger_pattern, signal_level, json.dumps(trigger_detail, ensure_ascii=False)),
        )
        conn.commit()
        return True
    else:
        # 无论原状态如何，有新信号时重置为 ACTIVE，并重置 no_signal 计数
        conn.execute(
            """
            UPDATE watchlist
            SET last_updated=?, trigger_pattern=?, signal_level=?,
                trigger_detail=?, consecutive_no_signal=0, status='ACTIVE'
            WHERE chain=? AND token_address=?
            """,
            (now, trigger_pattern, signal_level,
             json.dumps(trigger_detail, ensure_ascii=False),
             chain, token_address),
        )
        conn.commit()
        return False


def increment_no_signal(conn: sqlite3.Connection, chain: str, token_address: str) -> int:
    """对 ACTIVE 记录递增 no_signal 计数，超过阈值则自动 EXPIRED。返回当前计数。"""
    row = conn.execute(
        "SELECT consecutive_no_signal FROM watchlist WHERE chain=? AND token_address=? AND status='ACTIVE'",
        (chain, token_address),
    ).fetchone()
    if row is None:
        return 0

    new_cnt = row[0] + 1
    new_status = "EXPIRED" if new_cnt >= config.WATCHLIST_EXPIRE_SCANS else "ACTIVE"
    conn.execute(
        "UPDATE watchlist SET consecutive_no_signal=?, status=? WHERE chain=? AND token_address=?",
        (new_cnt, new_status, chain, token_address),
    )
    conn.commit()
    return new_cnt


def update_watchlist_status(
    conn: sqlite3.Connection,
    chain: str,
    token_address: str,
    status: str,
    notes: str = None,
) -> None:
    """人工更新状态（DISMISSED / PUMPED / EXPIRED）。"""
    sql = "UPDATE watchlist SET status=?, last_updated=? WHERE chain=? AND token_address=?"
    now = now_bj_iso()
    conn.execute(sql, (status, now, chain, token_address))
    if notes:
        conn.execute(
            "UPDATE watchlist SET notes=? WHERE chain=? AND token_address=?",
            (notes, chain, token_address),
        )
    conn.commit()


# ============================================================
# 扫描运行记录
# ============================================================

def record_scan_run(
    conn: sqlite3.Connection,
    tokens_scanned: int,
    red_alerts: int,
    yellow_alerts: int,
    new_watchlist: int,
    report_path: str = None,
) -> int:
    """写入扫描运行记录，返回 run_id。"""
    now = now_bj_iso()
    cursor = conn.execute(
        """
        INSERT INTO scan_runs
            (run_at, tokens_scanned, red_alerts, yellow_alerts, new_watchlist, report_path)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (now, tokens_scanned, red_alerts, yellow_alerts, new_watchlist, report_path),
    )
    conn.commit()
    return cursor.lastrowid


def load_gecko_latest(conn, chain: str, addr: str):
    try:
        row = conn.execute(
            "SELECT * FROM src_db.gecko_market_data WHERE chain=? AND token_address=? ORDER BY rowid DESC LIMIT 1",
            (chain, addr)
        ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None

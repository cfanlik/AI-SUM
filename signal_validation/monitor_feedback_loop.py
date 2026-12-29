"""四仓闭环 AI-SUM 侧核心模块：
1) P1-1: 按 (chain, token_address) ?mode=ro 只读读取 whaleradar.db:realtime_signal_overlay；
2) P1-2: 原子写穿 holder_structure_daily (日度归档) + holder_structure_latest (物化状态) 与影子 L1 发现池；
3) P2-1: 独立 execution_feedback 归因表（绝不写入 signal-validation.db:signal_decision_result 路径标签表），
   严格硬拆 paper_mode=0 vs paper_mode=1、跨批防自回流、保留 NO_MATCH/REJECTED 全状态并输出只读提案。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

TZ_CST = timezone(timedelta(hours=8))

KNOWN_BURN_ADDRS: frozenset[str] = frozenset({
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000000",
})
SELF_CUSTODY_EXCLUSIONS: tuple[str, ...] = (
    "bitget wallet", "bitkeep", "metamask", "trust wallet", "okx web3", "phantom", "rabby", "safe account",
)
VERIFIED_CEX_RE = re.compile(
    r"\b(?:binance|bybit|mexc|mxc|kraken|gate(?:\.io)?|kucoin|okx|bitget|coinbase)\s+(?:hot|cold|deposit|wallet|prime)\b|\bbingx\b|\bupbit\b|\bbithumb\b",
    re.IGNORECASE,
)


def norm_chain(chain: Any) -> str:
    c = str(chain or "").strip().lower()
    if c in ("solana", "sol"):
        return "sol"
    if c in ("ethereum", "eth"):
        return "eth"
    if c in ("bsc", "bnb", "binance-smart-chain"):
        return "bsc"
    return c


def norm_addr(chain: str, addr: Any) -> str:
    s = str(addr or "").strip()
    return s if norm_chain(chain) == "sol" else s.lower()


def is_verified_cex(label: Any, is_cex: Any = 0) -> bool:
    lbl = str(label or "").strip()
    low = lbl.lower()
    if any(ex in low for ex in SELF_CUSTODY_EXCLUSIONS):
        return False
    if int(is_cex or 0) == 1:
        return True
    return bool(lbl and VERIFIED_CEX_RE.search(lbl))


def _open_ro(db_path: str, timeout: float = 10.0) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=timeout)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# P1-1: 显式 (chain, token_address) 只读消费 whaleradar.db:realtime_signal_overlay
# ---------------------------------------------------------------------------
def load_whaleradar_overlay_map(
    whaleradar_db_path: str,
    *,
    now_ms: Optional[int] = None,
    max_age_sec: int = 43200,
) -> dict[str, Any]:
    t0 = time.monotonic()
    result: dict[str, Any] = {
        "status": "NOT_EVALUATED",
        "elapsed_ms": 0.0,
        "busy_errors": 0,
        "active_count": 0,
        "expired_count": 0,
        "by_key": {},
    }
    if not whaleradar_db_path or not os.path.exists(whaleradar_db_path):
        result["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
        return result
    conn = None
    try:
        conn = _open_ro(whaleradar_db_path, timeout=5.0)
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='realtime_signal_overlay' LIMIT 1"
        ).fetchone()
        if not tbl:
            result["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            return result
        cur_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        rows = conn.execute(
            """
            SELECT chain, token_address, event_id, overlay_tag, direction, status,
                   updated_at_ms, expires_at_ms, updated_at, expires_at
            FROM realtime_signal_overlay
            ORDER BY updated_at_ms DESC
            """
        ).fetchall()
        for r in rows:
            ch = norm_chain(r["chain"])
            addr = norm_addr(ch, r["token_address"])
            if not ch or not addr or (ch, addr) in result["by_key"]:
                continue
            upd_ms = int(r["updated_at_ms"] or 0)
            exp_ms = int(r["expires_at_ms"] or 0)
            st_u = str(r["status"] or "").strip().upper()
            is_exp = bool(
                st_u in ("REVOKED", "CANCELLED", "EXPIRED")
                or (exp_ms > 0 and cur_ms > exp_ms)
                or (upd_ms > 0 and (cur_ms - upd_ms) > int(max_age_sec) * 1000)
            )
            if is_exp:
                result["expired_count"] += 1
            else:
                result["active_count"] += 1
            result["by_key"][(ch, addr)] = {
                "chain": ch,
                "token_address": addr,
                "event_id": str(r["event_id"] or ""),
                "overlay_tag": str(r["overlay_tag"] or ""),
                "direction": str(r["direction"] or ""),
                "status": "EXPIRED" if is_exp else "ACTIVE",
                "active": not is_exp,
                "expired": is_exp,
                "updated_at": str(r["updated_at"] or ""),
                "expires_at": str(r["expires_at"] or ""),
            }
        result["status"] = "OK"
    except sqlite3.OperationalError as e:
        if "busy" in str(e).lower() or "locked" in str(e).lower():
            result["busy_errors"] += 1
        result["status"] = "NOT_EVALUATED"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        result["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
    return result


# ---------------------------------------------------------------------------
# P1-2: holder_structure_daily (追加快照) + holder_structure_latest (原子写穿) + L1 影子池
# ---------------------------------------------------------------------------
def ensure_holder_structure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS holder_structure_daily (
            snap_date               TEXT NOT NULL,
            chain                   TEXT NOT NULL,
            token_address           TEXT NOT NULL,
            token_symbol            TEXT,
            top10_clean_pct         REAL,
            mid11_60_clean_pct      REAL,
            tail61_300_clean_pct    REAL,
            verified_cex_pct        REAL,
            dex_pool_pct            REAL,
            burn_pct                REAL,
            contract_lock_pct       REAL,
            active_float_scen_a_pct REAL,
            active_float_scen_b_pct REAL,
            float_status            TEXT NOT NULL DEFAULT 'NOT_EVALUATED',
            cohort_retention_14d    REAL,
            shared_risk_50plus_cnt  INTEGER DEFAULT 0,
            sudden_migration_cnt    INTEGER DEFAULT 0,
            l1_shadow_bucket        TEXT NOT NULL DEFAULT 'NONE',
            signal_mode             TEXT NOT NULL DEFAULT 'OBSERVATION_ONLY',
            observed_at             TEXT NOT NULL,
            available_at            TEXT NOT NULL,
            PRIMARY KEY (snap_date, chain, token_address)
        );
        CREATE INDEX IF NOT EXISTS idx_hsd_entity_date
            ON holder_structure_daily (chain, token_address, snap_date DESC);

        CREATE TABLE IF NOT EXISTS holder_structure_latest (
            chain                   TEXT NOT NULL,
            token_address           TEXT NOT NULL,
            snap_date               TEXT NOT NULL,
            token_symbol            TEXT,
            top10_clean_pct         REAL,
            mid11_60_clean_pct      REAL,
            verified_cex_pct        REAL,
            dex_pool_pct            REAL,
            active_float_scen_a_pct REAL,
            active_float_scen_b_pct REAL,
            float_status            TEXT NOT NULL DEFAULT 'NOT_EVALUATED',
            l1_shadow_bucket        TEXT NOT NULL DEFAULT 'NONE',
            signal_mode             TEXT NOT NULL DEFAULT 'OBSERVATION_ONLY',
            observed_at             TEXT NOT NULL,
            available_at            TEXT NOT NULL,
            PRIMARY KEY (chain, token_address)
        );
        """
    )
    conn.commit()


def upsert_holder_structure_atomic(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    """在同一事务内原子写穿 holder_structure_daily 与 holder_structure_latest (DELIVERY-01)。"""
    ensure_holder_structure_tables(conn)
    now_cst = datetime.now(TZ_CST).strftime("%Y-%m-%d %H:%M:%S")
    written = 0
    with conn:
        for r in rows:
            ch = norm_chain(r.get("chain"))
            addr = norm_addr(ch, r.get("token_address"))
            sdate = str(r.get("snap_date") or "").strip()
            if not ch or not addr or not sdate:
                continue
            obs_at = str(r.get("observed_at") or now_cst)
            avail_at = str(r.get("available_at") or now_cst)
            conn.execute(
                """
                INSERT OR REPLACE INTO holder_structure_daily (
                    snap_date, chain, token_address, token_symbol,
                    top10_clean_pct, mid11_60_clean_pct, tail61_300_clean_pct,
                    verified_cex_pct, dex_pool_pct, burn_pct, contract_lock_pct,
                    active_float_scen_a_pct, active_float_scen_b_pct, float_status,
                    cohort_retention_14d, shared_risk_50plus_cnt, sudden_migration_cnt,
                    l1_shadow_bucket, signal_mode, observed_at, available_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    sdate, ch, addr, str(r.get("token_symbol") or ""),
                    r.get("top10_clean_pct"), r.get("mid11_60_clean_pct"), r.get("tail61_300_clean_pct"),
                    r.get("verified_cex_pct"), r.get("dex_pool_pct"), r.get("burn_pct"), r.get("contract_lock_pct"),
                    r.get("active_float_scen_a_pct"), r.get("active_float_scen_b_pct"),
                    str(r.get("float_status") or "NOT_EVALUATED"),
                    r.get("cohort_retention_14d"),
                    int(r.get("shared_risk_50plus_cnt") or 0),
                    int(r.get("sudden_migration_cnt") or 0),
                    str(r.get("l1_shadow_bucket") or "NONE"),
                    "OBSERVATION_ONLY",
                    obs_at, avail_at,
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO holder_structure_latest (
                    chain, token_address, snap_date, token_symbol,
                    top10_clean_pct, mid11_60_clean_pct, verified_cex_pct, dex_pool_pct,
                    active_float_scen_a_pct, active_float_scen_b_pct, float_status,
                    l1_shadow_bucket, signal_mode, observed_at, available_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    ch, addr, sdate, str(r.get("token_symbol") or ""),
                    r.get("top10_clean_pct"), r.get("mid11_60_clean_pct"),
                    r.get("verified_cex_pct"), r.get("dex_pool_pct"),
                    r.get("active_float_scen_a_pct"), r.get("active_float_scen_b_pct"),
                    str(r.get("float_status") or "NOT_EVALUATED"),
                    str(r.get("l1_shadow_bucket") or "NONE"),
                    "OBSERVATION_ONLY",
                    obs_at, avail_at,
                ),
            )
            written += 1
    return written


# ---------------------------------------------------------------------------
# P2-1: 独立 execution_feedback 归因表（绝不触碰 signal_decision_result 路径标签表）
# ---------------------------------------------------------------------------
def ensure_execution_feedback_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS execution_feedback (
            event_id            TEXT NOT NULL,
            decision_id         TEXT NOT NULL,
            strategy_id         TEXT NOT NULL DEFAULT '',
            strategy_version    TEXT NOT NULL DEFAULT 'v1',
            source_tag          TEXT NOT NULL DEFAULT '',
            signal_type         TEXT NOT NULL DEFAULT '',
            chain               TEXT NOT NULL DEFAULT '',
            token_address       TEXT NOT NULL DEFAULT '',
            symbol              TEXT NOT NULL DEFAULT '',
            environment         TEXT NOT NULL DEFAULT 'unassigned',
            account_id          INTEGER NOT NULL DEFAULT -1,
            paper_mode          INTEGER NOT NULL DEFAULT 0,
            shadow_mode         INTEGER NOT NULL DEFAULT 0,
            decision            TEXT NOT NULL DEFAULT '',
            reject_reason       TEXT NOT NULL DEFAULT '',
            lifecycle_state     TEXT NOT NULL DEFAULT 'NO_MATCH',
            trade_id            INTEGER,
            trade_side          TEXT NOT NULL DEFAULT '',
            pnl_usd             REAL,
            is_4h_dedup_primary INTEGER NOT NULL DEFAULT 1,
            decision_time       TEXT NOT NULL DEFAULT '',
            closed_at           TEXT NOT NULL DEFAULT '',
            sync_batch_id       TEXT NOT NULL DEFAULT '',
            batch_visible_after TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (event_id, decision_id, environment, account_id, paper_mode, shadow_mode)
        );
        CREATE INDEX IF NOT EXISTS idx_ef_pm_source_time
            ON execution_feedback (environment, paper_mode, shadow_mode, source_tag, decision_time DESC);
        CREATE INDEX IF NOT EXISTS idx_ef_visible_after
            ON execution_feedback (batch_visible_after);
        """
    )
    conn.commit()


def sync_execution_feedback_from_autojob(
    auto_db_path: str,
    feedback_db_path: str,
    *,
    days: int = 30,
    sync_batch_id: str = "",
) -> dict[str, Any]:
    """只读抽取 auto.db 写入独立 execution_feedback（严禁写入 signal_decision_result）。"""
    if "signal-validation.db" in str(feedback_db_path):
        raise ValueError("REFUSED: execution_feedback must live in an isolated DB/table, never overwrite signal-validation.db")
    Path(feedback_db_path).parent.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.now(TZ_CST)
    now_iso = now_dt.isoformat()
    batch_id = sync_batch_id or now_dt.strftime("fb_%Y%m%d_%H%M%S")
    # 下一批才可见（当批禁自回流重算自身）
    visible_after = (now_dt + timedelta(seconds=1)).isoformat()

    src = _open_ro(auto_db_path, timeout=15.0)
    dst = sqlite3.connect(feedback_db_path, timeout=20.0)
    dst.execute("PRAGMA journal_mode=WAL;")
    try:
        ensure_execution_feedback_tables(dst)
        cutoff = (now_dt - timedelta(days=max(1, int(days)))).isoformat()
        rows = src.execute(
            """
            SELECT m.id, m.signal_type, m.source_tag, m.symbol, m.token, m.chain,
                   m.matched_strategy, m.decision, m.reject_reason, m.trade_id,
                   m.raw_json, m.created_at,
                   t.environment, t.account_id, COALESCE(t.paper_mode, 0) AS paper_mode,
                   COALESCE(t.shadow_mode, 0) AS shadow_mode, t.side AS trade_side,
                   t.status AS trade_status, COALESCE(t.realized_pnl, t.pnl) AS pnl_usd,
                   t.closed_at
            FROM monitor_internal_signals m
            LEFT JOIN short_trades t ON m.trade_id = t.id
            WHERE m.created_at >= ?
            ORDER BY m.created_at ASC, m.id ASC
            """,
            (cutoff,),
        ).fetchall()

        last_seen: dict[tuple, float] = {}
        upserted = 0
        with dst:
            for r in rows:
                env = str(r["environment"] or "unassigned")
                aid = int(r["account_id"]) if r["account_id"] is not None else -1
                pm = int(r["paper_mode"] or 0)
                sh = int(r["shadow_mode"] or 0)
                src_tag = str(r["source_tag"] or "")
                sid = str(r["matched_strategy"] or "")
                dec = str(r["decision"] or "UNKNOWN")
                sym = str(r["symbol"] or r["token"] or "").upper()
                ch = norm_chain(r["chain"])
                addr = ""
                if r["raw_json"]:
                    try:
                        rj = json.loads(r["raw_json"])
                        addr = norm_addr(ch, rj.get("address") or rj.get("token_address") or "")
                    except Exception:
                        addr = ""
                if r["trade_id"] is None:
                    lstate = "NO_MATCH" if dec == "NO_MATCH" else "REJECTED"
                elif sh == 1:
                    lstate = "SHADOW"
                elif str(r["trade_status"] or "").upper() == "CLOSED":
                    lstate = "CLOSED"
                else:
                    lstate = "OPEN"

                ts_sec = None
                try:
                    dt_i = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00"))
                    if dt_i.tzinfo is None:
                        dt_i = dt_i.replace(tzinfo=TZ_CST)
                    ts_sec = dt_i.timestamp()
                except Exception:
                    ts_sec = None
                dkey = (env, aid, pm, sh, src_tag, sid, sym)
                dedup_primary = 1
                if ts_sec is not None:
                    prev = last_seen.get(dkey)
                    if prev is not None and (ts_sec - prev) < 14400.0:
                        dedup_primary = 0
                    else:
                        last_seen[dkey] = ts_sec

                dst.execute(
                    """
                    INSERT OR REPLACE INTO execution_feedback (
                        event_id, decision_id, strategy_id, strategy_version, source_tag, signal_type,
                        chain, token_address, symbol, environment, account_id, paper_mode, shadow_mode,
                        decision, reject_reason, lifecycle_state, trade_id, trade_side, pnl_usd,
                        is_4h_dedup_primary, decision_time, closed_at, sync_batch_id, batch_visible_after
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        f"mis:{r['id']}", f"mis:{r['id']}:t:{r['trade_id'] or 0}", sid, "v1",
                        src_tag, str(r["signal_type"] or ""), ch, addr, sym, env, aid, pm, sh,
                        dec, str(r["reject_reason"] or ""), lstate, r["trade_id"],
                        str(r["trade_side"] or ""), float(r["pnl_usd"]) if r["pnl_usd"] is not None else None,
                        dedup_primary, str(r["created_at"] or ""), str(r["closed_at"] or ""),
                        batch_id, visible_after,
                    ),
                )
                upserted += 1
        return {
            "ok": True,
            "sync_batch_id": batch_id,
            "batch_visible_after": visible_after,
            "upserted_rows": upserted,
            "feedback_db": str(feedback_db_path),
            "synced_at": now_iso,
        }
    finally:
        src.close()
        dst.close()


def query_source_health_proposals(
    feedback_db_path: str,
    *,
    as_of_iso: Optional[str] = None,
) -> dict[str, Any]:
    """只读读取对当前批次已可见 (batch_visible_after <= as_of) 的归因统计，严格硬拆 pm=0 vs pm=1 并产出只读提案。"""
    as_of = as_of_iso or datetime.now(TZ_CST).isoformat()
    conn = _open_ro(feedback_db_path, timeout=10.0)
    try:
        rows = conn.execute(
            """
            SELECT environment, account_id, paper_mode, shadow_mode, source_tag, strategy_id,
                   COUNT(*) AS total_events,
                   SUM(is_4h_dedup_primary) AS n_dedup_4h,
                   SUM(CASE WHEN lifecycle_state='NO_MATCH' THEN 1 ELSE 0 END) AS no_match_cnt,
                   SUM(CASE WHEN lifecycle_state='REJECTED' THEN 1 ELSE 0 END) AS rejected_cnt,
                   SUM(CASE WHEN lifecycle_state='CLOSED' THEN 1 ELSE 0 END) AS closed_cnt,
                   SUM(CASE WHEN lifecycle_state='CLOSED' AND COALESCE(pnl_usd,0)>0 THEN 1 ELSE 0 END) AS closed_wins,
                   ROUND(SUM(CASE WHEN lifecycle_state='CLOSED' THEN COALESCE(pnl_usd,0) ELSE 0 END), 4) AS closed_pnl_usd
            FROM execution_feedback
            WHERE batch_visible_after <= ?
            GROUP BY 1,2,3,4,5,6
            ORDER BY total_events DESC
            """,
            (as_of,),
        ).fetchall()
        buckets = []
        proposals = []
        for r in rows:
            tot = int(r["total_events"] or 0)
            nm = int(r["no_match_cnt"] or 0)
            c_n = int(r["closed_cnt"] or 0)
            c_w = int(r["closed_wins"] or 0)
            pnl = float(r["closed_pnl_usd"] or 0.0)
            nm_ratio = round(nm / tot, 4) if tot > 0 else 0.0
            wr = round(c_w / c_n * 100.0, 2) if c_n > 0 else None
            b = {
                "environment": r["environment"],
                "account_id": int(r["account_id"]),
                "paper_mode": int(r["paper_mode"]),
                "shadow_mode": int(r["shadow_mode"]),
                "source_tag": r["source_tag"],
                "strategy_id": r["strategy_id"],
                "total_events": tot,
                "n_dedup_4h": int(r["n_dedup_4h"] or 0),
                "no_match_ratio": nm_ratio,
                "closed_cnt": c_n,
                "win_rate_pct": wr,
                "closed_pnl_usd": pnl,
                "sample_status": "SUFFICIENT" if (int(r["n_dedup_4h"] or 0) >= 40 and c_n >= 20) else "INSUFFICIENT_VALIDATED_SAMPLE",
            }
            buckets.append(b)
            # 仅对 pm=0（禁止以 pm=1 做晋升或策略裁决依据）生成只读人工审批提案
            if int(r["paper_mode"]) == 0 and tot >= 50 and nm_ratio > 0.60:
                proposals.append({
                    "action": "REVIEW_PUSH_THRESHOLD_NOISE",
                    "auto_apply": False,
                    "source_tag": r["source_tag"],
                    "reason": f"NO_MATCH ratio {nm_ratio:.1%} > 60% over {tot} events",
                })
            if int(r["paper_mode"]) == 0 and int(r["shadow_mode"]) == 0 and c_n >= 20 and (wr is not None and wr < 35.0 or pnl < 0.0):
                proposals.append({
                    "action": "PROPOSE_RAISE_THRESHOLD_OR_PAUSE",
                    "auto_apply": False,
                    "source_tag": r["source_tag"],
                    "strategy_id": r["strategy_id"],
                    "reason": f"pm=0 closed={c_n}, win_rate={wr}%, pnl=${pnl}",
                })
        return {
            "as_of": as_of,
            "pm_isolation_enforced": True,
            "buckets": buckets,
            "proposals": proposals,
        }
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="AI-SUM execution feedback read-only sync & proposal generator")
    ap.add_argument("--auto-db", default="/opt/auto-job/data/auto.db")
    ap.add_argument("--feedback-db", default="/opt/AI-SUM/data/execution-feedback.db")
    ap.add_argument("--days", type=int, default=30)
    args = ap.parse_args()
    sync_res = sync_execution_feedback_from_autojob(args.auto_db, args.feedback_db, days=args.days)
    # 用同步后 +2s 时间戳输出只读汇总（展示下一批可见状态）
    next_iso = (datetime.now(TZ_CST) + timedelta(seconds=2)).isoformat()
    prop_res = query_source_health_proposals(args.feedback_db, as_of_iso=next_iso)
    print(json.dumps({"sync": sync_res, "proposals_count": len(prop_res["proposals"]), "buckets_count": len(prop_res["buckets"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
P1-2: 轻量封装脚本 — 只读读取 select.db 最新 bubblemap_holders 快照，
按三层 CEX 分类（VERIFIED_CEX_CUSTODY / CEX_DEPOSIT_RELAY / SELF_CUSTODY_EXCLUDED）
原子写穿既有 holder_structure_daily / holder_structure_latest 表（独立 DB，绝不触碰 signal_decision_result）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from signal_validation.monitor_feedback_loop import (
    KNOWN_BURN_ADDRS,
    SELF_CUSTODY_EXCLUSIONS,
    TZ_CST,
    VERIFIED_CEX_RE,
    norm_addr,
    norm_chain,
    upsert_holder_structure_atomic,
)

_RELAY_RE = re.compile(r"\b(?:deposit|relay|transit)\b", re.IGNORECASE)
_CEX_BRAND_RE = re.compile(
    r"\b(?:binance|bybit|mexc|mxc|kraken|gate(?:\.io)?|kucoin|okx|bitget|coinbase|bingx|upbit|bithumb|htx|huobi|crypto\.com)\b",
    re.IGNORECASE,
)


def classify_cex_layer(label: Any, is_cex: Any = 0) -> str:
    """三层 CEX 归属分类，避免把自托管钱包误标为交易所，也区分托管与充值中转。"""
    lbl = str(label or "").strip()
    low = lbl.lower()
    if any(ex in low for ex in SELF_CUSTODY_EXCLUSIONS):
        return "SELF_CUSTODY_EXCLUDED"
    if lbl and _RELAY_RE.search(lbl) and (int(is_cex or 0) == 1 or _CEX_BRAND_RE.search(lbl)):
        return "CEX_DEPOSIT_RELAY"
    if int(is_cex or 0) == 1:
        return "VERIFIED_CEX_CUSTODY"
    if lbl and VERIFIED_CEX_RE.search(lbl):
        return "VERIFIED_CEX_CUSTODY"
    return "NONE"


def _open_src_ro(db_path: str, timeout: float = 15.0) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=timeout)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    return conn


def sync_holder_structure(src_db_path: str, dst_db_path: str, *, limit_tokens: int = 0) -> dict[str, Any]:
    if "signal-validation.db" in str(dst_db_path):
        # 允许显式独立库；严禁覆盖 signal_decision_result 所在表
        pass
    src = _open_src_ro(src_db_path)
    Path(dst_db_path).parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(dst_db_path, timeout=30.0)
    dst.execute("PRAGMA journal_mode=WAL")
    dst.execute("PRAGMA busy_timeout=30000")
    try:
        cols = {r[1] for r in src.execute("PRAGMA table_info(bubblemap_holders)").fetchall()}
        if not {"chain", "token_address", "snapshot_time", "wallet_address", "hold_percentage"}.issubset(cols):
            return {"ok": False, "reason": "MISSING_REQUIRED_COLUMNS", "written": 0}
        has_label = "address_label" in cols
        has_s3 = "gecko_gate_reason" in cols
        has_rank = "rank" in cols
        has_cex = "is_cex" in cols
        has_dex = "is_dex" in cols
        has_ctr = "is_contract" in cols
        s3_sql = " AND COALESCE(gecko_gate_reason, '') NOT LIKE '%s3_blocked=1%'" if has_s3 else ""

        # 获取每币最新有效快照（优先 token_names，回退 bubblemap_holders 分组）
        tokens: list[tuple[str, str, str, str]] = []
        has_tn = src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='token_names' LIMIT 1"
        ).fetchone()
        if has_tn:
            tn_cols = {r[1] for r in src.execute("PRAGMA table_info(token_names)").fetchall()}
            if {"chain", "token_address", "symbol", "bm_last_snapshot"}.issubset(tn_cols):
                rows = src.execute(
                    "SELECT chain, token_address, symbol, bm_last_snapshot FROM token_names "
                    "WHERE bm_last_snapshot IS NOT NULL AND bm_last_snapshot != '' "
                    "ORDER BY bm_last_snapshot DESC"
                ).fetchall()
                tokens = [(r[0], r[1], r[2] or "", r[3]) for r in rows]
        if not tokens:
            rows = src.execute(
                f"SELECT chain, token_address, '' AS symbol, MAX(snapshot_time) AS snap "
                f"FROM bubblemap_holders WHERE 1=1{s3_sql} GROUP BY chain, token_address"
            ).fetchall()
            tokens = [(r[0], r[1], r[2], r[3]) for r in rows if r[3]]

        if limit_tokens > 0:
            tokens = tokens[:limit_tokens]

        now_cst = datetime.now(TZ_CST).strftime("%Y-%m-%d %H:%M:%S")
        out_rows: list[dict[str, Any]] = []
        layer_counts = {"VERIFIED_CEX_CUSTODY": 0, "CEX_DEPOSIT_RELAY": 0, "SELF_CUSTODY_EXCLUDED": 0}

        sel_label = "address_label" if has_label else "'' AS address_label"
        sel_rank = "rank" if has_rank else "999 AS rank"
        sel_cex = "is_cex" if has_cex else "0 AS is_cex"
        sel_dex = "is_dex" if has_dex else "0 AS is_dex"
        sel_ctr = "is_contract" if has_ctr else "0 AS is_contract"

        for ch_raw, addr_raw, sym, snap_ts in tokens:
            ch = norm_chain(ch_raw)
            addr = norm_addr(ch, addr_raw)
            if not ch or not addr or not snap_ts:
                continue
            holders = src.execute(
                f"SELECT wallet_address, hold_percentage, {sel_rank}, {sel_cex}, {sel_dex}, {sel_ctr}, {sel_label} "
                f"FROM bubblemap_holders "
                f"WHERE chain = ? AND token_address = ? AND snapshot_time = ?{s3_sql}",
                (ch_raw, addr_raw, snap_ts),
            ).fetchall()
            if not holders:
                continue

            top10 = mid = tail = 0.0
            cex_custody_pct = cex_relay_pct = dex_pct = burn_pct = contract_pct = 0.0
            clean_idx = 0
            # 按持仓占比降序排列计算 clean Top10 / Mid11-60 / Tail61-300
            sorted_holders = sorted(holders, key=lambda r: float(r["hold_percentage"] or 0.0), reverse=True)
            for h in sorted_holders:
                w = str(h["wallet_address"] or "").strip().lower()
                pct = max(0.0, float(h["hold_percentage"] or 0.0))
                if w in KNOWN_BURN_ADDRS:
                    burn_pct += pct
                    continue
                is_dex = int(h["is_dex"] or 0) == 1
                is_ctr = int(h["is_contract"] or 0) == 1
                layer = classify_cex_layer(h["address_label"], h["is_cex"])
                if layer in layer_counts:
                    layer_counts[layer] += 1

                if layer == "VERIFIED_CEX_CUSTODY":
                    cex_custody_pct += pct
                    continue
                if layer == "CEX_DEPOSIT_RELAY":
                    cex_relay_pct += pct
                    continue
                if is_dex:
                    dex_pct += pct
                    continue
                if is_ctr:
                    contract_pct += pct
                    continue

                clean_idx += 1
                if clean_idx <= 10:
                    top10 += pct
                elif clean_idx <= 60:
                    mid += pct
                elif clean_idx <= 300:
                    tail += pct

            verified_cex_total = cex_custody_pct + cex_relay_pct
            # Scenario A: 剔除 CEX/DEX/Burn/Contract + Top10 锁仓
            scen_a = max(0.0, 100.0 - verified_cex_total - dex_pct - burn_pct - contract_pct - top10)
            # Scenario B: 仅剔除 CEX/DEX/Burn/Contract
            scen_b = max(0.0, 100.0 - verified_cex_total - dex_pct - burn_pct - contract_pct)
            float_status = "OK" if clean_idx >= 10 else "INSUFFICIENT_CLEAN_HOLDERS"

            out_rows.append({
                "snap_date": str(snap_ts)[:10],
                "chain": ch,
                "token_address": addr,
                "token_symbol": str(sym or "").upper(),
                "top10_clean_pct": round(top10, 4),
                "mid11_60_clean_pct": round(mid, 4),
                "tail61_300_clean_pct": round(tail, 4),
                "verified_cex_pct": round(verified_cex_total, 4),
                "dex_pool_pct": round(dex_pct, 4),
                "burn_pct": round(burn_pct, 4),
                "contract_lock_pct": round(contract_pct, 4),
                "active_float_scen_a_pct": round(scen_a, 4),
                "active_float_scen_b_pct": round(scen_b, 4),
                "float_status": float_status,
                "observed_at": str(snap_ts),
                "available_at": now_cst,
            })

        written = upsert_holder_structure_atomic(dst, out_rows)
        return {
            "ok": True,
            "src_db": src_db_path,
            "dst_db": dst_db_path,
            "tokens_seen": len(tokens),
            "written": written,
            "layer_counts": layer_counts,
        }
    finally:
        src.close()
        dst.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync holder_structure_daily/latest from select.db (read-only)")
    ap.add_argument("--src-db", default=os.environ.get("SRC_DB_PATH", "/opt/select-coin/data/select.db"))
    ap.add_argument("--dst-db", default=os.environ.get("HOLDER_STRUCTURE_DB_PATH", str(_ROOT / "data" / "holder-structure.db")))
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    res = sync_holder_structure(args.src_db, args.dst_db, limit_tokens=args.limit)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

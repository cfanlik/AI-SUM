#!/usr/bin/env python3
"""
AI-SUM CEX-DEX 协同共振分析引擎 (C10 信号)
- 计算公式：
  C10 触发条件 = (24h CEX OI 变化 >= 30%) AND (链上吸筹大户的资金大比例来自 CEX 提现，即 dex_ratio_hop2 <= 0.30)
- 功能：捕获由 CEX 驱动暴涨的代币，生成 C10(CEX-DEX-ACC) 信号，在时效雷达报中高亮呈现。
"""
from __future__ import annotations

import os
import sys
import sqlite3
import argparse
from datetime import datetime, timezone
_AS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AS_ROOT not in sys.path:
    sys.path.insert(0, _AS_ROOT)
from futures_helper import get_full_futures_scan_time
from coverage_helper import s3_valid_clause as _s3_valid_clause

# ── 路径与配置 ──
_ENV_PATH = "/opt/AI-SUM/.env"
def _read_env(key: str, default: str = "") -> str:
    try:
        for line in open(_ENV_PATH):
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return default

SUM_DB_PATH = _read_env("SUM_DB_PATH", "/opt/AI-SUM/select-sum.db")
SRC_DB_PATH = _read_env("SRC_DB_PATH", "/opt/select-coin/data/select.db")

def get_direct_connection() -> sqlite3.Connection:
    """获取带只读 ATTACH 的 SQLite 连接"""
    conn = sqlite3.connect(SUM_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(f"ATTACH DATABASE '{SRC_DB_PATH}' AS src_db")
    return conn

def check_coordination(conn: sqlite3.Connection, chain: str, token_address: str) -> dict | None:
    """
    对指定代币执行 CEX-DEX 协同共振分析。
    因当前缺乏独立 CEX 提现归属证据，显式返回 status='NOT_EVALUATED' 且 triggered=False（严禁误报 C10）。
    """
    # 1. 检查 CEX 合约资金异动 (futures_snapshots)
    latest_ft = conn.execute("""
        SELECT scan_time, symbol, open_interest, oi_value_usd, oi_change_24h, funding_rate, long_short_ratio
        FROM src_db.futures_snapshots
        WHERE token_address = ?
        ORDER BY scan_time DESC LIMIT 1
    """, [token_address]).fetchone()

    if not latest_ft:
        return {"triggered": False, "status": "NOT_EVALUATED", "signal": "C10(CEX-DEX-ACC)", "reason": "no_futures_snapshot"}

    oi_chg = latest_ft["oi_change_24h"] or 0.0
    oi_usd = latest_ft["oi_value_usd"] or 0.0
    symbol = latest_ft["symbol"] or "?"

    # 触发阈值：24h OI 暴增 >= 30%，且合约持仓有一定底色 (>= $50k)
    if oi_chg < 0.30 or oi_usd < 50000:
        return {"triggered": False, "status": "NOT_EVALUATED", "signal": "C10(CEX-DEX-ACC)", "reason": "below_oi_threshold", "symbol": symbol, "oi_change_24h": oi_chg, "oi_value_usd": oi_usd}

    # 2. 检查链上吸筹大户 (bubblemap_holders) 中是否有 CEX 提现共振
    # 2.1 找出最新非毒化快照时间
    s3_sql = _s3_valid_clause(conn, db_alias="src_db")
    latest_snap = conn.execute(f"""
        SELECT MAX(snapshot_time) FROM src_db.bubblemap_holders
        WHERE chain = ? AND token_address = ?{s3_sql}
    """, [chain, token_address]).fetchone()

    snap_time = latest_snap[0] if latest_snap and latest_snap[0] else None
    if not snap_time:
        return {
            "triggered": False,
            "status": "NOT_EVALUATED",
            "signal": "C10(CEX-DEX-ACC)",
            "reason": "no_valid_bubblemap_snapshot",
            "symbol": symbol,
            "oi_change_24h": oi_chg,
            "oi_value_usd": oi_usd,
            "snap_time": None,
        }

    # 2.2 dex_ratio_hop2 <= 0.30 不能等同于 CEX 提现证据，仅保留可审计统计并显式返回 NOT_EVALUATED
    whales = conn.execute(f"""
        SELECT wallet_address, hold_percentage, dex_ratio_hop2, acc_score
        FROM src_db.bubblemap_holders
        WHERE chain = ? AND token_address = ? AND snapshot_time = ?
          AND is_accumulating = 1 AND is_cex = 0 AND is_contract = 0{s3_sql}
    """, [chain, token_address, snap_time]).fetchall()
    candidate_cnt = sum(1 for w in whales if w["dex_ratio_hop2"] is not None and w["dex_ratio_hop2"] <= 0.30)

    return {
        "triggered": False,
        "status": "NOT_EVALUATED",
        "signal": "C10(CEX-DEX-ACC)",
        "reason": "dex_ratio_hop2_insufficient_for_cex_withdrawal_attribution",
        "symbol": symbol,
        "oi_change_24h": oi_chg,
        "oi_value_usd": oi_usd,
        "funding_rate": latest_ft["funding_rate"] or 0.0,
        "long_short_ratio": latest_ft["long_short_ratio"] or 1.0,
        "candidate_whales_cnt": candidate_cnt,
        "total_acc_whales": len(whales),
        "snap_time": snap_time,
    }

def scan_all_coordination(conn: sqlite3.Connection) -> list[dict]:
    """遍历符合 CEX 合约异动条件的代币进行 CEX-DEX 协同共振检测（漏斗级超高效率优化版）"""
    # 1. 找出最新一期完整 futures_snapshots 扫描时间 (过滤单币残缺批)
    latest_scan_time = get_full_futures_scan_time(conn, "src_db.futures_snapshots")
    if not latest_scan_time:
        return []

    # 2. 从符合 CEX 暴增阈值的代币列表中进行筛选
    # 限制 24h OI 变化 >= 30%，且 OI 总额 >= $50k，且只针对最新扫描数据
    candidates = conn.execute("""
        SELECT DISTINCT token_address, symbol, oi_change_24h, oi_value_usd
        FROM src_db.futures_snapshots
        WHERE scan_time = ? AND oi_change_24h >= 0.30 AND oi_value_usd >= 50000 AND token_address IS NOT NULL
    """, [latest_scan_time]).fetchall()

    results = []
    for c in candidates:
        token_address = c["token_address"]
        # 在 bubblemap_holders 中找匹配的链
        chain_row = conn.execute("""
            SELECT chain FROM src_db.bubblemap_holders
            WHERE token_address = ? LIMIT 1
        """, [token_address]).fetchone()
        
        chain = chain_row["chain"] if chain_row else "bsc"
        
        res = check_coordination(conn, chain, token_address)
        if res and res.get("triggered"):
            res["chain"] = chain
            res["token_address"] = token_address
            results.append(res)
    return results

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CEX-DEX Coordination Engine")
    parser.add_argument("--test", action="store_true", help="Run diagnostic test over all tokens")
    parser.add_argument("--address", type=str, help="Test a single token address")
    parser.add_argument("--chain", type=str, default="bsc", help="Chain of single token (default: bsc)")
    args = parser.parse_args()

    conn = get_direct_connection()

    if args.address:
        print(f"[*] 正在测试单代币: {args.chain}/{args.address}...")
        res = check_coordination(conn, args.chain, args.address)
        if res and res.get("triggered"):
            print(f"[C10 TRIGGERED] 触发协同共振！")
            for k, v in res.items():
                print(f"  {k}: {v}")
        else:
            print("[-] 未触发协同共振。")
    elif args.test:
        print("[*] 正在执行漏斗加速版全库协同共振检测诊断...")
        matched = scan_all_coordination(conn)
        print(f"\n[+] 诊断完成，共捕获到 {len(matched)} 个符合 C10 协同共振信号的代币：")
        print("-" * 80)
        for m in matched:
            print(f"代币: {m['symbol']} ({m['chain']}:{m['token_address']})")
            print(f"  CEX 合约: OI 24h变化: +{m['oi_change_24h']*100:.1f}%, OI总额: ${m['oi_value_usd']:,.0f}")
            print(f"  链上共振: CEX提现吸筹大户: {m['cex_withdraw_whales_cnt']}/{m['total_acc_whales']} 个, "
                  f"提现大户持仓: {m['cex_withdraw_hold_pct']}%")
            print("-" * 80)
    else:
        # 默认模式，直接全库检测并输出简短摘要
        matched = scan_all_coordination(conn)
        print(f"CEX-DEX 协同共振分析就绪。当前共鸣代币数: {len(matched)}")
    
    conn.close()

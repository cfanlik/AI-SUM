#!/usr/bin/env python3
"""
alpha_filter — BSC Alpha 板块合约持仓与独立行情过滤引擎
实现 6 重门槛判别：
  1. Alpha 板块且为 BSC 链 (56)
  2. 已上合约，OI / 流通市值 <= 25% (支持正负 10% 敏感度波动 15%~35%)
  3. 合约持仓 U 本位价值 >= 5M USD
  4. 近 3-4 个月 (90d) 涨幅 < 5X (或 10X)
  5. 链上持仓 Top 20 集中度 >= 90% (支持 80%~95% 梯度)
  6. 合约持仓 24H/48H OI 增幅 < 20% (支持 10%~30% 梯度)
"""
from __future__ import annotations

import os
import sys
import sqlite3
import time
import logging
from datetime import datetime
_AS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AS_ROOT not in sys.path:
    sys.path.insert(0, _AS_ROOT)
from bj_time import ensure_beijing_tz as _ensure_bj_tz
_ensure_bj_tz()
from futures_helper import get_full_futures_scan_time

logger = logging.getLogger("alpha_filter")

_CHAIN_ALIAS = {
    "BSC": "bsc",
    "56": "bsc",
    "BNB": "bsc",
    "ETH": "eth",
    "ETHEREUM": "eth",
    "1": "eth",
    "BASE": "base",
    "8453": "base",
    "SOL": "sol",
    "SOLANA": "sol",
    "501": "sol",
    "ROBINHOOD": "robinhood",
    "RH": "robinhood",
    "4663": "robinhood",
    "SUI": "sui",
    "ARBITRUM": "arb",
    "ARB": "arb",
}


def _normalize_chain_key(chain: str) -> str:
    raw = str(chain or "").strip().upper()
    if not raw or raw == "UNKNOWN":
        return ""
    return _CHAIN_ALIAS.get(raw, raw.lower())

def get_db_connections(sum_db_path: str = None, src_db_path: str = None):
    if not sum_db_path:
        sum_db_path = os.environ.get("SUM_DB_PATH", "/opt/AI-SUM/select-sum.db")
    if not src_db_path:
        src_db_path = os.environ.get("SRC_DB_PATH", "/opt/select-coin/data/select.db")
    
    conn = sqlite3.connect(sum_db_path, timeout=25.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=25000")
    conn.execute(f"ATTACH DATABASE '{src_db_path}' AS src_db")
    return conn


def _run_write_tx_with_retry(conn: sqlite3.Connection, fn, max_retries: int = 1, retry_sleep_sec: float = 2.0) -> None:
    """在总预算(<60s << 180s)内执行原子写事务；遇 busy/locked 显式回滚后有限重试 1 次，杜绝半截提交与重复插入。"""
    attempts = 0
    while True:
        try:
            fn()
            conn.commit()
            return
        except sqlite3.OperationalError as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempts < max_retries:
                attempts += 1
                logger.warning(
                    "[alpha_filter] SQLite 写锁等待超时 (%s)，已原子回滚，%.1fs 后重试 (%d/%d)",
                    exc, retry_sleep_sec, attempts, max_retries,
                )
                time.sleep(retry_sleep_sec)
                continue
            raise

def ensure_alpha_tables(conn: sqlite3.Connection):
    existing = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('alpha_oi_daily_tracking', 'idx_aoi_date', 'idx_aoi_sym')"
        ).fetchall()
    }
    if len(existing) == 3:
        return

    def _ddl():
        conn.execute("""CREATE TABLE IF NOT EXISTS alpha_oi_daily_tracking (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time TEXT NOT NULL,
            snapshot_date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            token_address TEXT,
            chain TEXT DEFAULT 'BSC',
            total_oi_usd REAL NOT NULL,
            market_cap_usd REAL NOT NULL,
            oi_mcap_ratio REAL NOT NULL,
            oi_change_24h REAL NOT NULL,
            oi_change_48h REAL DEFAULT 0.0,
            top20_ratio REAL DEFAULT 0.0,
            price_now REAL DEFAULT 0.0,
            gain_90d_ratio REAL DEFAULT 1.0,
            stage TEXT NOT NULL,
            decision_verdict TEXT NOT NULL,
            risk_flags TEXT,
            primary_exchange TEXT DEFAULT 'BINANCE',
            created_at TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_aoi_date ON alpha_oi_daily_tracking(snapshot_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_aoi_sym ON alpha_oi_daily_tracking(symbol)")

    _run_write_tx_with_retry(conn, _ddl)

def evaluate_alpha_token(
    token_meta: dict,
    oi_threshold: float = 0.25,
    oi_chg_threshold: float = 0.20,
    top20_threshold: float = 0.90,
    gain_threshold: float = 5.0,
    oi_chg_min: float = -0.10,
) -> dict:
    """
    对单个代币执行 6 重门槛量化评估
    """
    sym = token_meta.get("symbol", "").upper()
    addr = token_meta.get("token_address", "")
    chain = token_meta.get("chain", "BSC").upper()
    oi_usd = float(token_meta.get("total_oi_usd") or 0.0)
    mcap = float(token_meta.get("market_cap_usd") or 0.0)
    oi_chg24 = float(token_meta.get("oi_change_24h") or 0.0)
    oi_chg48 = float(token_meta.get("oi_change_48h") or oi_chg24)
    top20 = float(token_meta.get("top20_ratio") or 0.0)
    gain_90d = float(token_meta.get("gain_90d_ratio") or 1.0)
    price = float(token_meta.get("price_now") or 0.0)

    mcap_reliable = bool(token_meta.get("mcap_reliable", True))
    mcap_invalid_reason = str(token_meta.get("mcap_invalid_reason") or "").strip()
    has_mcap = (mcap > 0) and mcap_reliable and (not mcap_invalid_reason)
    oi_ratio = (oi_usd / mcap) if has_mcap else 0.0

    # 门槛 1: 必须为 BSC 链
    is_bsc = (chain == "BSC" or "BSC" in chain)
    # 门槛 3: OI 价值 >= 5M
    is_oi_5m = (oi_usd >= 5_000_000)

    risk_flags = []
    if mcap_invalid_reason:
        risk_flags.append(mcap_invalid_reason)
    
    # 阶段判定与分类（缺失或不可靠市值数据时禁止误判 L3-Crash-Risk / L2-Squeeze）
    if has_mcap and (oi_ratio > 0.70 or oi_ratio > 1.0):
        stage = "🛑 L3-Crash-Risk"
        verdict = "超杠杆博弈危险区"
        risk_flags.append(f"极端超杠杆(OI达市值{oi_ratio*100:.1f}%)")
        strat = "绝对一票否决 / 严禁介入抄底"
    elif has_mcap and (0.35 < oi_ratio <= 0.70):
        stage = "⚡ L2-Squeeze"
        verdict = "拉升逼空博弈区"
        if oi_chg24 > 0.30:
            risk_flags.append("持仓暴增加速")
        strat = "多空博弈白热化，仅限短线带损，严禁高位重仓"
    elif has_mcap and oi_ratio <= oi_threshold and (oi_chg_min <= oi_chg24 < oi_chg_threshold) and is_oi_5m and is_bsc:
        if top20 >= top20_threshold and gain_90d <= gain_threshold:
            stage = "🚀 L1-Alpha-OI"
            verdict = "黄金潜伏建仓期"
            strat = "顶级低杠杆独立吸筹，现货分批埋伏 / 跟踪 48H 异动"
        else:
            stage = "👀 L2-潜力蓄势"
            verdict = "低杠杆蓄势区"
            if top20 < top20_threshold:
                risk_flags.append(f"Top20控盘度未达90%({top20*100:.1f}%)")
            if gain_90d > gain_threshold:
                risk_flags.append(f"90天涨幅超标({gain_90d:.1f}x)")
            strat = "观察链上集中度演进，底仓试探"
    else:
        stage = "─ L4-观察/未达标"
        verdict = "常态观察标的"
        if not has_mcap and not mcap_invalid_reason:
            risk_flags.append("缺失市值数据(暂不计杠杆比)")
        if not is_oi_5m:
            risk_flags.append(f"合约持仓不足5M(${oi_usd/1e6:.1f}M)")
        if not is_bsc:
            risk_flags.append(f"非BSC链({chain})")
        if oi_chg24 < oi_chg_min:
            risk_flags.append(f"合约持仓大幅流失({oi_chg24*100:.1f}% < {oi_chg_min*100:.0f}%)")
        strat = "常态跟踪，暂不入选"

    return {
        "symbol": sym,
        "token_address": addr,
        "chain": chain,
        "total_oi_usd": oi_usd,
        "market_cap_usd": mcap,
        "oi_mcap_ratio": round(oi_ratio, 4),
        "oi_change_24h": oi_chg24,
        "oi_change_48h": oi_chg48,
        "top20_ratio": round(top20, 4),
        "gain_90d_ratio": round(gain_90d, 2),
        "price_now": price,
        "stage": stage,
        "verdict": verdict,
        "risk_flags": "; ".join(risk_flags) if risk_flags else "无",
        "strategy": strat
    }

def run_alpha_scan(conn: sqlite3.Connection = None, oi_threshold: float = 0.25) -> list[dict]:
    """扫描全网多 CEX 与链上数据，生成全量 BSC Alpha 评估结果"""
    close_conn = False
    if conn is None:
        conn = get_db_connections()
        close_conn = True

    ensure_alpha_tables(conn)
    scan_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    snapshot_date = datetime.now().strftime("%Y-%m-%d")

    # 1. 查找已知合约标的 (从 multi_cex_futures_snapshots 或 futures_snapshots)
    use_multi = conn.execute("SELECT name FROM src_db.sqlite_master WHERE type='table' AND name='multi_cex_futures_snapshots'").fetchone()
    
    if use_multi:
        mc_cols = {r[1] for r in conn.execute("PRAGMA src_db.table_info(multi_cex_futures_snapshots)").fetchall()}
        where_full = "WHERE COALESCE(is_partial, 0) = 0" if "is_partial" in mc_cols else ""
        ft_query = f"""
            SELECT symbol, token_address, total_oi_usd as oi_usd, oi_change_24h, oi_change_48h, mark_price, primary_exchange
            FROM src_db.multi_cex_futures_snapshots
            WHERE scan_time = COALESCE(
                (SELECT MAX(scan_time) FROM src_db.multi_cex_futures_snapshots {where_full}),
                (SELECT MAX(scan_time) FROM src_db.multi_cex_futures_snapshots)
            )
        """
        futures_rows = conn.execute(ft_query).fetchall()
    else:
        latest_ft_time = get_full_futures_scan_time(conn, "src_db.futures_snapshots")
        if latest_ft_time:
            ft_query = """
                SELECT symbol, token_address, oi_value_usd as oi_usd, oi_change_24h, 0.0 as oi_change_48h, mark_price, 'BINANCE' as primary_exchange
                FROM src_db.futures_snapshots
                WHERE scan_time = ?
            """
            futures_rows = conn.execute(ft_query, (latest_ft_time,)).fetchall()
        else:
            futures_rows = []

    # 2. 预加载 alpha_tokens_daily 映射，杜绝循环内重复探测表与全表检索
    has_alpha = bool(conn.execute("SELECT name FROM src_db.sqlite_master WHERE type='table' AND name='alpha_tokens_daily'").fetchone())
    alpha_map = {}
    if has_alpha:
        try:
            atd_cols = {r[1] for r in conn.execute("PRAGMA src_db.table_info(alpha_tokens_daily)").fetchall()}
            order_parts = []
            if "snapshot_date" in atd_cols:
                order_parts.append("snapshot_date DESC")
            if "id" in atd_cols:
                order_parts.append("id DESC")
            order_sql = f" ORDER BY {', '.join(order_parts)}" if order_parts else ""
            # 保留已上合约的历史 Alpha 标的映射（不过滤 is_offline=1），按最新日期/最大 id 优先避免老行覆盖新行
            for ar in conn.execute(
                f"SELECT token_symbol, contract_address, chain FROM src_db.alpha_tokens_daily{order_sql}"
            ).fetchall():
                if ar[0]:
                    ak = ar[0].upper()
                    if ak not in alpha_map:
                        alpha_map[ak] = {
                            "chain": ar[2] or "BSC",
                            "address": ar[1] or ""
                        }
        except Exception as e:
            logger.warning(f"加载 alpha_tokens_daily 异常: {e}")

    # 3. 循环评估与精准剪枝 (带索引自愈与耗时压降)
    results = []
    inserted = []

    for r in futures_rows:
        sym = r["symbol"].upper()
        addr = r["token_address"] or ""
        oi_usd = float(r["oi_usd"] or 0.0)
        oi_chg24 = float(r["oi_change_24h"] or 0.0)
        oi_chg48 = float(r["oi_change_48h"] or oi_chg24)
        price = float(r["mark_price"] or 0.0)
        pri_ex = r["primary_exchange"] or "BINANCE"

        alpha_info = alpha_map.get(sym)
        chain = alpha_info["chain"] if alpha_info else ("BSC" if addr.startswith("0x") else "UNKNOWN")
        if not addr and alpha_info and alpha_info["address"]:
            addr = alpha_info["address"]

        mcap = 0.0
        top20_ratio = 0.0
        gain_90d = 1.0

        # 对有效链上合约地址（含 EVM/Solana）及 Symbol 多路查询 Gecko/token_names 市值兜底
        chain_key = _normalize_chain_key(chain)
        base_sym = sym[:-4] if sym.endswith("USDT") and len(sym) > 4 else sym
        if not addr:
            try:
                tn_sql_base = """
                    SELECT tn.chain, tn.token_address, COALESCE(NULLIF(tn.market_cap_usd, 0), 0)
                    FROM src_db.token_names tn
                    LEFT JOIN src_db.gecko_market_data gk
                        ON gk.chain = tn.chain AND LOWER(gk.token_address) = LOWER(tn.token_address)
                    WHERE UPPER(tn.symbol) IN (?, ?){chain_clause}
                    ORDER BY (COALESCE(gk.reserve_usd, 0) >= 10000) DESC, gk.scan_time DESC, COALESCE(gk.reserve_usd, 0) DESC
                    LIMIT 1
                """
                tn_match = None
                if chain_key:
                    tn_match = conn.execute(
                        tn_sql_base.format(chain_clause=" AND LOWER(tn.chain) = LOWER(?)"),
                        (base_sym, sym, chain_key),
                    ).fetchone()
                if not tn_match:
                    tn_match = conn.execute(
                        tn_sql_base.format(chain_clause=""),
                        (base_sym, sym),
                    ).fetchone()
                if tn_match:
                    if tn_match[0] and chain == "UNKNOWN":
                        chain = str(tn_match[0]).upper()
                        chain_key = _normalize_chain_key(chain)
                    if tn_match[1]:
                        addr = str(tn_match[1])
                    if tn_match[2] and float(tn_match[2]) > 0:
                        mcap = float(tn_match[2])
            except Exception:
                pass

        mcap_reliable = True
        mcap_invalid_reason = ""
        gk_mcap_raw = 0.0
        gk_fdv_raw = 0.0
        gk_reserve = 0.0
        gk_scan_time = ""
        gk_price = 0.0
        mcap_from_gk = False
        if addr:
            gk_sql_base = """
                SELECT COALESCE(NULLIF(market_cap_usd, 0), fdv_usd, 0),
                       price_usd,
                       COALESCE(market_cap_usd, 0),
                       COALESCE(fdv_usd, 0),
                       COALESCE(reserve_usd, 0),
                       COALESCE(scan_time, '')
                FROM src_db.gecko_market_data
                WHERE {chain_clause}LOWER(token_address) = LOWER(?)
                ORDER BY (COALESCE(reserve_usd, 0) >= 10000) DESC, scan_time DESC, COALESCE(reserve_usd, 0) DESC
                LIMIT 1
            """
            gk = None
            if chain_key:
                gk = conn.execute(
                    gk_sql_base.format(chain_clause="LOWER(chain) = LOWER(?) AND "),
                    (chain_key, addr),
                ).fetchone()
            if not gk:
                gk = conn.execute(
                    gk_sql_base.format(chain_clause=""),
                    (addr,),
                ).fetchone()
            if gk and gk[0]:
                mcap = float(gk[0])
                gk_price = float(gk[1] or 0.0)
                gk_mcap_raw = float(gk[2] or 0.0)
                gk_fdv_raw = float(gk[3] or 0.0)
                gk_reserve = float(gk[4] or 0.0)
                gk_scan_time = str(gk[5] or "")
                mcap_from_gk = True
            elif mcap <= 0:
                tn = conn.execute("SELECT market_cap_usd FROM src_db.token_names WHERE LOWER(token_address)=?", (addr.lower(),)).fetchone()
                if tn and tn[0] and float(tn[0]) > 0:
                    mcap = float(tn[0])

        # 市值可靠性 5 重白盒校验（零单币硬编码，拦截跨链包装/市值倒挂/死池/陈旧快照/价格错配）
        if mcap > 0:
            if not alpha_info:
                # 非 alpha_tokens_daily 登记标的严禁拿单链映射/包装合约市值除全网永续 OI 判 L3/L2
                mcap_reliable = False
                mcap_invalid_reason = "NON_ALPHA_CROSSCHAIN_UNVERIFIED"
            elif gk_mcap_raw > 0 and gk_fdv_raw > 0 and gk_mcap_raw > gk_fdv_raw * 1.05:
                mcap_reliable = False
                mcap_invalid_reason = f"MCAP_DATA_CONFLICT(mcap={gk_mcap_raw/1e6:.1f}M>fdv={gk_fdv_raw/1e6:.1f}M)"
            elif (mcap_from_gk and gk_reserve > 0 and gk_reserve < 10000.0) or mcap < 50000.0:
                mcap_reliable = False
                mcap_invalid_reason = f"MCAP_LOW_LIQ_POOL(liq=${gk_reserve:.0f},mc=${mcap:.0f})"
            elif gk_price > 0 and price > 0 and abs(gk_price - price) / price > 0.50:
                mcap_reliable = False
                mcap_invalid_reason = f"MCAP_PRICE_MISMATCH(gk={gk_price:.6g},perp={price:.6g})"
            elif gk_scan_time:
                try:
                    _gk_dt = datetime.strptime(gk_scan_time[:19], "%Y-%m-%d %H:%M:%S")
                    _sc_dt = datetime.strptime(scan_time[:19], "%Y-%m-%d %H:%M:%S")
                    if (_sc_dt - _gk_dt).total_seconds() > 14 * 86400:
                        mcap_reliable = False
                        mcap_invalid_reason = f"MCAP_STALE_GT14D({gk_scan_time[:10]})"
                except Exception:
                    pass

            # 查 Top 20 链上控盘度：动态小写 chain + 毒化过滤 + 组合索引
            if addr.startswith("0x") and (chain.upper() in ("BSC", "56") or "BSC" in chain.upper()):
                from coverage_helper import s3_valid_clause as _s3_valid_clause
                _bm_chain = "bsc" if chain.upper() in ("BSC", "56") or "BSC" in chain.upper() else chain.lower()
                _s3_sql = _s3_valid_clause(conn, db_alias="src_db")
                top20_row = conn.execute(f"""
                    SELECT SUM(hold_percentage)
                    FROM src_db.bubblemap_holders
                    WHERE chain = ? AND token_address = ? AND rank <= 20{_s3_sql}
                    AND snapshot_time = (
                        SELECT MAX(snapshot_time) FROM src_db.bubblemap_holders WHERE chain = ? AND token_address = ?{_s3_sql}
                    )
                """, (_bm_chain, addr, _bm_chain, addr)).fetchone()
                if top20_row and top20_row[0]:
                    top20_ratio = float(top20_row[0]) / 100.0

        # 查 90 天最低价 (针对持仓 >= 1M 或关注标的)
        if oi_usd >= 1000000 and price > 0:
            low_row = conn.execute("""
                SELECT MIN(mark_price)
                FROM src_db.futures_snapshots
                WHERE symbol = ? AND mark_price > 0
            """, (sym,)).fetchone()
            low_price = float(low_row[0]) if (low_row and low_row[0]) else price
            gain_90d = round(price / low_price, 2) if low_price > 0 else 1.0

        token_meta = {
            "symbol": sym,
            "token_address": addr,
            "chain": chain,
            "total_oi_usd": oi_usd,
            "market_cap_usd": mcap,
            "mcap_reliable": mcap_reliable,
            "mcap_invalid_reason": mcap_invalid_reason,
            "oi_change_24h": oi_chg24,
            "oi_change_48h": oi_chg48,
            "top20_ratio": top20_ratio,
            "gain_90d_ratio": gain_90d,
            "price_now": price,
            "primary_exchange": pri_ex
        }

        eval_res = evaluate_alpha_token(token_meta, oi_threshold=oi_threshold)
        eval_res["primary_exchange"] = pri_ex
        results.append(eval_res)

        inserted.append((
            scan_time, snapshot_date, eval_res["symbol"], eval_res["token_address"],
            eval_res["chain"], eval_res["total_oi_usd"], eval_res["market_cap_usd"],
            eval_res["oi_mcap_ratio"], eval_res["oi_change_24h"], eval_res["oi_change_48h"],
            eval_res["top20_ratio"], eval_res["price_now"], eval_res["gain_90d_ratio"],
            eval_res["stage"], eval_res["verdict"], eval_res["risk_flags"],
            eval_res["primary_exchange"], scan_time
        ))

    if inserted:
        def _do_insert():
            conn.executemany("""
                INSERT INTO alpha_oi_daily_tracking (
                    scan_time, snapshot_date, symbol, token_address, chain,
                    total_oi_usd, market_cap_usd, oi_mcap_ratio, oi_change_24h, oi_change_48h,
                    top20_ratio, price_now, gain_90d_ratio, stage, decision_verdict,
                    risk_flags, primary_exchange, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, inserted)

        try:
            _run_write_tx_with_retry(conn, _do_insert)
        finally:
            if close_conn:
                conn.close()
        return results

    if close_conn:
        conn.close()

    return results

if __name__ == "__main__":
    res = run_alpha_scan()
    print(f"Alpha Scan Complete. Total evaluated: {len(res)}")
    l1 = [r for r in res if "L1" in r["stage"]]
    l2_sq = [r for r in res if "L2-Squeeze" in r["stage"]]
    l3_cr = [r for r in res if "L3-Crash" in r["stage"]]
    print(f"L1 潜伏建仓: {len(l1)} | L2 逼空博弈: {len(l2_sq)} | L3 踩踏高危: {len(l3_cr)}")
    for item in (l1 + l2_sq + l3_cr)[:10]:
        print(f"{item['symbol']:10s} | {item['stage']:15s} | OI: ${item['total_oi_usd']/1e6:5.1f}M | OI/Mcap: {item['oi_mcap_ratio']*100:5.1f}% | 24h: {item['oi_change_24h']*100:+5.1f}% | 结论: {item['verdict']}")

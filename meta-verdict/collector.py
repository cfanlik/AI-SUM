"""
meta-verdict 数据收集器
从 select-sum.db 读取 5 个引擎的最新扫描结果，并跨库聚合 Gecko 深度、换手与持仓特征
"""
from __future__ import annotations
import os
import sqlite3
import logging
from dataclasses import dataclass, field
from typing import Optional

import sys as _sys
from pathlib import Path as _Path
_REPO_ROOT = str(_Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in _sys.path:
    _sys.path.insert(0, _REPO_ROOT)
from datetime import datetime as _dt
from coverage_helper import bj_cutoff_str, compute_flow_coverage, get_min_flow_coverage, s3_valid_clause
_MV_DIR = str(_Path(__file__).resolve().parent)
if _MV_DIR not in _sys.path:
    _sys.path.insert(0, _MV_DIR)
from asof_price_metrics import compute_asof_price_metrics, fetch_latest_token_history_row
logger = logging.getLogger("meta-verdict")


@dataclass
class TokenEngineData:
    chain: str
    token_address: str
    token_symbol: str = "?"
    engine_hits: int = 0
    diff_acc_count:  int = 0
    diff_acc_score:  float = 0.0
    vl_ratio:        float = 0.0
    new_acc_count:   int = 0
    exit_acc_count:  int = 0
    diff_stay_score: float = 0.0
    diff_total_score:float = 0.0

    # 市场深度与流动性 (来自 gecko_market_data)
    reserve_usd:     float = 0.0
    volume_24h:      float = 0.0
    price_usd:       float = 0.0
    market_cap_usd:  float = 0.0
    fdv_usd:         float = 0.0

    # 筹码与 CEX 渗透 (来自 unified_results / whale_snapshots)
    cex_hold_pct:       float = 0.0
    cex_delta_pct:      float = 0.0
    institutional_hold: float = 0.0
    top10_hold:         float = 0.0
    top2_hold:          float = 0.0
    lp_locked_ratio:    float = 0.0
    acc_hold_pct:       float | None = None

    # master-scan
    master_signal:  str = ""
    master_pattern: str = ""

    # opus-scan
    opus_acc_conf:  float = 0.0
    opus_dist_conf: float = 0.0
    opus_verdict:   str = ""

    # unified-scan
    unified_signal: str = ""
    unified_score:  float = 0.0

    # whale-scan
    whale_level: str = ""
    whale_conf:  float = 0.0

    # cost-basis-scan
    cb_verdict:      str   = ""
    cb_acc_pct:      float = 0.0
    cb_dist_pct:     float = 0.0
    cb_vwap:         float = 0.0
    cb_gecko_price:  float = 0.0
    cb_windfall_pct: float = 0.0
    cb_signals:      str   = ""

    # ── 新增: 新激活地址分箱与集中度 ──
    fresh_1_7d_count:   int = 0
    fresh_1d_count:     int = 0
    fresh_2d_count:     int = 0
    fresh_3d_count:     int = 0
    fresh_4_7d_count:   int = 0
    fresh_1_7d_hold_pct:float = 0.0

    # ── 新增: P2 出货风控与偏离度透传 ──
    hold_delta_72h_pct: float | None = None    # 72h 固定吸筹队列持仓变化率 (%, 旧口径保持兼容)
    hold_delta_72h_cst_pct: float | None = None # 72h 锚定 latest_snap_time 无穿越修正口径 (%)
    hold_delta_72h_clean_pct: float | None = None # 72h 清洁全池交集口径 (%, 对齐 monitor)
    cohort_inter_cnt:   int = 0                 # 清洁全池 72h 交集地址数
    price_ref_date:     str | None = None       # 信号首发基准日期 (signal_first_seen)
    price_ref_age_days: int | None = None       # 基准价距今天数
    rolling_7d_ret:     float | None = None     # 近 7 日滚动涨幅 (%)
    acc_count_latest:   int = 0                 # 最新快照吸筹地址数 (防误杀门禁)
    price_now_ret:      float | None = None     # 信号首发至今价格收益率 (%)
    retention_7d:       float = 0.0             # 7d 锁仓留存率 (%)
    resilience_index:   float | None = None     # 来自 token_history 的历史抗跌韧性原始分
    series_std:         float = 0.0             # 前置 5 轮标准差 (供 arbitrate 判定)
    hist_scores:        list = field(default_factory=list)  # 最近历史轮次得分

    # ── P0-B / P0-C: 流水覆盖率与成本引擎在线状态 ──
    flow_coverage:      float = 1.0
    coverage_gate:      str = "PASS"
    cb_sample_n:        int = 0
    cb_source:          str = "none"
    cb_engine_online:   bool = False
    # P0-3B: 独立影子成本观测字段（绝不写入 cb_verdict/cb_score，保障双轨评分 100% 零改动）
    shadow_cost_weighted_est: float | None = None
    shadow_cost_sample_n:     int = 0
    shadow_cost_supply_cov_pct: float = 0.0
    shadow_cost_status:       str = "NOT_EVALUATED"
    raw_master_signal:  str = ""
    raw_unified_signal: str = ""

    # ── P0-1 / P0-3: 原子归因、同刻无穿越行情与影子评估字段（绝不改动旧 8 列）──
    gate_atoms:             list = field(default_factory=list)
    gate_atoms_json:        str = "[]"
    price_as_of_ts:         str | None = None
    ret_24h_asof:           float | None = None
    rolling_7d_ret_strict:  float | None = None
    drawdown_30d_pct:       float | None = None
    shadow_gate_status:     str = "NOT_EVALUATED"
    shadow_verdict_v2:      str = "NOT_EVALUATED"
    cex_qty_net_flow_usd:   float | None = None
    cex_val_drift_usd:      float | None = None
    cex_flow_basis:         str = "NOT_EVALUATED"
    # P0-2 / P0-4: 主池唯一化、报价时效与缺测三态（默认 asof_evaluated=False 兼容旧合成单测）
    asof_evaluated:         bool = False
    avail_peak_dd_pct:      float | None = None
    avail_span_days:        float | None = None
    price_staleness:        str = "NOT_EVALUATED"
    price_completeness:     str = "NOT_EVALUATED"
    primary_pool:           str = "" 


def get_connection() -> sqlite3.Connection:
    import config
    conn = sqlite3.connect(config.SUM_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_tables(conn: sqlite3.Connection):
    """确保所有表存在"""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS opus_snapshots (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time      TEXT NOT NULL,
            chain          TEXT NOT NULL,
            token_address  TEXT NOT NULL,
            token_symbol   TEXT,
            acc_confidence REAL DEFAULT 0,
            dist_confidence REAL DEFAULT 0,
            verdict        TEXT DEFAULT 'NEUTRAL',
            acc_cnt        INTEGER DEFAULT 0,
            dex_verified_pct REAL DEFAULT 0,
            cex_delta_pct  REAL DEFAULT 0,
            phase          TEXT DEFAULT '',
            lp_usd         REAL DEFAULT 0,
            vl_ratio       REAL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_opus_token ON opus_snapshots(chain, token_address, scan_time);

        CREATE TABLE IF NOT EXISTS unified_snapshots (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time      TEXT NOT NULL,
            chain          TEXT NOT NULL,
            token_address  TEXT NOT NULL,
            token_symbol   TEXT,
            signal_level   TEXT DEFAULT '',
            score          REAL DEFAULT 0,
            verdict        TEXT DEFAULT 'NEUTRAL',
            acc_cnt        INTEGER DEFAULT 0,
            lp_usd         REAL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_unified_token ON unified_snapshots(chain, token_address, scan_time);

        CREATE TABLE IF NOT EXISTS whale_snapshots (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time      TEXT NOT NULL,
            chain          TEXT NOT NULL,
            token_address  TEXT NOT NULL,
            token_symbol   TEXT,
            confidence     REAL DEFAULT 0,
            level          TEXT DEFAULT 'CLEAN',
            top2_hold      REAL DEFAULT 0,
            top5_hold      REAL DEFAULT 0,
            lp_usd         REAL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_whale_token ON whale_snapshots(chain, token_address, scan_time);
    """)
    ensure_token_lifecycle_table(conn, commit=False)
    ensure_hop2_tracking_table(conn, commit=False)
    conn.commit()


def collect_all_tokens(conn: sqlite3.Connection, as_of_time: str | None = None) -> list[TokenEngineData]:
    """
    从 5 个引擎的数据表中收集最新结果，并跨库补充深度与时序指标
    """
    tokens: dict[str, TokenEngineData] = {}

    def key(chain, addr):
        return f"{chain}:{addr.lower()}"

    # ── 1. master-scan (watchlist 表) ──
    rows = conn.execute("""
        SELECT chain, token_address, token_symbol, signal_level, trigger_pattern, status
        FROM watchlist
    """).fetchall()
    for r in rows:
        k = key(r["chain"], r["token_address"])
        if k not in tokens:
            tokens[k] = TokenEngineData(chain=r["chain"], token_address=r["token_address"],
                                         token_symbol=r["token_symbol"] or "?")
        status = r["status"] or "ACTIVE"
        signal = r["signal_level"] or ""
        if status == "ACTIVE":
            tokens[k].master_signal = signal
        else:
            # 连续无信号已过期代币，清空 master 信号，贡献分归零
            tokens[k].master_signal = ""
        tokens[k].master_pattern = r["trigger_pattern"] or ""
        if tokens[k].master_signal:
            tokens[k].engine_hits += 1

    # ── 2. opus-scan ──
    rows = conn.execute("""
        SELECT o.*
        FROM opus_snapshots o
        INNER JOIN (
            SELECT chain, token_address, MAX(scan_time) AS latest
            FROM opus_snapshots GROUP BY chain, token_address
        ) m ON o.chain=m.chain AND o.token_address=m.token_address AND o.scan_time=m.latest
        WHERE o.verdict != 'NEUTRAL'
          AND o.scan_time >= datetime('now', '-48 hours')
    """).fetchall()
    for r in rows:
        k = key(r["chain"], r["token_address"])
        if k not in tokens:
            tokens[k] = TokenEngineData(chain=r["chain"], token_address=r["token_address"],
                                         token_symbol=r["token_symbol"] or "?")
        tokens[k].opus_acc_conf  = r["acc_confidence"] or 0
        tokens[k].opus_dist_conf = r["dist_confidence"] or 0
        tokens[k].opus_verdict   = r["verdict"] or ""
        tokens[k].engine_hits += 1

    # ── 3. unified-scan (读 unified_results 表) ──
    rows = conn.execute("""
        SELECT u.*
        FROM unified_results u
        INNER JOIN (
            SELECT chain, token_address, MAX(scan_time) AS latest
            FROM unified_results GROUP BY chain, token_address
        ) m ON u.chain=m.chain AND u.token_address=m.token_address AND u.scan_time=m.latest
        WHERE u.verdict NOT IN ('NEUTRAL', '')
    """).fetchall()
    for r in rows:
        k = key(r["chain"], r["token_address"])
        if k not in tokens:
            tokens[k] = TokenEngineData(chain=r["chain"], token_address=r["token_address"],
                                         token_symbol=r["token_symbol"] or "?")
        verdict = r["verdict"] or ""
        signal_map = {"DIAMOND": "DIAMOND", "STRONG_ACC": "RED", "MODERATE_ACC": "YELLOW",
                      "WHALE_DUMP": "WHALE_DUMP", "SLOW_DISTRIBUTION": "SLOW_DIST"}
        tokens[k].unified_signal = signal_map.get(verdict, verdict)
        tokens[k].unified_score  = r["acc_score"] or 0
        tokens[k].cex_hold_pct   = r["cex_hold_pct"] or 0.0
        tokens[k].cex_delta_pct  = r["cex_delta_pct"] or 0.0
        tokens[k].institutional_hold = r["institutional_hold"] or 0.0
        tokens[k].top10_hold     = r["top10_hold"] or 0.0
        tokens[k].top2_hold      = r["top2_hold"] or 0.0
        if "acc_hold_pct" in r.keys() and r["acc_hold_pct"] is not None:
            tokens[k].acc_hold_pct = round(float(r["acc_hold_pct"]), 4)
        tokens[k].engine_hits += 1

    # 补查全量最新 unified_results.acc_hold_pct（不限 verdict != NEUTRAL，避免微仓门禁缺值）
    try:
        uni_all = conn.execute("""
            SELECT u.chain, u.token_address, u.acc_hold_pct
            FROM unified_results u
            INNER JOIN (
                SELECT chain, token_address, MAX(scan_time) AS latest
                FROM unified_results GROUP BY chain, token_address
            ) m ON u.chain=m.chain AND u.token_address=m.token_address AND u.scan_time=m.latest
            WHERE u.acc_hold_pct IS NOT NULL
        """).fetchall()
        for ur in uni_all:
            uk = key(ur["chain"], ur["token_address"])
            if uk in tokens and tokens[uk].acc_hold_pct is None:
                tokens[uk].acc_hold_pct = round(float(ur["acc_hold_pct"]), 4)
    except Exception as _eu:
        logger.debug("补查 unified_results.acc_hold_pct 跳过: %s", _eu)

    # ── 4. whale-scan ──
    rows = conn.execute("""
        SELECT w.*
        FROM whale_snapshots w
        INNER JOIN (
            SELECT chain, token_address, MAX(scan_time) AS latest
            FROM whale_snapshots GROUP BY chain, token_address
        ) m ON w.chain=m.chain AND w.token_address=m.token_address AND w.scan_time=m.latest
        WHERE w.level != 'CLEAN'
    """).fetchall()
    for r in rows:
        k = key(r["chain"], r["token_address"])
        if k not in tokens:
            tokens[k] = TokenEngineData(chain=r["chain"], token_address=r["token_address"],
                                         token_symbol=r["token_symbol"] or "?")
        tokens[k].whale_level = r["level"] or ""
        tokens[k].whale_conf  = r["confidence"] or 0
        if r["top2_hold"]:
            tokens[k].top2_hold = r["top2_hold"]
        if r["top5_hold"] and not tokens[k].top10_hold:
            tokens[k].top10_hold = r["top5_hold"]
        tokens[k].engine_hits += 1

    # ── 5. cost-basis-scan (北京时间 48h 新鲜度门禁 + 在线状态探测) ──
    cb_cutoff_48h = bj_cutoff_str(48.0)
    cb_engine_online = False
    try:
        _cb_fresh = conn.execute(
            "SELECT COUNT(*) FROM cost_basis_snapshots WHERE scan_time >= ?",
            (cb_cutoff_48h,),
        ).fetchone()
        cb_engine_online = bool(_cb_fresh and _cb_fresh[0] > 0)
    except Exception:
        cb_engine_online = False
    rows = conn.execute("""
        SELECT c.*
        FROM cost_basis_snapshots c
        INNER JOIN (
            SELECT chain, token_address, MAX(scan_time) AS latest
            FROM cost_basis_snapshots
            WHERE scan_time >= ?
            GROUP BY chain, token_address
        ) m ON c.chain=m.chain AND c.token_address=m.token_address AND c.scan_time=m.latest
        WHERE c.verdict != 'NEUTRAL'
          AND c.scan_time >= ?
    """, (cb_cutoff_48h, cb_cutoff_48h)).fetchall()
    for r in rows:
        k = key(r["chain"], r["token_address"])
        if k not in tokens:
            tokens[k] = TokenEngineData(chain=r["chain"], token_address=r["token_address"],
                                         token_symbol=r["token_symbol"] or "?")
        tokens[k].cb_verdict      = r["verdict"] or ""
        tokens[k].cb_acc_pct      = r["acc_pct"] or 0
        tokens[k].cb_dist_pct     = r["dist_pct"] or 0
        tokens[k].cb_vwap         = r["vwap"] or 0
        tokens[k].cb_gecko_price  = r["gecko_price"] or 0
        tokens[k].cb_windfall_pct = r["windfall_pct"] or 0
        tokens[k].cb_signals      = r["triggered_signals"] or ""
        tokens[k].cb_source       = "cost_basis" if (tokens[k].cb_vwap or 0) > 0 else "none"
        if "cost_holders_count" in r.keys() and r["cost_holders_count"]:
            tokens[k].cb_sample_n = int(r["cost_holders_count"])
        tokens[k].engine_hits += 1
    for _tk in tokens.values():
        _tk.cb_engine_online = cb_engine_online

    # ── 跨库深度与时序风险差分分析（强制内核级只读连接，严禁写 src）──
    src_conn = None
    try:
        src_db = os.environ.get("SRC_DB_PATH", "/opt/select-coin/data/select.db")
        eff_as_of = as_of_time or _dt.now().strftime("%Y-%m-%d %H:%M:%S")
        src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=30.0)
        src_conn.execute("PRAGMA query_only=ON")
        src_conn.row_factory = sqlite3.Row
        # 仅在循环外查询 1 次 src 表结构，消除数百次重复 PRAGMA 开销
        bh_cols_set = {
            r[1] for r in src_conn.execute("PRAGMA table_info(bubblemap_holders)").fetchall()
        }
        infra_clauses = [
            f"AND COALESCE({ic}, 0) = 0"
            for ic in ("is_cex", "is_dex", "is_contract")
            if ic in bh_cols_set
        ]
        infra_sql = ("\n                      " + "\n                      ".join(infra_clauses)) if infra_clauses else ""
        has_gmgn_avg_price = "gmgn_avg_price" in bh_cols_set
        has_buy_amt_usd = "buy_amt_usd" in bh_cols_set
        min_flow_cov = get_min_flow_coverage()
        s3_sql = " AND COALESCE(gecko_gate_reason, '') NOT LIKE '%s3_blocked=1%'" if "gecko_gate_reason" in bh_cols_set else ""

        for k, t in tokens.items():
            # 价格与市场深度补全（过滤假流动性巨池与零成交幽灵池）
            mkt_rows = src_conn.execute("""
                SELECT price_usd, reserve_usd, volume_24h, vl_ratio, market_cap_usd, fdv_usd 
                FROM gecko_market_data 
                WHERE chain=? AND token_address=? AND price_usd > 0
                ORDER BY scan_time DESC LIMIT 20
            """, (t.chain, t.token_address)).fetchall()
            row_market = None
            if mkt_rows:
                for mr in mkt_rows:
                    r_usd = float(mr["reserve_usd"] or 0.0)
                    v_24h = float(mr["volume_24h"] or 0.0)
                    if r_usd > 5e7 and v_24h < max(5000.0, r_usd * 1e-4):
                        continue
                    if v_24h <= 0 and any(float(x["volume_24h"] or 0.0) > 0 for x in mkt_rows):
                        continue
                    row_market = mr
                    break
                if row_market is None:
                    row_market = mkt_rows[0]

            if row_market:
                if t.cb_gecko_price == 0 and row_market["price_usd"]:
                    t.cb_gecko_price = row_market["price_usd"]
                t.price_usd = row_market["price_usd"] or 0.0
                t.reserve_usd = row_market["reserve_usd"] or 0.0
                t.volume_24h = row_market["volume_24h"] or 0.0
                t.vl_ratio = row_market["vl_ratio"] or 0.0
                t.market_cap_usd = row_market["market_cap_usd"] or 0.0
                t.fdv_usd = row_market["fdv_usd"] or 0.0

            # P0-2: 同主池无穿越行情真源（现价/储备/量能/V/L 锁定同一 primary_pool，防粉尘池抢占）
            try:
                _asof_m = compute_asof_price_metrics(src_conn, t.chain, t.token_address, eff_as_of)
                t.asof_evaluated = True
                t.price_as_of_ts = _asof_m.get("price_as_of_ts")
                t.ret_24h_asof = _asof_m.get("ret_24h_asof")
                t.rolling_7d_ret_strict = _asof_m.get("rolling_7d_ret_strict")
                t.drawdown_30d_pct = _asof_m.get("drawdown_30d_pct")
                t.avail_peak_dd_pct = _asof_m.get("avail_peak_dd_pct")
                t.avail_span_days = _asof_m.get("avail_span_days")
                t.price_staleness = _asof_m.get("price_staleness", "MISSING")
                t.price_completeness = _asof_m.get("price_completeness", "MISSING")
                t.primary_pool = _asof_m.get("primary_pool", "")
                if _asof_m.get("price_as_of"):
                    t.price_usd = float(_asof_m["price_as_of"])
                    t.reserve_usd = float(_asof_m.get("primary_reserve_usd") or t.reserve_usd or 0.0)
                    t.volume_24h = float(_asof_m.get("primary_volume_24h") or t.volume_24h or 0.0)
                    t.vl_ratio = float(_asof_m.get("primary_vl_ratio") or t.vl_ratio or 0.0)
            except Exception as _ea:
                logger.debug("%s asof_price_metrics 计算跳过: %s", t.token_symbol, _ea)

            # 新增: 1-7天新激活地址时态统计（与全仓统一：剔除 CEX / DEX池 / 合约基础设施地址）
            try:
                row_fresh = src_conn.execute(f"""
                    SELECT 
                        COUNT(CASE WHEN first_activity_date IS NOT NULL AND first_activity_date != '' 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) >= 0 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) <= 7 THEN 1 END) AS fresh_1_7d_count,
                        COUNT(CASE WHEN first_activity_date IS NOT NULL AND first_activity_date != '' 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) >= 0 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) <= 1 THEN 1 END) AS fresh_1d_count,
                        COUNT(CASE WHEN first_activity_date IS NOT NULL AND first_activity_date != '' 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) > 1 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) <= 2 THEN 1 END) AS fresh_2d_count,
                        COUNT(CASE WHEN first_activity_date IS NOT NULL AND first_activity_date != '' 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) > 2 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) <= 3 THEN 1 END) AS fresh_3d_count,
                        COUNT(CASE WHEN first_activity_date IS NOT NULL AND first_activity_date != '' 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) > 3 
                                        AND (julianday(snapshot_time) - julianday(first_activity_date)) <= 7 THEN 1 END) AS fresh_4_7d_count,
                        COALESCE(SUM(CASE WHEN first_activity_date IS NOT NULL AND first_activity_date != '' 
                                              AND (julianday(snapshot_time) - julianday(first_activity_date)) >= 0 
                                              AND (julianday(snapshot_time) - julianday(first_activity_date)) <= 7 
                                         THEN hold_percentage ELSE 0 END), 0.0) AS fresh_1_7d_hold_pct
                    FROM bubblemap_holders
                    WHERE chain = ? AND token_address = ?
                      AND snapshot_time = (
                          SELECT MAX(snapshot_time) FROM bubblemap_holders WHERE chain = ? AND token_address = ?{s3_sql}
                      ){infra_sql}{s3_sql}
                """, (t.chain, t.token_address, t.chain, t.token_address)).fetchone()
                if row_fresh:
                    t.fresh_1_7d_count = row_fresh["fresh_1_7d_count"] or 0
                    t.fresh_1d_count = row_fresh["fresh_1d_count"] or 0
                    t.fresh_2d_count = row_fresh["fresh_2d_count"] or 0
                    t.fresh_3d_count = row_fresh["fresh_3d_count"] or 0
                    t.fresh_4_7d_count = row_fresh["fresh_4_7d_count"] or 0
                    t.fresh_1_7d_hold_pct = round(float(row_fresh["fresh_1_7d_hold_pct"] or 0.0), 2)
            except Exception as _efresh:
                logger.debug("%s 新激活地址分析跳过: %s", t.token_symbol, _efresh)

            # 72h 同源固定队列吸筹持仓衰减率与最新吸筹数计算 (同源口径，与抽屉 100% 对齐，零动态拼接)
            try:
                row_t_latest = src_conn.execute(f"""
                    SELECT snapshot_time FROM bubblemap_holders
                    WHERE chain = ? AND token_address = ?{s3_sql}
                    ORDER BY snapshot_time DESC LIMIT 1
                """, (t.chain, t.token_address)).fetchone()

                if row_t_latest and row_t_latest[0]:
                    latest_snap_time = row_t_latest[0]
                    if t.acc_hold_pct is None and "is_accumulating" in bh_cols_set and "hold_percentage" in bh_cols_set:
                        try:
                            _ahp_r = src_conn.execute(f"""
                                SELECT SUM(CASE WHEN is_accumulating=1 THEN hold_percentage ELSE 0 END)
                                FROM bubblemap_holders
                                WHERE chain = ? AND token_address = ? AND snapshot_time = ?{s3_sql}
                            """, (t.chain, t.token_address, latest_snap_time)).fetchone()
                            if _ahp_r and _ahp_r[0] is not None:
                                t.acc_hold_pct = round(float(_ahp_r[0]), 4)
                        except Exception:
                            pass

                    # Step 0: 计算最新净快照真实用户流水覆盖率 (flow_coverage >= 0.50 门禁)
                    if has_buy_amt_usd:
                        _flag_cols = [c for c in ("is_cex", "is_dex", "is_contract", "is_supernode") if c in bh_cols_set]
                        _sel_cols = ", ".join(["buy_amt_usd"] + _flag_cols)
                        cov_rows = [dict(cr) for cr in src_conn.execute(f"""
                            SELECT {_sel_cols} FROM bubblemap_holders
                            WHERE chain = ? AND token_address = ? AND snapshot_time = ?{s3_sql}
                        """, (t.chain, t.token_address, latest_snap_time)).fetchall()]
                        t.flow_coverage = compute_flow_coverage(cov_rows)
                        if t.flow_coverage < min_flow_cov:
                            t.coverage_gate = "INSUFFICIENT_FLOW_COVERAGE"
                            t.raw_master_signal = t.master_signal
                            t.raw_unified_signal = t.unified_signal
                            if t.master_signal in ("DIAMOND", "RED", "YELLOW"):
                                t.master_signal = ""
                            if t.unified_signal in ("DIAMOND", "RED", "YELLOW"):
                                t.unified_signal = ""

                    # Step 1: 提取当前快照吸筹地址集合与持币 (固定 3 参数预编译查询)
                    curr_wallets_rows = src_conn.execute(f"""
                        SELECT wallet_address, hold_amount FROM bubblemap_holders
                        WHERE chain = ? AND token_address = ? AND snapshot_time = ?
                          AND is_accumulating = 1{infra_sql}{s3_sql}
                    """, (t.chain, t.token_address, latest_snap_time)).fetchall()

                    # 当 cost_basis_snapshots 停滞缺失时，用同源 bubblemap_holders.gmgn_avg_price 中位数回退填充 cb_vwap 并记录样本数 n
                    if has_gmgn_avg_price:
                        avg_rows = src_conn.execute(f"""
                            SELECT gmgn_avg_price, COALESCE(hold_percentage, 0.0) FROM bubblemap_holders
                            WHERE chain = ? AND token_address = ? AND snapshot_time = ?
                              AND gmgn_avg_price > 0{s3_sql}
                        """, (t.chain, t.token_address, latest_snap_time)).fetchall()
                        if avg_rows:
                            pairs = [(float(ar[0]), max(0.0, float(ar[1] or 0.0))) for ar in avg_rows if ar[0] and float(ar[0]) > 0]
                            if pairs:
                                n_v = len(pairs)
                                w_sum = sum(pct for _, pct in pairs)
                                t.shadow_cost_sample_n = n_v
                                t.shadow_cost_supply_cov_pct = round(w_sum, 4)
                                if w_sum > 0:
                                    t.shadow_cost_weighted_est = round(sum(px * pct for px, pct in pairs) / w_sum, 10)
                                t.shadow_cost_status = "OK_SHADOW" if (n_v >= 8 and w_sum >= 3.0) else "INSUFFICIENT_COST_SAMPLE"
                                if t.cb_vwap <= 0:
                                    vals = sorted(px for px, _ in pairs)
                                    t.cb_sample_n = n_v
                                    t.cb_source = "gmgn_fallback"
                                    t.cb_vwap = vals[n_v // 2] if (n_v % 2) else (vals[n_v // 2 - 1] + vals[n_v // 2]) / 2.0
                                    cur_p = t.cb_gecko_price or t.price_usd
                                    if cur_p > 0 and t.cb_vwap > 0 and t.cb_windfall_pct == 0:
                                        t.cb_gecko_price = cur_p
                                        t.cb_windfall_pct = round((cur_p - t.cb_vwap) / t.cb_vwap * 100.0, 2)

                    if curr_wallets_rows:
                        curr_hold = sum(float(r[1] or 0) for r in curr_wallets_rows)
                        t.acc_count_latest = len(curr_wallets_rows)
                        cohort_wallets = {r[0] for r in curr_wallets_rows}

                        # Step 2: 定位 72h 前快照时间
                        row_t_72h = src_conn.execute(f"""
                            SELECT snapshot_time FROM bubblemap_holders
                            WHERE chain = ? AND token_address = ?
                              AND snapshot_time <= datetime('now', '-70 hours')
                              AND snapshot_time >= datetime('now', '-120 hours'){s3_sql}
                            ORDER BY snapshot_time DESC LIMIT 1
                        """, (t.chain, t.token_address)).fetchone()

                        if row_t_72h and row_t_72h[0]:
                            snap_72h_time = row_t_72h[0]

                            # Step 3: 读取 72h 前快照全量 holder，利用 set 内存交集求和 (单次 < 0.3ms，零长 SQL)
                            prev_rows = src_conn.execute(f"""
                                SELECT wallet_address, hold_amount FROM bubblemap_holders
                                WHERE chain = ? AND token_address = ? AND snapshot_time = ?{s3_sql}
                            """, (t.chain, t.token_address, snap_72h_time)).fetchall()

                            prev_hold = sum(
                                float(r[1] or 0) for r in prev_rows
                                if r[0] in cohort_wallets
                            )

                            if prev_hold > 0:
                                t.hold_delta_72h_pct = round(
                                    (curr_hold - prev_hold) / prev_hold * 100.0, 2
                                )

                        # C2-3/R7b/V7: Anchor 72h window strictly to latest_snap_time (zero UTC 8h drift & zero replay lookahead)
                        row_t_72h_cst = src_conn.execute(f"""
                            SELECT snapshot_time FROM bubblemap_holders
                            WHERE chain = ? AND token_address = ?
                              AND snapshot_time <= datetime(?, '-70 hours')
                              AND snapshot_time >= datetime(?, '-120 hours'){s3_sql}
                            ORDER BY snapshot_time DESC LIMIT 1
                        """, (t.chain, t.token_address, latest_snap_time, latest_snap_time)).fetchone()
                        if row_t_72h_cst and row_t_72h_cst[0]:
                            snap_72h_cst_time = row_t_72h_cst[0]
                            prev_cst_rows = src_conn.execute(f"""
                                SELECT wallet_address, hold_amount FROM bubblemap_holders
                                WHERE chain = ? AND token_address = ? AND snapshot_time = ?{infra_sql}{s3_sql}
                            """, (t.chain, t.token_address, snap_72h_cst_time)).fetchall()
                            prev_cst_map = {pr[0]: float(pr[1] or 0) for pr in prev_cst_rows}
                            prev_acc_hold_cst = sum(prev_cst_map.get(w, 0.0) for w in cohort_wallets)
                            if prev_acc_hold_cst > 0:
                                t.hold_delta_72h_cst_pct = round((curr_hold - prev_acc_hold_cst) / prev_acc_hold_cst * 100.0, 2)
                            curr_clean_rows = src_conn.execute(f"""
                                SELECT wallet_address, hold_amount FROM bubblemap_holders
                                WHERE chain = ? AND token_address = ? AND snapshot_time = ?{infra_sql}{s3_sql}
                            """, (t.chain, t.token_address, latest_snap_time)).fetchall()
                            inter_curr = 0.0
                            inter_prev = 0.0
                            inter_cnt = 0
                            for cw, ca in curr_clean_rows:
                                if cw in prev_cst_map:
                                    inter_curr += float(ca or 0)
                                    inter_prev += prev_cst_map[cw]
                                    inter_cnt += 1
                            t.cohort_inter_cnt = inter_cnt
                            if inter_prev > 0 and inter_cnt > 0:
                                t.hold_delta_72h_clean_pct = round((inter_curr - inter_prev) / inter_prev * 100.0, 2)
            except Exception as _e72:
                logger.debug("%s 72h持仓分析跳过: %s", t.token_symbol, _e72)

            # 时序与抗稀释特征计算
            try:
                rows_snap = src_conn.execute(f"""
                    SELECT snapshot_time, wallet_address, is_accumulating, acc_score
                    FROM bubblemap_holders
                    WHERE chain = ? AND token_address = ?{s3_sql} AND snapshot_time IN (
                        SELECT DISTINCT snapshot_time FROM bubblemap_holders
                        WHERE chain = ? AND token_address = ?{s3_sql}
                        ORDER BY snapshot_time DESC LIMIT 5
                    )
                """, (t.chain, t.token_address, t.chain, t.token_address)).fetchall()

                snaps = {}
                for r in rows_snap:
                    snaps.setdefault(r["snapshot_time"], {})[r["wallet_address"].lower()] = (r["is_accumulating"], r["acc_score"])
                
                times = sorted(snaps.keys(), reverse=True)
                if len(times) >= 2:
                    curr_time = times[0]
                    prev_time = None
                    from datetime import datetime
                    curr_dt = datetime.strptime(curr_time, "%Y-%m-%d %H:%M:%S")
                    
                    for t_str in times[1:]:
                        t_dt = datetime.strptime(t_str, "%Y-%m-%d %H:%M:%S")
                        if (curr_dt - t_dt).total_seconds() >= 600:
                            prev_time = t_str
                            break
                    
                    if not prev_time and len(times) >= 2:
                        prev_time = times[1]

                    if prev_time:
                        curr_acc = {addr: sc for addr, (is_acc, sc) in snaps[curr_time].items() if is_acc}
                        prev_acc = {addr: sc for addr, (is_acc, sc) in snaps[prev_time].items() if is_acc}
                        
                        t.diff_acc_count = len(curr_acc) - len(prev_acc)
                        t.new_acc_count = len(set(curr_acc.keys()) - set(prev_acc.keys()))
                        t.exit_acc_count = len(set(prev_acc.keys()) - set(curr_acc.keys()))
                        t.diff_total_score = round(sum(curr_acc.values()) - sum(prev_acc.values()), 2)
                        
                        stay_addrs = set(curr_acc.keys()) & set(prev_acc.keys())
                        if stay_addrs:
                            curr_stay_avg = sum(curr_acc[a] for a in stay_addrs) / len(stay_addrs)
                            prev_stay_avg = sum(prev_acc[a] for a in stay_addrs) / len(stay_addrs)
                            t.diff_stay_score = round(curr_stay_avg - prev_stay_avg, 2)
                        else:
                            t.diff_stay_score = 0.0
                            prev_stay_avg = sum(prev_acc.values()) / len(prev_acc) if prev_acc else 50.0

                        new_addrs = set(curr_acc.keys()) - set(prev_acc.keys())
                        weighted_curr_sum = sum(curr_acc[a] for a in stay_addrs)
                        total_weight = len(stay_addrs) * 1.0
                        
                        for a in new_addrs:
                            score_a = curr_acc[a]
                            baseline = prev_stay_avg
                            w_a = 0.3 if score_a < baseline else 1.0
                            weighted_curr_sum += score_a * w_a
                            total_weight += w_a
                            
                        anti_dilution_curr_avg = (weighted_curr_sum / total_weight) if total_weight > 0 else 0.0
                        prev_avg = sum(prev_acc.values()) / len(prev_acc) if prev_acc else 0.0
                        t.diff_acc_score = round(anti_dilution_curr_avg - prev_avg, 2)
            except Exception as _fe:
                logger.debug("token time-series analysis failed: %s", _fe)

        if src_conn is not None:
            src_conn.close()
            src_conn = None

        # 价格偏离度与历史回测收益补全 (查主库 token_history，兼容 chain 为空情况)
        try:
            for k, t in tokens.items():
                row_th = fetch_latest_token_history_row(
                    conn,
                    t.chain or "",
                    t.token_address,
                    "price_now_ret, retention_7d, resilience_index, signal_first_seen, rolling_7d_ret, computed_date",
                )
                if row_th:
                    if row_th["price_now_ret"] is not None:
                        t.price_now_ret = round(float(row_th["price_now_ret"]), 2)
                    if row_th["retention_7d"] is not None:
                        t.retention_7d = round(float(row_th["retention_7d"]), 2)
                    if "resilience_index" in row_th.keys() and row_th["resilience_index"] is not None:
                        t.resilience_index = round(float(row_th["resilience_index"]), 2)
                    if "rolling_7d_ret" in row_th.keys() and row_th["rolling_7d_ret"] is not None:
                        t.rolling_7d_ret = round(float(row_th["rolling_7d_ret"]), 2)
                    sfs = row_th["signal_first_seen"] if "signal_first_seen" in row_th.keys() else None
                    if sfs:
                        t.price_ref_date = str(sfs)[:10]
                        try:
                            ref_anchor = str(row_th["computed_date"] or "")[:10]
                            d_ref = datetime.strptime(t.price_ref_date, "%Y-%m-%d")
                            d_now = datetime.strptime(ref_anchor, "%Y-%m-%d") if ref_anchor else datetime.now()
                            t.price_ref_age_days = max(0, (d_now - d_ref).days)
                        except Exception:
                            t.price_ref_age_days = None
        except Exception as _eth:
            logger.debug("token_history 收益补全异常: %s", _eth)
    except Exception as _e:
        logger.warning(f"价格补全与时序分析失败: {_e}")
    finally:
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass

    return list(tokens.values())



def ensure_token_lifecycle_table(conn: sqlite3.Connection, commit: bool = True):
    """确保 token_lifecycle 表及索引 idx_lifecycle_sym_id 存在。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS token_lifecycle (
            chain          TEXT NOT NULL,
            token_address  TEXT NOT NULL,
            token_symbol   TEXT,
            current_stage  TEXT DEFAULT 'NEUTRAL',
            prev_stage     TEXT DEFAULT '',
            stage_since    TEXT,
            last_updated   TEXT,
            meta_score     REAL DEFAULT 0,
            transition     TEXT DEFAULT '',
            PRIMARY KEY (chain, token_address)
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(token_lifecycle)").fetchall()}
    sort_col = "id DESC" if "id" in cols else "last_updated DESC"
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_lifecycle_sym_id ON token_lifecycle(token_symbol COLLATE NOCASE, {sort_col})"
    )
    if commit:
        conn.commit()


def _sync_token_lifecycle_atomic(conn: sqlite3.Connection, r: dict):
    """单源物化生命周期写穿引擎：严格随 meta_snapshots 落库原子推进状态转移"""
    chain = r.get("chain", "bsc")
    token_address = (r.get("token_address") or "").lower()
    token_symbol = r.get("token_symbol", "")
    current_stage = r.get("stage", "") or "NEUTRAL"
    meta_score = r.get("meta_score", 0.0)
    scan_time = r.get("scan_time", "")

    if not token_address or not scan_time:
        return

    conn.execute("""
        CREATE TABLE IF NOT EXISTS token_lifecycle (
            chain          TEXT NOT NULL,
            token_address  TEXT NOT NULL,
            token_symbol   TEXT,
            current_stage  TEXT DEFAULT 'NEUTRAL',
            prev_stage     TEXT DEFAULT '',
            stage_since    TEXT,
            last_updated   TEXT,
            meta_score     REAL DEFAULT 0,
            transition     TEXT DEFAULT '',
            PRIMARY KEY (chain, token_address)
        )
    """)

    existing = conn.execute(
        "SELECT current_stage, stage_since FROM token_lifecycle WHERE chain=? AND lower(token_address)=?",
        (chain, token_address)
    ).fetchone()

    if existing:
        prev = existing[0] if isinstance(existing, tuple) else existing["current_stage"]
        old_since = existing[1] if isinstance(existing, tuple) else existing["stage_since"]
        since = old_since if current_stage == prev and old_since else scan_time
        transition = ""
        if prev in ("ACCUMULATING", "CONTROLLED") and current_stage == "DISTRIBUTING":
            transition = f"⚡ {prev}→DISTRIBUTING"
        elif prev and prev != current_stage:
            transition = f"🔄 {prev}→{current_stage}"

        conn.execute("""
            UPDATE token_lifecycle
            SET current_stage=?, prev_stage=?, stage_since=?, last_updated=?,
                meta_score=?, transition=?, token_symbol=?
            WHERE chain=? AND lower(token_address)=?
        """, (current_stage, prev, since, scan_time, meta_score, transition,
              token_symbol, chain, token_address))
    else:
        conn.execute("""
            INSERT OR REPLACE INTO token_lifecycle
            (chain, token_address, token_symbol, current_stage, prev_stage,
             stage_since, last_updated, meta_score, transition)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (chain, token_address, token_symbol, current_stage, "",
              scan_time, scan_time, meta_score, ""))


def save_meta_result(conn: sqlite3.Connection, result: dict):
    """保存 meta-verdict 仲裁结果"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta_snapshots (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time      TEXT NOT NULL,
            chain          TEXT NOT NULL,
            token_address  TEXT NOT NULL,
            token_symbol   TEXT,
            meta_score     REAL DEFAULT 0,
            meta_score_smooth REAL DEFAULT 0,
            meta_verdict   TEXT DEFAULT 'NEUTRAL',
            engine_hits    INTEGER DEFAULT 0,
            master_signal  TEXT DEFAULT '',
            opus_verdict   TEXT DEFAULT '',
            unified_signal TEXT DEFAULT '',
            whale_level    TEXT DEFAULT '',
            cb_verdict     TEXT DEFAULT '',
            stage          TEXT DEFAULT '',
            confidence_tier TEXT DEFAULT 'L3-Watch',
            resilience_index REAL DEFAULT 0,
            resilience_norm  REAL DEFAULT 0.5,
            master_score   REAL DEFAULT 0,
            opus_score     REAL DEFAULT 0,
            unified_score  REAL DEFAULT 0,
            whale_score    REAL DEFAULT 0,
            cb_score       REAL DEFAULT 0,
            hop2_score     REAL DEFAULT 0,
            UNIQUE(chain, token_address, scan_time)
        )
    """)
    for col, typedef in [
        ("meta_score_smooth", "REAL DEFAULT 0"),
        ("resilience_index", "REAL DEFAULT 0"),
        ("resilience_norm", "REAL DEFAULT 0.5"),
        ("confidence_tier", "TEXT DEFAULT 'L3-Watch'"),
        ("dump_penalty", "REAL DEFAULT 0"),
        ("dump_reasons", "TEXT DEFAULT ''"),
        ("price_now_ret", "REAL DEFAULT NULL"),
        ("hold_delta_72h_pct", "REAL DEFAULT NULL"),
        ("fresh_wallet_score", "REAL DEFAULT 0"),
        ("fresh_1_7d_count", "INTEGER DEFAULT 0"),
        ("fresh_1d_count", "INTEGER DEFAULT 0"),
        ("fresh_2d_count", "INTEGER DEFAULT 0"),
        ("fresh_3d_count", "INTEGER DEFAULT 0"),
        ("fresh_4_7d_count", "INTEGER DEFAULT 0"),
        ("fresh_1_7d_hold_pct", "REAL DEFAULT 0"),
        ("sybil_pattern", "TEXT DEFAULT 'REGULAR'"),
        ("fit_score_delta", "REAL DEFAULT 0"),
        ("calibrated_score", "REAL DEFAULT 0"),
        ("lifecycle_status", "TEXT DEFAULT 'NORMAL'"),
        ("fit_action_guide", "TEXT DEFAULT ''"),
        ("chain_flow_score", "REAL DEFAULT NULL"),
        ("chain_flow_verdict", "TEXT DEFAULT 'NOT_EVALUATED'"),
        ("opus_scale_tag", "TEXT DEFAULT 'LEGACY_REL_PCT'"),
        ("price_drawdown_gate", "TEXT DEFAULT 'NOT_EVALUATED'"),
        ("gate_source", "TEXT DEFAULT 'NONE'"),
        ("price_ref_date", "TEXT DEFAULT NULL"),
        ("price_ref_age_days", "INTEGER DEFAULT NULL"),
        ("rolling_7d_ret", "REAL DEFAULT NULL"),
        ("hold_delta_72h_cst_pct", "REAL DEFAULT NULL"),
        ("hold_delta_72h_clean_pct", "REAL DEFAULT NULL"),
        ("cohort_inter_cnt", "INTEGER DEFAULT 0"),
        ("gate_atoms_json", "TEXT DEFAULT '[]'"),
        ("price_as_of_ts", "TEXT DEFAULT NULL"),
        ("ret_24h_asof", "REAL DEFAULT NULL"),
        ("rolling_7d_ret_strict", "REAL DEFAULT NULL"),
        ("drawdown_30d_pct", "REAL DEFAULT NULL"),
        ("shadow_gate_status", "TEXT DEFAULT 'NOT_EVALUATED'"),
        ("shadow_verdict_v2", "TEXT DEFAULT 'NOT_EVALUATED'"),
        ("cex_qty_net_flow_usd", "REAL DEFAULT NULL"),
        ("cex_val_drift_usd", "REAL DEFAULT NULL"),
        ("cex_flow_basis", "TEXT DEFAULT 'NOT_EVALUATED'"),
        ("rule_version", "TEXT DEFAULT 'V1_LEGACY'"),
    ]:
        try:
            conn.execute(f"ALTER TABLE meta_snapshots ADD COLUMN {col} {typedef}")
        except Exception:
            pass
        
    payload = {
        "scan_time": "",
        "chain": "bsc",
        "token_address": "",
        "token_symbol": "",
        "meta_score": 0.0,
        "meta_score_smooth": 0.0,
        "meta_verdict": "NEUTRAL",
        "engine_hits": 0,
        "master_signal": "",
        "opus_verdict": "",
        "unified_signal": "",
        "whale_level": "",
        "cb_verdict": "",
        "stage": "",
        "confidence_tier": "L3-Watch",
        "resilience_index": 0.0,
        "resilience_norm": 0.5,
        "master_score": 0.0,
        "opus_score": 0.0,
        "unified_score": 0.0,
        "whale_score": 0.0,
        "cb_score": 0.0,
        "hop2_score": 0.0,
        "dump_penalty": 0.0,
        "dump_reasons": "",
        "price_now_ret": None,
        "hold_delta_72h_pct": None,
        "fresh_wallet_score": 0.0,
        "fresh_1_7d_count": 0,
        "fresh_1d_count": 0,
        "fresh_2d_count": 0,
        "fresh_3d_count": 0,
        "fresh_4_7d_count": 0,
        "fresh_1_7d_hold_pct": 0.0,
        "sybil_pattern": "REGULAR",
        "fit_score_delta": 0.0,
        "calibrated_score": 0.0,
        "lifecycle_status": "NORMAL",
        "fit_action_guide": "",
        "chain_flow_score": None,
        "chain_flow_verdict": "NOT_EVALUATED",
        "opus_scale_tag": "LEGACY_REL_PCT",
        "price_drawdown_gate": "NOT_EVALUATED",
        "gate_source": "NONE",
        "price_ref_date": None,
        "price_ref_age_days": None,
        "rolling_7d_ret": None,
        "hold_delta_72h_cst_pct": None,
        "hold_delta_72h_clean_pct": None,
        "cohort_inter_cnt": 0,
        "gate_atoms_json": "[]",
        "price_as_of_ts": None,
        "ret_24h_asof": None,
        "rolling_7d_ret_strict": None,
        "drawdown_30d_pct": None,
        "shadow_gate_status": "NOT_EVALUATED",
        "shadow_verdict_v2": "NOT_EVALUATED",
        "cex_qty_net_flow_usd": None,
        "cex_val_drift_usd": None,
        "cex_flow_basis": "NOT_EVALUATED",
        "rule_version": "V1_LEGACY",
    }
    payload.update(result)

    conn.execute("""
        INSERT OR REPLACE INTO meta_snapshots
        (scan_time, chain, token_address, token_symbol, meta_score, meta_score_smooth, meta_verdict,
         engine_hits, master_signal, opus_verdict, unified_signal, whale_level, cb_verdict, stage,
         confidence_tier, resilience_index, resilience_norm,
         master_score, opus_score, unified_score, whale_score, cb_score, hop2_score, dump_penalty, dump_reasons, price_now_ret, hold_delta_72h_pct, fresh_wallet_score, fresh_1_7d_count, fresh_1d_count, fresh_2d_count, fresh_3d_count, fresh_4_7d_count, fresh_1_7d_hold_pct, sybil_pattern, fit_score_delta, calibrated_score, lifecycle_status, fit_action_guide,
         chain_flow_score, chain_flow_verdict, opus_scale_tag, price_drawdown_gate, gate_source, price_ref_date, price_ref_age_days, rolling_7d_ret, hold_delta_72h_cst_pct, hold_delta_72h_clean_pct, cohort_inter_cnt, gate_atoms_json, price_as_of_ts, ret_24h_asof, rolling_7d_ret_strict, drawdown_30d_pct, shadow_gate_status, shadow_verdict_v2, cex_qty_net_flow_usd, cex_val_drift_usd, cex_flow_basis, rule_version)
        VALUES (:scan_time, :chain, :token_address, :token_symbol, :meta_score, :meta_score_smooth, :meta_verdict,
                :engine_hits, :master_signal, :opus_verdict, :unified_signal, :whale_level,
                :cb_verdict, :stage,
                :confidence_tier, :resilience_index, :resilience_norm,
                :master_score, :opus_score, :unified_score, :whale_score, :cb_score, :hop2_score, :dump_penalty, :dump_reasons, :price_now_ret, :hold_delta_72h_pct, :fresh_wallet_score, :fresh_1_7d_count, :fresh_1d_count, :fresh_2d_count, :fresh_3d_count, :fresh_4_7d_count, :fresh_1_7d_hold_pct, :sybil_pattern, :fit_score_delta, :calibrated_score, :lifecycle_status, :fit_action_guide,
                :chain_flow_score, :chain_flow_verdict, :opus_scale_tag, :price_drawdown_gate, :gate_source, :price_ref_date, :price_ref_age_days, :rolling_7d_ret, :hold_delta_72h_cst_pct, :hold_delta_72h_clean_pct, :cohort_inter_cnt, :gate_atoms_json, :price_as_of_ts, :ret_24h_asof, :rolling_7d_ret_strict, :drawdown_30d_pct, :shadow_gate_status, :shadow_verdict_v2, :cex_qty_net_flow_usd, :cex_val_drift_usd, :cex_flow_basis, :rule_version)
    """, payload)
    _sync_token_lifecycle_atomic(conn, payload)
    conn.commit()


# ── hop2 跟踪采集 ──

def ensure_hop2_tracking_table(conn: sqlite3.Connection, commit: bool = True):
    """确保 hop2_tracking 表存在、补齐索引 idx_hop2_sym_scan 并幂等扩展第七屏真金巨鲸与接力持久化列"""
    conn.execute("""CREATE TABLE IF NOT EXISTS hop2_tracking (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        scan_time           TEXT NOT NULL,
        chain               TEXT NOT NULL DEFAULT 'bsc',
        token_address       TEXT NOT NULL,
        token_symbol        TEXT,
        total_holders       INTEGER DEFAULT 0,
        acc_count           INTEGER DEFAULT 0,
        hop2_high_count     INTEGER DEFAULT 0,
        hop2_acc_count      INTEGER DEFAULT 0,
        tier_98_count       INTEGER DEFAULT 0,
        tier_90_count       INTEGER DEFAULT 0,
        tier_30_count       INTEGER DEFAULT 0,
        tier_80_count       INTEGER DEFAULT 0,
        entity_count        INTEGER DEFAULT 0,
        unique_entities     INTEGER DEFAULT 0,
        hop2_acc_pct        REAL DEFAULT 0,
        hop2_avg            REAL DEFAULT 0,
        price_usd           REAL DEFAULT 0,
        whale_10k_count     INTEGER DEFAULT 0,
        whale_10k_total_usd REAL DEFAULT 0,
        whale_10k_hold_pct  REAL DEFAULT 0,
        handover_span_days  INTEGER DEFAULT 0,
        handover_usd        REAL DEFAULT 0,
        UNIQUE(token_address, scan_time)
    )""")
    for col, typedef in (
        ("whale_10k_count", "INTEGER DEFAULT 0"),
        ("whale_10k_total_usd", "REAL DEFAULT 0"),
        ("whale_10k_hold_pct", "REAL DEFAULT 0"),
        ("handover_span_days", "INTEGER DEFAULT 0"),
        ("handover_usd", "REAL DEFAULT 0"),
    ):
        try:
            conn.execute(f"ALTER TABLE hop2_tracking ADD COLUMN {col} {typedef}")
        except Exception:
            pass
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_hop2_sym_scan ON hop2_tracking(token_symbol COLLATE NOCASE, scan_time DESC)"
    )
    if commit:
        conn.commit()


def collect_hop2_tracking(sum_conn: sqlite3.Connection, scan_time: str, tokens_to_track: list = None):
    import config as _cfg
    src_db = os.environ.get("SRC_DB_PATH", _cfg.SRC_DB_PATH)
    
    if tokens_to_track is not None:
        tokens = tokens_to_track
    else:
        tokens = sum_conn.execute(
            "SELECT chain, token_address, token_symbol FROM watchlist"
        ).fetchall()
    
    if not tokens:
        logger.info("[HOP2] watchlist 为空，跳过采集")
        return 0
    
    h2_src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=30.0)
    h2_src.execute("PRAGMA query_only=ON")
    h2_src.row_factory = sqlite3.Row
    
    # 预加载所有跟踪代币的最新快照时间，消除循环内 90+ 次 MAX(snapshot_time) 嵌套大表子查询
    latest_snaps = {}
    try:
        snap_rows = h2_src.execute("""
            SELECT chain, token_address, bm_last_snapshot
            FROM token_names
            WHERE bm_last_snapshot IS NOT NULL
        """).fetchall()
        for sr in snap_rows:
            latest_snaps[(sr["chain"], sr["token_address"])] = sr["bm_last_snapshot"]
    except Exception as e:
        logger.warning(f"[HOP2] 预加载 token_names 快照时间失败: {e}")

    bh_cols = set()
    try:
        bh_cols = {r[1] for r in h2_src.execute("PRAGMA table_info(bubblemap_holders)").fetchall()}
    except Exception:
        pass
    h2_infra_sql = "".join(
        f" AND COALESCE({ic}, 0) = 0" for ic in ("is_cex", "is_contract", "is_supernode") if ic in bh_cols
    )
    h2_s3_sql = " AND COALESCE(gecko_gate_reason, '') NOT LIKE '%s3_blocked=1%'" if "gecko_gate_reason" in bh_cols else ""

    saved = 0
    for t in tokens:
        chain = t["chain"]
        addr = t["token_address"]
        sym = t["token_symbol"] or "?"
        
        target_snap = latest_snaps.get((chain, addr))
        if target_snap:
            row = h2_src.execute(f"""
                SELECT
                    COUNT(*)                                                              AS total_holders,
                    COALESCE(SUM(is_accumulating), 0)                                     AS acc_count,
                    SUM(CASE WHEN dex_ratio_hop2 IS NOT NULL AND dex_ratio_hop2 >= 0.5
                             THEN 1 ELSE 0 END)                                           AS hop2_high_count,
                    SUM(CASE WHEN is_accumulating = 1
                             AND dex_ratio_hop2 IS NOT NULL AND dex_ratio_hop2 >= 0.5
                             THEN 1 ELSE 0 END)                                           AS hop2_acc_count,
                    SUM(CASE WHEN entity_id IS NOT NULL AND entity_id != ''
                             THEN 1 ELSE 0 END)                                           AS entity_count,
                    COUNT(DISTINCT CASE WHEN entity_id IS NOT NULL AND entity_id != ''
                                  THEN entity_id END)                                      AS unique_entities,
                    0                                                                     AS tier_98_count,
                    0                                                                     AS tier_90_count,
                    0                                                                     AS tier_30_count,
                    SUM(CASE WHEN dex_ratio_hop2 IS NOT NULL AND dex_ratio_hop2 >= 0.5
                             THEN 1 ELSE 0 END)                                           AS tier_80_count,
                    AVG(CASE WHEN is_accumulating = 1 THEN dex_ratio_hop2 END)            AS hop2_avg
                FROM bubblemap_holders
                WHERE chain = ? AND token_address = ? AND snapshot_time = ?{h2_infra_sql}{h2_s3_sql}
            """, [chain, addr, target_snap]).fetchone()
        else:
            row = h2_src.execute(f"""
                SELECT
                    COUNT(*)                                                              AS total_holders,
                    COALESCE(SUM(is_accumulating), 0)                                     AS acc_count,
                    SUM(CASE WHEN dex_ratio_hop2 IS NOT NULL AND dex_ratio_hop2 >= 0.5
                             THEN 1 ELSE 0 END)                                           AS hop2_high_count,
                    SUM(CASE WHEN is_accumulating = 1
                             AND dex_ratio_hop2 IS NOT NULL AND dex_ratio_hop2 >= 0.5
                             THEN 1 ELSE 0 END)                                           AS hop2_acc_count,
                    SUM(CASE WHEN entity_id IS NOT NULL AND entity_id != ''
                             THEN 1 ELSE 0 END)                                           AS entity_count,
                    COUNT(DISTINCT CASE WHEN entity_id IS NOT NULL AND entity_id != ''
                                  THEN entity_id END)                                      AS unique_entities,
                    0                                                                     AS tier_98_count,
                    0                                                                     AS tier_90_count,
                    0                                                                     AS tier_30_count,
                    SUM(CASE WHEN dex_ratio_hop2 IS NOT NULL AND dex_ratio_hop2 >= 0.5
                             THEN 1 ELSE 0 END)                                           AS tier_80_count,
                    AVG(CASE WHEN is_accumulating = 1 THEN dex_ratio_hop2 END)            AS hop2_avg
                FROM bubblemap_holders
                WHERE chain = ? AND token_address = ?
                  AND snapshot_time = (
                      SELECT MAX(snapshot_time) FROM bubblemap_holders WHERE chain = ? AND token_address = ?{h2_s3_sql}
                  ){h2_infra_sql}{h2_s3_sql}
            """, [chain, addr, chain, addr]).fetchone()
        
        if not row or (row["total_holders"] or 0) == 0:
            continue
        
        acc = row["acc_count"] or 0
        hop2_acc = row["hop2_acc_count"] or 0
        hop2_acc_pct = hop2_acc / max(acc, 1)
        
        price_row = h2_src.execute(
            "SELECT price_usd FROM gecko_market_data "
            "WHERE chain = ? AND token_address = ? AND price_usd > 0 "
            "ORDER BY scan_time DESC LIMIT 1",
            [chain, addr]
        ).fetchone()
        price = price_row[0] if price_row else 0
        
        sum_conn.execute("""
            INSERT OR REPLACE INTO hop2_tracking
            (scan_time, chain, token_address, token_symbol,
             total_holders, acc_count, hop2_high_count, hop2_acc_count,
             tier_98_count, tier_90_count, tier_30_count, tier_80_count,
             entity_count, unique_entities, hop2_acc_pct, hop2_avg, price_usd)
            VALUES (?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?)
        """, [
            scan_time, chain, addr, sym,
            row["total_holders"], acc, row["hop2_high_count"] or 0, hop2_acc,
            row["tier_98_count"] or 0, row["tier_90_count"] or 0,
            row["tier_30_count"] or 0, row["tier_80_count"] or 0,
            row["entity_count"] or 0, row["unique_entities"] or 0,
            round(hop2_acc_pct, 4), round(row["hop2_avg"] or 0, 4), price
        ])
        saved += 1
    
    sum_conn.commit()
    try:
        h2_src.close()
    except Exception:
        pass
    logger.info(f"[HOP2] hop2_tracking 写入 {saved}/{len(tokens)} 条")
    return saved


def update_hop2_screen7_metrics(sum_conn: sqlite3.Connection, scan_time: str, screen7_data: list[dict]) -> int:
    """将第七屏真实大额 Hop-2 (>= $10,000) 与长期仓位接力数据持久化同步回写至 hop2_tracking"""
    if not screen7_data:
        return 0
    ensure_hop2_tracking_table(sum_conn)
    updated = 0
    for item in screen7_data:
        addr = str(item.get("token_address") or "").strip()
        if not addr:
            continue
        chain = str(item.get("chain") or "bsc").strip()
        sym = str(item.get("symbol") or "").strip()
        whales = item.get("whales") or []
        w_cnt = int(len(whales))
        tot_usd = float(item.get("total_usd") or 0.0)
        tot_pct = float(item.get("total_pct") or 0.0)
        ho = item.get("handover") or {}
        ho_days = int(ho.get("span_days") or 0) if isinstance(ho, dict) else 0
        ho_usd = float(ho.get("effective_usd") or 0.0) if isinstance(ho, dict) else 0.0

        sum_conn.execute("""
            INSERT OR IGNORE INTO hop2_tracking (scan_time, chain, token_address, token_symbol)
            VALUES (?, ?, ?, ?)
        """, (scan_time, chain, addr, sym))
        cur = sum_conn.execute("""
            UPDATE hop2_tracking
            SET whale_10k_count = ?,
                whale_10k_total_usd = ?,
                whale_10k_hold_pct = ?,
                handover_span_days = ?,
                handover_usd = ?
            WHERE LOWER(token_address) = LOWER(?) AND scan_time = ?
        """, (w_cnt, round(tot_usd, 2), round(tot_pct, 4), ho_days, round(ho_usd, 2), addr, scan_time))
        if cur.rowcount:
            updated += cur.rowcount
    sum_conn.commit()
    logger.info(f"[HOP2-S7] 第七屏真金与接力持久化更新 {updated} 条")
    return updated

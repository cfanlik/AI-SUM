"""
meta-verdict 仲裁引擎 (Master Cockpit 双轨分流与风控增强版 — 接入 CEX 资金流拟合与 Watchdog 熔断)
5 引擎投票 → 加权积分 → CEX 资金流拟合 → 统一排名 + 生命周期状态机 + 轧空/真金双轨分流
"""
from __future__ import annotations
import json
import math
import os
import logging
from datetime import datetime
from dataclasses import dataclass, field
import config
import sqlite3
from collector import TokenEngineData

logger = logging.getLogger("arbitrator")


@dataclass
class MetaResult:
    chain: str
    token_address: str
    token_symbol: str

    meta_score: float = 0.0
    meta_score_smooth: float = 0.0
    meta_verdict: str = "NEUTRAL"   # ACC / DIST / NEUTRAL
    engine_hits: int = 0

    # 各引擎贡献分
    master_score:  float = 0.0
    opus_score:    float = 0.0
    unified_score: float = 0.0
    whale_score:   float = 0.0
    cb_score:      float = 0.0
    hop2_score:    float = 0.0

    # 原始数据透传
    master_signal:  str   = ""
    opus_verdict:   str   = ""
    unified_signal: str   = ""
    whale_level:    str   = ""
    cb_verdict:     str   = ""

    # 价格与成本数据（来自 cost-basis-scan & gecko）
    price_usd:      float = 0.0
    cb_gecko_price: float = 0.0
    cb_vwap:        float = 0.0
    cb_windfall_pct:float = 0.0
    cb_acc_pct:     float = 0.0
    cb_dist_pct:    float = 0.0
    cb_signals:     str   = ""

    # 深度与流动性透传
    reserve_usd:     float = 0.0
    volume_24h:      float = 0.0
    vl_ratio:        float = 0.0
    market_cap_usd:  float = 0.0
    fdv_usd:         float = 0.0

    # 筹码与 CEX 渗透透传
    cex_hold_pct:       float = 0.0
    cex_delta_pct:      float = 0.0
    institutional_hold: float = 0.0
    top10_hold:         float = 0.0
    lp_locked_ratio:    float = 0.0

    # CEX 资金流全网拟合指标 (链上研报 CEX 资金流穿透)
    cex_flow_net_usd:   float = 0.0             # 24h 净流入/流出 USD (负=净流出/提现, 正=净充值流入)
    cex_flow_in_usd:    float = 0.0             # 24h 充值流入 USD
    cex_flow_out_usd:   float = 0.0             # 24h 提现流出 USD
    cex_flow_tx_cnt:    int   = 0               # 24h CEX 交易笔数
    cex_flow_status:    str   = "NEUTRAL"       # ULTRA_ACC / OUTFLOW_ACC / INFLOW_DUMP / NEUTRAL / SOURCE_STALE
    cex_flow_desc:      str   = ""              # 资金流文本摘要 (如 -$2.45M 净提现)
    cex_flow_disp:      str   = ""              # Stage A 纯展示文本（币量流 · 估值漂移 · 真实窗口，严禁裸 |）

    # 5 轮时序拟合特征
    series_trajectory: str   = ""
    series_std:        float = 0.0
    series_desc:       str   = ""

    # 生命周期与置信度梯队 (完全独立隔离)
    stage: str = ""   # ACCUMULATING / CONTROLLED / DISTRIBUTING / WATCHLIST / NEUTRAL
    confidence_tier: str = "L3-Watch"   # L1-Alpha / L1-Squeeze / L1-Special / L2-Bet / L3-Watch / DENIED
    resilience_index: float = 0.0       # 历史抗跌韧性原始分
    resilience_norm: float = 0.5        # Sigmoid [0, 1] 稳健平滑分

    # 新激活地址与突击建仓集群指标
    fresh_wallet_score: float = 0.0
    sybil_pattern:      str   = "REGULAR"   # DUAL_RESONANCE / FRESH_SYBIL / HOP2_PENETRATION / REGULAR
    fresh_1_7d_count:   int = 0
    fresh_1d_count:     int = 0
    fresh_2d_count:     int = 0
    fresh_3d_count:     int = 0
    fresh_4_7d_count:   int = 0
    fresh_1_7d_hold_pct:float = 0.0

    # 真实市场价格前向拟合与过热预警指标
    fit_score_delta:   float = 0.0             # 市场前向拟合校准增量
    calibrated_score:  float = 0.0             # 最终校准得分 (meta_score + fit_delta)
    lifecycle_status:  str   = "NORMAL"        # ULTRA_ACC / ACCELERATING / STEADY / OVERHEATING / HIGH_DIVERGENCE / DECAY_BREAKDOWN / DENIED
    fit_action_guide:  str   = ""              # 操作指引

    # 出货风控结果透传
    dump_penalty:       float = 0.0             # 累计出货风控扣分
    dump_reasons:       str   = ""              # 出货与风控原因摘要
    price_now_ret:      float | None = None     # 信号首发至今收益率
    hold_delta_72h_pct: float | None = None     # 72h 持仓变动
    acc_count_latest:   int = 0                 # 最新吸筹地址数量
    consec_acc:         int = 0                 # 真实连续 ACC 轮次

    # P0-B / P0-C 透传字段
    flow_coverage:      float = 1.0
    coverage_gate:      str = "PASS"
    cb_sample_n:        int = 0
    cb_source:          str = "none"
    cb_engine_online:   bool = False
    raw_master_signal:  str = ""
    raw_unified_signal: str = ""

    # C2-2/V1 正交双轨列（绝不影响旧 meta_score / meta_verdict / stage / lifecycle_status）
    chain_flow_score:         float | None = None
    chain_flow_verdict:       str = "NOT_EVALUATED"
    opus_scale_tag:           str = "LEGACY_REL_PCT"
    price_drawdown_gate:      str = "NOT_EVALUATED"
    gate_source:              str = "NONE"
    price_ref_date:           str | None = None
    price_ref_age_days:       int | None = None
    rolling_7d_ret:           float | None = None
    hold_delta_72h_cst_pct:   float | None = None
    hold_delta_72h_clean_pct: float | None = None
    cohort_inter_cnt:         int = 0

    # P0-1 / P0-3: 结构化原子归因、同刻无穿越行情与影子评估列（绝不影响旧 8 列）
    gate_atoms:               list = field(default_factory=list)
    gate_atoms_json:          str = "[]"
    price_as_of_ts:           str | None = None
    ret_24h_asof:             float | None = None
    rolling_7d_ret_strict:    float | None = None
    drawdown_30d_pct:         float | None = None
    shadow_gate_status:       str = "NOT_EVALUATED"
    shadow_verdict_v2:        str = "NOT_EVALUATED"
    cex_qty_net_flow_usd:     float | None = None
    cex_val_drift_usd:        float | None = None
    cex_flow_basis:           str = "NOT_EVALUATED"
    cex_window_min_h:         float | None = None
    cex_window_max_h:         float | None = None
    cex_exchange_count:       int | None = None
    acc_hold_pct:             float | None = None
    stake_tier:               str = "NOT_EVALUATED"
    avail_peak_dd_pct:        float | None = None
    avail_span_days:          float | None = None
    price_staleness:          str = "NOT_EVALUATED"
    price_completeness:       str = "NOT_EVALUATED"
    cex_mapping_status:       str = "NOT_EVALUATED"
    rule_version:             str = "V2.1"


# ── 全局 CEX 资金流缓存与 Watchdog 熔断机制 ──
_cex_flow_cache = None
_cex_flow_cache_time = 0.0
_cex_flow_cache_path = None
_cex_flow_status = "NOT_LOADED"
_macro_info = {}


def load_cex_flow_data(src_db_path: str = None) -> tuple[dict[str, dict], dict[str, float], str]:
    """
    从 select.db 只读加载 CEX 资金流全网拟合快照 (带 Watchdog 超时熔断机制与新列动态兼容)
    返回: (token_flows, macro_info, status_code)
    """
    global _cex_flow_cache, _cex_flow_cache_time, _cex_flow_cache_path, _cex_flow_status, _macro_info
    
    # 软开关检测
    if not getattr(config, "CEX_FLOW_ENABLED", True):
        return {}, {}, "DISABLED"

    db_path = src_db_path or os.environ.get("SRC_DB_PATH") or getattr(config, "SRC_DB_PATH", "/opt/select-coin/data/select.db")
    if not os.path.exists(db_path):
        return {}, {}, "SOURCE_MISSING"

    now_ts = datetime.now().timestamp()
    if _cex_flow_cache is not None and _cex_flow_cache_path == db_path and (now_ts - _cex_flow_cache_time) < 300.0:
        return _cex_flow_cache, _macro_info, _cex_flow_status

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        conn.execute("PRAGMA query_only=ON")
        conn.row_factory = sqlite3.Row

        # 检查表是否存在
        table_exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='cex_flow_snapshots'").fetchone()
        if not table_exists:
            conn.close()
            return {}, {}, "TABLE_NOT_FOUND"

        # 查询最新批次
        row_batch = conn.execute("SELECT MAX(batch_date) FROM cex_flow_snapshots").fetchone()
        if not row_batch or not row_batch[0]:
            conn.close()
            return {}, {}, "SOURCE_EMPTY"

        batch_date_str = row_batch[0]
        # 解析批次时间进行 Watchdog 熔断检测 (超过 24h 视为数据过期，静默平滑降级)
        batch_dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
            try:
                batch_dt = datetime.strptime(batch_date_str.split(".")[0].replace("Z", ""), fmt)
                break
            except Exception:
                continue

        now = datetime.now()
        max_hours = getattr(config, "CEX_FLOW_MAX_HOURS", 24.0)
        if batch_dt and (now - batch_dt).total_seconds() / 3600.0 > max_hours:
            logger.warning("CEX 资金流快照过期 (批次: %s, 距今 %.1fh > %.1fh)，触发 Watchdog 静默熔断降级",
                           batch_date_str, (now - batch_dt).total_seconds() / 3600.0, max_hours)
            conn.close()
            _cex_flow_status = "SOURCE_STALE"
            return {}, {}, "SOURCE_STALE"

        # 动态探测 cex_flow_snapshots 扩展列（兼容新旧 Schema）
        cf_cols = {r[1] for r in conn.execute("PRAGMA table_info(cex_flow_snapshots)").fetchall()}
        opt_cols = [c for c in ("qty_net_flow_usd", "valuation_drift_usd", "window_min_h", "window_max_h", "exchange_count", "flow_basis") if c in cf_cols]
        sel_cols = "item_name, inflow_usd, outflow_usd, net_flow_usd, tx_count, ticket_avg_usd"
        if opt_cols:
            sel_cols = sel_cols + ", " + ", ".join(opt_cols)

        # 读取代币资金流
        token_rows = conn.execute(f"""
            SELECT {sel_cols}
            FROM cex_flow_snapshots
            WHERE batch_date = ? AND category = 'TOKEN'
        """, (batch_date_str,)).fetchall()

        token_map = {}
        for r in token_rows:
            d_row = dict(r)
            if not d_row.get("flow_basis"):
                d_row["flow_basis"] = "TX_OBSERVED" if ((d_row.get("tx_count") or 0) > 0 or (d_row.get("ticket_avg_usd") or 0) > 0) else "VALUATION_DIFF_PROXY"
            token_map[r["item_name"].upper()] = d_row

        # 读取宏观资金流并计算稳定币潮汐（优先原生币量流 qty_net_flow_usd）
        _m_qty = ", qty_net_flow_usd" if "qty_net_flow_usd" in cf_cols else ""
        macro_rows = conn.execute(f"""
            SELECT item_name, inflow_usd, outflow_usd, net_flow_usd{_m_qty}
            FROM cex_flow_snapshots
            WHERE batch_date = ? AND category IN ('MACRO', 'TOKEN')
        """, (batch_date_str,)).fetchall()

        macro_data = {"stablecoin_tide": 0.0, "usdt_net": 0.0, "usdc_net": 0.0, "btc_net": 0.0, "eth_net": 0.0}
        for mr in macro_rows:
            item = mr["item_name"].upper()
            _mv = mr["qty_net_flow_usd"] if ("qty_net_flow_usd" in mr.keys() and mr["qty_net_flow_usd"] is not None) else mr["net_flow_usd"]
            if item == "USDT":
                macro_data["usdt_net"] = _mv
            elif item == "USDC":
                macro_data["usdc_net"] = _mv
            elif item == "BTC":
                macro_data["btc_net"] = _mv
            elif item == "ETH":
                macro_data["eth_net"] = _mv

        macro_data["stablecoin_tide"] = macro_data["usdt_net"] + macro_data["usdc_net"]
        conn.close()

        _cex_flow_cache = token_map
        _macro_info = macro_data
        _cex_flow_cache_time = now_ts
        _cex_flow_cache_path = db_path
        _cex_flow_status = "OK"
        logger.info("CEX 资金流快照载入完成: %s (代币数 %d, 稳定币潮汐 $%.2fM)",
                    batch_date_str, len(token_map), macro_data["stablecoin_tide"] / 1e6)
        return token_map, macro_data, "OK"

    except Exception as e:
        logger.error("加载 CEX 资金流失败: %s", e)
        return {}, {}, "ERROR"


_CROSS_CHAIN_POR_BASES = {
    "XRP", "BTC", "WBTC", "BTCB", "ETH", "WETH", "SOL", "ADA", "DOGE",
    "DOT", "ATOM", "FIL", "LTC", "BCH", "TRX", "TON", "SUI", "APT",
    "NEAR", "AVAX", "LINK", "UNI",
}
_NATIVE_CHAINS = {
    "ETH": {"eth", "ethereum"},
    "WETH": {"eth", "ethereum"},
    "SOL": {"sol", "solana"},
    "BTC": {"btc", "bitcoin"},
    "TRX": {"tron", "trx"},
    "TON": {"ton"},
    "SUI": {"sui"},
    "APT": {"apt", "aptos"},
    "AVAX": {"avax", "avalanche"},
}


def _fmt_cex_usd(val: float | None) -> str:
    if val is None:
        return "N/A"
    v = float(val)
    sign = "+" if v >= 0 else "-"
    av = abs(v)
    if av >= 1e6:
        return f"{sign}${av/1e6:.2f}M"
    if av >= 1e3:
        return f"{sign}${av/1e3:.1f}K"
    return f"{sign}${av:.0f}"


def _build_cex_flow_disp(
    *,
    flow_info: dict | None,
    flow_status: str,
    net_usd: float,
    qty_usd: float | None,
    drift_usd: float | None,
    win_min_h: float | None,
    win_max_h: float | None,
    is_dup_sym: bool,
    sym: str,
    chain: str,
) -> str:
    if not flow_info:
        if flow_status == "SOURCE_STALE":
            return "数据熔断"
        return "NOT_EVALUATED (无CEX映射)"
    if win_min_h is not None and win_max_h is not None:
        win_str = f"{float(win_min_h):.1f}-{float(win_max_h):.1f}h"
    elif win_min_h is not None:
        win_str = f"{float(win_min_h):.1f}h"
    else:
        win_str = "窗未知"
    flags = []
    if win_min_h is not None and float(win_min_h) < 18.0:
        flags.append("短窗回退")
    su = (sym or "").upper()
    ch = (chain or "").lower()
    is_xchain = su in _CROSS_CHAIN_POR_BASES and ch not in _NATIVE_CHAINS.get(su, set())
    if is_dup_sym:
        flags.append("重名未映射")
    if is_xchain or not is_dup_sym:
        flags.append("Symbol代理")
    flag_str = ("·" + "·".join(flags)) if flags else ""
    if qty_usd is not None:
        eff_drift = drift_usd if drift_usd is not None else (net_usd - float(qty_usd))
        return f"币量流 {_fmt_cex_usd(qty_usd)} · 估值漂移 {_fmt_cex_usd(eff_drift)} ({win_str}{flag_str})"
    return f"估值差代理 {_fmt_cex_usd(net_usd)} ({win_str}{flag_str})"


def calculate_resilience_norm(raw_val: float | None) -> float | None:
    """Sigmoid 稳健归一化，消除离群极值影响，映射至 [0.0, 1.0]"""
    if raw_val is None:
        return None
    try:
        val = float(raw_val)
        return round(1.0 / (1.0 + math.exp(-val / 2.0)), 4)
    except Exception:
        return 0.5


def _meta_cols_safe(conn: sqlite3.Connection) -> set[str]:
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(meta_snapshots)").fetchall()}
    except Exception:
        return set()


def _version_family_clause(conn: sqlite3.Connection, v2_on: bool) -> str:
    cols = _meta_cols_safe(conn)
    parts = []
    if "rule_version" in cols:
        parts.append("COALESCE(rule_version, '') LIKE 'V2%'")
    if "gate_source" in cols:
        parts.append("gate_source = 'GATE_V2'")
    parts.append("scan_time >= '2026-12-31 19:38:17'")
    v2_expr = "(" + " OR ".join(parts) + ")"
    return f" AND {v2_expr}" if v2_on else f" AND NOT {v2_expr}"


def get_prev_consec_acc(conn: sqlite3.Connection, chain: str, token_address: str, before_scan_time: str = "", version_family: str | None = None) -> int:
    """获取代币在当前快照之前、同一大版本族内的连续 ACC 轮次（严格防穿越与跨版本污染）。"""
    if not conn:
        return 0
    try:
        vf_sql = ""
        if version_family in ("V2", "V1"):
            vf_sql = _version_family_clause(conn, version_family == "V2")
        if before_scan_time:
            cursor = conn.execute(f"""
                SELECT meta_verdict FROM meta_snapshots
                WHERE chain = ? AND lower(token_address) = lower(?) AND scan_time < ?{vf_sql}
                ORDER BY scan_time DESC LIMIT 30
            """, (chain, token_address.lower(), before_scan_time))
        else:
            cursor = conn.execute(f"""
                SELECT meta_verdict FROM meta_snapshots
                WHERE chain = ? AND lower(token_address) = lower(?){vf_sql}
                ORDER BY scan_time DESC LIMIT 30
            """, (chain, token_address.lower()))
        rows = cursor.fetchall()
        consec = 0
        for r in rows:
            v = r["meta_verdict"] if isinstance(r, sqlite3.Row) else r[0]
            if v == "ACC":
                consec += 1
            else:
                break
        return consec
    except Exception:
        return 0


def determine_confidence_tier(token: TokenEngineData, score: float, hits: int, consecutive_acc: int,
                             lifecycle_status: str = "", cex_flow_status: str = "", price_ret: float | None = None) -> str:
    """
    置信度等级评定算法 (含 L1-Alpha vs L1-Squeeze 自动分流、CEX 资金流拟合与 LP 锁仓风控)
    """
    sym = token.token_symbol.upper() if token.token_symbol else ""

    # 门禁 0: 命中出货判定、严重负分或生命周期破位否决，物理阻断降为 DENIED
    if score <= -2.0 or lifecycle_status in ("DECAY_BREAKDOWN", "DENIED"):
        return "DENIED"

    # 门禁 1: 极端低流动性或撤池死池拦截
    if token.reserve_usd > 0 and token.reserve_usd < 10000:
        return "DENIED"

    # 门禁 2: 极度派发/暴利狂抛拦截
    if token.cb_windfall_pct > 80.0 and token.cex_delta_pct > 30.0:
        return "DENIED"

    # 门禁 3: 致命破位与 CEX 充值抛售/极高换手一票否决（纯客观市场因子，无硬编码黑名单）
    if price_ret is not None and price_ret <= -18.0:
        if cex_flow_status == "INFLOW_DUMP" or token.vl_ratio > 12.0 or price_ret <= -50.0:
            return "DENIED"

    # ── L1 顶级共振标的判定 (得分 >= 7.0 且多引擎共振) ──
    if score >= 7.0:
        # 门禁: 极度分歧或高位过热追顶禁止进入 L1-Alpha
        if getattr(token, "series_std", 0) >= 1.8 or lifecycle_status == "OVERHEATING":
            return "L2-Bet"

        # 轧空分流器 (Squeeze Diverter)
        if token.vl_ratio > 10.0 or token.cex_delta_pct > 20.0:
            if lifecycle_status == "DECAY_BREAKDOWN" or cex_flow_status == "INFLOW_DUMP":
                return "DENIED"
            return "L1-Squeeze"
        
        # 机构高控盘特例
        if token.institutional_hold >= 90.0 and token.vl_ratio < 0.1:
            return "L1-Special"

        # 默认优质真金吸筹
        return "L1-Alpha"

    # ── L2 潜力吸筹梯队 ──
    if score >= 4.5 or (score >= 3.0 and hits >= 2):
        if token.vl_ratio > 15.0:
            return "L2-Speculative"
        return "L2-Bet"

    # ── L3 观察池 ──
    return "L3-Watch"


def arbitrate(token: TokenEngineData, hop2_pct: float = 0.0, conn: sqlite3.Connection = None, scan_time: str = "", dup_symbols: set[str] | None = None) -> MetaResult:
    """单代币加权积分仲裁 (穿透 CEX 资金流全网拟合与 Watchdog 熔断)"""
    t = token
    sym = t.token_symbol.upper() if t.token_symbol else ""

    res = MetaResult(
        chain=t.chain,
        token_address=t.token_address,
        token_symbol=t.token_symbol,
        master_signal=t.master_signal,
        opus_verdict=t.opus_verdict,
        unified_signal=t.unified_signal,
        whale_level=t.whale_level,
        cb_verdict=t.cb_verdict,
        price_usd=getattr(t, "price_usd", 0.0) or t.cb_gecko_price,
        cb_gecko_price=t.cb_gecko_price,
        cb_vwap=t.cb_vwap,
        cb_windfall_pct=t.cb_windfall_pct,
        cb_acc_pct=t.cb_acc_pct,
        cb_dist_pct=t.cb_dist_pct,
        cb_signals=t.cb_signals,
        reserve_usd=t.reserve_usd,
        volume_24h=t.volume_24h,
        vl_ratio=t.vl_ratio,
        market_cap_usd=t.market_cap_usd,
        fdv_usd=t.fdv_usd,
        cex_hold_pct=t.cex_hold_pct,
        cex_delta_pct=t.cex_delta_pct,
        institutional_hold=t.institutional_hold,
        top10_hold=t.top10_hold,
        lp_locked_ratio=t.lp_locked_ratio,
        flow_coverage=float(getattr(t, "flow_coverage", 1.0)),
        coverage_gate=getattr(t, "coverage_gate", "PASS"),
        cb_sample_n=int(getattr(t, "cb_sample_n", 0)),
        cb_source=getattr(t, "cb_source", "none"),
        cb_engine_online=bool(getattr(t, "cb_engine_online", False)),
        raw_master_signal=getattr(t, "raw_master_signal", "") or t.master_signal,
        raw_unified_signal=getattr(t, "raw_unified_signal", "") or t.unified_signal,
    )

    # 1. 计算各引擎贡献分 (依据 config 权重)
    m_weights = {"DIAMOND": 4.0, "RED": 2.0, "YELLOW": 1.0}
    res.master_score = m_weights.get(t.master_signal, 0.0)

    # opus-scan
    if t.opus_verdict == "ACCUMULATING":
        res.opus_score = round(t.opus_acc_conf / 50.0, 2)
    elif t.opus_verdict in ("SLOW_DISTRIBUTION", "DISTRIBUTING"):
        res.opus_score = -round(t.opus_dist_conf / 50.0, 2)

    # unified-scan
    u_weights = {"DIAMOND": 4.0, "RED": 2.0, "YELLOW": 1.0, "WHALE_DUMP": -3.0, "SLOW_DIST": -2.0}
    res.unified_score = u_weights.get(t.unified_signal, 0.0)

    # whale-scan
    w_weights = {"HIGH": 2.0, "MEDIUM": 1.0, "LOW": 0.0, "CLEAN": 0.0}
    res.whale_score = w_weights.get(t.whale_level, 0.0)

    # cost-basis-scan
    cb_weights = {"STRONG_ACC": 2.0, "ACC": 1.0, "NEUTRAL": 0.0, "DIST": -1.5, "STRONG_DIST": -3.0}
    res.cb_score = cb_weights.get(t.cb_verdict, 0.0)

    # hop2 加分
    acc_count = getattr(t, "acc_count_latest", 0)
    if acc_count >= 30:
        if hop2_pct > 0.20:
            res.hop2_score = 1.50
        elif hop2_pct > 0.10:
            res.hop2_score = 1.00
        elif hop2_pct > 0.05:
            res.hop2_score = 0.50
        else:
            res.hop2_score = 0.00
    else:
        res.hop2_score = 0.00

    # 透传新激活地址分箱指标
    res.fresh_1_7d_count = getattr(t, "fresh_1_7d_count", 0)
    res.fresh_1d_count = getattr(t, "fresh_1d_count", 0)
    res.fresh_2d_count = getattr(t, "fresh_2d_count", 0)
    res.fresh_3d_count = getattr(t, "fresh_3d_count", 0)
    res.fresh_4_7d_count = getattr(t, "fresh_4_7d_count", 0)
    res.fresh_1_7d_hold_pct = getattr(t, "fresh_1_7d_hold_pct", 0.0)

    # 1.6 新激活地址突击建仓调节分
    if res.fresh_1_7d_count >= 5 and res.fresh_1_7d_hold_pct >= 10.0:
        if res.fresh_1_7d_hold_pct >= 30.0 and res.fresh_1_7d_count >= 10:
            res.fresh_wallet_score = 1.50
        elif res.fresh_1_7d_hold_pct >= 20.0 and res.fresh_1_7d_count >= 5:
            res.fresh_wallet_score = 1.00
        else:
            res.fresh_wallet_score = 0.50
    elif res.fresh_1_7d_count >= 10 and res.fresh_1_7d_hold_pct >= 2.0:
        res.fresh_wallet_score = 0.50
    elif res.fresh_1_7d_count >= 10 and res.fresh_1_7d_hold_pct >= 1.0:
        res.fresh_wallet_score = 0.25
    else:
        res.fresh_wallet_score = 0.00

    # 1.7 筹码三态形态分类器
    has_hop2 = (res.hop2_score > 0 or hop2_pct > 0.05)
    has_fresh = (res.fresh_wallet_score > 0) or (res.fresh_1_7d_count >= 3 and res.fresh_1_7d_hold_pct >= 5.0) or (res.fresh_1_7d_count >= 10 and res.fresh_1_7d_hold_pct >= 1.0)
    
    if has_hop2 and has_fresh:
        res.sybil_pattern = "DUAL_RESONANCE"
        res.fresh_wallet_score = round(min(2.0, res.fresh_wallet_score + 0.50), 2)
    elif has_fresh:
        res.sybil_pattern = "FRESH_SYBIL"
    elif has_hop2:
        res.sybil_pattern = "HOP2_PENETRATION"
    else:
        res.sybil_pattern = "REGULAR"

    # 1.9 P0-B 双重门禁: 低流水覆盖率 (< MIN_FLOW_COVERAGE) 拦截正向吸筹加分
    _min_cov = float(os.getenv("MIN_FLOW_COVERAGE", "0.50"))
    _low_cov = res.flow_coverage < _min_cov or res.coverage_gate == "INSUFFICIENT_FLOW_COVERAGE"
    if _low_cov:
        res.coverage_gate = "INSUFFICIENT_FLOW_COVERAGE"
        if res.master_score > 0:
            res.master_score = 0.0
            res.master_signal = ""
        if res.unified_score > 0:
            res.unified_score = 0.0
            res.unified_signal = ""
        res.hop2_score = 0.0
        res.fresh_wallet_score = 0.0

    # 2. 汇总基础总分
    raw_total = res.master_score + res.opus_score + res.unified_score + res.whale_score + res.cb_score + res.hop2_score + res.fresh_wallet_score
    res.meta_score = round(raw_total, 2)
    res.engine_hits = sum(1 for s in [res.master_score, res.opus_score, res.unified_score, res.whale_score, res.cb_score] if s > 0)

    # ── 2.1 CEX 资金流拟合集成 (保持 cex_flow_status 判定不变以保 P0 零漂移，诚实化口径文本) ──
    _v2_on_pre = bool(getattr(config, "DRAWDOWN_GATE_V2_ENABLED", False))
    dup_set = {s.upper() for s in (dup_symbols or set())}
    is_dup_sym = bool(sym and sym in dup_set)
    _is_xchain_por = bool(sym in _CROSS_CHAIN_POR_BASES and (t.chain or "").lower() not in _NATIVE_CHAINS.get(sym, set()))
    _cex_map_status = "DUPLICATE_SYMBOL" if is_dup_sym else ("UNVERIFIED_CROSS_CHAIN" if _is_xchain_por else "SYMBOL_PROXY")
    res.cex_mapping_status = _cex_map_status
    token_flows, macro_data, flow_status = load_cex_flow_data()
    flow_info = token_flows.get(sym) if token_flows else None
    
    if flow_info:
        res.cex_flow_net_usd = flow_info.get("net_flow_usd", 0.0)
        res.cex_flow_in_usd = flow_info.get("inflow_usd", 0.0)
        res.cex_flow_out_usd = flow_info.get("outflow_usd", 0.0)
        res.cex_flow_tx_cnt = flow_info.get("tx_count", 0) or 0
        res.cex_qty_net_flow_usd = flow_info.get("qty_net_flow_usd")
        res.cex_val_drift_usd = flow_info.get("valuation_drift_usd")
        res.cex_window_min_h = flow_info.get("window_min_h")
        res.cex_window_max_h = flow_info.get("window_max_h")
        res.cex_exchange_count = flow_info.get("exchange_count")
        _basis = flow_info.get("flow_basis") or "VALUATION_DIFF_PROXY"
        res.cex_flow_basis = f"{_basis}|{_cex_map_status}" if _cex_map_status != "SYMBOL_PROXY" else _basis
        _basis_zh = "币量流" if _basis == "QTY_DELTA_MIDPRICE" else ("链上交易" if _basis == "TX_OBSERVED" else "估值差代理")
        if _cex_map_status != "SYMBOL_PROXY":
            _basis_zh = f"{_basis_zh}·{_cex_map_status}"

        _qty_vs_val_conflict = (
            res.cex_qty_net_flow_usd is not None
            and ((res.cex_qty_net_flow_usd < 0 and res.cex_flow_net_usd > 0) or (res.cex_qty_net_flow_usd > 0 and res.cex_flow_net_usd < 0))
        )
        if _qty_vs_val_conflict:
            _basis_zh = f"{_basis_zh}·币量流与估值差反向"

        _short_cex_win = res.cex_window_min_h is not None and float(res.cex_window_min_h) < 18.0
        if _v2_on_pre:
            # V2.1: 优先原生币量流；短窗或未确认映射一律 NEUTRAL（禁误判抛压也禁误提拔 ULTRA_ACC）
            _eff_cex = float(res.cex_qty_net_flow_usd) if res.cex_qty_net_flow_usd is not None else float(res.cex_flow_net_usd)
            if _short_cex_win or _cex_map_status != "SYMBOL_PROXY":
                res.cex_flow_status = "NEUTRAL"
            elif _eff_cex <= -500_000.0:
                res.cex_flow_status = "OUTFLOW_ACC"
            elif _eff_cex >= 1_000_000.0 or (res.cex_qty_net_flow_usd is None and res.cex_flow_in_usd >= 5_000_000.0):
                res.cex_flow_status = "INFLOW_DUMP"
            else:
                res.cex_flow_status = "NEUTRAL"
        else:
            if res.cex_flow_net_usd <= -500_000.0:
                res.cex_flow_status = "OUTFLOW_ACC"
            elif res.cex_flow_net_usd >= 1_000_000.0 or res.cex_flow_in_usd >= 5_000_000.0:
                res.cex_flow_status = "INFLOW_DUMP"
            else:
                res.cex_flow_status = "NEUTRAL"

        res.cex_flow_disp = _build_cex_flow_disp(
            flow_info=flow_info,
            flow_status=flow_status,
            net_usd=res.cex_flow_net_usd,
            qty_usd=res.cex_qty_net_flow_usd,
            drift_usd=res.cex_val_drift_usd,
            win_min_h=res.cex_window_min_h,
            win_max_h=res.cex_window_max_h,
            is_dup_sym=is_dup_sym,
            sym=sym,
            chain=t.chain,
        )
        res.cex_flow_desc = res.cex_flow_disp if _v2_on_pre else (
            f"-${abs(res.cex_flow_net_usd)/1e6:.2f}M (净流出/{_basis_zh})" if res.cex_flow_status == "OUTFLOW_ACC"
            else (f"+${res.cex_flow_net_usd/1e6:.2f}M (充值抛压/{_basis_zh})" if res.cex_flow_status == "INFLOW_DUMP"
            else (f"{res.cex_flow_net_usd/1e6:+.2f}M ({_basis_zh})" if abs(res.cex_flow_net_usd) >= 1e5 else f"{res.cex_flow_net_usd/1e3:+.0f}K ({_basis_zh})"))
        )
    else:
        res.cex_flow_status = flow_status if flow_status in ("SOURCE_STALE", "DISABLED") else "NEUTRAL"
        if flow_status == "SOURCE_STALE":
            res.cex_flow_desc = "数据熔断"
            res.cex_flow_basis = "SOURCE_STALE"
        else:
            res.cex_flow_desc = "NOT_EVALUATED (无CEX映射)"
            res.cex_flow_basis = "SYMBOL_AGG_UNMAPPED" if is_dup_sym else "NOT_EVALUATED"
        res.cex_flow_disp = _build_cex_flow_disp(
            flow_info=None,
            flow_status=flow_status,
            net_usd=0.0,
            qty_usd=None,
            drift_usd=None,
            win_min_h=None,
            win_max_h=None,
            is_dup_sym=is_dup_sym,
            sym=sym,
            chain=t.chain,
        )

    # ── 2.2 出货风控与结构化原子归因（按 DRAWDOWN_GATE_V2_ENABLED 分流 V1/V2）──
    _v2_on = bool(getattr(config, "DRAWDOWN_GATE_V2_ENABLED", False))
    _stake_gate_on = bool(getattr(config, "LOW_ACC_STAKE_GATE_ENABLED", True))
    _dump_penalty = 0.0
    _c_pen = 0.0
    _o_pen = 0.0
    _cex_only_pen = 0.0
    _dump_reasons = []
    _gate_atoms = []
    _ref_date = getattr(t, "price_ref_date", None)
    _ref_age = getattr(t, "price_ref_age_days", None)
    _as_of_ts = scan_time or getattr(t, "price_as_of_ts", None)
    _ref_tag = f"cum@{_ref_date}(age={_ref_age}d)" if _ref_date else "cum@UNKNOWN"
    _ref_disp = f", 基准{_ref_date}/{_ref_age}d" if (_ref_date and _ref_age is not None) else (f", 基准{_ref_date}" if _ref_date else "")

    # 维度 A: 价格偏离连续平滑惩罚算子（仅 V1 旧模式启用；V2 由 evaluate_drawdown_gate_v2 统一接管）
    if (not _v2_on) and t.price_now_ret is not None and t.price_now_ret <= -30.0:
        p_loss = abs(t.price_now_ret)
        ratio = min(1.0, (p_loss - 30.0) / (70.0 - 30.0))
        p_pen = round(1.0 + 2.0 * ratio, 2)
        _dump_penalty += p_pen
        _gate_atoms.append({
            "code": "CUM_PRICE_LOSS_PEN",
            "actual": round(float(t.price_now_ret), 2),
            "threshold": -30.0,
            "window": _ref_tag,
            "as_of": _as_of_ts,
            "penalty": p_pen,
        })
        if p_pen >= 2.5:
            _dump_reasons.append(f"信号累计暴跌({t.price_now_ret:+.1f}%{_ref_disp})")
        else:
            _dump_reasons.append(f"累计价格偏离({t.price_now_ret:+.1f}%{_ref_disp})")

    # 维度 B: 72h 同源队列持仓衰减
    if t.hold_delta_72h_pct is not None and t.acc_count_latest >= 10 and t.hold_delta_72h_pct <= -5.0:
        h_loss = abs(t.hold_delta_72h_pct)
        ratio = min(1.0, (h_loss - 5.0) / (15.0 - 5.0))
        c_pen = round(0.5 + 1.0 * ratio, 2)
        _c_pen = c_pen
        _dump_penalty += c_pen
        _gate_atoms.append({
            "code": "COHORT_72H_DECAY",
            "actual": round(float(t.hold_delta_72h_pct), 2),
            "threshold": -5.0,
            "window": "72h_cohort",
            "as_of": _as_of_ts,
            "penalty": c_pen,
        })
        if c_pen >= 1.3:
            _dump_reasons.append(f"72h持仓断崖抛售({t.hold_delta_72h_pct:+.1f}%)")
        elif c_pen >= 0.9:
            _dump_reasons.append(f"72h持仓显著流失({t.hold_delta_72h_pct:+.1f}%)")
        else:
            _dump_reasons.append(f"72h持仓轻度松动({t.hold_delta_72h_pct:+.1f}%)")

    # 维度 C: Opus 出货置信度
    if t.opus_verdict in ("SLOW_DISTRIBUTION", "DISTRIBUTING") and t.opus_dist_conf >= 30.0:
        ratio = min(1.0, (t.opus_dist_conf - 30.0) / (60.0 - 30.0))
        o_pen = round(0.5 + 1.0 * ratio, 2)
        _o_pen = o_pen
        _dump_penalty += o_pen
        _gate_atoms.append({
            "code": "OPUS_DIST_CONF",
            "actual": round(float(t.opus_dist_conf), 2),
            "threshold": 30.0,
            "window": "latest_opus",
            "as_of": _as_of_ts,
            "penalty": o_pen,
        })
        _dump_reasons.append(f"opus出货({t.opus_verdict},{t.opus_dist_conf:.0f}%)")

    # 维度 D: 诱多套牢背离算子 (BDC)（仅 V1 旧模式启用）
    if (not _v2_on) and t.price_now_ret is not None and t.price_now_ret <= -50.0:
        h_gain = max(0.0, t.hold_delta_72h_pct or 0.0)
        p_loss_ratio = min(1.0, abs(t.price_now_ret) / 100.0)
        opus_factor = 0.5 + 0.5 * (t.opus_dist_conf / 100.0 if t.opus_verdict in ("SLOW_DISTRIBUTION", "DISTRIBUTING") else 0.0)
        bdc = round(p_loss_ratio * (1.0 - math.exp(-h_gain / 10.0) if h_gain > 0 else 0.5) * opus_factor, 2)
        if bdc >= 0.35 and t.hold_delta_72h_pct is not None and t.hold_delta_72h_pct >= 0:
            _gate_atoms.append({
                "code": "BDC_DIVERGENCE",
                "actual": bdc,
                "threshold": 0.35,
                "window": "72h_vs_cum",
                "as_of": _as_of_ts,
                "penalty": 0.0,
            })
            _dump_reasons.append(f"诱多套牢背离(BDC={bdc:.2f},局部持币{t.hold_delta_72h_pct:+.1f}% vs 破位{t.price_now_ret:+.1f}%)")

    # ── 维度 E: 逐个原子拆开写入（未命中 CEX_INFLOW_DUMP 严禁出现 CEX充值 / 充值抛压 / 充值套现）──
    is_breakdown = False
    if (not _v2_on) and t.price_now_ret is not None and t.price_now_ret <= -18.0:
        hit_cex_inflow = (res.cex_flow_status == "INFLOW_DUMP")
        hit_vl = (t.vl_ratio > 12.0)
        hit_drop50 = (t.price_now_ret <= -50.0)
        if hit_cex_inflow or hit_vl or hit_drop50:
            is_breakdown = True
            _dump_penalty += 2.50
            ret_disp = f"{t.price_now_ret:+.1f}%"
            _pen_assigned = False
            if hit_cex_inflow:
                _gate_atoms.append({
                    "code": "CEX_INFLOW_DUMP",
                    "actual": round(float(res.cex_flow_net_usd), 2),
                    "threshold": 1000000.0,
                    "window": f"{res.cex_window_min_h or 18}-{res.cex_window_max_h or 30}h",
                    "as_of": _as_of_ts,
                    "penalty": 2.50,
                    "basis": res.cex_flow_basis,
                })
                _pen_assigned = True
                _cex_note = f", basis={res.cex_flow_basis}"
                if res.cex_qty_net_flow_usd is not None and ((res.cex_qty_net_flow_usd < 0 and res.cex_flow_net_usd > 0) or (res.cex_qty_net_flow_usd > 0 and res.cex_flow_net_usd < 0)):
                    _cex_note += ", 币量流与估值差反向"
                _dump_reasons.append(f"CEX充值净流入(+${res.cex_flow_net_usd/1e6:.2f}M{_cex_note})")
            if hit_vl:
                _gate_atoms.append({
                    "code": "VL_RATIO_HIGH",
                    "actual": round(float(t.vl_ratio), 2),
                    "threshold": 12.0,
                    "window": "24h",
                    "as_of": _as_of_ts,
                    "penalty": 0.0 if _pen_assigned else 2.50,
                })
                _pen_assigned = True
                _dump_reasons.append(f"高换手异常(V/L={t.vl_ratio:.1f}x)")
            if hit_drop50:
                _gate_atoms.append({
                    "code": "CUM_PRICE_DROP_50",
                    "actual": round(float(t.price_now_ret), 2),
                    "threshold": -50.0,
                    "window": _ref_tag,
                    "as_of": _as_of_ts,
                    "penalty": 0.0 if _pen_assigned else 2.50,
                })
                _dump_reasons.append(f"累计收益破位({ret_disp}, 仅价格规则)")

    # 透传偏离度数据供报告层展示
    res.price_now_ret = t.price_now_ret
    res.hold_delta_72h_pct = t.hold_delta_72h_pct
    res.hold_delta_72h_cst_pct = getattr(t, "hold_delta_72h_cst_pct", None)
    res.hold_delta_72h_clean_pct = getattr(t, "hold_delta_72h_clean_pct", None)
    res.cohort_inter_cnt = int(getattr(t, "cohort_inter_cnt", 0) or 0)
    res.price_ref_date = getattr(t, "price_ref_date", None)
    res.price_ref_age_days = getattr(t, "price_ref_age_days", None)
    res.rolling_7d_ret = getattr(t, "rolling_7d_ret", None)
    res.acc_count_latest = t.acc_count_latest
    res.acc_hold_pct = getattr(t, "acc_hold_pct", None)

    # 透传同刻无穿越行情并统一运行 evaluate_drawdown_gate_v2（V1 模式仅影子落列；V2 模式正式接管）
    res.price_as_of_ts = getattr(t, "price_as_of_ts", None)
    res.ret_24h_asof = getattr(t, "ret_24h_asof", None)
    res.rolling_7d_ret_strict = getattr(t, "rolling_7d_ret_strict", None)
    res.drawdown_30d_pct = getattr(t, "drawdown_30d_pct", None)
    _shadow_res = {
        "shadow_gate_status": "NOT_EVALUATED",
        "shadow_verdict_v2": "NOT_EVALUATED",
        "is_breakdown": False,
        "price_penalty": 0.0,
        "price_drawdown_gate": "NOT_EVALUATED",
        "gate_atoms_v2": [],
        "reasons_v2": [],
        "stake_tier": "NOT_EVALUATED",
    }
    try:
        from asof_price_metrics import evaluate_drawdown_gate_v2
        res.avail_peak_dd_pct = getattr(t, "avail_peak_dd_pct", None)
        res.avail_span_days = getattr(t, "avail_span_days", None)
        res.price_staleness = getattr(t, "price_staleness", "NOT_EVALUATED")
        res.price_completeness = getattr(t, "price_completeness", "NOT_EVALUATED")
        res.rule_version = "V2.1" if _v2_on else "V1_ROLLBACK"
        _shadow_res = evaluate_drawdown_gate_v2(
            {
                "ret_24h_asof": res.ret_24h_asof,
                "rolling_7d_ret_strict": res.rolling_7d_ret_strict,
                "drawdown_30d_pct": res.drawdown_30d_pct,
                "price_as_of_ts": res.price_as_of_ts,
                "avail_peak_dd_pct": res.avail_peak_dd_pct,
                "avail_span_days": res.avail_span_days,
            },
            cex_qty_net_flow_usd=res.cex_qty_net_flow_usd,
            cex_val_net_flow_usd=res.cex_flow_net_usd if flow_info else None,
            cex_window_min_h=res.cex_window_min_h,
            cex_window_max_h=res.cex_window_max_h,
            cex_mapping_status=_cex_map_status,
            vl_ratio=t.vl_ratio,
            cum_ret=t.price_now_ret,
            acc_hold_pct=res.acc_hold_pct,
            is_dup_sym=is_dup_sym,
            as_of_ts=_as_of_ts,
            r7_breakdown_pct=float(getattr(config, "V2_R7_BREAKDOWN_PCT", -15.0)),
            dd30_breakdown_pct=float(getattr(config, "V2_DD30_BREAKDOWN_PCT", -30.0)),
            dd30_warn_pct=float(getattr(config, "V2_DD30_WARN_PCT", -20.0)),
            r24_crash_pct=float(getattr(config, "V2_R24_CRASH_PCT", -20.0)),
            cex_qty_inflow_usd=float(getattr(config, "V2_CEX_QTY_INFLOW_USD", 1_000_000.0)),
            micro_acc_veto_pct=float(getattr(config, "V2_MICRO_ACC_VETO_PCT", 1.0)),
            low_acc_cap_pct=float(getattr(config, "V2_LOW_ACC_CAP_PCT", 2.5)),
        )
        res.shadow_gate_status = _shadow_res["shadow_gate_status"]
        res.shadow_verdict_v2 = _shadow_res["shadow_verdict_v2"]
        res.stake_tier = _shadow_res.get("stake_tier", "NOT_EVALUATED")
    except Exception:
        res.shadow_gate_status = "NOT_EVALUATED"
        res.shadow_verdict_v2 = "NOT_EVALUATED"
        res.stake_tier = "NOT_EVALUATED"

    if _v2_on:
        is_breakdown = bool(_shadow_res.get("is_breakdown", False))
        _v2_pen = float(_shadow_res.get("price_penalty", 0.0) or 0.0)
        if _v2_pen > 0:
            _dump_penalty += _v2_pen
        _gate_atoms.extend(_shadow_res.get("gate_atoms_v2", []))
        _dump_reasons.extend(_shadow_res.get("reasons_v2", []))

    _micro_veto_hit = False
    _low_cap_hit = False
    _pre_stake_score = round(res.meta_score - _dump_penalty, 2)
    if _v2_on and _stake_gate_on and (not is_breakdown) and _pre_stake_score >= 3.0:
        if res.stake_tier == "LOW_ACC_STAKE_CAP":
            _low_cap_hit = True
            _dump_penalty += 0.80
            _gate_atoms.append({
                "code": "LOW_ACC_STAKE_CAP",
                "actual": round(float(res.acc_hold_pct), 4) if res.acc_hold_pct is not None else None,
                "threshold": float(getattr(config, "V2_LOW_ACC_CAP_PCT", 2.5)),
                "window": "latest_snapshot",
                "as_of": _as_of_ts,
                "penalty": 0.80,
            })
            _dump_reasons.append(f"吸筹持仓占比偏低({res.acc_hold_pct:.2f}%<{float(getattr(config, 'V2_LOW_ACC_CAP_PCT', 2.5)):.1f}%, 限制L1晋升)")
        elif res.stake_tier == "MICRO_ACC_STAKE_VETO":
            _micro_veto_hit = True
            _gate_atoms.append({
                "code": "MICRO_ACC_STAKE_VETO",
                "actual": round(float(res.acc_hold_pct), 4) if res.acc_hold_pct is not None else None,
                "threshold": float(getattr(config, "V2_MICRO_ACC_VETO_PCT", 1.0)),
                "window": "latest_snapshot",
                "as_of": _as_of_ts,
                "penalty": 0.0,
            })
            _dump_reasons.append(f"微仓分散吸筹({res.acc_hold_pct:.2f}%<{float(getattr(config, 'V2_MICRO_ACC_VETO_PCT', 1.0)):.1f}%, 抑制ACC信号)")

    res.gate_atoms = _gate_atoms
    res.gate_atoms_json = json.dumps(_gate_atoms, ensure_ascii=False)
    if _dump_penalty > 0:
        res.meta_score = round(res.meta_score - _dump_penalty, 2)
        res.dump_penalty = round(_dump_penalty, 2)
    if _dump_reasons:
        res.dump_reasons = "; ".join(_dump_reasons)

    # C2-2 正交纯链上筹码分与 verdict（剥离价格破位与微仓扣分；V2 下有原生币量流且无流入时不误扣 _cex_only_pen）
    if _v2_on:
        if any(a.get("code") == "CEX_QTY_INFLOW_PRESSURE" for a in _gate_atoms):
            _cex_only_pen = 2.50
    elif res.cex_flow_status == "INFLOW_DUMP":
        _cex_only_pen = 2.50
    res.chain_flow_score = round(raw_total - _c_pen - _o_pen - _cex_only_pen, 2)
    res.opus_scale_tag = "LEGACY_REL_PCT"
    if _low_cov and res.chain_flow_score >= 3.0:
        res.chain_flow_verdict = "INSUFFICIENT_FLOW_COVERAGE"
    elif res.chain_flow_score >= 3.0:
        res.chain_flow_verdict = "ACC"
    elif res.chain_flow_score <= -2.0:
        res.chain_flow_verdict = "DIST"
    else:
        res.chain_flow_verdict = "NEUTRAL"

    if _v2_on:
        res.price_drawdown_gate = _shadow_res.get("price_drawdown_gate", "NOT_EVALUATED")
        res.gate_source = "GATE_V2" if is_breakdown else "NONE"
    else:
        if t.price_now_ret is None:
            res.price_drawdown_gate = "NOT_EVALUATED"
        elif t.price_now_ret <= -70.0:
            res.price_drawdown_gate = "DECAY_70"
        elif t.price_now_ret <= -50.0:
            res.price_drawdown_gate = "DECAY_50"
        elif t.price_now_ret <= -15.0:
            res.price_drawdown_gate = "WARN_15"
        else:
            res.price_drawdown_gate = "PASS"
        res.gate_source = "ARBITRATOR" if is_breakdown else "NONE"

    # 3. 判定 meta_verdict & stage（含 V2.1 缺测与过期报价晋级封顶）
    _asof_eval = bool(getattr(t, "asof_evaluated", False))
    _missing_win_cnt = sum(1 for _w in (res.ret_24h_asof, res.rolling_7d_ret_strict, res.drawdown_30d_pct) if _w is None)
    _stale_quote_hit = bool(_v2_on and _asof_eval and res.price_staleness == "STALE_24H")
    _missing_cap_hit = bool(_v2_on and _asof_eval and _missing_win_cnt >= 2)
    _incomplete_px_hit = bool(_v2_on and _asof_eval and (res.price_completeness != "COMPLETE" or res.price_staleness != "FRESH"))
    _evidence_cap_hit = False

    is_force_dist = (not _v2_on) and (t.price_now_ret is not None and t.price_now_ret <= -70.0)
    if is_breakdown:
        res.meta_verdict = "DIST"
        res.stage = "DISTRIBUTING"
        res.lifecycle_status = "DECAY_BREAKDOWN"
        res.fit_action_guide = "一票否决阻断 / 严禁抄底"
    elif _low_cov and res.meta_score >= 3.0 and not is_force_dist:
        res.meta_verdict = "INSUFFICIENT_FLOW_COVERAGE"
        res.stage = "WATCHLIST"
        res.lifecycle_status = "INSUFFICIENT_FLOW_COVERAGE"
        res.fit_action_guide = "新入池流水覆盖不足(<50%)，仅作观察等待补齐基线"
    elif _micro_veto_hit:
        res.meta_verdict = "NEUTRAL"
        res.stage = "WATCHLIST"
        res.lifecycle_status = "NORMAL"
        res.fit_action_guide = "微仓分散吸筹(<1.0%)，仅观察不介入"
    elif res.meta_score >= 3.0 and not is_force_dist:
        if _stale_quote_hit or _missing_cap_hit:
            _evidence_cap_hit = True
            _ev_code = "QUOTE_STALE_24H" if _stale_quote_hit else "PENDING_PRICE_EVIDENCE"
            _ev_msg = "报价滞后超24h，禁止ACC晋级" if _stale_quote_hit else f"价格窗口缺失({_missing_win_cnt}/3)，封顶观察等待补齐证据"
            _gate_atoms.append({"code": _ev_code, "actual": _missing_win_cnt, "threshold": 2, "window": res.price_staleness, "as_of": _as_of_ts, "penalty": 0.0})
            res.gate_atoms = _gate_atoms
            res.gate_atoms_json = json.dumps(_gate_atoms, ensure_ascii=False)
            res.dump_reasons = f"{res.dump_reasons}; {_ev_msg}".strip("; ")
            res.meta_verdict = "NEUTRAL"
            res.stage = "WATCHLIST"
            res.lifecycle_status = "NORMAL"
            res.fit_action_guide = _ev_msg
        else:
            res.meta_verdict = "ACC"
            res.stage = "ACCUMULATING"
    elif res.meta_score <= -2.0 or is_force_dist:
        res.meta_verdict = "DIST"
        res.stage = "DISTRIBUTING"
    else:
        res.meta_verdict = "NEUTRAL"
        res.stage = "WATCHLIST" if res.engine_hits >= 1 else "NEUTRAL"

    # 4. 拟合生命周期状态判定与纠偏（纯特征驱动，彻底移除代币白/黑名单特权）
    if _v2_on:
        _stake_ok_ultra = (not _stake_gate_on) or (res.stake_tier == "PASS" if _asof_eval else res.stake_tier in ("PASS", "NOT_EVALUATED"))
        _px_ok_ultra = (not _incomplete_px_hit) and (res.rolling_7d_ret_strict is None or res.rolling_7d_ret_strict > -8.0) and (res.drawdown_30d_pct is None or res.drawdown_30d_pct > -20.0)
        if (not _low_cov) and (not _micro_veto_hit) and (not _evidence_cap_hit) and res.meta_score >= 7.0 and res.cex_flow_status in ("OUTFLOW_ACC", "NEUTRAL"):
            if not is_breakdown and _stake_ok_ultra and _px_ok_ultra:
                res.lifecycle_status = "ULTRA_ACC"
                res.fit_action_guide = "现货分批建仓 / 中长线持有"
        _overheat_ret = res.rolling_7d_ret_strict if res.rolling_7d_ret_strict is not None else t.price_now_ret
        _overheat_thr = 40.0 if res.rolling_7d_ret_strict is not None else 50.0
        if (not is_breakdown) and (not _micro_veto_hit) and res.meta_score >= 8.0 and _overheat_ret is not None and _overheat_ret >= _overheat_thr and getattr(t, "series_std", 0) >= 1.2:
            res.lifecycle_status = "OVERHEATING"
            res.fit_action_guide = "现货高位止盈 / 规避追高"
    else:
        if (not _low_cov) and res.meta_score >= 7.0 and res.cex_flow_status in ("OUTFLOW_ACC", "NEUTRAL"):
            if not is_breakdown and (t.price_now_ret is None or t.price_now_ret > -15.0):
                res.lifecycle_status = "ULTRA_ACC"
                res.fit_action_guide = "现货分批建仓 / 中长线持有"
        if res.meta_score >= 8.0 and t.price_now_ret is not None and t.price_now_ret >= 50.0 and getattr(t, "series_std", 0) >= 1.2:
            res.lifecycle_status = "OVERHEATING"
            res.fit_action_guide = "现货高位止盈 / 规避追高"

    # 4.5 真实计算 meta_score_smooth 与 resilience_index / resilience_norm
    hist_scores = list(getattr(t, "hist_scores", []) or [])
    if not hist_scores and conn is not None:
        try:
            _vf_q = _version_family_clause(conn, _v2_on)
            q_rows = conn.execute(
                f"""SELECT meta_score FROM meta_snapshots
                   WHERE chain = ? AND lower(token_address) = lower(?) AND scan_time < ?{_vf_q}
                   ORDER BY scan_time DESC LIMIT 4""",
                (t.chain, t.token_address, scan_time or "9999-12-31")
            ).fetchall()
            hist_scores = [float(r[0]) for r in q_rows[::-1] if r[0] is not None]
        except Exception:
            hist_scores = []
    seq = hist_scores[-4:] + [res.meta_score]
    weights = list(range(1, len(seq) + 1))
    res.meta_score_smooth = round(sum(w * v for w, v in zip(weights, seq)) / sum(weights), 2)

    raw_resilience = getattr(t, "resilience_index", None)
    if raw_resilience is None:
        if t.price_now_ret is not None and t.retention_7d > 0:
            raw_resilience = t.price_now_ret / max(1.0 - t.retention_7d / 100.0, 0.01)
        elif t.price_now_ret is not None:
            raw_resilience = t.price_now_ret
        else:
            raw_resilience = res.meta_score * 10.0
    res.resilience_index = round(float(raw_resilience), 2)
    norm_val = calculate_resilience_norm(res.resilience_index / 100.0)
    res.resilience_norm = norm_val if norm_val is not None else 0.5

    # 5. 置信度梯队评定与真实连续吸筹轮次透传
    prev_consec = get_prev_consec_acc(conn, t.chain, t.token_address, before_scan_time=scan_time, version_family=("V2" if _v2_on else "V1"))
    res.consec_acc = prev_consec + 1 if res.meta_verdict == "ACC" else 0
    res.series_std = float(getattr(t, "series_std", 0.0) or 0.0)
    if _low_cov and res.meta_verdict != "DIST":
        res.confidence_tier = "L3-Watch"
    elif _micro_veto_hit:
        res.confidence_tier = "WATCH"
    else:
        res.confidence_tier = determine_confidence_tier(
            t, res.meta_score, res.engine_hits, res.consec_acc,
            lifecycle_status=res.lifecycle_status,
            cex_flow_status="NEUTRAL" if (_v2_on and not any(a.get("code") == "CEX_QTY_INFLOW_PRESSURE" for a in _gate_atoms)) else res.cex_flow_status,
            price_ret=None if _v2_on else t.price_now_ret
        )
        if _evidence_cap_hit:
            res.confidence_tier = "L3-Watch"
        elif (_low_cap_hit or _incomplete_px_hit) and res.confidence_tier in ("L1-Alpha", "L1-Squeeze", "L1-Special"):
            res.confidence_tier = "L2-Bet"

    # 校准分初值赋值（V2 破位已在 arbitrator 单次扣完 2.50~4.00，不再叠扣 -1.20）
    if res.lifecycle_status == "ULTRA_ACC":
        res.fit_score_delta = 1.10
    elif res.lifecycle_status == "OVERHEATING":
        res.fit_score_delta = -0.50
    elif res.lifecycle_status == "DECAY_BREAKDOWN":
        res.fit_score_delta = 0.0 if _v2_on else -1.20
    else:
        res.fit_score_delta = 0.0
    res.calibrated_score = round(max(0.0, res.meta_score + res.fit_score_delta), 2)

    return res


# 兼容别名
run_arbitration = arbitrate

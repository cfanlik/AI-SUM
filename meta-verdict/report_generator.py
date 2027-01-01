"""
meta-verdict 报告生成器 (Master Cockpit 决策总控驾驶舱终极标准版)
四屏标准输出 (红绿灯单行表格 + 六维全景面板 + 5轮多快照拟合 + 全局 Tips 规范)
所有表格代币列统一命名为【代币】且单元格纯净输出，100% 触发前端【60天持币正相关性 (ρ)】详情抽屉
"""
from __future__ import annotations
import os
import sys
import logging
from datetime import datetime
from pathlib import Path
from arbitrator import MetaResult
from trend_analyzer import TrendReport
import config

logger = logging.getLogger("meta-verdict")

STAGE_LABEL = {
    "CONTROLLED":   "🔒 极度控盘",
    "ACCUMULATING": "🎯 吸筹中",
    "WATCHLIST":    "👀 观察中",
    "DISTRIBUTING": "💀 派发中",
    "NEUTRAL":      "─ 中性",
}


def format_price(val) -> str:
    if val is None:
        return "—"
    try:
        val = float(val)
    except (ValueError, TypeError):
        return "—"
    if val == 0:
        return "0"
    if val >= 1:
        return f"${val:.2f}"
    if val >= 0.01:
        return f"${val:.4f}"
    s = f"{val:.8f}".rstrip('0')
    if s.endswith('.'):
        s = s[:-1]
    if s == "0" or float(s) == 0:
        return f"${val:.2e}"
    return f"${s}"


def escape_md_cell(val) -> str:
    """转义 Markdown 表格单元格内容：去除换行，将内部裸 | 替换为 · 防拆列。"""
    if val is None:
        return ""
    s = str(val).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return s.replace("|", "·")


def format_token_cell(symbol: str, chain: str) -> str:
    """标准代币列格式化，兼顾 60天持币抽屉触发与跨链区分"""
    sym = (symbol or "?").upper()
    ch = (chain or "").lower()
    if ch and ch != "bsc":
        return f"**{sym} [{ch.upper()}]**"
    return f"**{sym}**"

def _render_screen8_table(items: list[dict]) -> list[str]:
    lines = [
        "| 梯队 | 代币 | 基础仲裁分 | 拟合校准分 (Δ) | 连续吸筹 (consec) | 7d留存锁仓 | 引擎分歧 (σ) | 生命周期状态 | 操作指引 |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    if not items:
        lines.append("| — | *暂无入选标的* | — | — | — | — | — | — | — |")
        return lines

    for d in items:
        tok_cell = format_token_cell(d.get("token_symbol", ""), d.get("chain", ""))
        delta_val = d.get("fit_delta", 0.0)
        delta_str = f"+{delta_val:.2f}" if delta_val >= 0 else f"{delta_val:.2f}"
        calib_str = f"**{d.get('calibrated_score', 0.0):.2f}** ({delta_str})"
        status_badge = d.get("lifecycle_status", "NORMAL")
        if status_badge == "OVERHEATING":
            status_badge = "🔴 **过热预警**"
        elif status_badge == "ACCELERATING":
            status_badge = "🟢 **加速蓄力**"
        elif status_badge == "HIGH_DIVERGENCE":
            status_badge = "⚠️ **高分歧**"
        elif status_badge == "DENIED":
            status_badge = "🚫 **一票否决**"
        elif status_badge == "DIST_WARN":
            status_badge = "⚠️ **出货阻断**"
        elif status_badge == "CHURN_ALERT":
            status_badge = "⚠️ **筹码松动**"
        lines.append(
            f"| `{escape_md_cell(d.get('confidence_tier', 'L3-Watch'))}` | {escape_md_cell(tok_cell)} | {d.get('meta_score', 0.0):.2f} | {escape_md_cell(calib_str)} | {d.get('consec_acc', 0)} 轮 | {d.get('retention_7d', 0.0):.1f}% | {d.get('score_sigma', 0.0):.2f} | {escape_md_cell(status_badge)} | {escape_md_cell(d.get('action_guide', ''))} |"
        )
    return lines


def generate_report(
    acc_list: list[MetaResult],
    dist_list: list[MetaResult],
    all_count: int,
    scan_time: str,
    trend: TrendReport = None,
    health: list[dict] = None,
    conflicts: list = None,
    all_arbitrated: list[MetaResult] = None,
    screen7_data: list[dict] = None,
    screen8_data: list[dict] | dict = None,
    output_dir: str | Path | None = None,
    write_files: bool = True,
) -> str:
    """终端 + MD 双输出 (四屏标准决策驾驶舱)"""

    # P0-B: 正式第一屏 / 第二屏 ACC 榜仅纳入 flow_coverage >= 0.50 的成熟标的
    _min_cov_rg = float(os.getenv("MIN_FLOW_COVERAGE", "0.50"))
    def _is_low_cov(x) -> bool:
        return (
            getattr(x, "coverage_gate", "PASS") == "INSUFFICIENT_FLOW_COVERAGE"
            or float(getattr(x, "flow_coverage", 1.0)) < _min_cov_rg
        )
    mature_acc_list = [r for r in acc_list if not _is_low_cov(r)]
    all_ranked = mature_acc_list + [r for r in dist_list if r not in mature_acc_list]
    all_ranked.sort(key=lambda x: x.meta_score, reverse=True)

    # P0-C: 动态计算在线引擎状态（4/5 vs 5/5）
    _cb_online = False
    if health:
        for _h in health:
            if _h.get("engine") in ("cost_basis", "cost-basis") and _h.get("status") == "✅":
                _cb_online = True
                break
    _pool_all = all_arbitrated if all_arbitrated else (acc_list + dist_list)
    if not _cb_online and _pool_all:
        _cb_online = any(bool(getattr(x, "cb_engine_online", False)) for x in _pool_all)
    _engine_status_str = "🏥 5/5 引擎在线" if _cb_online else "🏥 4/5 引擎在线 (cost-basis 停用, C2 均价补位)"

    # ── 1. 终端概览 ──
    print(f"\n{'='*80}")
    print(f"🔮 Meta-Verdict 决策总控驾驶舱 (Master Cockpit) | {scan_time}")
    print(f"   有效评估: {all_count} | 🎯 吸筹共振: {len(mature_acc_list)} | 💀 出货派发: {len(dist_list)}")
    print(f"{'='*80}")

    # ── 2. 分类红绿灯标的 ──
    # ── 2. 分类红绿灯标的 (含 CEX 资金流拟合与出货/过热拦截) ──
    l1_alpha = [r for r in all_ranked if r.confidence_tier == "L1-Alpha" and getattr(r, "lifecycle_status", "") != "OVERHEATING"]
    l1_squeeze = [r for r in all_ranked if r.confidence_tier == "L1-Squeeze"]
    l1_special = [r for r in all_ranked if r.confidence_tier == "L1-Special"]
    overheating = [r for r in all_ranked if getattr(r, "lifecycle_status", "") == "OVERHEATING"]
    breakdown_blocked = [r for r in all_ranked if getattr(r, "lifecycle_status", "") == "DECAY_BREAKDOWN"]
    dump_rug = [r for r in all_ranked if (r.meta_verdict == "DIST" or r.confidence_tier == "DENIED") and r not in breakdown_blocked]

    # 获取宏观水温
    from arbitrator import load_cex_flow_data
    _, macro_info, flow_status = load_cex_flow_data()
    tide_val = macro_info.get("stablecoin_tide", 0.0) / 1e6
    tide_str = f"${tide_val:+.2f}M" if tide_val != 0 else "—"

    # ── 3. 构造 Markdown 报表 ──
    md_lines = [
        f"# 🔮 Meta-Verdict 全局决策总控驾驶舱 (Master Cockpit) — {scan_time}",
        f"",
        f"> **全局概览**: 纳入评估代币 `{all_count}` 个 | 🎯 吸筹共振 `{len(mature_acc_list)}` 个 | 💀 派发出货 `{len(dist_list)}` 个 | 🌊 稳定币潮汐 `{tide_str}` | {_engine_status_str}",
        f"> **交互说明**: 点击任意表格中的【代币】名称，即可在右侧弹出查看 **🔥 60天持币正相关性 (ρ)** 真实面积图、生命周期及积分时序。",
        f"",
        f"---",
        f"",
        f"## 🚦 第一屏：全局红绿灯决策态势 (Executive Traffic Lights)",
        f"",
        f"| 决策分类 | 代币 | 仲裁 / 校准分 (链上轨) | 现价 (24h/7d/30d回撤 \\| 旧累计@基准日) | CEX 储备变化 (币量流/估值差代理) | 拟合生命周期 (Δfit / 影子v2) | 命中原子条件 | 推荐应对策略 |",
        f"| :--- | :--- | :---: | :---: | :---: | :---: | :--- | :--- |",
    ]

    def _render_s1_row(category: str, r, default_reason: str, default_strategy: str) -> str:
        tok_str = format_token_cell(r.token_symbol, r.chain)
        _cf_s = getattr(r, "chain_flow_score", None)
        _cf_v = getattr(r, "chain_flow_verdict", "NOT_EVALUATED")
        _cf_str = f"{_cf_s:.2f}/{_cf_v}" if _cf_s is not None else f"{_cf_v}"
        score_pair = f"**{r.meta_score:.2f}** / **{getattr(r, 'calibrated_score', r.meta_score):.2f}** ({_cf_str})"
        
        p_val = getattr(r, "price_usd", 0.0) or getattr(r, "cb_gecko_price", 0.0)
        p_str = format_price(p_val) if p_val > 0 else "—"
        _r24 = getattr(r, "ret_24h_asof", None)
        _r7s = getattr(r, "rolling_7d_ret_strict", None)
        _dd30 = getattr(r, "drawdown_30d_pct", None)
        _r24_s = f"{_r24:+.1f}%" if _r24 is not None else "N/A"
        _r7_s = f"{_r7s:+.1f}%" if _r7s is not None else "N/A"
        _avail_dd = getattr(r, "avail_peak_dd_pct", None)
        _avail_sp = getattr(r, "avail_span_days", None)
        _stale_tag = " STALE_24H" if getattr(r, "price_staleness", "") == "STALE_24H" else ""
        if _dd30 is not None:
            _dd30_s = f"30dDD:{_dd30:+.1f}%{_stale_tag}"
        elif _avail_dd is not None and _avail_sp is not None:
            _dd30_s = f"availDD({_avail_sp:.0f}d):{_avail_dd:+.1f}%{_stale_tag}"
        else:
            _dd30_s = f"30dDD:N/A{_stale_tag}"
        ret_val = getattr(r, "price_now_ret", None)
        _ref_d = getattr(r, "price_ref_date", None)
        _ref_age = getattr(r, "price_ref_age_days", None)
        _cum_s = f"{ret_val:+.1f}%" if ret_val is not None else "N/A"
        if _ref_d and _ref_age is not None:
            _cum_s = f"{_cum_s}@{_ref_d}/{_ref_age}d"
        elif _ref_d:
            _cum_s = f"{_cum_s}@{_ref_d}"
        price_disp = f"{p_str} ({_r24_s}/{_r7_s}/30dDD:{_dd30_s} \\| 旧:{_cum_s})"

        cex_disp = escape_md_cell(getattr(r, "cex_flow_disp", "") or getattr(r, "cex_flow_desc", "") or "NOT_EVALUATED (无CEX映射)")

        status = getattr(r, "lifecycle_status", "NORMAL")
        delta = getattr(r, "fit_score_delta", 0.0)
        _sh_st = getattr(r, "shadow_gate_status", "NOT_EVALUATED")
        fit_disp = f"`{status}` ({delta:+.2f}) / 影:{_sh_st}"

        _raw_dump = getattr(r, "dump_reasons", "")
        _atoms = getattr(r, "gate_atoms", None) or []
        _atom_codes = ",".join(a.get("code", "") for a in _atoms if a.get("code"))
        if "拦截" in category or "误判" in category or "死池" in category or "破位" in category:
            reason = _raw_dump or (f"命中原子: {_atom_codes}" if _atom_codes else (default_reason or "证据缺失 (NOT_EVALUATED)"))
        else:
            reason = default_reason or _raw_dump or "证据缺失 (NOT_EVALUATED)"
        strategy = getattr(r, "fit_action_guide", "") or default_strategy

        return f"| **{escape_md_cell(category)}** | {escape_md_cell(tok_str)} | {escape_md_cell(score_pair)} | {price_disp} | {cex_disp} | {escape_md_cell(fit_disp)} | {escape_md_cell(reason)} | {escape_md_cell(strategy)} |"

    # 1. 稳健真金 (L1-Alpha)
    for r in l1_alpha[:5]:
        reason = "真金持续死锁加仓，走势极其稳健"
        if getattr(r, "lifecycle_status", "") == "ULTRA_ACC":
            if getattr(r, "cex_flow_status", "") == "OUTFLOW_ACC":
                reason = "CEX 储备净流出与链上真金吸筹共振"
            else:
                reason = "链上真金持续吸筹共振 (CEX未达净流出或未映射)"
        md_lines.append(_render_s1_row("🚀 L1-Alpha (稳健真金)", r, reason, "现货分批建仓 / 中长线持有"))

    # 2. 轧空博弈 (L1-Squeeze)
    for r in l1_squeeze[:3]:
        md_lines.append(_render_s1_row("⚡ L1-Squeeze (轧空博弈)", r, "极浅池高换手轧空，筹码向CEX归集", "仅限短线带止损博弈，严禁长线死锁"))

    # 3. 高位过热纠偏（如实渲染触发原因，严禁硬套“暴涨”静态文案）
    for r in overheating[:3]:
        _oh_parts = []
        _r7_o = getattr(r, "rolling_7d_ret_strict", None)
        _r24_o = getattr(r, "ret_24h_asof", None)
        _c_acc = int(getattr(r, "consec_acc", 0) or 0)
        _sig_o = float(getattr(r, "series_std", 0.0) or 0.0)
        if _r7_o is not None:
            _oh_parts.append(f"近7d={_r7_o:+.1f}%")
        if _r24_o is not None:
            _oh_parts.append(f"24h={_r24_o:+.1f}%")
        _oh_parts.append(f"score={r.meta_score:.2f}, consec={_c_acc}, σ={_sig_o:.2f}")
        _oh_guide = getattr(r, "fit_action_guide", "") or "高位风险提示 / 规避追高"
        _oh_reason = f"{_oh_guide} ({', '.join(_oh_parts)})"
        md_lines.append(_render_s1_row("⚠️ 高位过热 (止盈)", r, _oh_reason, _oh_guide))

    # 4. 致命破位拦截（严格由真实原子原因渲染，严禁虚假充值兜底）
    for r in breakdown_blocked[:5]:
        _atoms = getattr(r, "gate_atoms", None) or []
        _atom_codes = ",".join(a.get("code", "") for a in _atoms if a.get("code"))
        reason = getattr(r, "dump_reasons", "") or (f"命中原子: {_atom_codes}" if _atom_codes else "证据缺失 (NOT_EVALUATED)")
        md_lines.append(_render_s1_row("🛑 致命破位 (拦截)", r, reason, "一票否决阻断 / 严禁抄底"))

    # 5. 严重看涨误判与集中出货
    for r in dump_rug[:5]:
        if r.price_now_ret is not None and r.price_now_ret <= -70.0:
            category = "💀 严重看涨误判"
            strategy = "认亏止损 / 永久移出观察池"
            reason = f"信号首发至今累计跌幅 {r.price_now_ret:+.1f}%"
        elif r.dump_penalty >= 2.0 or (r.hold_delta_72h_pct is not None and r.hold_delta_72h_pct <= -15.0):
            category = "🚨 主力集中出货"
            strategy = "触发风控拦截 / 严禁做多抄底"
            reason = r.dump_reasons or "72h同源队列持仓断崖流失"
        elif getattr(r, "cex_flow_status", "") == "INFLOW_DUMP" and r.meta_score >= 6.0:
            category = "🚨 诱多充值背离"
            strategy = "风控拦截 / 严禁介入"
            flow_desc = getattr(r, "cex_flow_desc", "突发大额充值")
            reason = f"DEX强吸筹({r.meta_score:.2f}分)但CEX突发充值抛压({flow_desc})"
        else:
            category = "⚠️ 动能衰竭破位"
            strategy = "暂停加仓 / 严格执行止损"
            reason = r.dump_reasons or "仲裁分转负 (证据缺失: NOT_EVALUATED)"

        md_lines.append(_render_s1_row(category, r, reason, strategy))

    md_lines.extend([
        f"",
        f"---",
        f"",
        f"## 📊 第二屏：六维量化超级全景总面板 (Executive Master Grid)",
        f"",
        f"| 排名 | 代币 | 仲裁分 | 决策梯队 | 5 轮时序轨迹 (σ) | 换手乘数 (V/L) | 机构控盘 | CEX占比 (Δ) | 均价 / 现价 | 浮盈状态 | 核心归因定性 |",
        f"| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ])

    # 第二屏填充 (Top 25 标的，代币列固定为 | **SYMBOL** |)
    for idx, r in enumerate(all_ranked[:25]):
        rank = idx + 1
        tier_badge = {
            "L1-Alpha": "🚀 L1-Alpha",
            "L1-Squeeze": "⚡ L1-Squeeze",
            "L1-Special": "🔒 L1-Special",
            "L2-Bet": "👀 L2-Bet",
            "L2-Speculative": "🎲 L2-投机",
            "L3-Watch": "─ L3-观察",
            "DENIED": "🛑 DENIED"
        }.get(r.confidence_tier, r.confidence_tier)

        traj = r.series_trajectory if r.series_trajectory else f"{r.meta_score:.1f}"
        std_str = f"(σ={r.series_std:.2f})" if r.series_std > 0 else ""
        vl_str = f"{r.vl_ratio:.2f}x" if r.vl_ratio > 0 else "—"
        inst_str = f"{r.institutional_hold:.1f}%" if r.institutional_hold > 0 else "—"
        cex_str = f"{r.cex_hold_pct:.1f}% ({r.cex_delta_pct:+.1f}%)" if r.cex_hold_pct > 0 else "—"
        price_str = format_price(r.cb_gecko_price) if r.cb_gecko_price > 0 else "—"
        if r.cb_vwap > 0:
            vwap_str = format_price(r.cb_vwap)
            _cb_n = int(getattr(r, "cb_sample_n", 0) or 0)
            _n_tag = f" (n={_cb_n})" if _cb_n > 0 else ""
            cost_price_cell = f"{vwap_str} / {price_str}{_n_tag}"
        else:
            cost_price_cell = f"NOT_EVALUATED / {price_str}"
        
        if r.cb_vwap > 0 and r.cb_gecko_price > 0:
            pnl_val = (r.cb_gecko_price - r.cb_vwap) / r.cb_vwap * 100.0
            pnl_str = f"{pnl_val:+.1f}%"
        else:
            pnl_str = "NOT_EVALUATED"

        desc = r.series_desc if r.series_desc else f"共振 {r.engine_hits} 引擎"
        if r.confidence_tier == "DENIED" or r.meta_verdict == "DIST":
            desc = r.dump_reasons if r.dump_reasons else r.series_desc
        elif r.confidence_tier == "L1-Squeeze":
            desc = f"极浅池高换手轧空，筹码向CEX归集"
        elif r.confidence_tier == "L1-Alpha":
            desc = f"真金持续死锁加仓，走势极其稳健"

        tok_str = format_token_cell(r.token_symbol, r.chain)
        md_lines.append(
            f"| **{rank}** | {escape_md_cell(tok_str)} | **{r.meta_score:.2f}** | {escape_md_cell(tier_badge)} | `{escape_md_cell(traj)}` {escape_md_cell(std_str)} | {vl_str} | {inst_str} | {escape_md_cell(cex_str)} | {escape_md_cell(cost_price_cell)} | {pnl_str} | {escape_md_cell(desc)} |"
        )

    # ── 新入池流水覆盖不足观察区 (INSUFFICIENT_FLOW_COVERAGE) ──
    _low_cov_obs = [
        r for r in _pool_all
        if _is_low_cov(r) and (
            getattr(r, "acc_count_latest", 0) >= 1
            or getattr(r, "raw_master_signal", "")
            or getattr(r, "raw_unified_signal", "")
        )
    ]
    _seen_obs = set()
    _dedup_obs = []
    for _r in _low_cov_obs:
        _ok = f"{_r.chain}:{_r.token_address.lower()}"
        if _ok not in _seen_obs:
            _seen_obs.add(_ok)
            _dedup_obs.append(_r)
    _dedup_obs.sort(key=lambda x: (getattr(x, "acc_count_latest", 0), float(getattr(x, "flow_coverage", 0.0))), reverse=True)
    md_lines.extend([
        "",
        "### 🔍 新入池流水覆盖不足观察区 (INSUFFICIENT_FLOW_COVERAGE, flow_coverage < 50%)",
        "",
    ])
    if _dedup_obs:
        md_lines.extend([
            "| 代币 | 链 | 真实流水覆盖率 | 当前吸筹户数 | 已拦截原始信号 | 状态说明 |",
            "| :--- | :---: | :---: | :---: | :---: | :--- |",
        ])
        for _r in _dedup_obs:
            _sigs = []
            if getattr(_r, "raw_master_signal", ""):
                _sigs.append(f"master:{_r.raw_master_signal}")
            if getattr(_r, "raw_unified_signal", ""):
                _sigs.append(f"unified:{_r.raw_unified_signal}")
            _sig_str = ", ".join(_sigs) if _sigs else "局部吸筹"
            _tok_obs = format_token_cell(_r.token_symbol, _r.chain)
            _cov_pct = float(getattr(_r, "flow_coverage", 0.0)) * 100.0
            _acc_n = int(getattr(_r, "acc_count_latest", 0))
            md_lines.append(
                f"| {_tok_obs} | {_r.chain} | {_cov_pct:.1f}% | {_acc_n} | `{_sig_str}` | `INSUFFICIENT_FLOW_COVERAGE` (未入正式ACC榜) |"
            )
    else:
        md_lines.append("> 当前无流水覆盖率 < 50% 且含局部吸筹迹象的新入池标的。")

    # ── 第三屏：5 轮时序拟合矩阵 (代币列固定为 | **SYMBOL** |) ──
    md_lines.extend([
        f"",
        f"---",
        f"",
        f"## ⏳ 第三屏：连续 5 轮多快照时序拟合矩阵 (Window = 5 Snapshots)",
        f"",
        f"| 代币 | 5 轮得分演化轨迹 | 初值 → 现值 | 拟合增量 Δ | 波动度 σ | 动态演变定性 |",
        f"| :--- | :--- | :---: | :---: | :---: | :--- |",
    ])

    if trend and trend.series_metrics:
        for k, sm in list(trend.series_metrics.items())[:15]:
            md_lines.append(
                f"| **{sm.token_symbol}** | `{sm.trajectory_str}` | {sm.scores_trajectory[0]:.1f} → {sm.scores_trajectory[-1]:.1f} | {sm.score_delta_5:+.2f} | {sm.score_std:.2f} | {sm.trend_category} ({sm.summary_thesis}) |"
            )

    # ── 第四屏：报表说明与风控参数字典 (Tips) ──
    md_lines.extend([
        "",
        "---",
        "",
        "## 📖 第四屏：报表说明与风控参数字典 (Tips)",
        "",
        "### 1. 核心量化指标字典",
        "| 字段 / 参数 | 物理定义与算法规则 | 阈值标准与决策含义 |",
        "| :--- | :--- | :--- |",
        "| **换手乘数 (V/L)** | 24小时成交量与流动性池深度比值 (Volume / Liquidity) | `> 10.0x` 触发流动性挤压警报；`> 15.0x` 判定为短线轧空投机 |",
        "| **CEX占比 (Δ)** | 交易所地址持仓占比及其相较于初始快照的增量 | `Δ > +20%` 表明链上筹码正快速向中心化交易所归集 |",
        "| **波动度 (σ)** | 连续 5 轮仲裁得分的标准差 (StdDev) | `σ < 0.3` 为极度稳健吸筹；`σ > 2.0` 为多空剧烈拉锯博弈 |",
        "| **拟合增量 (Δ)** | 连续 5 轮快照首尾仲裁得分净变化值 (Score_curr - Score_init) | `Δ > +2.0` 加速爆发；`Δ < -2.0` 动能断崖跳水 |",
        "| **7天内新激活小号 (Fresh)** | BubbleMap Top 300 中首次活跃距快照 <= 7 天的地址数量与持仓占比 | 门禁 `N >= 5` 且 `Hold >= 10%` 触发突击建仓调节加分 |",
        "| **小号集群调节分 (Score)** | 依据 7 天内新激活小号控盘度赋予的独立正向激励调节分 | 基础最高 `+1.50` 分，若触发穿透双共振最高 `+2.00` 分 |",
        "| **筹码建仓形态 (Pattern)** | 区分穿透与新号的三态分类 (双共振/纯新号/纯穿透) | `🔥双共振` 代表复合老鼠仓，`🌱纯新号` 代表突击潜伏盘 |",
        "",
        "### 2. 置信梯队与风控分类标准",
        "| 决策梯队 / 分类 | 触发门槛与判定规则 | 推荐应对处置策略 |",
        "| :--- | :--- | :--- |",
        "| **🚀 L1-Alpha (稳健真金)** | 仲裁分 >= 7.0，DEX 真金率高，独立地址持续死锁加仓 | 现货分批建仓 / 中长线持有 |",
        "| **⚡ L1-Squeeze (轧空博弈)** | 仲裁分 >= 7.0 但换手 V/L > 10x 或 CEX 增量 > 20% | 极浅池推动的高风险博弈，仅限短线带止损操作 |",
        "| **💀 严重看涨误判** | 信号首发至今累计价格收益率 `price_now_ret <= -70.0%` | 认亏止损，系统一票否决转入 DIST 与 DENIED |",
        "| **🚨 主力集中出货** | 72h 吸筹队列持仓流失 > 15% 或 `opus-scan` 出货置信度 >= 50% | 触发风控拦截，严禁盲目做多抄底 |",
        "| **🛑 撤池死池 / RUG** | 流动性池储备 `reserve_usd < $10,000` 或检测到撤池 | 零流动性不可交易，直接回避 |",
        "",
        "### 3. 核心认知盲区解答：为什么“60天持币量在涨”，系统却亮红灯高危预警？",
        "> **微观悖论揭秘（局部散户套牢加仓 vs 宏观巨鲸疯狂砸盘）**：",
        "> - **右侧抽屉 60 天持币图**: 仅统计固定的 100 余个吸筹地址。在阴跌趋势中，散户往往越跌越买被动套牢补仓，但这批地址持币总量通常**不足代币总供应量的 1%**（例如 GWEI 仅占 0.95%）；",
        "> - **宏观巨鲸真实动向**: 全网前 3~5 个顶级巨鲸往往掌控全网 **70%~90% 以上** 的绝对筹码。当巨鲸在二级市场上以散户买入量数十倍的规模大额出货砸盘时，价格必然断崖暴跌 80% 以上；",
        "> - **系统风控逻辑**: 决策总控驾驶舱不会被 1% 的局部散户加仓所蒙蔽，一旦发现二级市场价格严重背离（亏损 > 70%）或巨鲸大幅减仓，将**一票否决直接亮起高危红灯**，坚决保护用户本金免遭灭顶之灾。",
        "",
        "### 4. 穿透雷达、小号集群与前向拟合参数字典",
        "| 字段 / 参数 | 物理定义与算法规则 | 阈值标准与决策含义 |",
        "| :--- | :--- | :--- |",
        "| **小号突击梯队 (1d/2d/3d/4-7d)** | 首次链上活跃距快照 24h、48h、72h、3-7 天的新地址梯队分布 | 1d 突击号激增提示老鼠仓突击建仓；4-7d 前置号代表长线蓄势 |",
        "| **Hop-2 穿透真金总估值 (>$10K)** | 资金经二级跳板路由穿透且单地址净值 > $10,000 的大户持仓估值 | 穿透净值 > $50K 判定为机构级深度真金建仓 |",
        "| **长期平移接力沉淀** | 老钱包向新钱包转移且在新地址中静止沉淀 > 30 天的筹码接力金额 | 沉淀金额 > $100K 判定为战略巨鲸平移接力不流通 |",
        "| **拟合校准分 (Δ)** | 结合真实二级市场价格动量、CEX资金流及回撤惩罚后的终态校准分 | 增量 Δ > +1.0 为共振冲刺；Δ < -1.0 为动能衰减惩罚 |",
        "| **引擎分歧 (σ)** | 5 套底层分析引擎综合评分之间的离散度标准差 | σ < 0.5 共识极高；σ > 1.5 存在模型分歧，提示多空博弈 |",
        "",
        "### 5. DefiLlama CEX 储备快照口径与字典 (Proof-of-Reserves)",
        "| 字段 / 参数 | 物理定义与算法规则 | 阈值标准与决策含义 |",
        "| :--- | :--- | :--- |",
        "| **CEX 储备滑动变化 (18~30h)** | 来自 DefiLlama CEX Proof-of-Reserves 快照差分，明确区分币量流 (`QTY_DELTA_MIDPRICE`) 与旧估值差代理 (`VALUATION_DIFF_PROXY`) | 负值=储备净流出；正值=储备净流入；估值差代理受币价波动影响，不等同确定充值交易 |",
        "| **储备流向加速度 (Δ%)** | 相较上一批次滑动储备变化的百分比变化率 (Flow_curr - Flow_prev)/|Flow_prev| | |Δ%| >= 20% 触发阶跃异动观测 |",
        "| **交易笔数 / 微观群体** | DefiLlama PoR 为储备余额快照，不含链上单笔充提笔数 (`tx_count=0`) | 无真实交易笔数源时一律输出 `NOT_EVALUATED`，不推断巨鲸/散户均额 |",
        "| **3d 储备方向一致性** | 连续多批次储备差分同向为负（净流出）的批次占比 | 仅作背景观测，不单独充当抛压实锤 |",
        "",
        "---",
    ])

    # ── 第五屏：暴跌出货与严重看涨误判专项风控看板 (动静结合自洽时序风控雷达) ──
    dump_pool = []
    seen_tokens = set()
    if all_arbitrated:
        for r in all_arbitrated:
            u_key = f"{r.chain}:{r.token_address.lower()}"
            if u_key in seen_tokens:
                continue

            # 挂载 5 轮时序拟合轨迹与加速度增量
            if trend and hasattr(trend, "series_metrics") and u_key in trend.series_metrics:
                sm = trend.series_metrics[u_key]
                r.score_delta_5 = sm.score_delta_5
                r.trajectory_str = sm.trajectory_str
            else:
                r.score_delta_5 = 0.0
                r.trajectory_str = f"{r.meta_score:.1f}"

            # 全连续自洽风控准入门槛 (凡产生实质性风控暴露者均自洽准入)
            h72 = r.hold_delta_72h_pct if r.hold_delta_72h_pct is not None else 0.0
            acc_cnt = getattr(r, "acc_count_latest", 0)
            has_dump_risk = (
                r.meta_verdict == "DIST" or 
                r.dump_penalty >= 0.5 or 
                (h72 <= -5.0 and acc_cnt >= 10) or 
                (r.price_now_ret is not None and r.price_now_ret <= -30.0)
            )
            if has_dump_risk:
                dump_pool.append(r)
                seen_tokens.add(u_key)
        
        # 动静结合三主键纯量化自洽排序 (第一主键: 队列流失严重度优先置顶)
        def get_dump_sort_key(x):
            h = x.hold_delta_72h_pct if x.hold_delta_72h_pct is not None else 0.0
            cnt = getattr(x, "acc_count_latest", 0)
            is_cohort_dump = (h <= -5.0 and cnt >= 10)
            
            # 第一主键: 存在队列流失者赋予最高优先级 0 (无流失为 1)，内部按流失深度排序 (负值越深越靠前)
            tier_priority = 0 if is_cohort_dump else 1
            cohort_loss_depth = h if is_cohort_dump else 0.0
            
            # 第二主键: 仲裁总分 meta_score 升序 (负分越深越靠前)
            score = round(x.meta_score, 2)
            
            # 第三主键: 5 轮时序恶化加速度 score_delta_5 与价格收益率 price_now_ret 升序
            delta_5 = round(getattr(x, "score_delta_5", 0.0), 2)
            ret = x.price_now_ret if x.price_now_ret is not None else 0.0
            
            return (tier_priority, cohort_loss_depth, score, delta_5, ret)

        dump_pool.sort(key=get_dump_sort_key)

    if dump_pool:
        md_lines.extend([
            "",
            "### 6. BSC Alpha 合约持仓独立行情与杠杆风控参数字典",
            "| 字段 / 参数 | 物理定义与算法规则 | 阈值标准与决策含义 |",
            "| :--- | :--- | :--- |",
            "| **合约杠杆率 (OI/Mcap)** | 全网中心化交易所未平仓合约总价值与代币真实流通市值的比值 | `<= 25% (±10%)` 为低杠杆潜伏建仓期；`> 35%~70%` 为拉升逼空期；`> 70%~100%` 为超杠杆踩踏高危期 |",
            "| **持仓增速 (24H ΔOI)** | 过去 24 小时全网 CEX 合约未平仓价值的百分比增幅 | `< 20%` 为平稳暗中吸筹；`> 30%` 为加速拉升或散户跟单过热 |",
            "| **链上 Top20 控盘度** | BSC 链上前 20 大非交易所持币地址合计占流通总量的比例 | `>= 90% (±5%)` 具备绝对庄控定价权，可脱离大盘走出独立走势 |",
            "| **90天涨幅倍数** | 当前价格相较于过去 90 天最低价的比值 (Price / Low_90d) | `< 5.0x` (或 < 10.0x) 排除已暴涨数倍的终局出货盘 |",
            "| **决策分类: L1-Alpha-OI** | 满足全部 6 大建仓门槛（低杠杆 + 平稳吸筹 + 极高控盘 + 未暴涨） | 具备极高抗跌性与逆势爆发潜能，为现货埋伏首选 |",
            "| **决策分类: L3-Crash-Risk** | OI/Mcap > 70% 或 24H 去杠杆 > 20% 且累计涨幅过大 | 极易发生连环爆仓崩塌，系统执行一票否决风控拦截 |",
            "",
            "---",
            "",
            "## 🚨 第五屏：暴跌出货与严重看涨误判专项风控看板 (Crash & Heavy Distribution Radar)",
            "",
            "> **风控总则**: 融合截面绝对负分与 5 轮时序恶化加速度（跳水越快越危险）进行动静双轮驱动排序。汇集链上主力砸盘、72h 持仓断崖跳水及历史严重看涨误判标的。点击【代币】可查看详细持币图解。",
            "",
            "| 风险分类 | 代币 | 仲裁分 | 5 轮得分演化轨迹 (Δ5) | 旧累计收益(@基准日/账龄) | 72h 持仓变动 | 累计惩罚 | 命中原子条件 / 风险归因 | 推荐处置策略 |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
        ])

        # 扩充容量，保障全量 DIST 标的 100% 完整覆盖展示
        for r in dump_pool[:40]:
            delta_5 = getattr(r, "score_delta_5", 0.0)
            traj_str = f"`{r.trajectory_str}` (Δ{delta_5:+.1f})" if r.trajectory_str else f"`{r.meta_score:.1f}`"

            # ── 主导风险张量分类器 (Dominant Risk Tensor Classifier, 零阶跃悬崖) ──
            ret = r.price_now_ret if r.price_now_ret is not None else 0.0
            h72 = r.hold_delta_72h_pct if r.hold_delta_72h_pct is not None else 0.0
            dump_pen = getattr(r, "dump_penalty", 0.0)

            # 各维度归一化风险暴露强度 I_k in [0, 1]
            i_collapse = min(1.0, max(0.0, (abs(ret) - 40.0) / 25.0)) if ret <= -40.0 else 0.0
            i_cohort_dump = min(1.0, max(0.0, (abs(h72) - 5.0) / 10.0)) if h72 <= -5.0 else 0.0
            i_momentum = min(1.0, max(0.0, (abs(delta_5) - 1.0) / 2.0)) if delta_5 <= -1.0 else 0.0
            if dump_pen >= 2.0 and r.meta_score <= -2.5:
                i_momentum = max(i_momentum, 0.8)
            i_whale = 0.0
            if "opus出货" in getattr(r, "dump_reasons", ""):
                i_whale = min(1.0, max(0.0, dump_pen / 1.5))

            # 自适应平滑分流
            if i_collapse >= 0.8:
                cat = "💀 严重看涨误判"
                strategy = "认亏止损 / 永久移出观察池"
            elif i_cohort_dump >= 0.8:
                cat = "🚨 吸筹队列抛售"
                strategy = "触发物理阻断 / 严禁做多抄底"
            elif i_momentum >= 0.6:
                cat = "🚨 动能断崖跳水"
                strategy = "触发风控拦截 / 严禁做多抄底"
            elif i_whale >= 0.6:
                cat = "🚨 巨鲸派发/转入CEX" if getattr(r, "cex_flow_status", "") == "INFLOW_DUMP" else "🚨 链上信号转弱(opus出货)"
                strategy = "触发风控拦截 / 严禁做多抄底"
            elif getattr(r, "cex_flow_status", "") == "INFLOW_DUMP" and r.meta_score >= 6.0:
                cat = "🚨 诱多充值背离"
                strategy = "风控拦截 / 严禁介入"
            elif i_cohort_dump > 0.0:
                cat = "⚠️ 队列显著流失" if i_cohort_dump >= 0.5 else "⚠️ 队列持仓松动"
                strategy = "严控多头仓位 / 暂停买入严密监控"
            elif r.meta_verdict == "DIST":
                cat = "🛑 持续阴跌出货"
                strategy = "触发风控拦截 / 严禁做多抄底"
            else:
                cat = "⚠️ 动能衰竭破位"
                strategy = "暂停加仓 / 严格执行止损"

            if r.price_now_ret is not None:
                _s5_rd = getattr(r, "price_ref_date", None)
                _s5_age = getattr(r, "price_ref_age_days", None)
                if _s5_rd and _s5_age is not None:
                    ret_str = f"{r.price_now_ret:+.1f}% (@{_s5_rd}/{_s5_age}d)"
                elif _s5_rd:
                    ret_str = f"{r.price_now_ret:+.1f}% (@{_s5_rd})"
                else:
                    ret_str = f"{r.price_now_ret:+.1f}%"
            else:
                ret_str = "NOT_EVALUATED"
            hold_str = f"{r.hold_delta_72h_pct:+.1f}%" if r.hold_delta_72h_pct is not None else "NOT_EVALUATED"
            penalty_str = f"-{r.dump_penalty:.1f}" if r.dump_penalty > 0 else "0.0"
            if r.dump_reasons:
                reasons = r.dump_reasons
            elif cat == "🚨 诱多充值背离" and getattr(r, "cex_flow_status", "") == "INFLOW_DUMP":
                flow_desc = getattr(r, "cex_flow_desc", "CEX储备净流入")
                reasons = f"DEX强吸筹({r.meta_score:.2f}分)但CEX充值抛压({flow_desc})"
            else:
                _s5_atoms = getattr(r, "gate_atoms", None) or []
                _s5_codes = ",".join(a.get("code", "") for a in _s5_atoms if a.get("code"))
                reasons = f"命中原子: {_s5_codes}" if _s5_codes else f"证据缺失 (NOT_EVALUATED), 旧累计 {ret_str}"

            tok_str = format_token_cell(r.token_symbol, r.chain)
            md_lines.append(
                f"| **{cat}** | {tok_str} | **{r.meta_score:.2f}** | {traj_str} | {ret_str} | {hold_str} | {penalty_str} | {reasons} | {strategy} |"
            )

    # ── 第六屏：新激活地址与突击建仓小号集群雷达 ──
    fresh_pool = []
    pool_source = all_arbitrated if all_arbitrated else all_ranked
    for r in pool_source:
        if getattr(r, "fresh_wallet_score", 0.0) > 0 or (getattr(r, "fresh_1_7d_count", 0) >= 3 and getattr(r, "fresh_1_7d_hold_pct", 0.0) >= 5.0) or (getattr(r, "fresh_1_7d_count", 0) >= 10 and getattr(r, "fresh_1_7d_hold_pct", 0.0) >= 1.0):
            fresh_pool.append(r)
    fresh_pool.sort(key=lambda x: (x.fresh_wallet_score, x.fresh_1_7d_hold_pct, x.fresh_1_7d_count), reverse=True)

    if fresh_pool:
        md_lines.extend([
            "",
            "---",
            "",
            "## 🌱 第六屏：新激活地址与突击建仓小号集群雷达 (Fresh Wallets & Sybil Cluster Radar)",
            "",
            "> **雷达总则**: 穿透 BubbleMap Top 300 持币地址首次链上活跃时间（`first_activity_date`），精准捕捉操盘主力利用批创新号、多地址突击归集筹码的隐秘老鼠仓与操盘小号集群（三通道门禁：高控盘老鼠仓 [7天内新号 >= 5 且持仓占比 >= 10%]，多号协同建仓 [7天内新号 >= 10 且持仓占比 >= 2%]，或 微量分散潜伏小号群 [7天内新号 >= 10 且持仓占比 >= 1%]）。",
            "",
            "| 操盘定性 | 代币 | 仲裁分 (调节分) | 7天内小号数 (持仓占比) | 1天突击号 | 2天次新号 | 3天蓄势号 | 4-7天前置号 | 行为特征与操盘意图 | 推荐应对策略 |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
        ])

        for r in fresh_pool[:30]:
            cnt_7d = getattr(r, "fresh_1_7d_count", 0)
            pct_7d = getattr(r, "fresh_1_7d_hold_pct", 0.0)
            cnt_1d = getattr(r, "fresh_1d_count", 0)
            cnt_2d = getattr(r, "fresh_2d_count", 0)
            cnt_3d = getattr(r, "fresh_3d_count", 0)
            cnt_4_7d = getattr(r, "fresh_4_7d_count", 0)
            fw_score = getattr(r, "fresh_wallet_score", 0.0)

            score_str = f"**{r.meta_score:.2f}** (+{fw_score:.2f})" if fw_score > 0 else f"**{r.meta_score:.2f}**"
            wallets_str = f"**{cnt_7d} 个** ({pct_7d:.1f}%)"

            pat = getattr(r, "sybil_pattern", "")
            if pat == "DUAL_RESONANCE":
                cat = "🔥 穿透+新号双共振"
                behavior = f"存在间接DEX穿透链路，且7天内激活 {cnt_7d} 个新号拿筹(控盘{pct_7d:.1f}%)，复合组织度极高"
                strategy = "高置信复合庄家盘 / 紧密跟踪资金拓扑与放量突破"
            elif pct_7d >= 30.0 and cnt_7d >= 10:
                cat = "🚨 重度小号集群控盘"
                behavior = f"7天内批创 {cnt_7d} 个新地址突击建仓，持仓高达 {pct_7d:.1f}%，控盘极其集中"
                strategy = "警惕强庄对倒拉砸 / 紧密跟踪拓扑归集"
            elif cnt_1d >= 5 or (cnt_1d >= 3 and pct_7d >= 15.0):
                cat = "⚡ 24h突击建仓集群"
                behavior = f"24小时内突击涌入 {cnt_1d} 个新号集中拿筹，短线异动极其猛烈"
                strategy = "短线异动拉升前兆 / 重点关注起步突破"
            elif cnt_7d >= 10 and pct_7d >= 2.0:
                cat = "🐜 多地址微量协同集群"
                behavior = f"7天内激活 {cnt_7d} 个新地址分散低位突击建仓，持仓占比 {pct_7d:.1f}%，具备多账户协同特征"
                strategy = "多账户隐蔽建仓 / 持续跟踪筹码是否向单一实体归集"
            elif cnt_7d >= 10 and pct_7d >= 1.0:
                cat = "🌱 微量分散潜伏小号群"
                behavior = f"7天内涌入 {cnt_7d} 个新地址低位隐蔽布局，持仓占比 {pct_7d:.1f}%，单号持仓极轻"
                strategy = "防穿透隐蔽建仓 / 持续跟踪后续是否有第二波归集拉升"
            elif fw_score >= 0.5:
                cat = "🌱 持续蓄水老鼠仓群"
                behavior = f"7天内多梯队激活新号隐蔽吸筹，累计控盘 {pct_7d:.1f}%"
                strategy = "主力低位暗中蓄势 / 顺势轻仓跟踪"
            else:
                cat = "👀 轻度新号异动"
                behavior = f"发现 {cnt_7d} 个近期新地址拿筹，持仓占比 {pct_7d:.1f}%"
                strategy = "维持常规观察 / 关注后续是否有集群扩量"

            tok_str = format_token_cell(r.token_symbol, r.chain)
            md_lines.append(
                f"| **{cat}** | {tok_str} | {score_str} | {wallets_str} | {cnt_1d} | {cnt_2d} | {cnt_3d} | {cnt_4_7d} | {behavior} | {strategy} |"
            )

    # ── 第七屏：Hop-2 大额资金穿透与长期仓位接力雷达 ──
    if screen7_data:
        def _fmt_usd(val: float) -> str:
            if not val or val <= 0:
                return "—"
            if val >= 1_000_000:
                return f"${val/1_000_000:.2f}M"
            if val >= 1_000:
                return f"${val/1_000:.1f}K"
            return f"${val:.2f}"

        ho_cnt = sum(1 for item in screen7_data if item.get("handover"))
        print(f"\n🌊 第七屏: Hop-2 大额资金穿透与长期仓位接力雷达 (总命中: {len(screen7_data)} | 长期平移接力: {ho_cnt})")
        for item in screen7_data[:5]:
            ho_mark = " [🔒平移接力]" if item.get("handover") else ""
            w_cnt = len(item.get("whales", []))
            pct_val = item.get("total_pct", 0.0)
            u_str = _fmt_usd(item.get("total_usd", 0.0))
            print(f"  🐋 {item['symbol']} ({item['chain']}): 穿透估值 {u_str} | {w_cnt} 户 ({pct_val:.2f}%){ho_mark}")

        md_lines.extend([
            "",
            "---",
            "",
            "## 🌊 第七屏：Hop-2 大额资金穿透与长期仓位接力雷达 (Whale Hop-2 & Position Handover Radar > $10,000)",
            "",
            "> **雷达总则**: 本屏专门穿透 BubbleMap Top 300 持币大户的二跳资金路由（Hop-2），精准捕获隐蔽通过中间地址、子钱包或非直接 DEX 路径注资的**单户/累计真金 >= $10,000 USD** 的核心主力；同时自动比对 14d~60d 历史快照，挖掘并透视**等额仓位平移接力（Handover）与超长期静默锁仓（Dormancy）**标的。",
            "",
            "### 1. 🌊 资金穿透与长期接力核心标的榜 (Top Whale Penetration & Handover)",
            "| 操盘分类 | 代币 | 链 | 现决策梯队 | 穿透真金总估值 (>$10K) | 巨鲸户数 (持仓占比) | 最大单户真金 | 长期平移接力沉淀 | 核心行为特征与策略建议 |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
        ])

        for item in screen7_data[:30]:
            sym = item.get("symbol", "")
            chain = item.get("chain", "")
            tier = item.get("confidence_tier", "L3-Watch")
            tot_usd = item.get("total_usd", 0.0)
            whales = item.get("whales", [])
            w_cnt = len(whales)
            w_pct = item.get("total_pct", 0.0)
            max_u = item.get("max_usd", 0.0)
            ho = item.get("handover")

            if ho and tot_usd >= 10000.0:
                cat = "🐋 长期穿透锁仓巨鲸"
                ho_str = f"**{ho['span_days']}天** (`{ho['origin_address'][:6]}...`→`{ho['target_address'][:6]}...`)"
                feat = f"二跳穿透真金 {_fmt_usd(tot_usd)} 且在 {ho['span_days']} 天前完成等额仓位平移，死锁未动"
                strat = "超长期底仓沉淀 / 现货分批布局中长线"
            elif ho:
                cat = "🔒 长期等额换仓接力"
                ho_str = f"**{ho['span_days']}天** (`{ho['origin_address'][:6]}...`→`{ho['target_address'][:6]}...`)"
                feat = f"历史持仓 {ho['transferred_amount']:,.0f} 枚全额平移，静默锁仓 {ho['span_days']} 天"
                strat = "机构换仓防排查 / 观察启动信号"
            elif tot_usd >= 100000.0:
                cat = "⚡ 超大额资金穿透 (>$100K)"
                ho_str = "—"
                feat = f"二跳穿透真金高达 {_fmt_usd(tot_usd)}，{w_cnt} 户死锁控盘 {w_pct:.2f}%"
                strat = "重金真金沉淀 / 顺势轻仓跟随"
            else:
                cat = "🌊 大额真金穿透 (>$10K)"
                ho_str = "—"
                feat = f"二跳穿透真金 {_fmt_usd(tot_usd)}，{w_cnt} 户控盘 {w_pct:.2f}%"
                strat = "资金穿透实锤 / 关注突破买点"

            tot_usd_str = f"**{_fmt_usd(tot_usd)}**"
            whales_str = f"{w_cnt} 户 ({w_pct:.2f}%)" if w_cnt > 0 else "—"
            max_u_str = _fmt_usd(max_u)
            tok_str = format_token_cell(sym, chain)

            md_lines.append(
                f"| **{cat}** | {tok_str} | {chain} | `{tier}` | {tot_usd_str} | {whales_str} | {max_u_str} | {ho_str} | {feat} | {strat} |"
            )

        md_lines.extend([
            "",
            "### 2. 🔍 穿透大户与换仓地址白盒透视 (Address-Level Whitebox Ledger)",
            "| 代币 | 角色类型 | 物理钱包地址 | 持仓占比% | 实盘真金估值 | 二跳DEX% | 历史换仓来源 | 锁仓天数 |",
            "| :--- | :--- | :--- | :---: | :---: | :---: | :--- | :---: |",
        ])

        for item in screen7_data[:20]:
            sym = item.get("symbol", "")
            ho = item.get("handover")
            for w in item.get("whales", [])[:2]:
                w_addr = w.get("address", "")
                addr_fmt = f"`{w_addr[:8]}...{w_addr[-6:]}`" if len(w_addr) >= 14 else f"`{w_addr}`"
                is_ho_target = (ho and ho['target_address'].lower() == w_addr.lower())
                ho_orig = f"`{ho['origin_address'][:6]}...{ho['origin_address'][-4:]}`" if is_ho_target else "—"
                ho_days = f"{ho['span_days']}天" if is_ho_target else "—"
                md_lines.append(
                    f"| **{sym}** | 穿透大户 | {addr_fmt} | {w.get('hold_pct', 0.0):.2f}% | **${w.get('effective_usd', 0.0):,.2f}** | {w.get('hop2_ratio', 0.0)*100:.0f}% | {ho_orig} | {ho_days} |"
                )

    # ── 第八屏: 真实市场价格前向拟合与过热-衰减预警雷达 (Forward Price-Fit & Overheating Radar) ──
    if screen8_data:
        md_lines.extend([
            "",
            "---",
            "",
            "## 🎯 第八屏：真实市场价格前向拟合与过热-衰减预警雷达 (Forward Price-Fit & Overheating Radar)",
            "> 基于 VPS 生产行情高频时序与真实前向收益实证（N=20387）校准：强化连续吸筹正向动能，施加极高分过热滞涨衰减与引擎分歧对冲。四大核心矩阵精炼聚焦（Top 5），全景降噪。",
        ])
        if isinstance(screen8_data, dict):
            sections = [
                ("### 1. 🚀 L1 顶级共振与真金冲刺池 (Top 5)", screen8_data.get("l1_top", [])),
                ("### 2. 💎 L2 潜力蓄力池 (Top 5)", screen8_data.get("l2_top", [])),
                ("### 3. ⚠️ 极高分过热滞涨与风险预警池 (Risk Alert Top 5)", screen8_data.get("alert_top", [])),
                ("### 4. 🌱 L3 观察池连续吸筹黑马 (Top 5)", screen8_data.get("l3_top", [])),
            ]
            for title, items in sections:
                md_lines.extend(["", title, ""])
                md_lines.extend(_render_screen8_table(items))
        elif isinstance(screen8_data, list):
            md_lines.extend([""])
            md_lines.extend(_render_screen8_table(screen8_data))

    # ── 第九屏: 全网 CEX 资金流时序加速度与筹码背离雷达 (CEX Flow Delta & Microstructure Radar) ──
    try:
        from cex_divergence_analyzer import analyze_cex_flow_divergence
        div_res = analyze_cex_flow_divergence(all_arbitrated)
        top_alerts = div_res.get("top_alerts", [])
        micro_matrix = div_res.get("micro_matrix", [])
        stats = div_res.get("stats", {})
        
        if stats.get("status") == "SOURCE_STALE":
            md_lines.extend([
                "",
                "---",
                "",
                "## 🌊 第九屏：全网 CEX 资金流时序加速度与筹码背离雷达 (CEX Flow Delta & Microstructure Radar)",
                f"> ⚠️ **数据源时效熔断**: CEX 资金流快照已过期 ({stats.get('latest_batch', '')}，距今 {stats.get('stale_hours', 0)}h > 24h)，已安全阻断陈旧差分数据透传。待新批次入库后自动恢复。",
                ""
            ])
        elif top_alerts or micro_matrix:
            _s9_basis = stats.get("flow_basis", "NOT_EVALUATED")
            _s9_wmin = stats.get("window_min_h")
            _s9_wmax = stats.get("window_max_h")
            _s9_win_str = f" | 窗口: {_s9_wmin}~{_s9_wmax}h" if (_s9_wmin is not None and _s9_wmax is not None) else ""
            md_lines.extend([
                "",
                "---",
                "",
                "## 🌊 第九屏：DefiLlama CEX 储备差分与背离观测雷达 (CEX PoR Reserve Delta Radar)",
                f"> **数据源**: DefiLlama CEX Proof-of-Reserves ({stats.get('prev_batch', '')} → {stats.get('latest_batch', '')}) | 口径: `{_s9_basis}`{_s9_win_str} | **覆盖率**: AI-SUM 标的 {stats.get('aisum_covered', 0)} 个 ({stats.get('coverage_pct', 0.0):.1f}%)",
                "> **量化维度**: `储备变化 (Δflow)` · `交易笔数 (PoR无笔数时标 NOT_EVALUATED)` · `3d 方向一致性` · `DEX-CEX 背景观测`",
                "",
                "### 🚦 看板 A：CEX 储备滑动差分与阶跃异动 Top 15 (加速度 Δ ≥ 20%+)",
                "",
                "| 代币 | 滑动储备变化 | 环比变化量 (Δ USD) | 变化幅度 (Δ%) | 交易笔数 (Tx) | 单笔均额 | 3d 一致性 | 微观群体形态 | 异动定性与观测说明 |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
            ])
            for r in top_alerts:
                sym_str = format_token_cell(r["token"], "ALL")
                net_str = f"${r['net_latest']:+,.0f}"
                delta_str = f"${r['flow_delta']:+,.0f}"
                pct_str = f"**{r['flow_delta_pct']:+.1f}%**"
                _no_tx = (int(r.get("tx_latest") or 0) <= 0 and float(r.get("ticket_latest") or 0.0) <= 0.0) or r.get("tx_delta_pct") is None
                if _no_tx:
                    tx_str = "NOT_EVALUATED"
                    ticket_str = "NOT_EVALUATED"
                    crowd = "NOT_EVALUATED (PoR无笔数)"
                else:
                    tx_str = f"{r['tx_latest']} ({r['tx_delta_pct']:+.1f}%)"
                    ticket_str = f"${r['ticket_latest']:,.0f}"
                    crowd = r["crowd_type"]
                cons_str = f"{r['consistency_pct']:.0f}% 流出"
                warn = r["warning_msg"]
                md_lines.append(f"| {escape_md_cell(sym_str)} | {escape_md_cell(net_str)} | {escape_md_cell(delta_str)} | {escape_md_cell(pct_str)} | {escape_md_cell(tx_str)} | {escape_md_cell(ticket_str)} | {escape_md_cell(cons_str)} | {escape_md_cell(crowd)} | {escape_md_cell(warn)} |")

            if micro_matrix:
                md_lines.extend([
                    "",
                    "### 👥 看板 B：筹码微观结构与散户/巨鲸背离矩阵 (Microstructure Matrix)",
                    "",
                    "| 行为分类 | 代表标的 | 交易笔数 | 单笔均额 | 物理行为图景 | 推荐应对策略 |",
                    "| :--- | :--- | :---: | :---: | :--- | :--- |",
                ])
                for m in micro_matrix:
                    md_lines.append(f"| **{escape_md_cell(m['category'])}** | {escape_md_cell(m['tokens'])} | {escape_md_cell(m['tx_range'])} | **{escape_md_cell(m['ticket_range'])}** | {escape_md_cell(m['desc'])} | {escape_md_cell(m['strategy'])} |")
    except Exception as e:
        logger.error(f"第九屏构建失败: {e}", exc_info=True)


    # --- 第十屏：BSC Alpha 庄家低杠杆建仓与独立行情过滤雷达 ---
    try:
        _ai_sum_root = str(Path(__file__).resolve().parent.parent)
        if _ai_sum_root not in sys.path:
            sys.path.insert(0, _ai_sum_root)
        from alpha_oi_scan.alpha_filter import run_alpha_scan
        alpha_res = run_alpha_scan()
        if alpha_res:
            md_lines.extend([
                "",
                "---",
                "",
                "## 🔥 第十屏：BSC Alpha 庄家低杠杆建仓与独立行情过滤雷达 (Alpha BSC CEX-OI Setup Radar)",
                "",
                "> **核心逻辑**: 当大盘普跌或震荡时，满足 `OI / 流通市值 <= 25% (±10%)`、`24H OI 增幅 < 20%`、`链上 Top20 控盘 >= 90%` 且 `合约持仓 >= 5M` 的 BSC Alpha 标的展现出极高独立抗跌胜率与突击拉升潜能；反之，`OI / 流通市值 > 70%~100%` 属于超杠杆博弈危险区，极易发生多杀多连环爆仓踩踏。",
                "",
                "| 代币 (Ticker) | 决策阶段 (Stage) | 全网合约持仓 (CEX OI) | 交易所分布 (Top Ex) | 真实流通市值 (Mcap) | OI / Mcap (杠杆率) | 24H OI 增幅 (Δ) | 链上Top20控盘 | 90d涨幅倍数 | 独立行情定性与归因 | 推荐应对策略 |",
                "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
            ])
            stage_order = {"🚀 L1-Alpha-OI": 1, "👀 L2-潜力蓄势": 2, "⚡ L2-Squeeze": 3, "🛑 L3-Crash-Risk": 4, "─ L4-观察/未达标": 5}
            sorted_alpha = sorted(alpha_res, key=lambda x: (stage_order.get(x["stage"], 99), -x["total_oi_usd"]))
            for item in sorted_alpha[:15]:
                sym_str = f"**{item['symbol']}**"
                stage_str = f"**{item['stage']}**"
                oi_str = f"${item['total_oi_usd']/1e6:.1f}M"
                ex_str = item.get("primary_exchange", "BINANCE")
                mcap_str = f"${item['market_cap_usd']/1e6:.1f}M" if item["market_cap_usd"] > 0 else "—"
                ratio_str = f"**{item['oi_mcap_ratio']*100:.1f}%**" if item["oi_mcap_ratio"] < 99 else "超标"
                chg_str = f"{item['oi_change_24h']*100:+.1f}%"
                top20_str = f"{item['top20_ratio']*100:.1f}%" if item['top20_ratio'] > 0 else "—"
                gain_str = f"{item['gain_90d_ratio']:.1f}x"
                verdict_str = item["verdict"]
                strat_str = item["strategy"]
                md_lines.append(f"| {sym_str} | {stage_str} | {oi_str} | {ex_str} | {mcap_str} | {ratio_str} | {chg_str} | {top20_str} | {gain_str} | {verdict_str} | {strat_str} |")
    except Exception as e:
        logger.error(f"第十屏构建失败: {e}", exc_info=True)
    
    # --- 第十一屏：全网高杠杆衍生品去杠杆与闪崩踩踏风控驾驶舱 ---
    try:
        _ai_sum_root = str(Path(__file__).resolve().parent.parent)
        if _ai_sum_root not in sys.path:
            sys.path.insert(0, _ai_sum_root)
        from alpha_oi_scan.leverage_crash_radar import run_leverage_crash_scan
        crash_res = run_leverage_crash_scan()
        if crash_res:
            md_lines.extend([
                "",
                "---",
                "",
                "## 🚨 第十一屏：全网高杠杆衍生品去杠杆与闪崩踩踏风控驾驶舱 (Extreme Leverage Fragility & Crash Cascading Radar)",
                "",
            ])
            # 提取衍生品快照最新采集时间
            latest_time_str = "未知"
            freshness_alert = "✅ 实时数据"
            try:
                import sqlite3 as _sql
                from futures_helper import get_full_futures_scan_time
                _src_p = os.environ.get("SRC_DB_PATH", "/opt/select-coin/data/select.db")
                _c = _sql.connect(f"file:{_src_p}?mode=ro", uri=True, timeout=10.0)
                _max_t = get_full_futures_scan_time(_c, "futures_snapshots")
                _c.close()
                if _max_t:
                    latest_time_str = _max_t
                    _dt = datetime.strptime(_max_t, "%Y-%m-%d %H:%M:%S")
                    _diff_h = (datetime.now() - _dt).total_seconds() / 3600.0
                    if _diff_h > 6.0:
                        freshness_alert = f"⚠️ 存在时滞 (距今已 {_diff_h:.1f}h，待下轮前置刷新)"
                    else:
                        freshness_alert = "✅ 实时同步"
            except Exception:
                pass

            md_lines.extend([
                f"> **核心逻辑**: 当标的 `OI / 流通市值 >= 200%` 或单日去杠杆 `ΔOI <= -30%` 时，场内进入极度脆弱火药桶或连环多杀多踩踏态；结合 CEX 现货 2% 深度抽单与顶背离检测，100% 物理阻断逆势追多与盲目抄底接飞刀。",
                f"> **数据新鲜度**: 全网衍生品快照时间: `{latest_time_str}` ({freshness_alert})",
            ])
            md_lines.extend(["",
                "### 🚦 看板 A：全网极度脆弱高杠杆火药桶预警榜 Top 15 (OI/Mcap 风险降序)",
                "| 代币 (Symbol) | 决策阶段 (Stage) | 全网合约持仓 (OI) | 流通市值 (Mcap) | 杠杆倍率 (OI/Mcap) | 24H OI增减 | 资金费率 | 多空比 (LSR) | 极度脆弱性定性 | 推荐风控指令 |",
                "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
            ])
            for item in crash_res.get("overheat_top", [])[:15]:
                sym_str = f"**{item['symbol']}**"
                stage_str = f"**{item['stage']}**"
                oi_str = f"${item['total_oi_usd']/1e6:.1f}M"
                mcap_str = f"${item['market_cap_usd']/1e6:.1f}M" if item["market_cap_usd"] > 0 else "—"
                ratio_str = f"**{item['oi_mcap_ratio']*100:.0f}%**" if item["oi_mcap_ratio"] < 99 else "超标"
                chg_str = f"{item['oi_change_24h']*100:+.1f}%"
                fr_str = f"{item['funding_rate']:.5f}"
                lsr_str = f"{item['long_short_ratio']:.2f}"
                verdict_str = item["decision_verdict"]
                strat_str = item["strategy"]
                md_lines.append(f"| {sym_str} | {stage_str} | {oi_str} | {mcap_str} | {ratio_str} | {chg_str} | {fr_str} | {lsr_str} | {verdict_str} | {strat_str} |")
                
            md_lines.extend([
                "",
                "### 💀 看板 B：多杀多连环爆仓去杠杆进行时 (ΔOI <= -15% & 踩踏出货)",
                "| 代币 (Symbol) | 决策阶段 (Stage) | 全网持仓 (OI) | 单日去杠杆幅度 (ΔOI) | 1H 去杠杆 (Δ) | 资金费率 | 多空比 (LSR) | 踩踏微观行为归因 | 强制避险指令 |",
                "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
            ])
            for item in crash_res.get("crash_top", [])[:10]:
                sym_str = f"**{item['symbol']}**"
                stage_str = f"**{item['stage']}**"
                oi_str = f"${item['total_oi_usd']/1e6:.1f}M"
                chg_str = f"**{item['oi_change_24h']*100:+.1f}%**"
                chg1h_str = f"{item['oi_change_1h']*100:+.1f}%"
                fr_str = f"{item['funding_rate']:.5f}"
                lsr_str = f"{item['long_short_ratio']:.2f}"
                verdict_str = item["decision_verdict"]
                strat_str = item["strategy"]
                md_lines.append(f"| {sym_str} | {stage_str} | {oi_str} | {chg_str} | {chg1h_str} | {fr_str} | {lsr_str} | {verdict_str} | {strat_str} |")
                
            md_lines.extend([
                "",
                "### 🚀 看板 C：CEX 衍生品强轧空暴涨突破榜 (Squeeze Surge Top 10)",
                "| 代币 (Symbol) | 决策阶段 (Stage) | 全网持仓 (OI) | 24H OI增幅 (Δ) | 资金费率 | 多空比 (LSR) | 轧空动能定性 | 顺势交易策略 |",
                "| :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
            ])
            for item in crash_res.get("squeeze_top", [])[:10]:
                sym_str = f"**{item['symbol']}**"
                stage_str = f"**{item['stage']}**"
                oi_str = f"${item['total_oi_usd']/1e6:.1f}M"
                chg_str = f"**{item['oi_change_24h']*100:+.1f}%**"
                fr_str = f"{item['funding_rate']:.5f}"
                lsr_str = f"**{item['long_short_ratio']:.2f}**"
                verdict_str = item["decision_verdict"]
                strat_str = item["strategy"]
                md_lines.append(f"| {sym_str} | {stage_str} | {oi_str} | {chg_str} | {fr_str} | {lsr_str} | {verdict_str} | {strat_str} |")
            cal_sum = crash_res.get("calibration_summary") or {}
            cal_line = ""
            if cal_sum:
                cal_line = (
                    f"> **60d 动态校准权重** (`{cal_sum.get('weight_mode', 'EQUAL_FALLBACK')}` | "
                    f"`{cal_sum.get('status', 'N/A')}` | `n={cal_sum.get('sample_n', 0)}` | "
                    f"做空条件提升 `dist_lift={cal_sum.get('dist_cond_lift_24h')}%` (active={cal_sum.get('dist_resonance_active', 0)}) | "
                    f"护盘动态阈值 `P{int(float(cal_sum.get('whale_lock_quantile') or 0.5)*100)}={cal_sum.get('whale_lock_rho_threshold')}`)"
                )
            md_lines.extend([
                "",
                "### ⏳ 看板 D：连续 5 轮高杠杆多快照时序演进轨迹与波动度 (Window = 5 Snapshots)",
            ])
            if cal_line:
                md_lines.append(cal_line)
            md_lines.extend([
                "| 代币 (Symbol) | 5 轮持仓演化轨迹 (OI Trajectory) | 初值 → 现值 | 拟合增量 (Δ3/Δ5) | 连升/连降 | px5 / LSR / FR | R² / σ | 动态分 (多/空) | 信号与护盘标签 | 动态时序演化定性 |",
                "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
            ])
            for t in crash_res.get("trajectory_top", [])[:20]:
                sym_str = f"**{t['symbol']}**"
                traj_str = f"`{t['trajectory_str']}`"
                range_str = f"${t['init_oi']:.1f}M → ${t['curr_oi']:.1f}M"
                p3 = t.get("pct3")
                p5 = t.get("pct5", t.get("pct_oi", 0.0))
                delta_str = f"**{t['delta_oi']:+.2f}M ({p5:+.1f}%)**" + (f" / Δ3:{p3:+.1f}%" if p3 is not None else "")
                step_str = f"↑{t.get('up_steps', 0)}/↓{t.get('dn_steps', 0)}"
                px_fr_str = f"{t.get('px_pct5', 0.0):+.1f}% / {t.get('long_short_ratio', 1.0):.2f} / {t.get('funding_rate', 0.0)*100:+.3f}%"
                sigma_str = f"R²={t.get('r2_linearity', 0.0):.2f} / σ={t['sigma_norm']:.2f}"
                score_str = f"{t.get('long_composite_score', 0.0):.1f} / {t.get('short_composite_score', 0.0):.1f}"
                tags = [x for x in str(t.get("matched_signals") or "").split(",") if x]
                if t.get("double_short_resonance"):
                    tags.append("DOUBLE_SHORT_RESONANCE")
                if t.get("whale_lock_guard"):
                    tags.append("WHALE_LOCK_GUARD")
                tag_str = "`" + ",".join(tags) + "`" if tags else "—"
                thesis_str = t["thesis"]
                md_lines.append(f"| {escape_md_cell(sym_str)} | {escape_md_cell(traj_str)} | {escape_md_cell(range_str)} | {escape_md_cell(delta_str)} | {escape_md_cell(step_str)} | {escape_md_cell(px_fr_str)} | {escape_md_cell(sigma_str)} | {escape_md_cell(score_str)} | {escape_md_cell(tag_str)} | {escape_md_cell(thesis_str)} |")
    except Exception as e:
        logger.error(f"第十一屏构建失败: {e}", exc_info=True)

    md_lines.extend([
        "",
        "---",
        "",
        "## 🔗 底层专业子引擎钻取索引 (Drilldown Links)",
        "- 🚀 [拉升前兆与流动性共振报告 (Pump Radar)](../pump/latest_pump_report.md)",
        "- 📊 [长期画像与多周期回测报告 (History Backtest)](../history/latest_history_report.md)",
        "- ⚡ [实盘突发异动与穿透观察专报 (Anomaly Watch)](../anomaly/latest_实时信号验证报告_实盘观察.md)",
        "",
    ])

    report_content = "\n".join(md_lines)

    # 写入文件（支持单测传入隔离 output_dir 或关闭落盘，避免污染生产报告目录）
    if write_files:
        import config as _cfg
        out_dir = Path(output_dir) if output_dir else Path(_cfg.REPORT_DIR)
        out_dir.mkdir(parents=True, exist_ok=True)

        ts_clean = scan_time.replace(":", "").replace("-", "").replace(" ", "_")
        report_file = out_dir / f"meta_{ts_clean}.md"
        report_file.write_text(report_content, encoding="utf-8")

        latest_file = out_dir / "latest_meta_dashboard.md"
        latest_file.write_text(report_content, encoding="utf-8")

        logger.info(f"Master Cockpit 总控报告已成功生成: {report_file} 和 {latest_file}")
    return report_content

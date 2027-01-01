"""
price_fit_radar.py — 真实市场前向行情拟合与过热-衰减预警雷达引擎
基于 VPS 真实前向行情实证（N=20387，跨代币 N=171）构建的确定性物理校准模型
"""
from __future__ import annotations
import json
import math
from dataclasses import dataclass
import sqlite3
import config as _pfr_cfg
from asof_price_metrics import fetch_latest_token_history_row

@dataclass
class FitCalibrationResult:
    token_address: str
    calibrated_score: float
    fit_delta: float
    consec_acc: int
    score_sigma: float
    retention_7d: float
    lifecycle_status: str       # ACCELERATING / STEADY / OVERHEATING / HIGH_DIVERGENCE / DIST_WARN / CHURN_ALERT / DENIED / NORMAL
    action_guide: str           # 操作指引: 重仓持有 / 稳态观察 / 减仓止盈 / 规避追高 / 风控拦截

def calculate_fit_calibration(res, token_data, conn: sqlite3.Connection = None) -> FitCalibrationResult:
    """
    单代币前向行情校准算法:
    1. 终审一票否决门禁: 若被判为 DENIED 或 DIST，绝对阻断加速蓄力标签 (杜绝逻辑自相矛盾)
    2. 动静互补连续吸筹与留存安全垫:
       - consec >= 7 and retention >= 70%: +1.10 (动能+锁仓垫), ACCELERATING
       - consec >= 7 and retention >= 50%: +0.80, ACCELERATING
       - consec >= 7 and 0 < retention < 50%: -0.50, 标记 CHURN_ALERT (筹码大幅流失警惕伪吸筹)
       - consec >= 3 and retention >= 70%: +0.70, ACCELERATING
       - consec >= 3 and retention >= 50%: +0.40, ACCELERATING
       - consec >= 3 and 0 < retention < 50%: +0.00, NORMAL
       - retention == 0.0 (新币/缺失): consec >= 7 -> +0.80, consec >= 3 -> +0.40
       - consec < 3 and retention >= 70%: +0.30 (纯安全垫)
    3. 成本出货 / 死亡螺旋硬门禁: cb_verdict == 'DEATH_SPIRAL' 阻断加速蓄力，标记 DIST_WARN
    4. 引擎/时序分歧惩罚: sigma >= 1.6 -> 线性衰减 (实证 MDD IC=-0.2072)
    5. 极高分过热衰减: score >= 3.8 且无新动能 -> -0.8, 标记 OVERHEATING (防追顶)
    """
    tier = getattr(res, "confidence_tier", "")
    verdict = getattr(res, "meta_verdict", "")
    cb_verdict = getattr(res, "cb_verdict", "")
    consec = int(getattr(res, "consec_acc", 0) or 0)
    sigma = getattr(res, "series_std", 0.0) or 0.0

    # 优先从 token_data 读取 retention_7d，兜底直查 token_history
    retention = getattr(token_data, "retention_7d", None)
    if retention is None or retention == 0.0:
        retention = getattr(token_data, "retention_ratio", 0.0) or 0.0
    if not retention and conn:
        try:
            row_th = fetch_latest_token_history_row(
                conn, getattr(res, "chain", "") or "", res.token_address, "retention_7d"
            )
            if row_th and row_th[0] is not None:
                retention = round(float(row_th[0]), 2)
        except Exception:
            pass
    retention = retention or 0.0

    # 读取最新市场收益率 (供 Gate 0.5 破位硬门禁前置判断)
    price_ret = getattr(res, "price_now_ret", None)
    if price_ret is None and token_data:
        price_ret = getattr(token_data, "price_now_ret", None)
    if price_ret is None and conn:
        try:
            row_p = fetch_latest_token_history_row(
                conn, getattr(res, "chain", "") or "", res.token_address, "price_now_ret"
            )
            if row_p and row_p[0] is not None:
                price_ret = round(float(row_p[0]), 2)
                if getattr(res, "price_now_ret", None) is None:
                    res.price_now_ret = price_ret
        except Exception:
            pass

    # ── 门禁 0.5 [ALGO-01 前置熔断]: 二级市场价格破位 <= -15% 一票否决硬门禁 ──
    # 同步覆写 meta_verdict / confidence_tier / stage，彻底杜绝同批 L1/L2 与 DECAY_BREAKDOWN 精神分裂
    _v2_on = bool(getattr(_pfr_cfg, "DRAWDOWN_GATE_V2_ENABLED", False))
    _stake_gate_on = bool(getattr(_pfr_cfg, "LOW_ACC_STAKE_GATE_ENABLED", True))
    _stake_tier = getattr(res, "stake_tier", "NOT_EVALUATED")
    if (not _v2_on) and price_ret is not None and price_ret <= -15.0:
        delta = -1.20
        status = "DECAY_BREAKDOWN"
        guide = f"价格下行破位({price_ret:.1f}%)，一票否决严禁介入"
        res.meta_verdict = "DIST"
        res.stage = "DISTRIBUTING"
        res.confidence_tier = "DENIED"
        res.lifecycle_status = status
        if getattr(res, "gate_source", "NONE") in ("NONE", "", None):
            res.gate_source = "GATE_0.5"
        if getattr(res, "price_drawdown_gate", "NOT_EVALUATED") in ("NOT_EVALUATED", "PASS", ""):
            res.price_drawdown_gate = "DECAY_70" if price_ret <= -70.0 else ("DECAY_50" if price_ret <= -50.0 else "WARN_15")
        # 追加 Gate 0.5 原子原因并确保 dump_reasons 不留空（禁误导充值兜底）
        _atoms = list(getattr(res, "gate_atoms", None) or [])
        if not any(a.get("code") == "GATE_0.5_CUM_DROP" for a in _atoms):
            _ref_d = getattr(res, "price_ref_date", None)
            _atoms.append({
                "code": "GATE_0.5_CUM_DROP",
                "actual": round(float(price_ret), 2),
                "threshold": -15.0,
                "window": f"cum@{_ref_d}" if _ref_d else "cum@UNKNOWN",
                "as_of": getattr(res, "price_as_of_ts", None),
                "penalty": delta,
            })
        res.gate_atoms = _atoms
        res.gate_atoms_json = json.dumps(_atoms, ensure_ascii=False)
        if not getattr(res, "dump_reasons", ""):
            res.dump_reasons = f"旧累计规则破位({price_ret:.1f}%, 仅价格规则)"
        final_score = round(max(0.0, res.meta_score + delta), 2)
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=final_score,
            fit_delta=round(delta, 2),
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status=status,
            action_guide=guide
        )

    # P2 V2 破位优先保留 DECAY_BREAKDOWN（绝不被下方门禁 0 覆写为 DENIED，也不重复扣 -1.20）
    if _v2_on and getattr(res, "lifecycle_status", "") == "DECAY_BREAKDOWN":
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=round(max(0.0, res.meta_score), 2),
            fit_delta=0.0,
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status="DECAY_BREAKDOWN",
            action_guide="一票否决阻断 / 严禁抄底"
        )

    # 门禁 0: 终审一票否决权高于历史吸筹动能 (非负截断)
    if tier == "DENIED" or verdict == "DIST" or res.meta_score <= -2.0:
        if tier != "DENIED" and (verdict == "DIST" or res.meta_score <= -2.0):
            res.confidence_tier = "DENIED"
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=round(max(0.0, res.meta_score), 2),
            fit_delta=0.0,
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status="DENIED",
            action_guide="风控拦截 / 严禁介入"
        )

    # 门禁 0.1: CEX 资金流拟合与仲裁前置核心状态继承
    curr_status = getattr(res, "lifecycle_status", "")
    if curr_status == "ULTRA_ACC":
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=round(max(0.0, res.meta_score + 1.10), 2),
            fit_delta=1.10,
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status="ULTRA_ACC",
            action_guide="顶级真金共振，现货分批建仓 / 中长线持有"
        )
    elif curr_status == "OVERHEATING":
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=round(max(0.0, res.meta_score - 0.50), 2),
            fit_delta=-0.50,
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status="OVERHEATING",
            action_guide="现货高位止盈 / 规避追高"
        )
    elif curr_status == "DECAY_BREAKDOWN":
        _dec_delta = 0.0 if _v2_on else -1.20
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=round(max(0.0, res.meta_score + _dec_delta), 2),
            fit_delta=_dec_delta,
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status="DECAY_BREAKDOWN",
            action_guide="一票否决阻断 / 严禁抄底"
        )
    if _v2_on and _stake_gate_on and _stake_tier == "MICRO_ACC_STAKE_VETO":
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=round(max(0.0, res.meta_score), 2),
            fit_delta=0.0,
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status="NORMAL",
            action_guide="微仓分散吸筹(<1.0%)，仅观察不介入"
        )
    _atom_codes_pfr = {a.get("code", "") for a in (getattr(res, "gate_atoms", None) or []) if isinstance(a, dict)}
    if _v2_on and ("PENDING_PRICE_EVIDENCE" in _atom_codes_pfr or "QUOTE_STALE_24H" in _atom_codes_pfr):
        return FitCalibrationResult(
            token_address=res.token_address,
            calibrated_score=round(max(0.0, res.meta_score), 2),
            fit_delta=0.0,
            consec_acc=consec,
            score_sigma=sigma,
            retention_7d=retention,
            lifecycle_status="NORMAL",
            action_guide=getattr(res, "fit_action_guide", "") or "价格证据缺失/过期，维持观察"
        )

    delta = 0.0
    status = "NORMAL"
    guide = "中性观察"

    # 1. 动静互补与连续吸筹模型 (结合 retention_7d 存量与 consec 动能)
    if consec >= 7:
        if retention >= 70.0:
            delta += 1.10  # 0.80 (动能) + 0.30 (锁仓安全垫)
            status = "ACCELERATING"
            guide = "核心强动能，真金持续蓄力"
        elif retention >= 50.0:
            delta += 0.80
            status = "ACCELERATING"
            guide = "多轮持续吸筹，动能健康"
        elif retention > 0.0:
            # 留存不足 50%：筹码严重松动溃逃（如 TAKE 39.4%），剥夺动能加分并预警
            delta -= 0.50
            status = "CHURN_ALERT"
            guide = f"大户留存骤降({retention:.1f}%)，筹码严重流失"
        else:
            # 修复漏洞：历史留存数据缺失/为0时，严禁盲目判定加速蓄力，回退 NORMAL
            delta += 0.00
            status = "NORMAL"
            guide = "历史留存数据缺失，维持中性观察"
    elif consec >= 3:
        if retention >= 70.0:
            delta += 0.70  # 0.40 (动能) + 0.30 (锁仓安全垫)
            status = "ACCELERATING"
            guide = "稳步建仓，大户锁仓良好"
        elif retention >= 50.0:
            delta += 0.40
            status = "ACCELERATING"
            guide = "多轮持续吸筹，动能健康"
        elif retention > 0.0:
            delta += 0.00
            status = "NORMAL"
            guide = "动能初现但留存偏低，观察沉淀"
        else:
            # 修复漏洞：历史留存数据缺失/为0时，回退 NORMAL
            delta += 0.00
            status = "NORMAL"
            guide = "历史留存数据缺失，维持中性观察"
    else:
        if retention >= 70.0:
            delta += 0.30
            guide = "长期大户锁仓，具备抗跌安全垫"

    # 2. 成本出货 / 死亡螺旋硬门禁 (若成本端爆出死亡螺旋，强行拦截出货)
    if cb_verdict == "DEATH_SPIRAL":
        delta -= 0.80
        status = "DIST_WARN"
        guide = "成本死亡螺旋预警，主力深水出货"

    # 3. 分歧度风险对冲 (实证 MDD IC=-0.2072)
    _pen_div = 0.0
    if sigma >= 1.6:
        _pen_div = round(0.6 * (sigma - 1.6), 2)
        delta -= _pen_div
        status = "HIGH_DIVERGENCE"
        guide = f"得分分歧拉锯(σ={sigma:.2f})，谨防暴跌回撤"

    # 4. 高分未满3轮分治：仅正涨幅可判 OVERHEATING；无正涨幅为 UNCONFIRMED_SPIKE 且不与 HIGH_DIVERGENCE 叠扣
    if res.meta_score >= 3.8 and consec < 3:
        _r7_p = getattr(res, "rolling_7d_ret_strict", None)
        _r24_p = getattr(res, "ret_24h_asof", None)
        _asof_ev_p = bool(getattr(token_data, "asof_evaluated", False)) if token_data is not None else False
        if _asof_ev_p:
            _has_pos_surge = (_r7_p is not None and float(_r7_p) >= 25.0) or (_r24_p is not None and float(_r24_p) >= 15.0)
        else:
            _has_pos_surge = (_r7_p is not None and float(_r7_p) >= 25.0) or (price_ret is not None and float(price_ret) >= 50.0)
        if _v2_on:
            _extra = max(0.0, 0.80 - _pen_div)
            delta -= _extra
        else:
            delta -= 0.80
        if _has_pos_surge:
            status = "OVERHEATING"
            guide = "短期涨幅较大且高分未满3轮，警惕高位追高"
        elif _v2_on:
            if status == "HIGH_DIVERGENCE":
                guide = f"{guide}·高分首现待确认"
            else:
                status = "NORMAL"
                guide = "高分首现未满3轮待确认(UNCONFIRMED_SPIKE)"
        else:
            status = "OVERHEATING"
            guide = "高位动能衰竭，触发过热追高预警"
        if getattr(res, "confidence_tier", "") in ("L1-Alpha", "L1-Squeeze", "L1-Special"):
            res.confidence_tier = "L2-Bet"

    # P2 微仓占比封顶：禁止 consec_acc 把 LOW_ACC_STAKE_CAP 标的反向提拔为 ACCELERATING 或净加分
    if _v2_on and _stake_gate_on and _stake_tier == "LOW_ACC_STAKE_CAP":
        if delta > 0:
            delta = 0.0
        if status == "ACCELERATING":
            status = "NORMAL"
            guide = "吸筹持仓占比偏低(<2.5%)，禁止晋升加速/L1"

    final_score = round(max(0.0, res.meta_score + delta), 2)
    return FitCalibrationResult(
        token_address=res.token_address,
        calibrated_score=final_score,
        fit_delta=round(delta, 2),
        consec_acc=consec,
        score_sigma=sigma,
        retention_7d=retention,
        lifecycle_status=status,
        action_guide=guide
    )

def build_screen8_radar_data(all_arbitrated: list, conn: sqlite3.Connection = None) -> dict[str, list[dict]]:
    """
    分层精炼重构：将全库 140+ 标的大杂烩平铺重构为四大精炼决策矩阵 (每类精选 Top 5)
    彻底杜绝 DENIED 标的混入，大幅降噪 85%+
    返回格式:
    {
        "l1_top": [...],     # L1 顶级共振冲刺池 (Top 5)
        "l2_top": [...],     # L2 潜力蓄力池 (Top 5)
        "alert_top": [...],  # 极高分过热滞涨与风险预警池 (Alert Top 5)
        "l3_top": [...],     # L3 观察池连续吸筹黑马 (Top 5)
    }
    """
    items = []
    for r in all_arbitrated:
        calib = getattr(r, "_calib_result", None)
        if calib:
            items.append({
                "chain": r.chain,
                "token_address": r.token_address,
                "token_symbol": r.token_symbol,
                "meta_score": r.meta_score,
                "calibrated_score": calib.calibrated_score,
                "fit_delta": calib.fit_delta,
                "consec_acc": calib.consec_acc,
                "score_sigma": calib.score_sigma,
                "retention_7d": calib.retention_7d,
                "lifecycle_status": calib.lifecycle_status,
                "action_guide": calib.action_guide,
                "confidence_tier": r.confidence_tier,
                "meta_verdict": r.meta_verdict,
            })

    # 1. 过滤有效非否决标的
    valid_items = [d for d in items if d["confidence_tier"] != "DENIED" and d["meta_verdict"] != "DIST" and d["meta_score"] > 0]

    # ── 模块 1: L1 顶级共振与真金冲刺池 (Top 5) ──
    l1_candidates = [
        d for d in valid_items 
        if d["confidence_tier"] in ("L1-Alpha", "L1-Squeeze", "L1-Special") 
        and d["meta_score"] >= 7.0
        and d["lifecycle_status"] not in ("OVERHEATING", "HIGH_DIVERGENCE", "DIST_WARN", "CHURN_ALERT", "DECAY_BREAKDOWN")
    ]
    l1_candidates.sort(key=lambda x: x["calibrated_score"], reverse=True)
    l1_top = l1_candidates[:5]

    # ── 模块 2: L2 潜力蓄力池 (Top 5) ──
    l2_candidates = [
        d for d in valid_items 
        if d["confidence_tier"] in ("L2-Bet", "L2-Speculative") 
        and d["lifecycle_status"] not in ("OVERHEATING", "HIGH_DIVERGENCE", "DIST_WARN", "CHURN_ALERT", "DECAY_BREAKDOWN")
    ]
    l2_candidates.sort(key=lambda x: x["calibrated_score"], reverse=True)
    l2_top = l2_candidates[:5]

    # ── 模块 3: 极高分过热滞涨与风险预警池 (Risk Alert Top 5) ──
    # 包含 OVERHEATING / HIGH_DIVERGENCE / DIST_WARN / CHURN_ALERT 或 score_sigma >= 1.6
    alert_candidates = [
        d for d in items 
        if d["lifecycle_status"] in ("OVERHEATING", "HIGH_DIVERGENCE", "DIST_WARN", "CHURN_ALERT", "DECAY_BREAKDOWN")
        or d["score_sigma"] >= 1.6
    ]
    severity_map = {"DECAY_BREAKDOWN": 5, "DIST_WARN": 4, "CHURN_ALERT": 3, "OVERHEATING": 2, "HIGH_DIVERGENCE": 1}
    alert_candidates.sort(
        key=lambda x: (severity_map.get(x["lifecycle_status"], 0), x["score_sigma"]),
        reverse=True
    )
    alert_top = alert_candidates[:5]

    # ── 模块 4: L3 观察池连续吸筹黑马 (Top 5) ──
    # 在 L3-Watch 中按真实持续吸筹轮次 (全系统最强正信号 IC=+0.2023) 沙里淘金
    l3_candidates = [
        d for d in valid_items 
        if d["confidence_tier"] == "L3-Watch" 
        and d["consec_acc"] >= 7
        and d["lifecycle_status"] not in ("DIST_WARN", "CHURN_ALERT", "DECAY_BREAKDOWN")
    ]
    l3_candidates.sort(key=lambda x: (x["consec_acc"], x["calibrated_score"]), reverse=True)
    l3_top = l3_candidates[:5]

    return {
        "l1_top": l1_top,
        "l2_top": l2_top,
        "alert_top": alert_top,
        "l3_top": l3_top,
    }

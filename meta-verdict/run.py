#!/usr/bin/env python3
from __future__ import annotations
"""
meta-verdict 主入口
五引擎仲裁 → 趋势分析 → 综合排名 + 生命周期状态

用法:
    python3 meta-verdict/run.py          # 全量仲裁
    python3 meta-verdict/run.py --symbol GWEI  # 单币诊断
"""
import os as _os, sys as _sys
_AS_ROOT = _os.path.dirname(_os.path.abspath(__file__))
if _os.path.basename(_AS_ROOT) != 'AI-SUM' and _os.path.exists(_os.path.join(_os.path.dirname(_AS_ROOT), 'bj_time.py')):
    _AS_ROOT = _os.path.dirname(_AS_ROOT)
if _AS_ROOT not in _sys.path:
    _sys.path.insert(0, _AS_ROOT)
from bj_time import ensure_beijing_tz as _ensure_bj_tz
_ensure_bj_tz()
import sys
import os
import logging
import argparse
from datetime import datetime
from pathlib import Path

# 确保 meta-verdict 目录及 AI-SUM 项目根目录均加入 sys.path
_current_dir = Path(__file__).resolve().parent
_root_dir = _current_dir.parent
if str(_current_dir) not in sys.path:
    sys.path.insert(0, str(_current_dir))
if str(_root_dir) not in sys.path:
    sys.path.insert(0, str(_root_dir))

import config
from collector import get_connection, ensure_tables, collect_all_tokens, save_meta_result, ensure_hop2_tracking_table, ensure_token_lifecycle_table, collect_hop2_tracking, update_hop2_screen7_metrics
from arbitrator import run_arbitration, arbitrate
from trend_analyzer import analyze_trend
from report_generator import generate_report

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("meta-verdict")


def main():
    parser = argparse.ArgumentParser(description="meta-verdict 五引擎仲裁")
    parser.add_argument("--symbol", help="单币诊断")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    scan_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    ensure_tables(conn)
    ensure_hop2_tracking_table(conn)

    # ── 引擎健康自检 ──
    health = _check_engine_health(conn)

    # 收集所有代币跨引擎数据
    all_data = collect_all_tokens(conn)
    logger.info(f"收集到 {len(all_data)} 个有信号代币（至少 1 个引擎命中）")

    # 单币过滤
    if args.symbol:
        all_data = [d for d in all_data if d.token_symbol.upper() == args.symbol.upper()]
        if not all_data:
            logger.error(f"未找到代币: {args.symbol}")
            conn.close()
            return
        args.verbose = True

    # ── hop2 前置动态跟踪采集 ──
    tokens_to_track = [
        {"chain": d.chain, "token_address": d.token_address.lower(), "token_symbol": d.token_symbol}
        for d in all_data
    ]
    hop2_saved = collect_hop2_tracking(conn, scan_time, tokens_to_track)
    logger.info(f"hop2_tracking 动态采集完成: {hop2_saved} 条")

    # 从刚灌好的 hop2_tracking 表中批量读取当前快照百分比
    hop2_map = {}
    try:
        for row in conn.execute("SELECT chain, token_address, hop2_acc_pct FROM hop2_tracking WHERE scan_time = ?", [scan_time]):
            _a = row["token_address"].lower()
            _c = (row["chain"] or "").lower()
            hop2_map[(_c, _a)] = row["hop2_acc_pct"] or 0
            hop2_map.setdefault(_a, row["hop2_acc_pct"] or 0)
    except Exception as _e:
        logger.error(f"加载 hop2 映射失败: {_e}")

    # ── Step 1 (C3 原子管道): 预读最近 5 轮历史得分算前置 series_std，供 arbitrate 判断过热与波动 ──
    try:
        import numpy as _np
        from arbitrator import _version_family_clause as _vfc
        _vf_run = "V2" if getattr(config, "DRAWDOWN_GATE_V2_ENABLED", False) else "V1"
        _vf_sql = _vfc(conn, _vf_run == "V2")
        hist_rows = conn.execute(
            f"""SELECT chain, lower(token_address) AS addr, meta_score, scan_time
               FROM meta_snapshots
               WHERE scan_time < ?{_vf_sql}
               ORDER BY scan_time DESC LIMIT 2000""",
            (scan_time,)
        ).fetchall()
        hist_map = {}
        for hr in hist_rows:
            k = (hr["chain"], hr["addr"])
            lst = hist_map.setdefault(k, [])
            if len(lst) < 5 and hr["meta_score"] is not None:
                lst.append(float(hr["meta_score"]))
        for d in all_data:
            seq = list(reversed(hist_map.get((d.chain, d.token_address.lower()), [])))
            d.hist_scores = seq
            d.series_std = round(float(_np.std(seq)), 2) if len(seq) >= 2 else 0.0
    except Exception as _he:
        logger.warning(f"预读历史时序 std 失败(回退0.0): {_he}")

    # ── Step 2: 全量仲裁（出厂即获 hop2、smooth、resilience 与 consec_acc）──
    _sym_keys: dict[str, set[tuple[str, str]]] = {}
    for _d in all_data:
        _su = (_d.token_symbol or "").upper()
        if _su and _su != "?":
            _sym_keys.setdefault(_su, set()).add(((_d.chain or "").lower(), (_d.token_address or "").lower()))
    dup_symbols = {_su for _su, _ks in _sym_keys.items() if len(_ks) > 1}
    all_arbitrated = [arbitrate(d, hop2_pct=hop2_map.get((d.chain.lower(), d.token_address.lower()), hop2_map.get(d.token_address.lower(), 0.0)), conn=conn, scan_time=scan_time, dup_symbols=dup_symbols) for d in all_data]

    # ── Step 3: 内存态趋势分析 + 第八屏真实价格校准（含 Gate 0.5 -15% 一票否决同步覆写）──
    trend = analyze_trend(conn, all_arbitrated, scan_time, version_family=("V2" if getattr(config, "DRAWDOWN_GATE_V2_ENABLED", False) else "V1"))
    if trend.has_prev:
        logger.info(f"趋势对比: vs {trend.prev_scan_time} | "
                     f"新进{len(trend.newcomers)} 退出{len(trend.exits)} "
                     f"↑{trend.score_up} ↓{trend.score_down} →{trend.stable} "
                     f"跃变{len(trend.jumps)}")

    screen8_data = {}
    try:
        import price_fit_radar
        token_data_map = {}
        for d in all_data:
            token_data_map[(d.chain.lower(), d.token_address.lower())] = d
            token_data_map.setdefault(d.token_address.lower(), d)
        for r in all_arbitrated:
            t_data = token_data_map.get((r.chain.lower(), r.token_address.lower()), token_data_map.get(r.token_address.lower()))
            # 内存态终审分歧校验：若计入当轮后 series_std >= 1.8，禁止留居 L1-Alpha/Squeeze
            if getattr(r, "series_std", 0.0) >= 1.8 and r.confidence_tier in ("L1-Alpha", "L1-Squeeze", "L1-Special"):
                r.confidence_tier = "L2-Bet"
            calib = price_fit_radar.calculate_fit_calibration(r, t_data, conn=conn)
            r.fit_score_delta = calib.fit_delta
            r.calibrated_score = calib.calibrated_score
            if getattr(r, "coverage_gate", "PASS") == "INSUFFICIENT_FLOW_COVERAGE" and r.meta_verdict != "DIST":
                r.lifecycle_status = "INSUFFICIENT_FLOW_COVERAGE"
                r.fit_action_guide = "新入池流水覆盖不足(<50%)，仅作观察等待补齐基线"
            else:
                r.lifecycle_status = calib.lifecycle_status
                r.fit_action_guide = calib.action_guide
                if calib.lifecycle_status == "OVERHEATING" and r.confidence_tier in ("L1-Alpha", "L1-Squeeze", "L1-Special"):
                    r.confidence_tier = "L2-Bet"
            r._calib_result = calib

        screen8_data = price_fit_radar.build_screen8_radar_data(all_arbitrated, conn=conn)
        logger.info(f"第八屏雷达数据构建完成: L1={len(screen8_data.get('l1_top', []))}, L2={len(screen8_data.get('l2_top', []))}, Alert={len(screen8_data.get('alert_top', []))}, L3={len(screen8_data.get('l3_top', []))}")
    except Exception as e:
        logger.error(f"第八屏构建失败: {e}", exc_info=True)

    # 基于内存终审态分流，保证报告与入库 100% 一致
    _min_cov_run = float(os.getenv("MIN_FLOW_COVERAGE", "0.50"))
    acc_list = sorted([
        r for r in all_arbitrated
        if r.meta_verdict == "ACC" and float(getattr(r, "flow_coverage", 1.0)) >= _min_cov_run
    ], key=lambda r: r.meta_score, reverse=True)
    dist_list = sorted([r for r in all_arbitrated if r.meta_verdict == "DIST"], key=lambda r: r.meta_score)

    # ── Step 4: 一次性原子写穿 meta_snapshots 与 token_lifecycle（零二次覆写）──
    for r in all_arbitrated:
        save_meta_result(conn, {
            "scan_time":      scan_time,
            "chain":          r.chain,
            "token_address":  r.token_address,
            "token_symbol":   r.token_symbol,
            "meta_score":     r.meta_score,
            "meta_score_smooth": r.meta_score_smooth,
            "meta_verdict":   r.meta_verdict,
            "engine_hits":    r.engine_hits,
            "master_signal":  r.master_signal,
            "opus_verdict":   r.opus_verdict,
            "unified_signal": r.unified_signal,
            "whale_level":    r.whale_level,
            "cb_verdict":     r.cb_verdict,
            "stage":          r.stage,
            "confidence_tier": getattr(r, "confidence_tier", "L3-Watch"),
            "resilience_index": getattr(r, "resilience_index", 0.0),
            "resilience_norm": getattr(r, "resilience_norm", 0.5),
            "master_score":   r.master_score,
            "opus_score":     r.opus_score,
            "unified_score":  r.unified_score,
            "whale_score":    r.whale_score,
            "cb_score":       r.cb_score,
            "hop2_score":     r.hop2_score,
            "fresh_wallet_score": getattr(r, "fresh_wallet_score", 0.0),
            "fresh_1_7d_count": getattr(r, "fresh_1_7d_count", 0),
            "fresh_1d_count": getattr(r, "fresh_1d_count", 0),
            "fresh_2d_count": getattr(r, "fresh_2d_count", 0),
            "fresh_3d_count": getattr(r, "fresh_3d_count", 0),
            "fresh_4_7d_count": getattr(r, "fresh_4_7d_count", 0),
            "fresh_1_7d_hold_pct": getattr(r, "fresh_1_7d_hold_pct", 0.0),
            "sybil_pattern":      getattr(r, "sybil_pattern", "REGULAR"),
            "fit_score_delta":    getattr(r, "fit_score_delta", 0.0),
            "calibrated_score":   getattr(r, "calibrated_score", 0.0),
            "lifecycle_status":   getattr(r, "lifecycle_status", "NORMAL"),
            "fit_action_guide":   getattr(r, "fit_action_guide", ""),
            "dump_penalty":       getattr(r, "dump_penalty", 0.0),
            "dump_reasons":       getattr(r, "dump_reasons", ""),
            "price_now_ret":      getattr(r, "price_now_ret", None),
            "hold_delta_72h_pct": getattr(r, "hold_delta_72h_pct", None),
            "chain_flow_score": getattr(r, "chain_flow_score", None),
            "chain_flow_verdict": getattr(r, "chain_flow_verdict", "NOT_EVALUATED"),
            "opus_scale_tag": getattr(r, "opus_scale_tag", "LEGACY_REL_PCT"),
            "price_drawdown_gate": getattr(r, "price_drawdown_gate", "NOT_EVALUATED"),
            "gate_source": getattr(r, "gate_source", "NONE"),
            "price_ref_date": getattr(r, "price_ref_date", None),
            "price_ref_age_days": getattr(r, "price_ref_age_days", None),
            "rolling_7d_ret": getattr(r, "rolling_7d_ret", None),
            "hold_delta_72h_cst_pct": getattr(r, "hold_delta_72h_cst_pct", None),
            "hold_delta_72h_clean_pct": getattr(r, "hold_delta_72h_clean_pct", None),
            "cohort_inter_cnt": getattr(r, "cohort_inter_cnt", 0),
            "gate_atoms_json": getattr(r, "gate_atoms_json", "[]"),
            "price_as_of_ts": getattr(r, "price_as_of_ts", None),
            "ret_24h_asof": getattr(r, "ret_24h_asof", None),
            "rolling_7d_ret_strict": getattr(r, "rolling_7d_ret_strict", None),
            "drawdown_30d_pct": getattr(r, "drawdown_30d_pct", None),
            "shadow_gate_status": getattr(r, "shadow_gate_status", "NOT_EVALUATED"),
            "shadow_verdict_v2": getattr(r, "shadow_verdict_v2", "NOT_EVALUATED"),
            "cex_qty_net_flow_usd": getattr(r, "cex_qty_net_flow_usd", None),
            "cex_val_drift_usd": getattr(r, "cex_val_drift_usd", None),
            "cex_flow_basis": getattr(r, "cex_flow_basis", "NOT_EVALUATED"),
            "rule_version": getattr(r, "rule_version", "V2.1" if getattr(config, "DRAWDOWN_GATE_V2_ENABLED", False) else "V1_ROLLBACK"),
        })

    # ── 矛盾检测 ──
    from conflict_detector import detect_conflicts
    conflicts = detect_conflicts(all_arbitrated, all_data)

    # ── 第七屏：Hop-2 大额资金穿透与长期仓位接力扫描 ──
    screen7_data = []
    try:
        from hop2_whale_scanner import scan_hop2_whales
        from position_handover import scan_position_handovers
        import sqlite3
        src_conn = sqlite3.connect(f"file:{config.SRC_DB_PATH}?mode=ro", uri=True, timeout=30.0)
        tokens_for_s7 = [
            {"chain": d.chain, "token_address": d.token_address.lower(), "token_symbol": d.token_symbol}
            for d in all_data
        ]
        hop2_whales_map = scan_hop2_whales(src_conn, tokens_for_s7, min_usd=10000.0)
        handover_map = scan_position_handovers(src_conn, tokens_for_s7, min_days=14, min_usd=10000.0)
        src_conn.close()

        tier_map = {}
        for d in all_arbitrated:
            tier_map[(d.chain.lower(), d.token_address.lower())] = getattr(d, "confidence_tier", "L3-Watch")
            tier_map.setdefault(d.token_address.lower(), getattr(d, "confidence_tier", "L3-Watch"))
        score_map = {d.token_address.lower(): d.meta_score for d in all_arbitrated}

        all_keys = set(hop2_whales_map.keys()) | set(handover_map.keys())
        for k in all_keys:
            hw = hop2_whales_map.get(k)
            ho = handover_map.get(k)
            chain = hw["chain"] if hw else ho["chain"]
            addr = hw["token_address"] if hw else ho["token_address"]
            sym = hw["token_symbol"] if hw else ho["token_symbol"]

            screen7_data.append({
                "symbol": sym,
                "chain": chain,
                "token_address": addr,
                "meta_score": score_map.get(addr.lower(), 0.0),
                "confidence_tier": tier_map.get(addr.lower(), "L3-Watch"),
                "whales": hw["whales"] if hw else [],
                "total_usd": hw["total_usd"] if hw else 0.0,
                "total_pct": hw["total_pct"] if hw else 0.0,
                "max_usd": hw["max_usd"] if hw else 0.0,
                "handover": ho["handover"] if ho else None,
            })

        screen7_data.sort(key=lambda x: (1 if x["handover"] else 0, x["total_usd"]), reverse=True)
        logger.info(f"第七屏数据构建完成: {len(screen7_data)} 个标的命中")
        try:
            update_hop2_screen7_metrics(conn, scan_time, screen7_data)
        except Exception as _s7e:
            logger.warning(f"第七屏摘要回写 hop2_tracking 异常: {_s7e}")
    except Exception as e:
        logger.error(f"第七屏扫描失败: {e}", exc_info=True)

    # 生成报告（含趋势+健康+矛盾+第七屏+第八屏）
    generate_report(acc_list, dist_list, len(all_data), scan_time, trend, health, conflicts, all_arbitrated=all_arbitrated, screen7_data=screen7_data, screen8_data=screen8_data)

    # ── 拉升前兆扫描 ──
    try:
        from pump_detector import run as pump_run
        pump_results = pump_run(scan_time)
        imm_count = sum(1 for r in pump_results if r.get("level") == "IMMINENT")
        logger.info(f"pump_detector 完成: {len(pump_results)} 代币, IMMINENT={imm_count}")
    except Exception as e:
        logger.error(f"pump_detector 失败: {e}")
    conn.close()


def _check_engine_health(conn) -> list[dict]:
    """检测每个引擎最新 scan_time，若 > 阈值 → 告警"""
    checks = {
        "master":     ("watchlist",              "last_updated"),
        "opus":       ("opus_snapshots",         "scan_time"),
        "whale":      ("whale_snapshots",        "scan_time"),
        "unified":    ("unified_results",        "scan_time"),
        "cost_basis": ("cost_basis_snapshots",   "scan_time"),
    }
    results = []
    now = datetime.now()
    for name, (table, col) in checks.items():
        try:
            row = conn.execute(f"SELECT MAX({col}) FROM {table}").fetchone()
            if not row or not row[0]:
                results.append({"engine": name, "status": "❌", "detail": "表为空", "gap_h": 999})
                continue
            last_str = row[0]
            # 兼容多种日期格式（含时区）
            last = None
            # 先尝试 fromisoformat（Python 3.11+ 支持时区）
            try:
                last = datetime.fromisoformat(last_str.replace("+00:00", "").replace("Z", ""))
            except Exception:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
                    try:
                        last = datetime.strptime(last_str, fmt)
                        break
                    except ValueError:
                        continue
            if last is None:
                results.append({"engine": name, "status": "⚠", "detail": f"日期解析失败: {last_str}", "gap_h": 999})
                continue
            gap_h = (now - last).total_seconds() / 3600
            if gap_h < config.ENGINE_HEALTH_MAX_HOURS:
                results.append({"engine": name, "status": "✅", "detail": f"{gap_h:.1f}h前", "gap_h": gap_h})
            else:
                results.append({"engine": name, "status": "⚠", "detail": f"{gap_h:.0f}h前", "gap_h": gap_h})
        except Exception as e:
            results.append({"engine": name, "status": "❌", "detail": str(e), "gap_h": 999})
    return results


def _update_lifecycle(conn, results, scan_time: str):
    """更新代币生命周期状态机"""
    ensure_token_lifecycle_table(conn, commit=False)

    for r in results:
        existing = conn.execute(
            "SELECT current_stage, stage_since FROM token_lifecycle WHERE chain=? AND token_address=?",
            (r.chain, r.token_address)
        ).fetchone()

        if existing:
            prev = existing[0] if isinstance(existing, tuple) else existing["current_stage"]
            old_since = existing[1] if isinstance(existing, tuple) else existing["stage_since"]
            since = old_since if r.stage == prev and old_since else scan_time
            transition = ""
            if prev in ("ACCUMULATING", "CONTROLLED") and r.stage == "DISTRIBUTING":
                transition = f"⚡ {prev}→DISTRIBUTING"
                logger.warning(f"生命周期跃迁: {r.token_symbol} {transition}")
            elif prev and prev != r.stage:
                transition = f"🔄 {prev}→{r.stage}"
            conn.execute("""
                UPDATE token_lifecycle
                SET current_stage=?, prev_stage=?, stage_since=?, last_updated=?,
                    meta_score=?, transition=?, token_symbol=?
                WHERE chain=? AND lower(token_address)=?
            """, (r.stage, prev, since, scan_time, r.meta_score, transition,
                  r.token_symbol, r.chain, r.token_address.lower()))
        else:
            conn.execute("""
                INSERT INTO token_lifecycle
                (chain, token_address, token_symbol, current_stage, prev_stage,
                 stage_since, last_updated, meta_score)
                VALUES (?,?,?,?,?,?,?,?)
            """, (r.chain, r.token_address, r.token_symbol, r.stage, "",
                  scan_time, scan_time, r.meta_score))

    conn.commit()
    logger.info(f"生命周期表已更新 {len(results)} 条记录")


if __name__ == "__main__":
    main()

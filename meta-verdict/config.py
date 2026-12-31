"""
meta-verdict 配置
"""
from __future__ import annotations

# ── 数据路径 ──
import os
_env_path = "/opt/AI-SUM/.env"
def _read_env(key, default=""):
    env_val = os.environ.get(key)
    if env_val:
        return env_val.strip()
    try:
        with open(_env_path, encoding="utf-8") as _ef:
            for line in _ef:
                if line.startswith(f"{key}="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return default

SUM_DB_PATH = _read_env("SUM_DB_PATH", "/opt/AI-SUM/select-sum.db")
SRC_DB_PATH = _read_env("SRC_DB_PATH", "/opt/select-coin/data/select.db")
REPORT_DIR  = _read_env("META_REPORT_DIR", "/opt/AI-SUM/report/meta")

# ── 积分权重 ──
MASTER_DIAMOND = 4
MASTER_RED     = 2
MASTER_YELLOW  = 1

OPUS_ACC_SCALE  = 0.04
OPUS_DIST_SCALE = 0.04

UNIFIED_SCORE = {
    "DIAMOND": 4,
    "RED":     2,
    "YELLOW":  1,
}

# unified 出货方向积分
UNIFIED_DIST_SCORE = {
    "SLOW_DIST":    -2,
    "WHALE_DUMP":   -3,
}

WHALE_HIGH   = 3
WHALE_MEDIUM = 2
WHALE_LOW    = 1

CB_SCORE = {
    "SQUEEZE_ACC_HIGH": 3,
    "STEALTH_ACC":      3,
    "SQUEEZE_ACC_MED":  2,
    "SQUEEZE_ACC_LOW":  1,
    "IRON_HOLD":        2,
    "DEATH_SPIRAL":    -5,
    "LIQUIDITY_CRISIS":-3,
    "PROFIT_EXIT":     -2,
    "BAG_PASSING":     -1,
    "COORDINATED_HOLD": 2,
}

# ── 仲裁阈值 ──
META_ACC_THRESHOLD  = 3.0
META_DIST_THRESHOLD = -2.0
META_TOP_N          = 20

# ── 趋势分析 ──
TREND_JUMP_THRESHOLD = 1.5    # 积分跃变阈值
ENGINE_HEALTH_MAX_HOURS = 3   # 引擎健康告警阈值（小时）

# ── hop2 庄控跟踪积分 (v5) ──
HOP2_ACC_BONUS = {
    "high":   1.5,   # hop2_acc_pct >= 30%
    "medium": 0.8,   # hop2_acc_pct >= 15%
    "low":    0.0,   # hop2_acc_pct < 15%
}

# ── CEX 资金流拟合与 Watchdog 熔断 (SSOT 规范) ──
CEX_FLOW_ENABLED   = True
CEX_FLOW_MAX_HOURS = 24.0

# ── Phase 4 (P2): 回撤门禁 v2、微仓占比准入与 token_history_v2 读取开关 ──
def _read_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        raw = _read_env(key, "true" if default else "false")
    return str(raw).strip().lower() in ("1", "true", "yes", "on")

DRAWDOWN_GATE_V2_ENABLED: bool = _read_bool("DRAWDOWN_GATE_V2_ENABLED", True)
LOW_ACC_STAKE_GATE_ENABLED: bool = _read_bool("LOW_ACC_STAKE_GATE_ENABLED", True)
TOKEN_HISTORY_V2_READ_ENABLED: bool = _read_bool("TOKEN_HISTORY_V2_READ_ENABLED", True)

V2_R7_BREAKDOWN_PCT: float = float(_read_env("V2_R7_BREAKDOWN_PCT", "-15.0"))
V2_DD30_BREAKDOWN_PCT: float = float(_read_env("V2_DD30_BREAKDOWN_PCT", "-30.0"))
V2_DD30_WARN_PCT: float = float(_read_env("V2_DD30_WARN_PCT", "-20.0"))
V2_DD30_SEVERE_PCT: float = float(_read_env("V2_DD30_SEVERE_PCT", "-50.0"))
V2_R24_CRASH_PCT: float = float(_read_env("V2_R24_CRASH_PCT", "-20.0"))
V2_CEX_QTY_INFLOW_USD: float = float(_read_env("V2_CEX_QTY_INFLOW_USD", "1000000.0"))
V2_MICRO_ACC_VETO_PCT: float = float(_read_env("V2_MICRO_ACC_VETO_PCT", "1.0"))
V2_LOW_ACC_CAP_PCT: float = float(_read_env("V2_LOW_ACC_CAP_PCT", "2.5"))

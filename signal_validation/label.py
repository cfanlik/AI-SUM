from __future__ import annotations
import sqlite3
import math
import bisect
from collections import defaultdict
from datetime import datetime, timedelta

def d(x):
    return datetime.fromisoformat(str(x).replace('Z', '+00:00').replace('+00:00', ''))

def med(x):
    x = sorted(x)
    return x[len(x)//2] if len(x)%2 else (x[len(x)//2-1] + x[len(x)//2])/2

def is_v3_dex(dex_id):
    if not dex_id:
        return False
    did = str(dex_id).lower()
    return 'v3' in did or 'clmm' in did or 'slipstream' in did or 'fusion' in did or 'v4' in did

def wilson_lower_bound(pos, total, confidence=0.95):
    if total == 0:
        return 0.0
    z = 1.96 # 95% confidence
    phat = pos / total
    return (phat + z*z/(2*total) - z * math.sqrt((phat*(1-phat)+z*z/(4*total))/total)) / (1 + z*z/total)

def evaluate_single_asset_path(
    chain: str,
    token_address: str,
    frozen_pool: str,
    candidate_pools: list[str],
    a_time: datetime,
    daily_snapshots: list[dict],
    identity_conflict: bool,
    conflict_time: datetime | None,
    v2_mul: float,
    v3_mul: float,
    breakout: float,
    select_db_path: str | any
) -> dict:
    label = 'censored'
    bt = None
    reason = '30d 内未满足 B 或 I'
    label_end_time = a_time + timedelta(days=30)
    
    pts = []
    for s in sorted(daily_snapshots, key=lambda x: d(x['source_scan_time'])):
        pts.append((
            d(s['source_scan_time']),
            float(s['price_usd']),
            float(s['reserve_usd']),
            float(s['daily_24h_rolling_volume_proxy']),
            s['dex_id'],
            s['pool_address']
        ))
        
    split_idx = 0
    for idx, p in enumerate(pts):
        if p[0] >= a_time:
            split_idx = idx
            break
            
    for i in range(split_idx, len(pts)):
        ts, p, lp, v, dex_id, curr_pool = pts[i]
        
        # 判定天数上限：A后30天
        if ts > a_time + timedelta(days=30):
            break
            
        window = pts[i-7:i]
        if len(window) < 7:
            continue
            
        bl = med([x[2] for x in window])
        bv = med([x[3] for x in window])
        
        # I 硬拦截 1: LP 下降 40%
        lp_invalid = (lp <= bl * 0.60)
        
        # I 硬拦截 2: 连续 2 天的主池漂移冲突 (C2)
        drift_invalid = (identity_conflict and conflict_time and ts >= conflict_time)
        
        if lp_invalid or drift_invalid:
            label = 'I_invalidated'
            bt = ts
            reason_list = []
            if lp_invalid:
                reason_list.append('LP 相对前 7 日中位下降>=40%')
            if drift_invalid:
                reason_list.append('主池漂移 identity_conflict')
            reason = " + ".join(reason_list)
            label_end_time = ts
            break
            
        vol_mul = v3_mul if is_v3_dex(dex_id) else v2_mul
        b_vol = (v >= max(1.0, bv) * vol_mul)
        
        if p >= max(x[1] for x in window) * breakout and b_vol and lp >= bl * 0.90:
            label = 'B_triggered'
            bt = ts
            reason = f'7d 突破+成交量自适应({vol_mul}x)+LP未下降'
            label_end_time = ts + timedelta(days=7)
            break
            
    r1d, r3d, r7d = None, None, None
    mdd_7d = None
    outcome_incomplete = 'PASS'
    soft_risk = 'PASS'
    
    if label == 'B_triggered' and bt is not None:
        times = [x[0] for x in pts]
        idx_entry = bisect.bisect_right([t.timestamp() for t in times], bt.timestamp())
        if idx_entry < len(pts):
            entry_time = pts[idx_entry][0]
            entry_p = pts[idx_entry][1]
            
            # C3: 结果期覆盖度解耦审计 [entry_time, entry_time + 7d] (至少 7 天且最大缺口 <= 1d)
            obs_pts = [x for x in pts if entry_time <= x[0] <= entry_time + timedelta(days=7)]
            obs_dates = sorted(list(set(x[0].date() for x in obs_pts)))
            
            outcome_gap_days = 0
            if len(obs_dates) >= 2:
                for idx_d in range(len(obs_dates)-1):
                    gap = (obs_dates[idx_d+1] - obs_dates[idx_d]).days - 1
                    if gap > outcome_gap_days:
                        outcome_gap_days = gap
                        
            if len(obs_dates) >= 7 and outcome_gap_days <= 1:
                # C5: 扣除滑点费用估算 0.5% 计算净收益
                fee_deduct = 0.005 # 0.5%
                r1d = round((obs_pts[0][1]/entry_p - 1 - fee_deduct)*100, 2) if len(obs_pts) > 1 else None
                r3d = round((obs_pts[min(2, len(obs_pts)-1)][1]/entry_p - 1 - fee_deduct)*100, 2) if len(obs_pts) > 2 else None
                r7d = round((obs_pts[-1][1]/entry_p - 1 - fee_deduct)*100, 2) if len(obs_pts) > 6 else None
                
                min_p = min(x[1] for x in obs_pts)
                mdd_7d = round((min_p/entry_p - 1)*100, 2)
            else:
                outcome_incomplete = 'outcome_incomplete'
        else:
            outcome_incomplete = 'outcome_incomplete'
                
        # 巨鲸快照无未来泄漏代理审计 (F6)
        at_str = a_time.isoformat(sep=' ')
        bt_str = bt.isoformat(sep=' ')
        
        # 适配 SourceLoader
        if hasattr(select_db_path, 'query_bubblemap_holders_union'):
            loader = select_db_path
            a_holders = loader.query_bubblemap_holders_union(chain, token_address, at_str)
            b_holders = loader.query_bubblemap_holders_union(chain, token_address, bt_str)
        else:
            import sys as _sys
            from pathlib import Path as _Path
            _rr = str(_Path(__file__).resolve().parent.parent)
            if _rr not in _sys.path: _sys.path.insert(0, _rr)
            from coverage_helper import s3_valid_clause as _s3_valid_clause
            conn = sqlite3.connect(f'file:{select_db_path}?mode=ro', uri=True)
            conn.row_factory = sqlite3.Row
            _s3_sql = _s3_valid_clause(conn)
            c = conn.cursor()
            a_holders = c.execute(f'''
                SELECT snapshot_time, hold_percentage FROM bubblemap_holders
                WHERE chain=? AND token_address=? AND snapshot_time<=?{_s3_sql}
                ORDER BY snapshot_time DESC LIMIT 40
            ''', (chain, token_address, at_str)).fetchall()
            b_holders = c.execute(f'''
                SELECT snapshot_time, hold_percentage FROM bubblemap_holders
                WHERE chain=? AND token_address=? AND snapshot_time<=?{_s3_sql}
                ORDER BY snapshot_time DESC LIMIT 40
            ''', (chain, token_address, bt_str)).fetchall()
            conn.close()
        
        if a_holders and b_holders:
            a_gps = defaultdict(list)
            for r in a_holders: a_gps[r['snapshot_time']].append(float(r['hold_percentage'] or 0))
            b_gps = defaultdict(list)
            for r in b_holders: b_gps[r['snapshot_time']].append(float(r['hold_percentage'] or 0))
            
            a_ts = sorted(list(a_gps.keys()), reverse=True)[0]
            a_top10 = sum(sorted(a_gps[a_ts], reverse=True)[:10])
            
            b_ts = sorted(list(b_gps.keys()), reverse=True)[0]
            b_top10 = sum(sorted(b_gps[b_ts], reverse=True)[:10])
            
            if a_top10 - b_top10 >= 5.0:
                soft_risk = 'Top10_hold_net_variation_alert'

    return {
        'path_label': label,
        'path_time': bt.isoformat(sep=' ') if bt else None,
        'label_end_time': label_end_time.isoformat(sep=' '),
        'reason': reason,
        'r1d': r1d,
        'r3d': r3d,
        'r7d': r7d,
        'mdd_7d': mdd_7d,
        'outcome_incomplete': outcome_incomplete,
        'soft_risk': soft_risk if label == 'B_triggered' else 'PASS'
    }


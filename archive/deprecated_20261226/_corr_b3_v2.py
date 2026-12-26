import sys, json, numpy as np
sys.path.insert(0, '/tmp/aeq')
from datetime import date, timedelta
from app.core.config import get_settings
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from signal_oos_backtest import (load_market, daily_atr, simulate_windows,
                                 main_contract_surface)
from signal_b3_pairs import compute_targets
from signal_b1_momentum import compute_targets as compute_targets_b1
from app.backtest.walkforward import WalkForwardParams


def to_date(x):
    if isinstance(x, str):
        return date.fromisoformat(x[:10])
    if isinstance(x, date):
        return x
    return None


def daily_net(trades, exit_key, net_key):
    s = {}
    for t in trades:
        d = to_date(t.get(exit_key))
        if d is None:
            continue
        s[d] = s.get(d, 0.0) + float(t.get(net_key, 0.0))
    return s


def pearson(a, b):
    a = np.asarray(a, float); b = np.asarray(b, float)
    if a.std() == 0 or b.std() == 0:
        return float('nan')
    return float(np.corrcoef(a, b)[0, 1])


def spearman(a, b):
    a = np.asarray(a, float); b = np.asarray(b, float)
    ra = a.argsort().argsort().astype(float)
    rb = b.argsort().argsort().astype(float)
    return pearson(ra, rb)


settings = get_settings()
engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
session = sessionmaker(bind=engine)()
syms = [s.symbol for s in settings.main_contracts]
start = date(2021, 1, 1); end = date(2026, 10, 30)
data_start = start - timedelta(days=400)
opens, closes, highs, lows = load_market(session, syms, data_start, end)
atr = daily_atr(highs, lows, closes)
contract_map = main_contract_surface(session, syms, list(opens.index))
coef_cache = {}
session.close(); engine.dispose()

# ---- B3 trades ----
targets = compute_targets(closes, opens=opens)
targets = targets.reindex(index=opens.index, columns=syms).fillna(0.0)
wfp = WalkForwardParams(train_days=720, test_days=60, step_days=60,
                        warmup_days=150, reestimate=False)
b3 = simulate_windows(targets, opens, closes, atr, wfp, start, end, 1, 3.0,
                      contract_map=contract_map, coef_cache=coef_cache)
print('B3 trades:', len(b3))

# ---- V2 trades ----
v2 = json.load(open('/tmp/alpha_regime_oos.json'))
trades = None; tk = None
for k, v in v2.items():
    if isinstance(v, list) and v and isinstance(v[0], dict):
        trades = v; tk = k; break
print('V2 trades key=', tk, 'len=', len(trades))
print('V2 sample keys=', list(trades[0].keys()))
ek = 'exit_dt' if 'exit_dt' in trades[0] else ('exit_date' if 'exit_date' in trades[0] else None)
nk = 'net' if 'net' in trades[0] else ('net_R' if 'net_R' in trades[0] else ('pnl' if 'pnl' in trades[0] else None))
print('V2 exit_key=', ek, 'net_key=', nk)

b3_bydate = daily_net(b3, 'exit_dt', 'net')
v2_bydate = daily_net(trades, ek, nk)

dates = sorted(set(b3_bydate) | set(v2_bydate))
b3_arr = np.array([b3_bydate.get(d, 0.0) for d in dates])
v2_arr = np.array([v2_bydate.get(d, 0.0) for d in dates])
mask = (b3_arr != 0) | (v2_arr != 0)
print('common days=', len(dates), 'B3 nonzero days=', int((b3_arr != 0).sum()),
      'V2 nonzero days=', int((v2_arr != 0).sum()))
print('Pearson(all days)=', round(pearson(b3_arr, v2_arr), 4))
print('Pearson(active days)=', round(pearson(b3_arr[mask], v2_arr[mask]), 4))
print('Spearman(all days)=', round(spearman(b3_arr, v2_arr), 4))
same = ((b3_arr[mask] > 0) & (v2_arr[mask] > 0)) | ((b3_arr[mask] < 0) & (v2_arr[mask] < 0))
print('same-sign frac(active days)=', round(float(same.sum()) / max(1, int(mask.sum())), 4))
print('B3 total net_R=', round(float(b3_arr.sum()), 1))

# ---- B1 trades (cross-sectional momentum) ----
b1_targets = compute_targets_b1(closes, opens=opens)
b1_targets = b1_targets.reindex(index=opens.index, columns=syms).fillna(0.0)
b1 = simulate_windows(b1_targets, opens, closes, atr, wfp, start, end, 21, 3.0,
                      contract_map=contract_map, coef_cache={})
b1_bydate = daily_net(b1, 'exit_dt', 'net')
b1_arr = np.array([b1_bydate.get(d, 0.0) for d in dates])
mask1 = (b1_arr != 0) | (v2_arr != 0)
print('--- B1 ---')
print('B1 trades:', len(b1), 'nonzero days=', int((b1_arr != 0).sum()))
print('B1 Pearson(all days) vs V2=', round(pearson(b1_arr, v2_arr), 4))
print('B1 Pearson(active days) vs V2=', round(pearson(b1_arr[mask1], v2_arr[mask1]), 4))
print('B1 Spearman(all days) vs V2=', round(spearman(b1_arr, v2_arr), 4))
print('B1 total net_R=', round(float(b1_arr.sum()), 1))

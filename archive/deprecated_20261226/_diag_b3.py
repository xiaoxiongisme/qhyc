import time, sys, numpy as np
sys.path.insert(0, '/tmp/aeq')
from datetime import date, timedelta
from app.core.config import get_settings
from app.core.db import session_scope
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from signal_oos_backtest import (load_market, daily_atr, simulate_windows,
                                 permute_targets, seg_stats, main_contract_surface)
from signal_b3_pairs import compute_targets
from app.backtest.walkforward import WalkForwardParams

settings = get_settings()
engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
session = sessionmaker(bind=engine)()
syms = [s.symbol for s in settings.main_contracts]
start = date(2021, 1, 1); end = date(2026, 10, 30)
data_start = start - timedelta(days=400)
t0 = time.time()
opens, closes, highs, lows = load_market(session, syms, data_start, end)
atr = daily_atr(highs, lows, closes)
contract_map = main_contract_surface(session, syms, list(opens.index))
coef_cache = {}
session.close(); engine.dispose()
print('load_done', round(time.time() - t0, 1), flush=True)

targets = compute_targets(closes, opens=opens)
targets = targets.reindex(index=opens.index, columns=syms).fillna(0.0)
wfp = WalkForwardParams(train_days=720, test_days=60, step_days=60,
                        warmup_days=150, reestimate=False)
t0 = time.time()
tr = simulate_windows(targets, opens, closes, atr, wfp, start, end, 1, 3.0,
                      contract_map=contract_map, coef_cache=coef_cache)
print('sim_noperm', len(tr), round(time.time() - t0, 1), flush=True)

rng = np.random.default_rng(0)
t0 = time.time()
pt = permute_targets(targets, rng)
print('perm_done', round(time.time() - t0, 1), flush=True)
t0 = time.time()
tr2 = simulate_windows(pt, opens, closes, atr, wfp, start, end, 1, 3.0,
                       contract_map=contract_map, coef_cache=coef_cache)
print('sim_perm', len(tr2), round(time.time() - t0, 1), flush=True)
print('perm_agg', seg_stats(tr2)['sum_net_R'], flush=True)

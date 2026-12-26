"""九期复核：2026 年"全亏"与 ΣR 的算术一致性检验。

疑点：frac_power 的 2026 折显示 frac=0.01667 时 nav=0.8397（-16%），
但 by_year 统计 2026 的 mean_net_R=+0.11017 / n=32（ΣR≈+3.53）。
若 ΣR 为正，(1+f·R) 连乘不应得到 -16%。二者必有一错。

本脚本直接打印：
 1) 2026 年成交的 Σ net R、逐笔 R
 2) 用 engine 原样跑 2026 单年（reset E0）的 nav_end 与 Σrealized
 3) 逐笔 lots / risk / 权益，定位差异来源
"""
import argparse
import sys
from datetime import date, timedelta

sys.path.insert(0, "/tmp/aeq")
sys.path.insert(0, "/tmp/aeq/scripts")
import numpy as np
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from signal_b3_riskfix import BASIS, SL_MULT, load_dim, simulate_fx
from signal_b3_compound_oos import PAIRS_ALL
from signal_oos_backtest import (WalkForwardParams, daily_atr, load_market,
                                 main_contract_surface, simulate_windows)
from signal_b3_pairs import compute_targets

ap = argparse.ArgumentParser()
ap.add_argument("--frac", type=float, default=0.01667)
ap.add_argument("--year", default="2026")
args = ap.parse_args()

settings = get_settings()
engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
session = sessionmaker(bind=engine)()
symbols = [s.symbol for s in settings.main_contracts]
start, end = date(2021, 1, 1), date(2026, 10, 30)
wfp = WalkForwardParams(train_days=720, test_days=60, step_days=60,
                        warmup_days=150, reestimate=False)
dim = load_dim(session)
opens, closes, highs, lows = load_market(session, symbols, start - timedelta(days=400),
                                        end, calendar_mode="weekend_drop")
calendar = [d for d in opens.index
            if start <= (d if isinstance(d, date) else d.date()) <= end]
atr = daily_atr(highs, lows, closes)
contract_map = main_contract_surface(session, symbols, list(opens.index))
tgt, _ = compute_targets(closes, pairs=PAIRS_ALL, window=60, entry_z=2.0,
                         exit_z=0.5, return_strength=True)
t = tgt.reindex(index=opens.index, columns=symbols).fillna(0.0)
trades = simulate_windows(t, opens, closes, atr, wfp, start, end, rebalance_n=1,
                          sl_mult=SL_MULT, contract_map=contract_map, coef_cache={})
print(f"[init] n_trades={len(trades)} cal={len(calendar)}")

y = args.year
sel = [i for i, x in enumerate(trades) if str(x["entry_dt"])[:4] == y]
Rs = [trades[i]["pnl"] / trades[i]["risk"] - trades[i]["cost_pts"] / trades[i]["risk"]
      for i in sel]
print(f"[{y}] n={len(sel)}  sum_net_R={sum(Rs):.4f}  mean={np.mean(Rs):.4f}")
print(f"[{y}] 连续模型 (1+f*R) 连乘 = {np.prod([1 + args.frac * r for r in Rs]):.4f}")

# 单年 reset 跑引擎
idx = [i for i, d in enumerate(calendar) if str(d)[:4] == y]
cal_y = [calendar[i] for i in idx]
nav, cal2, ev, diag, lots = simulate_fx(trades, closes, cal_y, dim, args.frac, BASIS)
print(f"[{y}] engine nav_end={nav[-1]:.2f} multiple={nav[-1]/1e6:.4f}")
print(f"[{y}] diag={diag}")
print(f"[{y}] lots for year-trades: "
      f"{[(trades[i]['entry_dt'], lots.get(i)) for i in sel][:12]}")

# 逐笔：R 与 手数×风险 的实际金额收益
print("\n entry      symbol  side   lots   R      dPnL(¥)   eq_after")
eq = 1e6
for i in sel[:20]:
    tr = trades[i]
    r = tr["pnl"] / tr["risk"] - tr["cost_pts"] / tr["risk"]
    mult = dim[tr["symbol"][:-3]][0]
    lots_i = lots.get(i)
    if lots_i is None:
        print(f" {tr['entry_dt']} {tr['symbol']:8s} (no lots)")
        continue
    dp = (tr["pnl"] - tr["cost_pts"]) * mult * lots_i
    eq += dp
    print(f" {str(tr['entry_dt'])[:10]} {tr['symbol']:8s} {tr['side']:5s} {lots_i:5d} "
          f"{r:+.3f} {dp:>+10.0f} {eq:>12.0f}")
print("done.")

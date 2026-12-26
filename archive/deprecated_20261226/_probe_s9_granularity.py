"""九期复核：1 手地板（最小可交易规模）对 2026 的定量影响。

目的：坐实「2026 离散亏损主要是整数手约束，而非策略衰减」，
并为下一步「granularity-aware sizing」给出可执行性证据。

输出：
 D1 2026 逐笔实际风险/权益 分布（相对目标 frac 的倍数）
 D2 反事实：跳过「1 手风险 > k×目标」的成交后，2026 的 nav / MDD
 D3 全期同口径对照（避免只看 2026 造成选择性偏差）
"""
import sys
from datetime import date, timedelta

sys.path.insert(0, "/tmp/aeq")
sys.path.insert(0, "/tmp/aeq/scripts")
import numpy as np
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from signal_b3_compound_oos import PAIRS_ALL
from signal_b3_pairs import compute_targets
from signal_b3_riskfix import BASIS, SL_MULT, load_dim, simulate_fx
from signal_oos_backtest import (WalkForwardParams, daily_atr, load_market,
                                 main_contract_surface, simulate_windows)

FRAC = 0.01667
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
cmap = main_contract_surface(session, symbols, list(opens.index))
tgt, _ = compute_targets(closes, pairs=PAIRS_ALL, window=60, entry_z=2.0,
                         exit_z=0.5, return_strength=True)
t = tgt.reindex(index=opens.index, columns=symbols).fillna(0.0)
trades = simulate_windows(t, opens, closes, atr, wfp, start, end, rebalance_n=1,
                          sl_mult=SL_MULT, contract_map=cmap, coef_cache={})
print(f"[init] n_trades={len(trades)}")

# 逐笔 1 手风险（占 1e6 权益）
one_lot_risk = []
for tr in trades:
    var = tr["symbol"][:-3]
    mult = dim[var][0]
    one_lot_risk.append(tr["risk"] * mult / 1e6)
one_lot_risk = np.array(one_lot_risk)
sel26 = np.array([str(x["entry_dt"])[:4] == "2026" for x in trades])
print(f"\n[D1] 单笔 1 手风险占 1e6 权益：median={np.median(one_lot_risk):.4f} "
      f"p90={np.percentile(one_lot_risk,90):.4f} max={one_lot_risk.max():.4f}")
print(f"     目标 frac={FRAC:.5f}；>2x 目标的笔数={int((one_lot_risk > 2*FRAC).sum())}/{len(trades)}")
print(f"     2026 年 >2x={int((one_lot_risk[sel26] > 2*FRAC).sum())}/{int(sel26.sum())} "
      f">5x={int((one_lot_risk[sel26] > 5*FRAC).sum())}")
worst = np.argsort(-one_lot_risk)[:8]
for i in worst:
    tr = trades[i]
    print(f"     最贵: {tr['symbol']:8s} {str(tr['entry_dt'])[:10]} "
          f"1手风险={one_lot_risk[i]*100:.2f}% 权益")

# D2/D3 反事实：跳过 1 手风险 > k×目标 的成交
def run(filtered, y0="2021", y1="2026"):
    idx = [i for i, d in enumerate(calendar) if y0 <= str(d)[:4] <= y1]
    cal = [calendar[i] for i in idx]
    nav, _, ev, diag, _ = simulate_fx(filtered, closes, cal, dim, FRAC, BASIS)
    return nav, cal, diag


print("\n[D2/D3] 反事实：跳过「1 手风险 > k×目标」的成交")
print("  k     n_kept  full_nav  full_mdd  2026_nav  2026_mdd")
for k in (999, 5, 3, 2, 1.5):
    keep = [tr for i, tr in enumerate(trades) if one_lot_risk[i] <= k * FRAC]
    nav, cal, diag = run(keep)
    s = np.array(nav)
    c = np.array([str(x) for x in cal])
    m26 = c >= "2026"
    peak = np.maximum.accumulate(s)
    mdd = float(((peak - s) / 1e6).max())
    s26 = s[m26]
    if len(s26) > 1:
        p26 = np.maximum.accumulate(s26)
        mdd26 = float(((p26 - s26) / 1e6).max())
        nav26 = s26[-1] / s26[0]
    else:
        mdd26, nav26 = float("nan"), float("nan")
    print(f"  {k:<5} {len(keep):>6d}  {s[-1]/1e6:>8.4f}  {mdd:>8.5f}  {nav26:>8.4f}  {mdd26:>8.5f}")
print("done.")

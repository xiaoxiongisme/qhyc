#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B3 扩配对前置探针（临时脚本 _*.py，gitignore，不进交付）：
   1) 品种 Universe 与逐品种数据覆盖度（纪律6：跑结论前先查数据覆盖度）；
   2) 日收益两两相关：全样本 vs 训练期(<=2023)，交集=稳健高相关对。
   挑配对时优先用「训练期相关 + 经济同板块」，避免用全样本/OOS 表现挑对造成选择偏差。
"""
import json
from datetime import date

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# --- 2026-11-06 修：补仓库根到 sys.path，使 `python scripts/xxx.py` 可直接 import app.*
#     此前容器 Dockerfile 未设 PYTHONPATH、脚本自身也无引导 →
#     ModuleNotFoundError: No module named 'app'（tests/ 由根 conftest.py 兜底，不受影响）。
import sys
from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'app').is_dir())))

from app.core.config import get_settings
from signal_oos_backtest import load_market

settings = get_settings()
engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
session = sessionmaker(bind=engine)()

symbols = [s.symbol for s in settings.main_contracts]
print("n_symbols =", len(symbols), flush=True)

mn, mx = session.execute(text("SELECT min(bucket), max(bucket) FROM l1_mkt.bar_60m")).one()
print("bar_60m range:", mn, "->", mx, flush=True)

start, end = date(2019, 1, 1), date(2026, 10, 30)
print("loading market...", flush=True)
opens, closes, highs, lows = load_market(session, symbols, start, end)
print("load done: n_dates=", len(closes.index),
      closes.index[0], "->", closes.index[-1], flush=True)

try:
    from app.data.cost import _variety
    def variety(s):
        try:
            return _variety(s)
        except Exception:
            return "?"
except Exception:
    def variety(s):
        return "?"

cov = []
for s in symbols:
    c = closes[s].dropna()
    cov.append({"symbol": s, "variety": variety(s), "n_days": int(len(c)),
                "first": str(c.index[0]) if len(c) else None,
                "last": str(c.index[-1]) if len(c) else None})
cov.sort(key=lambda x: (x["variety"], x["symbol"]))
print("\n=== coverage (n_days 升序可见短样本品种) ===", flush=True)
for x in cov:
    print(f"  {x['symbol']:10s} var={x['variety']:6s} n={x['n_days']:5d} "
          f"{x['first']} -> {x['last']}", flush=True)

ret = closes.pct_change(fill_method=None)  # 禁止前向填充，避免短样本新品虚高相关
full_corr = ret.corr(min_periods=250)
train = ret[ret.index <= date(2023, 12, 31)]
train_corr = train.corr(min_periods=250)


def top_pairs(corr, thr=0.5, topn=45):
    cols = list(corr.columns)
    out = []
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            v = corr.at[a, b]
            if v == v and v >= thr:
                out.append((round(float(v), 3), a, b))
    out.sort(reverse=True)
    return out[:topn]


fp = top_pairs(full_corr)
tp = top_pairs(train_corr)
print("\n=== FULL-sample top pairs (corr>=0.5) ===", flush=True)
for v, a, b in fp:
    print(f"  {v:.3f}  {a}-{b}", flush=True)
print("\n=== TRAIN(<=2023) top pairs (corr>=0.5) ===", flush=True)
for v, a, b in tp:
    print(f"  {v:.3f}  {a}-{b}", flush=True)

fs = {(a, b) for _, a, b in fp}
ts = {(a, b) for _, a, b in tp}
inter = sorted(fs & ts)
print("\n=== INTERSECTION: stable high-corr in BOTH full & train ===", len(inter), flush=True)
for a, b in inter:
    print(f"  {a}-{b}  full={full_corr.at[a,b]:.3f} train={train_corr.at[a,b]:.3f}", flush=True)

json.dump({"n_symbols": len(symbols), "bar_range": [str(mn), str(mx)],
           "n_dates": len(closes.index),
           "coverage": cov,
           "full_top": [[v, a, b] for v, a, b in fp],
           "train_top": [[v, a, b] for v, a, b in tp],
           "intersection": [[float(full_corr.at[a, b]), float(train_corr.at[a, b]), a, b]
                            for a, b in inter]},
          open("/tmp/probe_b3_universe.json", "w"), ensure_ascii=False, indent=1, default=str)
session.close()
engine.dispose()
print("\nsaved /tmp/probe_b3_universe.json", flush=True)

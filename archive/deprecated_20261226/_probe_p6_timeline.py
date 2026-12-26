#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""六期审计·决定性实证：判定「9 组单腿裸露」是真未对冲，还是分组口径误拆。

背景：修复版 _probe_p6_naked 显示 9 组中仅 2 组建仓日有一腿 open 缺失，
其余 7 组建仓日两腿 open/ATR 均有效、targets 恒对称 → 原「数据缺失/缺腿」归因不成立。
疑因：FU888 日线 open 缺 291 天(~15%)，某些调仓日 FU 腿无法开/平仓，
两腿 pos 状态机去同步，之后建仓日错开；naked_groups 按 (entry_dt,pair) 分组把
「错日配对」误拆成两个单腿组。

口径A（原 §21/§22）：(entry_dt, pair) 归并，腿数!=2 → 裸露
口径B（本探针·贪心邻近配对）：同 pair 内按 entry 排序，时间差<=7 日且 side 相反
       配成一对，剩余未配对的才算「真单腿裸露」
若口径B 真裸露数显著少于口径A → 证明原分组口径夸大了裸露头寸，
§22「剔除单腿后 MDD 减半」的归因须重估。

不改 simulate、不改库。用法：python _probe_p6_timeline.py --out /tmp/...
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import get_settings
from app.backtest.walkforward import _windows, _dt, WalkForwardParams
from signal_oos_backtest import (load_market, daily_atr, main_contract_surface,
                                 simulate_windows, SL_MULT)
from signal_b3_pairs import PAIRS as BASE_PAIRS, compute_targets
from signal_b3_grid import EXT_PAIRS
from signal_b3_capacity import pair_of

PAIRS_ALL = list(BASE_PAIRS) + EXT_PAIRS


def dd(x):
    d = _dt(x)
    return d.date() if isinstance(d, datetime) else d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2021-01-01")
    ap.add_argument("--end", default="2026-10-30")
    ap.add_argument("--max-gap-days", type=int, default=7)
    ap.add_argument("--out", default="/tmp/probe_p6_timeline.json")
    args = ap.parse_args()

    settings = get_settings()
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
    session = sessionmaker(bind=engine)()
    symbols = [s.symbol for s in settings.main_contracts]
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)

    wfp = WalkForwardParams(train_days=720, test_days=60, step_days=60,
                            warmup_days=150, reestimate=False)
    wlist = list(_windows(start, end, wfp))
    print(f"[wf] n_windows={len(wlist)} 前3={[(str(a),str(d)) for a,b,c,d in wlist[:3]]}",
          flush=True)

    opens, closes, highs, lows = load_market(session, symbols,
                                              start - timedelta(days=400), end)
    atr = daily_atr(highs, lows, closes)
    contract_map = main_contract_surface(session, symbols, list(opens.index))
    tgt, _ = compute_targets(closes, pairs=PAIRS_ALL, window=60,
                             entry_z=2.0, exit_z=0.5, return_strength=True)
    t = tgt.reindex(index=opens.index, columns=symbols).fillna(0.0)
    trades = simulate_windows(t, opens, closes, atr, wfp, start, end,
                              rebalance_n=1, sl_mult=SL_MULT,
                              contract_map=contract_map, coef_cache={})
    print(f"[sim] n_trades={len(trades)}", flush=True)

    # ---- 口径A：原分组 ----
    gA = defaultdict(list)
    for tr in trades:
        gA[(str(dd(tr["entry_dt"])), pair_of(tr["symbol"], PAIRS_ALL))].append(tr)
    nakedA = {k: v for k, v in gA.items() if len(v) != 2}
    bypairA = defaultdict(int)
    for (d, p) in nakedA:
        bypairA[p] += 1
    print(f"[口径A] 单腿组={len(nakedA)} 逐对={dict(bypairA)}", flush=True)

    # ---- 口径B：贪心邻近配对 ----
    bypair = defaultdict(list)
    for tr in trades:
        bypair[pair_of(tr["symbol"], PAIRS_ALL)].append(tr)
    paired, true_naked = 0, []
    pair_detail = {}
    for p, ts in bypair.items():
        ts = sorted(ts, key=lambda x: dd(x["entry_dt"]))
        used = [False] * len(ts)
        for i, tr in enumerate(ts):
            if used[i]:
                continue
            best, bestd = None, 10**9
            for j in range(i + 1, len(ts)):
                if used[j] or ts[j]["side"] == tr["side"]:
                    continue
                gap = (dd(ts[j]["entry_dt"]) - dd(tr["entry_dt"])).days
                if 0 <= gap <= args.max_gap_days and gap < bestd:
                    bestd, best = gap, j
            if best is not None:
                used[i] = used[best] = True
                paired += 1
            else:
                true_naked.append(tr)
        # 未 used[i] 且被后面配上的跳过；剩余即 true_naked
        pair_detail[p] = {"n_trades": len(ts), "n_paired_by_B": paired if False else None}
    # 重新精确统计每对
    for p, ts in bypair.items():
        pair_detail[p] = {"n_trades": len(ts),
                          "n_true_naked": sum(1 for x in true_naked
                                              if pair_of(x["symbol"], PAIRS_ALL) == p)}
    print(f"[口径B] 成功配对={paired} 真单腿裸露={len(true_naked)} "
          f"逐对真裸露={ {p:v['n_true_naked'] for p,v in pair_detail.items() if v['n_true_naked']} }",
          flush=True)

    # ---- FU-SC 成交时间线（人工可核对错日配对） ----
    fsc = sorted([tr for tr in trades if pair_of(tr["symbol"], PAIRS_ALL) == "FU-SC"],
                 key=lambda x: (dd(x["entry_dt"]), x["symbol"]))
    timeline = [{"entry": str(dd(x["entry_dt"])), "exit": str(dd(x["exit_dt"])),
                 "symbol": x["symbol"], "side": x["side"],
                 "pnl": round(float(x["pnl"]), 1),
                 "hold": x["holding_days"]} for x in fsc]
    print("[FU-SC 时间线] entry | exit | sym | side | pnl | hold", flush=True)
    for r in timeline:
        print(f"   {r['entry']} {r['exit']} {r['symbol']:6} {r['side']:5} "
              f"{r['pnl']:>8} {r['hold']:>3}d", flush=True)

    # 原口径A 的每单腿组，未成交腿在 ±max_gap 是否另有成交（错日配对证据）
    cross = []
    for (d, p), legs in sorted(nakedA.items()):
        traded_syms = {x["symbol"] for x in legs}
        pair_ts = bypair[p]
        all_legs = pair_of(legs[0]["symbol"], PAIRS_ALL)
        va, vb = (p.split("-") + [""])[:2]
        other = [s for s in (va + "888", vb + "888") if s not in traded_syms]
        near = []
        for s in other:
            for tr in pair_ts:
                if tr["symbol"] == s:
                    gap = (dd(tr["entry_dt"]) - date.fromisoformat(d)).days
                    if abs(gap) <= args.max_gap_days:
                        near.append({"sym": s, "entry": str(dd(tr["entry_dt"])),
                                     "side": tr["side"], "gap_days": gap})
        cross.append({"entry": d, "pair": p, "traded": [x["symbol"] for x in legs],
                      "other_leg_nearby": near,
                      "has_offsetting_nearby": len(near) > 0})
        print(f"   [A组] {d} {p} traded={[x['symbol'] for x in legs]} "
              f"另一腿±{args.max_gap_days}日成交={near}", flush=True)

    n_with_near = sum(1 for x in cross if x["has_offsetting_nearby"])
    report = {
        "meta": {"start": str(start), "end": str(end), "max_gap_days": args.max_gap_days,
                 "n_trades": len(trades), "n_windows": len(wlist)},
        "grouping_A": {"n_naked_groups": len(nakedA), "by_pair": dict(bypairA)},
        "grouping_B_greedy": {"n_paired": paired, "n_true_naked": len(true_naked),
                              "by_pair_true_naked": {p: v["n_true_naked"]
                                                     for p, v in pair_detail.items()
                                                     if v["n_true_naked"]}},
        "nakedA_groups_with_offsetting_leg_nearby": n_with_near,
        "cross_check": cross,
        "fu_sc_timeline": timeline,
        "verdict_rule": "若口径B真裸露<<口径A 且多数A组在±gap有另一腿成交 → "
                        "原『9组单腿裸露/缺腿未对冲』主要系 (entry_dt,pair) 分组误拆错日配对，"
                        "§21/§22 的缺腿归因与『剔除后MDD减半』须重估",
    }
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str),
                              encoding="utf-8")
    print(f"saved {args.out}", flush=True)
    session.close(); engine.dispose()


if __name__ == "__main__":
    main()

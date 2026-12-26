#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""七期 P1（只读探针）：session_map 夜盘成交语义可执行性验证。

六期 §26.2 发现：session_map 把「次日 open」语义从日盘开盘改成
前一日夜盘开盘（hour>=21 的 bar 归到次日、open 取 first），导致
2026 胜率 100% / MDD=0 的漂亮数字，被判定「不作生产预期」。

【初版口径纠错】实测全局小时分布为 {0,1,2,9:50,10,11,14,15,22,23}，
**21 点无任何 bar** —— bar_60m 的 bucket 标的是 bar 结束时刻
（夜盘 21:00-22:00 记为 22:00；日盘 09:00-10:00 记为 10:00）。
初版按 hour==21/9 筛选导致「26 品种全纯日盘、gap n=0」全是假象，
已按真实小时口径（夜盘 22/23/0/1/2、日盘 9/10/11/13/14/15）重做。

本探针实证该语义的物理基础与代价（不推断、只量化）：
  A. bar_60m 全局小时分布 —— 证实 bucket 为结束时刻、夜盘 bar 真实存在
  B. B3 26 品种按 session_date 分组的夜盘/日盘覆盖；每对两腿是否同时有夜盘
  C. groupby.first 时序自检 —— SQL 无 ORDER BY，抽样核验归位后「当日 open」
     是否真等于最早 bar 的 open（排除潜在口径 bug）
  D. 隔夜跳空量级 —— 同一交易日 夜盘首bar open → 日盘首bar open 的 gap%
     （分品种 / 分对），量化「提前约 12 小时成交」的系统性偏差

判定输出结构化 verdict，不改库、不改底座。
用法：python _probe_s7_session.py --out /tmp/probe_s7_session.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import get_settings
from signal_b3_pairs import PAIRS as BASE_PAIRS
from signal_b3_grid import EXT_PAIRS

PAIRS_ALL = list(BASE_PAIRS) + EXT_PAIRS
# PAIRS/EXT_PAIRS 均为 (品种A, 品种B) 元组，非 "A-B" 字符串
B3_VARS = sorted({v for pair in PAIRS_ALL for v in pair})
B3_SYMS = [v + "888" for v in B3_VARS]
# bucket = bar 结束时刻：夜盘 21:00-22:00→22:00 ... 02:00-03:00→02:00(次日凌晨)
NIGHT_H = {22, 23, 0, 1, 2}
DAY_H = {9, 10, 11, 13, 14, 15}


def _session_date(ts):
    """复现 load_market(calendar_mode='session_map') 的归位：hour>=21 归次日；周末推周一。"""
    d = ts.date()
    if ts.hour >= 21:
        d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _stats(arr):
    a = np.asarray(arr, dtype=float)
    if len(a) == 0:
        return {"n": 0}
    return {"n": int(len(a)), "mean_pct": round(float(a.mean()), 4),
            "abs_mean_pct": round(float(np.abs(a).mean()), 4),
            "median_pct": round(float(np.median(a)), 4),
            "p10_pct": round(float(np.percentile(a, 10)), 4),
            "p90_pct": round(float(np.percentile(a, 90)), 4),
            "pct_positive": round(float((a > 0).mean()) * 100, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/probe_s7_session.json")
    args = ap.parse_args()

    settings = get_settings()
    engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)

    # ---- A. 全局小时分布 ----
    hrs = engine.connect().execute(text(
        "SELECT extract(hour from bucket)::int h, count(*) "
        "FROM l1_mkt.bar_60m GROUP BY 1 ORDER BY 1")).fetchall()
    hour_dist = {int(h): int(n) for h, n in hrs}
    print("=== A 全局小时分布 ===", flush=True)
    print(" ", hour_dist, flush=True)
    night_total = sum(n for h, n in hour_dist.items() if h in NIGHT_H)
    day_total = sum(n for h, n in hour_dist.items() if h in DAY_H)
    print(f"  夜盘时段{ sorted(NIGHT_H) }合计={night_total} "
          f"日盘时段{ sorted(DAY_H) }合计={day_total}", flush=True)
    bucket_is_end = hour_dist.get(21, 0) == 0 and hour_dist.get(22, 0) > 0
    print(f"  21点bar数={hour_dist.get(21, 0)}, 22点bar数={hour_dist.get(22, 0)} "
          f"→ bucket 标结束时刻: {bucket_is_end}", flush=True)

    # ---- B/D 数据：取 B3 品种全部 60m bar，附归位交易日 ----
    rows = engine.connect().execute(text(
        "SELECT symbol, bucket, extract(hour from bucket)::int h, open "
        "FROM l1_mkt.bar_60m WHERE symbol = ANY(:syms)"),
        {"syms": B3_SYMS}).fetchall()
    df = pd.DataFrame(rows, columns=["symbol", "bucket", "h", "open"])
    df["open"] = df["open"].astype(float)
    df["bucket"] = pd.to_datetime(df["bucket"])
    df["sd"] = df["bucket"].map(_session_date)
    df["is_night"] = df["h"].isin(NIGHT_H)
    df["is_day"] = df["h"].isin(DAY_H)
    print(f"\n[data] B3 bar行数={len(df)} 品种数={df.symbol.nunique()} "
          f"归位交易日数={df.sd.nunique()}", flush=True)

    # ---- B. 夜盘/日盘覆盖 ----
    night_days = df[df.is_night].groupby("symbol")["sd"].nunique().to_dict()
    day_days = df[df.is_day].groupby("symbol")["sd"].nunique().to_dict()
    both_days = {}
    for s, g in df.groupby("symbol"):
        nd = set(g[g.is_night]["sd"])
        dd = set(g[g.is_day]["sd"])
        both_days[s] = len(nd & dd)
    print("\n=== B B3 品种夜盘/日盘覆盖（归位交易日数）===", flush=True)
    for s in B3_SYMS:
        print(f"  {s}: 夜盘日={night_days.get(s,0):5d} 日盘日={day_days.get(s,0):5d} "
              f"同日两者都有={both_days.get(s,0):5d}", flush=True)
    has_night = [s for s in B3_SYMS if night_days.get(s, 0) > 0]
    pure_day = [s for s in B3_SYMS if night_days.get(s, 0) == 0]
    pair_cov = {}
    for a, b in PAIRS_ALL:
        p = f"{a}-{b}"
        na, nb = night_days.get(a + "888", 0), night_days.get(b + "888", 0)
        pair_cov[p] = {"legs_with_night": int(na > 0) + int(nb > 0),
                       "night_days_legA": na, "night_days_legB": nb,
                       "coverage_ratio": round(min(na, nb) / max(na, nb), 4) if max(na, nb) else 0}
    both_legs = sum(1 for v in pair_cov.values() if v["legs_with_night"] == 2)
    print(f"  两腿都有夜盘的对: {both_legs}/{len(PAIRS_ALL)}", flush=True)

    # ---- C. groupby.first 时序自检（抽样 3 品种）----
    order_check = []
    sample_syms = ["SC888", "FU888", "RB888"]
    for s in sample_syms:
        r = engine.connect().execute(text(
            "SELECT bucket, open FROM l1_mkt.bar_60m WHERE symbol = :s "
            "AND bucket >= '2026-03-01' AND bucket <= '2026-03-10' ORDER BY 1"),
            {"s": s}).fetchall()
        if not r:
            continue
        sub = pd.DataFrame(r, columns=["bucket", "open"])
        sub["open"] = sub["open"].astype(float)
        sub["bucket"] = pd.to_datetime(sub["bucket"])
        sub["sd"] = sub["bucket"].map(_session_date)
        for sd, g in sub.groupby("sd"):
            g_sorted = g.sort_values("bucket")
            first_raw = g.iloc[0]
            first_time = g_sorted.iloc[0]
            order_check.append({
                "symbol": s, "session_date": str(sd), "n_bars": len(g),
                "first_raw_bucket": str(first_raw["bucket"]),
                "first_by_time_bucket": str(first_time["bucket"]),
                "first_raw_open": round(float(first_raw["open"]), 2),
                "first_by_time_open": round(float(first_time["open"]), 2),
                "match": abs(float(first_raw["open"]) - float(first_time["open"])) < 1e-6,
            })
    n_match = sum(1 for x in order_check if x["match"])
    first_hours = Counter(int(str(x["first_by_time_bucket"])[11:13]) for x in order_check)
    print("\n=== C groupby.first 时序自检 ===", flush=True)
    print(f"  抽样 {len(order_check)} 组，first(原始顺序)==first(时间排序): "
          f"{n_match}/{len(order_check)}；首bar小时分布={dict(first_hours)}", flush=True)
    for x in order_check[:6]:
        print(f"   {x['symbol']} {x['session_date']} n={x['n_bars']} "
              f"first={x['first_by_time_bucket']}({x['first_by_time_open']}) "
              f"match={x['match']}", flush=True)

    # ---- D. 隔夜跳空：同一归位交易日 夜盘首bar → 日盘首bar ----
    gaps = defaultdict(list)
    for (s, sd), g in df.groupby(["symbol", "sd"]):
        g = g.sort_values("bucket")
        nb = g[g.is_night]
        db = g[g.is_day]
        if nb.empty or db.empty:
            continue
        no, do = float(nb.iloc[0]["open"]), float(db.iloc[0]["open"])
        if no == 0 or no != no or do != do:
            continue
        gaps[s].append((do / no - 1.0) * 100.0)
    gap_by_sym = {s: _stats(v) for s, v in gaps.items()}
    all_gaps = [x for v in gaps.values() for x in v]
    gap_by_pair = {}
    for a, b in PAIRS_ALL:
        merged = gaps.get(a + "888", []) + gaps.get(b + "888", [])
        gap_by_pair[f"{a}-{b}"] = _stats(merged)
    print("\n=== D 隔夜跳空 夜盘首bar→日盘首bar (gap%) ===", flush=True)
    print("  全体:", _stats(all_gaps), flush=True)
    for s in sorted(gap_by_sym):
        st = gap_by_sym[s]
        if st["n"]:
            print(f"   {s}: n={st['n']} mean={st['mean_pct']} "
                  f"abs_mean={st['abs_mean_pct']} p10/p90={st['p10_pct']}/{st['p90_pct']} "
                  f"正比例={st['pct_positive']}%", flush=True)

    verdict = {
        "night_bar_exists": night_total > 0,
        "bucket_is_bar_end": bool(bucket_is_end),
        "n_b3_with_night": len(has_night), "n_b3_pure_day": len(pure_day),
        "pure_day_symbols": pure_day,
        "pairs_both_legs_have_night": both_legs, "n_pairs": len(PAIRS_ALL),
        "groupby_first_matches_time_order": n_match == len(order_check) and len(order_check) > 0,
        "n_order_check": len(order_check), "n_order_match": n_match,
        "session_map_first_bar_hours": dict(first_hours),
        "overnight_gap_all": _stats(all_gaps),
    }
    print("\n=== verdict ===", flush=True)
    for k, v in verdict.items():
        print(f"  {k}: {v}", flush=True)

    report = {
        "meta": {"purpose": "七期 P1 session_map 夜盘成交语义可执行性（只读实证）",
                 "b3_varieties": len(B3_VARS), "n_pairs": len(PAIRS_ALL),
                 "night_hours": sorted(NIGHT_H), "day_hours": sorted(DAY_H),
                 "caveats": [
                     "bucket 标 bar 结束时刻，夜盘首bar落在22:00(对应21:00-22:00时段)；六期『21:00开盘』表述按数据修正为『夜盘22:00首bar』",
                     "groupby.first 自检仅抽样 3 品种×2026-03-01~10，非全量",
                     "session_date 只按星期推、不处理法定节假日（与 load_market 一致）",
                 ]},
        "A_hour_distribution": hour_dist,
        "B_coverage": {"night_days": night_days, "day_days": day_days,
                       "both_days": both_days, "has_night": has_night,
                       "pure_day": pure_day, "pair_coverage": pair_cov},
        "C_first_order_check": {"n": len(order_check), "n_match": n_match,
                                "first_bar_hours": dict(first_hours), "detail": order_check},
        "D_overnight_gap": {"by_symbol": gap_by_sym, "by_pair": gap_by_pair,
                            "all": _stats(all_gaps)},
        "verdict": verdict,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    print(f"\n[done] saved {args.out}", flush=True)
    engine.dispose()


if __name__ == "__main__":
    main()

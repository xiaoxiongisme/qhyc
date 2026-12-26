#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""六期 P0 回溯验证：FU888「缺 331 天」是否其实是「周六夜盘伪交易日」。

P0 初探出现与预期不符的结果：331 个缺失日中 330 个是周六、且全为 no_bar_at_all。
假设：load_market 的日历 = FU888∪SC888 日期并集；SC 原油夜盘跨到周六凌晨 →
被 .dt.floor("D") 记成「周六」；FU 夜盘不跨日 → 该日无 bar → open=NaN。
若成立，则「补 FU888 bar」前提错误（周六本无交易），正解是修正日历口径。

本探针只读实证：
  1. 全库 60m bar 按 (本地星期, 本地小时) 分布 —— 看周六 bar 的真实时刻
  2. FU888 / SC888 各自周六 bar 数
  3. 周六有 bar 的品种清单与数量
  4. l3_ref.trade_calendar 对周六/周日的 is_open 标记
  5. 剔除周六日后 FU888 在剩余日历的覆盖率（是否 100%）
  6. 正常工作日(Mon-Fri)中 FU888 仍缺 open 的天数（真·数据缺口）
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import get_settings
from signal_oos_backtest import load_market


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--end", default="2026-10-30")
    ap.add_argument("--out", default="/tmp/probe_s6_calendar.json")
    args = ap.parse_args()

    settings = get_settings()
    engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
    session = sessionmaker(bind=engine)()
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    tz = "AT TIME ZONE 'Asia/Shanghai'"
    report = {"meta": {"start": str(start), "end": str(end),
                        "purpose": "P0 回溯验证：周六夜盘伪交易日假说"}}

    # 1. 全库 bar 按本地星期/小时分布
    rows = session.execute(text(f"""
        SELECT EXTRACT(DOW FROM bucket {tz})::int AS dow,
               EXTRACT(HOUR FROM bucket {tz})::int AS hr,
               count(*) AS n, count(DISTINCT symbol) AS n_sym
        FROM l1_mkt.bar_60m
        WHERE bucket>=:s AND bucket<=:e
        GROUP BY 1,2 ORDER BY 1,2
    """), {"s": pd.Timestamp(start), "e": pd.Timestamp(end)}).all()
    dist = [{"dow": int(r[0]), "hour": int(r[1]), "n_bars": int(r[2]),
             "n_symbols": int(r[3])} for r in rows]
    sat = [x for x in dist if x["dow"] == 6]
    sun = [x for x in dist if x["dow"] == 0]
    print(f"[1] 周六 bar 小时分布: {[(x['hour'], x['n_bars'], x['n_symbols']) for x in sat]}", flush=True)
    print(f"[1] 周日 bar 小时分布: {[(x['hour'], x['n_bars'], x['n_symbols']) for x in sun]}", flush=True)
    print(f"[1] 工作日小时范围: {sorted({x['hour'] for x in dist if 1 <= x['dow'] <= 5})}", flush=True)
    report["hour_distribution"] = {
        "saturday": sat, "sunday": sun,
        "weekday_hours": sorted({x["hour"] for x in dist if 1 <= x["dow"] <= 5}),
        "n_saturday_bars": sum(x["n_bars"] for x in sat),
        "n_sunday_bars": sum(x["n_bars"] for x in sun),
    }

    # 2. FU888 / SC888 周六 bar 数
    per = {}
    for sym in ("FU888", "SC888"):
        r = session.execute(text(f"""
            SELECT count(*), count(*) FILTER (
              WHERE EXTRACT(DOW FROM bucket {tz})=6)
            FROM l1_mkt.bar_60m WHERE symbol=:s AND bucket>=:s0 AND bucket<=:e
        """), {"s": sym, "s0": pd.Timestamp(start), "e": pd.Timestamp(end)}).one()
        per[sym] = {"n_bars_total": int(r[0]), "n_saturday_bars": int(r[1])}
        print(f"[2] {sym}: total={r[0]} saturday={r[1]}", flush=True)
    report["per_symbol_saturday"] = per

    # 3. 周六有 bar 的品种
    sym_rows = session.execute(text(f"""
        SELECT symbol, count(*) n FROM l1_mkt.bar_60m
        WHERE bucket>=:s AND bucket<=:e
          AND EXTRACT(DOW FROM bucket {tz})=6
        GROUP BY symbol ORDER BY n DESC
    """), {"s": pd.Timestamp(start), "e": pd.Timestamp(end)}).all()
    sat_syms = [{"symbol": r[0], "n_bars": int(r[1])} for r in sym_rows]
    print(f"[3] 周六有 bar 的品种数={len(sat_syms)} top8={sat_syms[:8]}", flush=True)
    report["saturday_symbols"] = {"n_symbols": len(sat_syms), "list": sat_syms}

    # 4. trade_calendar 周末标记
    try:
        tc_cols = session.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_schema='l3_ref' AND table_name='trade_calendar'
            ORDER BY ordinal_position
        """)).all()
        print(f"[4] trade_calendar columns={[c[0] for c in tc_cols]}", flush=True)
        report["trade_calendar_columns"] = [c[0] for c in tc_cols]
        tc = session.execute(text("""
            SELECT EXTRACT(DOW FROM trade_date)::int dow, is_open, count(*)
            FROM l3_ref.trade_calendar
            WHERE trade_date>=:s AND trade_date<=:e
            GROUP BY 1,2 ORDER BY 1,2
        """), {"s": start, "e": end}).all()
        tcl = [{"dow": int(r[0]), "is_open": r[1], "n": int(r[2])} for r in tc]
        print(f"[4] trade_calendar dow/is_open: {tcl}", flush=True)
        report["trade_calendar"] = tcl
    except Exception as e:
        report["trade_calendar_error"] = str(e)
        print(f"[4] ERROR {e}", flush=True)

    # 5/6. 剔除周末后 FU888 覆盖率；工作日仍缺 open 的天数
    opens, closes, highs, lows = load_market(session, ["FU888", "SC888"], start, end)
    miss = [str(d)[:10] for d in opens.index if pd.isna(opens.loc[d, "FU888"])]
    def dow(d):
        return date.fromisoformat(d).weekday()   # 0=Mon .. 6=Sun
    miss_weekend = [d for d in miss if dow(d) >= 5]
    miss_weekday = [d for d in miss if dow(d) < 5]
    n_weekday_cal = sum(1 for d in opens.index if d.weekday() < 5)
    print(f"[5] 缺失 {len(miss)} 天中：周末 {len(miss_weekend)} / 工作日 {len(miss_weekday)}", flush=True)
    print(f"[5] 工作日日历 {n_weekday_cal} 天，剔除周末后 FU888 覆盖 "
          f"{(n_weekday_cal-len(miss_weekday))/n_weekday_cal:.2%}", flush=True)
    print(f"[6] 工作日真实缺口: {miss_weekday}", flush=True)
    report["weekend_vs_weekday"] = {
        "n_missing_total": len(miss),
        "n_missing_weekend": len(miss_weekend),
        "n_missing_weekday": len(miss_weekday),
        "missing_weekday_dates": miss_weekday,
        "n_weekday_calendar": n_weekday_cal,
        "fu_coverage_after_dropping_weekend":
            round((n_weekday_cal - len(miss_weekday)) / n_weekday_cal, 6),
    }

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    print(f"[done] saved {args.out}", flush=True)


if __name__ == "__main__":
    main()

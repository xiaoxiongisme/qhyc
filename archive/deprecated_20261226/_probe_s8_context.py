#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""八期前置探针（只读）：① 数据边界复查 ② settle/结算价源全库扫描与覆盖率
③ 保证金率源核对。纪律6：判「不可补」前必须扫全业务 schema。

用法：python _probe_s8_context.py --out /tmp/probe_s8_context.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import create_engine, text

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import get_settings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/probe_s8_context.json")
    args = ap.parse_args()

    engine = create_engine(get_settings().db_url, pool_size=2, max_overflow=4)
    s = engine.connect()
    out = {}

    # ---- A 数据边界复查（较七期 2026-11-02 11:00 是否推进）----
    cut = "2026-10-30 23:59:59"
    row = s.execute(text(
        "SELECT max(bucket), count(*) FILTER (WHERE bucket > :cut), "
        "count(DISTINCT (bucket::date)) FILTER (WHERE bucket > :cut), "
        "count(DISTINCT symbol) FILTER (WHERE bucket > :cut) "
        "FROM l1_mkt.bar_60m"
    ), {"cut": cut}).one()
    out["A_boundary"] = {
        "max_bucket": str(row[0]),
        "n_bars_after_20261030": int(row[1] or 0),
        "n_distinct_days_after_20261030": int(row[2] or 0),
        "n_symbols_after_20261030": int(row[3] or 0),
        "seven_phase_max_bucket": "2026-11-02 11:00",
        "advanced_vs_seven_phase": str(row[0]) > "2026-11-02 11:00",
    }
    # 11-02 逐小时分布（判断是否收盘：15 点为日盘收盘）
    hrs = s.execute(text(
        "SELECT date_part('hour', bucket)::int AS h, count(*) AS n "
        "FROM l1_mkt.bar_60m WHERE bucket::date = DATE '2026-11-02' "
        "GROUP BY 1 ORDER BY 1"
    )).all()
    out["A_nov02_hours"] = {str(h): int(n) for h, n in hrs}
    # 10-30 之后每个 distinct 日的 bar 数（识别 10-31 周六夜盘伪日 / 11-02 未收盘）
    days = s.execute(text(
        "SELECT bucket::date::text AS d, count(*) AS n, "
        "min(date_part('hour', bucket))::int AS hmin, "
        "max(date_part('hour', bucket))::int AS hmax "
        "FROM l1_mkt.bar_60m WHERE bucket > :cut "
        "GROUP BY 1 ORDER BY 1"
    ), {"cut": cut}).all()
    out["A_days_after"] = [
        {"date": d, "n_bars": int(n), "hour_min": int(hmin), "hour_max": int(hmax)}
        for d, n, hmin, hmax in days
    ]

    # ---- B 全库 settle / settlement 列扫描 ----
    cols = s.execute(text("""
        SELECT table_schema, table_name, column_name, data_type
        FROM information_schema.columns
        WHERE (column_name ILIKE '%settle%' OR column_name ILIKE '%clearing%')
          AND table_schema NOT IN ('pg_catalog', 'information_schema')
          AND table_schema !~ '^_timescaledb'
        ORDER BY 1, 2, 3
    """)).all()
    out["B_settle_columns"] = [
        {"schema": a, "table": b, "column": c, "type": d} for a, b, c, d in cols
    ]

    # ---- C 候选表覆盖率（含 888 主连覆盖）----
    cands = []
    for sch, tbl, col, dtype in cols:
        s.rollback()  # 重置可能被上一条失败 SQL 中止的事务（TimescaleDB 内部表易触发）
        info = {"schema": sch, "table": tbl, "settle_col": col}
        try:
            tcols = [r[0] for r in s.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = :s AND table_name = :t ORDER BY ordinal_position"
            ), {"s": sch, "t": tbl}).all()]
            date_col = next((c for c in tcols if c in (
                "trade_date", "date", "dt", "bucket", "stat_date", "business_date",
                "trading_day")), None)
            sym_col = next((c for c in tcols if c in (
                "symbol", "contract", "code", "variety_code", "instrument",
                "contract_code", "ts_code")), None)
            info.update({"n_columns": len(tcols), "columns": tcols,
                         "date_col": date_col, "sym_col": sym_col})
            sel = f'count(*), count("{col}")'
            if date_col:
                sel += f', min("{date_col}")::text, max("{date_col}")::text'
            if sym_col:
                sel += f', count(DISTINCT "{sym_col}")'
            r = s.execute(text(f'SELECT {sel} FROM "{sch}"."{tbl}"')).one()
            n = int(r[0] or 0)
            nn = int(r[1] or 0)
            info["coverage"] = {"n_rows": n, "n_settle_nonnull": nn,
                                "nonnull_pct": round(100.0 * nn / n, 2) if n else None}
            k = 2
            if date_col:
                info["coverage"]["min_date"] = r[k]
                info["coverage"]["max_date"] = r[k + 1]
                k += 2
            if sym_col:
                info["coverage"]["n_distinct_symbols"] = int(r[k] or 0)
                # 888 主连覆盖（B3 结算价可直接使用的关键判据）
                r2 = s.execute(text(
                    f'SELECT count(*), count("{col}"), count(DISTINCT "{sym_col}") '
                    f'FROM "{sch}"."{tbl}" WHERE "{sym_col}" LIKE \'%888%\''
                )).one()
                info["coverage_888"] = {
                    "n_rows": int(r2[0] or 0),
                    "n_settle_nonnull": int(r2[1] or 0),
                    "n_distinct_888_symbols": int(r2[2] or 0),
                }
        except Exception as e:
            info["error"] = str(e)[:250]
            s.rollback()
        cands.append(info)
    out["C_candidates"] = cands

    # ---- D 保证金率源（六期已证齐备，仅核对）----
    try:
        r = s.execute(text(
            "SELECT count(*), min(trade_date)::text, max(trade_date)::text, "
            "count(DISTINCT code) FROM public.futures_rule"
        )).one()
        out["D_futures_rule"] = {"n_rows": int(r[0] or 0), "min_date": r[1],
                                 "max_date": r[2], "n_codes": int(r[3] or 0)}
    except Exception as e:
        out["D_futures_rule"] = {"error": str(e)[:250]}

    out["meta"] = {"purpose": "八期前置只读探针：边界/settle源/保证金源",
                   "note": "判不可用前扫全库；888 主连覆盖为 B3 结算价可直接使用的关键判据"}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str)[:6000], flush=True)
    s.close()
    engine.dispose()


if __name__ == "__main__":
    main()

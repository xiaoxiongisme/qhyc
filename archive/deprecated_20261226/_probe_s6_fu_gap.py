#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""六期 P0：探查 FU888 日线 open 缺 291 天(15.2%)的成因与可补全源（只读）。

纪律6：判「可补/不可补」前先扫全业务 schema，不重蹈 §12「carry 不可行」误判。
关键口径锁定：load_market 用 open=("open","first")，pandas first 跳过 NaN，
故 open=NaN 意味着「当日所有 60m bar 的 open 字段均为空」，而 high/low/close
用 max/min/last 仍可聚合 —— 这解释了 ATR 1898 天正、open 仅 1618 天。

本探针：
  A. 复用 load_market 同口径复现缺失日清单（与回测逐位一致）
  B. 细分缺失形态：整日无 bar / 有 bar 但 open 全 NULL / 其他；星期与年份分布
  C. 扫全业务 schema：列出所有表 + 含 open/开盘价列的表
  D. l0_raw.contract_daily 列名 + FU 覆盖 + 样本行
  E. main_contract_map 的 FU 映射覆盖

不写库、不改 simulate。用法：python _probe_s6_fu_gap.py --out /tmp/...
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
import logging

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import get_settings
from signal_oos_backtest import load_market


def jdefault(o):
    if isinstance(o, (date, datetime)):
        return str(o)
    if isinstance(o, pd.Timestamp):
        return str(o)
    return str(o)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--end", default="2026-10-30")
    ap.add_argument("--out", default="/tmp/probe_s6_fu_gap.json")
    args = ap.parse_args()

    settings = get_settings()
    engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
    session = sessionmaker(bind=engine)()
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    report = {"meta": {"start": str(start), "end": str(end),
                       "purpose": "六期 P0 FU888 open 缺失成因 + 补全源探查（只读）"}}

    max_bucket = str(session.execute(text("SELECT max(bucket) FROM l1_mkt.bar_60m")).scalar())
    report["meta"]["bar_60m_max_bucket"] = max_bucket
    print(f"[data] bar_60m max_bucket={max_bucket}", flush=True)

    # ---------- A. 同口径复现缺失日 ----------
    opens, closes, highs, lows = load_market(session, ["FU888", "SC888"], start, end)
    miss = [str(d)[:10] for d in opens.index if pd.isna(opens.loc[d, "FU888"])]
    n_cal = len(opens.index)
    print(f"[A] calendar_days={n_cal} FU888_open_missing={len(miss)} "
          f"({len(miss)/n_cal:.2%}) SC888_missing={int(opens['SC888'].isna().sum())}", flush=True)
    report["A_reproduce"] = {
        "n_calendar_days": n_cal,
        "fu_open_missing": len(miss),
        "fu_open_present": n_cal - len(miss),
        "sc_open_missing": int(opens["SC888"].isna().sum()),
        "missing_dates": miss,
    }

    # ---------- B. 60m bar 明细同口径 groupby ----------
    rows = session.execute(text(
        "SELECT bucket, open, high, low, close FROM l1_mkt.bar_60m "
        "WHERE symbol='FU888' AND bucket>=:s AND bucket<=:e ORDER BY bucket"),
        {"s": pd.Timestamp(start), "e": pd.Timestamp(end)}).all()
    df = pd.DataFrame(rows, columns=["dt", "open", "high", "low", "close"])
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].astype(float)
    df["date"] = df["dt"].dt.floor("D")
    g = df.groupby("date").agg(
        n_bars=("open", "size"),
        n_open_valid=("open", "count"),
        n_high_valid=("high", "count"),
        n_low_valid=("low", "count"),
        n_close_valid=("close", "count"),
    )
    g.index = [str(x)[:10] for x in g.index]
    gmap = g.to_dict("index")

    shape = Counter()
    year_ct, dow_ct = Counter(), Counter()
    detail = []
    for d in miss:
        row = gmap.get(d)
        if row is None:
            shape["no_bar_at_all"] += 1
            cat = "no_bar_at_all"
            info = {}
        elif row["n_open_valid"] == 0:
            shape["bars_but_all_open_null"] += 1
            cat = "bars_but_all_open_null"
            info = row
        else:
            shape["open_valid_but_resample_nan"] += 1
            cat = "open_valid_but_resample_nan"
            info = row
        year_ct[d[:4]] += 1
        try:
            dow_ct[date.fromisoformat(d).strftime("%a")] += 1
        except Exception as exc:
            logger.warning("[silent-swallow] 异常被静默忽略（此处原本为 pass）: %s", exc, exc_info=True)
        detail.append({"date": d, "category": cat,
                       "bars": info.get("n_bars"),
                       "open_valid": info.get("n_open_valid"),
                       "high_valid": info.get("n_high_valid"),
                       "low_valid": info.get("n_low_valid"),
                       "close_valid": info.get("n_close_valid")})
    print(f"[B] shape={dict(shape)}", flush=True)
    print(f"[B] by_year={dict(sorted(year_ct.items()))}", flush=True)
    print(f"[B] by_weekday={dict(dow_ct)}", flush=True)
    report["B_missing_shape"] = {
        "shape_counts": dict(shape),
        "by_year": dict(sorted(year_ct.items())),
        "by_weekday": dict(dow_ct),
        "n_days_with_any_bar": int(len(g)),
        "detail": detail,
    }

    # 缺失日的 high/low/close 可用性（决定能否用当日行情近似重建 open）
    hl_usable = sum(1 for x in detail if (x["high_valid"] or 0) > 0 and (x["low_valid"] or 0) > 0)
    report["B_missing_shape"]["n_missing_days_with_high_low"] = hl_usable

    # ---------- C. 扫全业务 schema ----------
    all_tabs = session.execute(text("""
        SELECT table_schema, table_name FROM information_schema.tables
        WHERE table_schema NOT IN ('pg_catalog','information_schema')
          AND table_type='BASE TABLE' ORDER BY table_schema, table_name
    """)).all()
    schema_tabs = {}
    for s, t in all_tabs:
        schema_tabs.setdefault(s, []).append(t)
    open_cols = session.execute(text("""
        SELECT table_schema, table_name, column_name, data_type
        FROM information_schema.columns
        WHERE table_schema NOT IN ('pg_catalog','information_schema')
          AND (column_name ILIKE '%open%' OR column_name ILIKE '%opening%')
        ORDER BY table_schema, table_name, ordinal_position
    """)).all()
    print(f"[C] business_schemas={list(schema_tabs)} n_tables={len(all_tabs)}", flush=True)
    for s, t, c, dt in open_cols:
        print(f"[C]   open_col: {s}.{t}.{c} ({dt})", flush=True)
    report["C_schema"] = {
        "business_schemas": {k: v for k, v in schema_tabs.items()},
        "n_tables": len(all_tabs),
        "tables_with_open_column": [
            {"schema": s, "table": t, "column": c, "type": dt}
            for s, t, c, dt in open_cols],
    }

    # ---------- D. l0_raw.contract_daily ----------
    try:
        cd_cols = session.execute(text("""
            SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema='l0_raw' AND table_name='contract_daily'
            ORDER BY ordinal_position
        """)).all()
        print(f"[D] contract_daily columns={[c[0] for c in cd_cols]}", flush=True)
        cur = session.execute(text("SELECT * FROM l0_raw.contract_daily LIMIT 3"))
        sample_keys = list(cur.keys())
        sample_rows = [dict(zip(sample_keys, [str(v) for v in r])) for r in cur.all()]
        print(f"[D] sample={sample_rows[:2]}", flush=True)
        cd_info = {"columns": [{"name": c, "type": dt} for c, dt in cd_cols],
                   "sample_keys": sample_keys, "sample_rows": sample_rows}
        # 动态识别品种列与 open 列，统计 FU 覆盖
        cand_sym = [c for c in sample_keys if c.lower() in
                    ("symbol", "contract", "code", "contract_code", "instrument", "product", "variety")]
        cand_open = [c for c in sample_keys if "open" in c.lower()]
        cd_info["candidate_symbol_cols"] = cand_sym
        cd_info["candidate_open_cols"] = cand_open
        if cand_sym:
            sc = cand_sym[0]
            n_fu = session.execute(text(
                f"SELECT count(*) FROM l0_raw.contract_daily WHERE upper({sc}) LIKE 'FU%'"
            )).scalar()
            cd_info["n_rows_fu_like"] = int(n_fu)
            if n_fu:
                rng = session.execute(text(
                    f"SELECT min(trade_date)::text, max(trade_date)::text, "
                    f"count(DISTINCT upper({sc})) FROM l0_raw.contract_daily "
                    f"WHERE upper({sc}) LIKE 'FU%'"
                )).one()
                cd_info["fu_range"] = {"min": rng[0], "max": rng[1],
                                       "n_distinct_contracts": int(rng[2])}
            print(f"[D] n_rows_FU_like={n_fu} fu_range={cd_info.get('fu_range')}", flush=True)
        report["D_contract_daily"] = cd_info
    except Exception as e:
        report["D_contract_daily"] = {"error": str(e)}
        print(f"[D] ERROR {e}", flush=True)

    # ---------- E. main_contract_map FU ----------
    try:
        r = session.execute(text("""
            SELECT min(trade_date)::text, max(trade_date)::text, count(*)
            FROM main_contract_map WHERE upper(product)='FU'
        """)).one()
        print(f"[E] main_contract_map FU: {r[0]} .. {r[1]} n={r[2]}", flush=True)
        report["E_main_contract_map_FU"] = {"min": r[0], "max": r[1], "n_rows": int(r[2])}
        rows2 = session.execute(text("""
            SELECT trade_date, product, COALESCE(underlying, main_symbol)
            FROM main_contract_map WHERE upper(product)='FU' ORDER BY trade_date LIMIT 3
        """)).all()
        report["E_main_contract_map_FU"]["sample"] = [
            {"trade_date": str(x[0]), "product": x[1], "contract": x[2]} for x in rows2]
    except Exception as e:
        report["E_main_contract_map_FU"] = {"error": str(e)}
        print(f"[E] ERROR {e}", flush=True)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=jdefault)
    print(f"[done] saved {args.out}", flush=True)


if __name__ == "__main__":
    main()

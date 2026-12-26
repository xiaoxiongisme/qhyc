#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""九期 P0 前置探针（只读）：确认 risk 分母口径、保证金率历史表与数据边界。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import get_settings


def q(session, sql, label):
    rows = session.execute(text(sql)).all()
    print(f"[{label}] {rows}", flush=True)
    return rows


def main():
    out = {}
    engine = create_engine(get_settings().db_url, pool_size=2, max_overflow=4)
    session = sessionmaker(bind=engine)()

    cols = q(session, """
        SELECT column_name, data_type FROM information_schema.columns
        WHERE table_schema='public' AND table_name='futures_rule'
        ORDER BY ordinal_position
    """, "futures_rule_cols")
    out["futures_rule_columns"] = [list(x) for x in cols]

    q(session, "SELECT count(*) FROM public.futures_rule", "futures_rule_count")
    try:
        q(session, """SELECT min(effective_date)::text, max(effective_date)::text
                      FROM public.futures_rule""", "futures_rule_span")
    except Exception as e:  # noqa: BLE001
        session.rollback()
        print("[futures_rule_span] FAIL", e, flush=True)

    # 数据边界：bar_60m 最大 bucket 与当日小时分布
    q(session, """SELECT max(bucket)::text FROM l1_mkt.bar_60m""", "bar60m_max")
    q(session, """SELECT EXTRACT(hour FROM bucket)::int AS h, count(*) AS n
                  FROM l1_mkt.bar_60m
                  WHERE bucket >= '2026-10-30' GROUP BY 1 ORDER BY 1""", "bar60m_recent_hours")
    q(session, """SELECT bucket::text, count(*) FROM l1_mkt.bar_60m
                  WHERE bucket >= '2026-11-02' GROUP BY 1 ORDER BY 1""", "bar60m_1102")
    q(session, """SELECT max(trade_date)::text, count(*) FROM public.daily_bar
                  WHERE symbol LIKE '%888%' AND trade_date >= '2026-10-28'""", "daily_bar_recent")

    # 保证金率：dim_variety 静态档 vs futures_rule 历史档
    q(session, """SELECT count(*) FROM l3_ref.dim_variety WHERE margin_rate_long > 0""",
      "dim_margin_rows")
    q(session, """SELECT count(DISTINCT variety_code) FROM l3_ref.cfg_symbol_margin""",
      "cfg_symbol_margin_varieties")

    with open("/tmp/aeq/probe_s9_context.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2, default=str)
    session.close()
    engine.dispose()


if __name__ == "__main__":
    main()

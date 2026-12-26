#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""九期 P2 前置探针（只读）：futures_rule 的粒度、与 dim_variety 静态率的关系。"""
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


def main():
    engine = create_engine(get_settings().db_url, pool_size=2, max_overflow=4)
    s = sessionmaker(bind=engine)()
    out = {}

    def q(sql, label, params=None):
        try:
            rows = s.execute(text(sql), params or {}).all()
        except Exception as e:  # noqa: BLE001
            s.rollback()
            print(f"[{label}] FAIL {e}", flush=True)
            return []
        print(f"[{label}] {rows[:12]}{' …' if len(rows) > 12 else ''}", flush=True)
        return rows

    out["span"] = [list(x) for x in q(
        "SELECT min(trade_date)::text, max(trade_date)::text, count(*) FROM public.futures_rule",
        "span")]
    out["grain"] = [list(x) for x in q(
        """SELECT count(*) AS rows, count(DISTINCT (variety, trade_date)) AS variety_days,
                  count(DISTINCT variety) AS varieties, count(DISTINCT code) AS codes
           FROM public.futures_rule""", "grain")]
    out["multi_per_variety_day"] = [list(x) for x in q(
        """SELECT n, count(*) FROM (
             SELECT variety, trade_date, count(*) AS n FROM public.futures_rule
             GROUP BY 1,2) z GROUP BY 1 ORDER BY 1 LIMIT 8""", "multi_per_variety_day")]
    out["sample_cu"] = [list(x) for x in q(
        """SELECT variety, code, trade_date::text, margin_ratio, multiplier, exchange
           FROM public.futures_rule WHERE variety IN ('CU','FU','SC')
             AND trade_date >= '2026-10-01' ORDER BY variety, trade_date DESC, code LIMIT 12""",
        "sample_cu")]
    out["vs_static"] = [list(x) for x in q(
        """SELECT d.variety_code, d.margin_rate_long, d.multiplier,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY r.margin_ratio) AS fr_med,
                  count(*) AS n
           FROM l3_ref.dim_variety d
           JOIN public.futures_rule r ON upper(r.variety) = upper(d.variety_code)
           GROUP BY 1,2,3 ORDER BY 1 LIMIT 15""", "vs_static")]
    out["ratio_bands"] = [list(x) for x in q(
        """SELECT width_bucket(margin_ratio, 0.05, 0.30, 10) AS b, count(*)
           FROM public.futures_rule GROUP BY 1 ORDER BY 1""", "ratio_bands")]
    out["per_variety_days"] = [list(x) for x in q(
        """SELECT variety, count(DISTINCT trade_date) AS d, min(trade_date)::text,
                  max(trade_date)::text FROM public.futures_rule
           GROUP BY 1 ORDER BY 2 DESC LIMIT 10""", "per_variety_days")]

    with open("/tmp/aeq/probe_s9_margin.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2, default=str)
    s.close()
    engine.dispose()


if __name__ == "__main__":
    main()

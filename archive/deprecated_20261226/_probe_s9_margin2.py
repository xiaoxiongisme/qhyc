#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""九期 P2 探针 2：futures_rule.code 与品种代码的映射、B3 品种覆盖率、单位。"""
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

B3_CODES = ["FU", "SC", "SF", "SM", "C", "CS", "CU", "ZN", "NI", "SS",
            "RB", "HC", "PP", "L", "AU", "AG", "SA", "FG", "V", "MA"]


def main():
    engine = create_engine(get_settings().db_url, pool_size=2, max_overflow=4)
    s = sessionmaker(bind=engine)()

    def q(sql, label):
        try:
            rows = s.execute(text(sql)).all()
        except Exception as e:  # noqa: BLE001
            s.rollback()
            print(f"[{label}] FAIL {e}", flush=True)
            return []
        print(f"[{label}] {rows[:14]}{' …' if len(rows) > 14 else ''}", flush=True)
        return rows

    q("""SELECT column_name, data_type FROM information_schema.columns
         WHERE table_schema='l3_ref' AND table_name='dim_variety' ORDER BY ordinal_position""",
      "dim_variety_cols")
    q("""SELECT code, variety, exchange, count(*) n, min(trade_date)::text, max(trade_date)::text
         FROM public.futures_rule WHERE variety LIKE '%燃油%' OR variety LIKE '%原油%'
         GROUP BY 1,2,3""", "fuel_crude")
    q("""SELECT variety, code, exchange FROM public.futures_rule
         WHERE variety IN ('甲醇','聚丙烯','玻璃','纯碱','锰硅','硅铁','玉米','玉米淀粉',
                           '热轧卷板','螺纹钢','镍','不锈钢','锌','铜','黄金','白银')
         GROUP BY 1,2,3 ORDER BY 1""", "cn_name_map")
    q("""SELECT DISTINCT code FROM public.futures_rule WHERE code IN
         ('FU','SC','SF','SM','C','CS','CU','ZN','NI','SS','RB','HC','PP','L','AU','AG','SA','FG')
         ORDER BY 1""", "b3_codes_present")
    q("""SELECT percentile_cont(0.1) WITHIN GROUP (ORDER BY margin_ratio),
                percentile_cont(0.5) WITHIN GROUP (ORDER BY margin_ratio),
                percentile_cont(0.9) WITHIN GROUP (ORDER BY margin_ratio)
         FROM public.futures_rule WHERE margin_ratio IS NOT NULL""", "ratio_pct_dist")
    q("""SELECT trade_date::text, variety, code, margin_ratio, price_limit, multiplier
         FROM public.futures_rule WHERE code='FU' AND trade_date >= '2026-10-20'
         ORDER BY trade_date DESC LIMIT 8""", "fu_recent")
    q("""SELECT count(*) FILTER (WHERE margin_ratio IS NULL) AS null_ratio,
                count(*) FILTER (WHERE multiplier IS NULL) AS null_mult
         FROM public.futures_rule""", "nulls")

    with open("/tmp/aeq/probe_s9_margin2.json", "w", encoding="utf-8") as f:
        json.dump({"codes": B3_CODES}, f, ensure_ascii=False)
    s.close()
    engine.dispose()


if __name__ == "__main__":
    main()

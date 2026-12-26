#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""五期前置探针（只读，纪律6）：判「绝对金额资金占用折算」与「2026 回撤跟踪」可行性。

先于任何信号/曲线构造，回答：
  Q1 全业务 schema 里是否存在合约乘数 / 保证金率 / 合约规格 / 手续费列
     （决定能否做绝对金额保证金折算；若不存在则只能用名义本金占用口径）。
  Q2 l1_mkt.bar_60m 最新 bucket（决定 2026-10 之后是否还有样本可跟踪）。
  Q3 l0_raw.contract_daily 最新日期与列（备用日线源 / 乘数来源）。
  Q4 l3_ref / 主力映射表结构。
  Q5 成本系数来源（cost_coefficients 依赖）是否含保证金率。
输出 /tmp/probe_p5_context.json
"""
from __future__ import annotations

import json
from pathlib import Path

# --- 2026-11-06 修：补仓库根到 sys.path，使 `python scripts/xxx.py` 可直接 import app.*
#     此前容器 Dockerfile 未设 PYTHONPATH、脚本自身也无引导 →
#     ModuleNotFoundError: No module named 'app'（tests/ 由根 conftest.py 兜底，不受影响）。
import sys
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'app').is_dir())))

from app.core.config import get_settings
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

OUT = "/tmp/probe_p5_context.json"
KEYWORDS = ("multiplier", "margin", "mult", "contract_size", "contract_unit",
            "unit", "fee", "tick", "deposit", "volume_multiple", "lot_size",
            "price_tick", "guarantee")


def main():
    settings = get_settings()
    engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
    s = sessionmaker(bind=engine)()
    rep = {}

    def rows(label, sql):
        try:
            r = s.execute(text(sql)).all()
            print(f"[{label}] n={len(r)}", flush=True)
            return r
        except Exception as e:
            print(f"[{label}] ERROR {e}", flush=True)
            return []

    # ---- Q1a 所有业务 schema 的表（排除系统 + timescaledb 内部 chunk）----
    tabs = rows("business_tables", """
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_type = 'BASE TABLE'
          AND table_schema NOT IN ('pg_catalog', 'information_schema')
          AND table_schema NOT LIKE 'timescaledb_%'
          AND table_name NOT LIKE '_hyper_%'
        ORDER BY table_schema, table_name
    """)
    rep["business_tables"] = [f"{a}.{b}" for a, b in tabs]
    print(f"  n_business_tables={len(tabs)}", flush=True)

    # ---- Q1b 扫列名：乘数 / 保证金 / 规格 / 费率 ----
    cond = " OR ".join(f"column_name ILIKE '%{k}%'" for k in KEYWORDS)
    cols = rows("spec_like_columns", f"""
        SELECT table_schema, table_name, column_name, data_type
        FROM information_schema.columns
        WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
          AND table_schema NOT LIKE 'timescaledb_%'
          AND table_name NOT LIKE '_hyper_%'
          AND ({cond})
        ORDER BY table_schema, table_name, ordinal_position
    """)
    rep["spec_like_columns"] = [[a, b, c, d] for a, b, c, d in cols]
    print("  ---- 命中列 ----", flush=True)
    for a, b, c, d in cols:
        print(f"    {a}.{b}.{c}  {d}", flush=True)

    # ---- Q2 bar_60m 最新边界 ----
    r = rows("bar_60m_range", """
        SELECT min(bucket) AS dmin, max(bucket) AS dmax,
               count(DISTINCT symbol) AS n_sym, count(*) AS n_rows
        FROM l1_mkt.bar_60m
    """)
    rep["bar_60m_range"] = [str(x) for x in (r[0] if r else [])]
    r2 = rows("bar_60m_2026q4", """
        SELECT max(bucket)::date AS dmax, count(*) AS n_rows,
               count(DISTINCT symbol) AS n_sym
        FROM l1_mkt.bar_60m WHERE bucket >= '2026-10-01'
    """)
    rep["bar_60m_2026q4"] = [str(x) for x in (r2[0] if r2 else [])]
    # 主连 888 的最新日期（B3 用的标的）
    r3 = rows("bar_60m_main_latest", """
        SELECT symbol, max(bucket)::date AS dmax, count(*) AS n
        FROM l1_mkt.bar_60m
        WHERE symbol LIKE '%888' AND bucket >= '2026-09-01'
        GROUP BY symbol ORDER BY symbol
    """)
    rep["bar_60m_main_latest"] = [[str(a), str(b), int(c)] for a, b, c in r3]

    # ---- Q3 contract_daily ----
    try:
        r = s.execute(text("""
            SELECT min(trade_date)::text, max(trade_date)::text,
                   count(DISTINCT symbol), count(*)
            FROM l0_raw.contract_daily
        """)).one()
        rep["contract_daily_range"] = [str(x) for x in r]
    except Exception as e:
        rep["contract_daily_range"] = [f"ERROR {e}"]
    cd = rows("contract_daily_columns", """
        SELECT column_name, data_type FROM information_schema.columns
        WHERE table_schema = 'l0_raw' AND table_name = 'contract_daily'
        ORDER BY ordinal_position
    """)
    rep["contract_daily_columns"] = [[a, b] for a, b in cd]
    print("  [contract_daily_range]", rep["contract_daily_range"], flush=True)
    print("  [contract_daily_columns]", [c[0] for c in cd], flush=True)

    # ---- Q4 主力映射表结构 ----
    mm = rows("main_contract_map_columns", """
        SELECT column_name, data_type FROM information_schema.columns
        WHERE table_name = 'main_contract_map' ORDER BY ordinal_position
    """)
    rep["main_contract_map_columns"] = [[a, b] for a, b in mm]

    # ---- Q5 成本系数来源：含 fee/rate/slip 的表 ----
    fee = rows("fee_like_columns", """
        SELECT table_schema, table_name, column_name
        FROM information_schema.columns
        WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
          AND table_schema NOT LIKE 'timescaledb_%'
          AND table_name NOT LIKE '_hyper_%'
          AND (column_name ILIKE '%fee%' OR column_name ILIKE '%slip%'
               OR column_name ILIKE '%rate%' OR column_name ILIKE '%commission%')
        ORDER BY table_schema, table_name, ordinal_position
    """)
    rep["fee_like_columns"] = [[a, b, c] for a, b, c in fee]

    Path(OUT).write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str),
                         encoding="utf-8")
    print(f"saved {OUT}", flush=True)


if __name__ == "__main__":
    main()

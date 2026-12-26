#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B2/B4 关键表深挖：列结构 / 真实行数 / 时间范围 / 品种覆盖 / 样例。

纪律6：判「可行」前必须先看数据覆盖度（起止日期、覆盖品种数），不能只看表存在。
临时脚本 _*.py，gitignore，结论回填 docs §12。只读。
"""
import json

from sqlalchemy import create_engine, text

# --- 2026-11-06 修：补仓库根到 sys.path，使 `python scripts/xxx.py` 可直接 import app.*
#     此前容器 Dockerfile 未设 PYTHONPATH、脚本自身也无引导 →
#     ModuleNotFoundError: No module named 'app'（tests/ 由根 conftest.py 兜底，不受影响）。
import sys
from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'app').is_dir())))

from app.core.config import get_settings

TABLES = [
    ("l0_raw", "inventory"),
    ("l0_raw", "warehouse_receipt"),
    ("l0_raw", "spot_basis"),
    ("l0_raw", "roll_yield"),
    ("l0_raw", "contract_daily"),
    ("l0_raw", "macro_china"),
    ("l0_raw", "member_position_rank"),
    ("l2_adj", "factor_registry"),
    ("l2_adj", "factor_value"),
]

engine = create_engine(get_settings().db_url, pool_size=4)
out = []

with engine.connect() as c:
    for schema, table in TABLES:
        full = f'"{schema}"."{table}"'
        rec = {"schema": schema, "table": table}
        print(f"\n===== {schema}.{table} =====", flush=True)
        try:
            cols = c.execute(text("""
                SELECT column_name, data_type FROM information_schema.columns
                WHERE table_schema=:s AND table_name=:t ORDER BY ordinal_position
            """), {"s": schema, "t": table}).all()
            colnames = [x[0] for x in cols]
            rec["columns"] = [list(x) for x in cols]
            print("  cols:", colnames, flush=True)
        except Exception as e:
            rec["error"] = str(e)
            print("  ERROR cols:", type(e).__name__, flush=True)
            out.append(rec)
            continue

        timecols = [x for x in colnames
                    if any(k in x.lower() for k in
                           ("date", "time", "day", "bucket", "_ts", "_dt", "trade_dt"))]
        varcols = [x for x in colnames
                   if any(k in x.lower() for k in
                          ("symbol", "variety", "product", "contract", "variety_code",
                           "commodity", "code"))]

        try:
            n = c.execute(text(f"SELECT count(*) FROM {full}")).scalar()
            rec["real_rows"] = n
            print(f"  real_rows={n}", flush=True)
        except Exception as e:
            print("  count ERR", type(e).__name__, flush=True)

        rec["time_range"] = {}
        for tc in timecols[:3]:
            try:
                mn, mx = c.execute(text(
                    f'SELECT min("{tc}")::text, max("{tc}")::text FROM {full}')).one()
                rec["time_range"][tc] = [mn, mx]
                print(f"  {tc}: {mn} -> {mx}", flush=True)
            except Exception as e:
                rec["time_range"][tc] = f"ERR:{type(e).__name__}"

        rec["variety"] = {}
        for vc in varcols[:2]:
            try:
                nd = c.execute(text(
                    f'SELECT count(DISTINCT "{vc}") FROM {full}')).scalar()
                samp = c.execute(text(
                    f'SELECT DISTINCT "{vc}"::text FROM {full} '
                    f'WHERE "{vc}" IS NOT NULL ORDER BY 1 LIMIT 8')).all()
                rec["variety"][vc] = {"distinct": int(nd),
                                      "sample": [x[0] for x in samp]}
                print(f"  {vc}: distinct={nd} sample={[x[0] for x in samp]}", flush=True)
            except Exception as e:
                rec["variety"][vc] = f"ERR:{type(e).__name__}"

        try:
            r = c.execute(text(f"SELECT * FROM {full} LIMIT 2")).all()
            rec["sample"] = [str(list(x)) for x in r]
            print("  sample:", rec["sample"], flush=True)
        except Exception as e:
            print("  sample ERR", type(e).__name__, flush=True)
        out.append(rec)

json.dump(out, open("/tmp/probe_b2b4_detail.json", "w"),
          ensure_ascii=False, indent=1, default=str)
engine.dispose()
print("\nsaved /tmp/probe_b2b4_detail.json", flush=True)

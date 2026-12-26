#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B2(库存/仓单) / B4(跨市场: 外盘/现货/关联市场) 数据接入可行性探针。

纪律6：跑结论前先查数据覆盖度 —— 绝不假设数据存在。本脚本只读，不建表不写库。
临时脚本 _*.py 按仓库约定 gitignore，不进交付；结论回填 docs §12。
"""
import json
from datetime import date, datetime

from sqlalchemy import create_engine, text

# --- 2026-11-06 修：补仓库根到 sys.path，使 `python scripts/xxx.py` 可直接 import app.*
#     此前容器 Dockerfile 未设 PYTHONPATH、脚本自身也无引导 →
#     ModuleNotFoundError: No module named 'app'（tests/ 由根 conftest.py 兜底，不受影响）。
import sys
from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'app').is_dir())))

from app.core.config import get_settings

KEYWORDS = [
    "stock", "invent", "warehouse", "receipt", "warrant", "basis", "spot",
    "fundamental", "foreign", "global", "cross", "external", "macro",
    "overseas", "inventory", "仓", "库存", "现货", "仓单", "基差",
]

engine = create_engine(get_settings().db_url, pool_size=4)


def scalar(c, sql, params=None):
    try:
        r = c.execute(text(sql), params or {}).scalar()
        return r
    except Exception as e:
        return f"ERR:{type(e).__name__}"


with engine.connect() as c:
    # 1) 全部普通表 + 估计行数
    rows = c.execute(text("""
        SELECT n.nspname, c.relname, c.reltuples::bigint
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r'
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
        ORDER BY 1, 2
    """)).all()
    tables = [(s, t, int(r or 0)) for s, t, r in rows]
    print(f"=== ALL TABLES ({len(tables)}) ===", flush=True)
    for s, t, r in tables:
        print(f"  {s}.{t:45s} est_rows~{r}", flush=True)

    # 2) TimescaleDB hypertables
    try:
        ht = c.execute(text("""
            SELECT hypertable_schema, hypertable_name, num_dimensions
            FROM timescaledb_information.hypertables ORDER BY 1,2
        """)).all()
        print(f"\n=== HYPERTABLES ({len(ht)}) ===", flush=True)
        for x in ht:
            print("  ", x, flush=True)
    except Exception as e:
        print("\n=== HYPERTABLES: 不可用 ===", type(e).__name__, flush=True)

    # 3) 关键词命中表 -> 列结构 + 时间范围 + 样例
    hits = [(s, t, r) for s, t, r in tables if any(k in t.lower() for k in KEYWORDS)]
    print(f"\n=== KEYWORD HITS ({len(hits)}) ===", flush=True)
    detail = []
    for s, t, r in hits:
        full = f'"{s}"."{t}"'
        cols = c.execute(text("""
            SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema=:s AND table_name=:t ORDER BY ordinal_position
        """), {"s": s, "t": t}).all()
        colnames = [x[0] for x in cols]
        timecols = [c0 for c0 in colnames
                    if any(k in c0.lower() for k in
                           ("date", "time", "day", "bucket", "ts", "dt"))]
        rng = {}
        for tc in timecols[:2]:
            try:
                mn, mx = c.execute(text(
                    f'SELECT min("{tc}"), max("{tc}") FROM {full}')).one()
                rng[tc] = [str(mn), str(mx)]
            except Exception as e:
                rng[tc] = f"ERR:{type(e).__name__}"
        try:
            nrows = c.execute(text(f"SELECT count(*) FROM {full}")).scalar()
        except Exception:
            nrows = None
        info = {"schema": s, "table": t, "est_rows": r, "real_rows": nrows,
                "columns": [list(x) for x in cols], "time_range": rng}
        detail.append(info)
        print(f"\n  --- {s}.{t}  rows={nrows} est~{r} ---", flush=True)
        print(f"      cols: {colnames}", flush=True)
        print(f"      time_range: {rng}", flush=True)

    # 4) 专门确认 l1_mkt 下有哪些表（B2/B4 是否已在行情层）
    l1 = [(s, t, r) for s, t, r in tables if s == "l1_mkt"]
    print(f"\n=== l1_mkt TABLES ({len(l1)}) ===", flush=True)
    for s, t, r in l1:
        print(f"  {t:45s} est_rows~{r}", flush=True)

    # 5) 主连 888 之外是否存在真实月份合约（此前 B1 carry 不可行的原因复核）
    try:
        n_sym = scalar(c, "SELECT count(DISTINCT symbol) FROM l1_mkt.bar_60m")
        sample = c.execute(text(
            "SELECT DISTINCT symbol FROM l1_mkt.bar_60m ORDER BY symbol LIMIT 8")).all()
        non888 = scalar(c, """
            SELECT count(*) FROM (SELECT DISTINCT symbol FROM l1_mkt.bar_60m
                                  WHERE symbol NOT LIKE '%888') x""")
        print(f"\n=== bar_60m symbol 复核 ===", flush=True)
        print(f"  distinct symbols={n_sym}  non-888 symbols={non888}", flush=True)
        print(f"  sample={[x[0] for x in sample]}", flush=True)
    except Exception as e:
        print("\n=== bar_60m 复核失败 ===", type(e).__name__, flush=True)

    out = {"all_tables": [[s, t, r] for s, t, r in tables],
           "keyword_hits": detail,
           "l1_mkt": [[s, t, r] for s, t, r in l1]}
    json.dump(out, open("/tmp/probe_data_sources.json", "w"),
              ensure_ascii=False, indent=1, default=str)

engine.dispose()
print("\nsaved /tmp/probe_data_sources.json", flush=True)

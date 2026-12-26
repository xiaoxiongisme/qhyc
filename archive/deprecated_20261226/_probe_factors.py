#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""l2_adj 现成基本面因子清单与覆盖度探针（B2/B4 接入方案依据）。
临时脚本 _*.py，gitignore。只读。结论回填 docs §12。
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

engine = create_engine(get_settings().db_url, pool_size=4)
out = {}
with engine.connect() as c:
    reg = c.execute(text("""
        SELECT factor_id, name, category, data_sources, min_history_days,
               horizon, lag_days, enabled, default_weight
        FROM l2_adj.factor_registry ORDER BY factor_id
    """)).all()
    print(f"=== FACTOR_REGISTRY ({len(reg)}) ===", flush=True)
    for r in reg:
        print(f"  {r[0]:22s} cat={r[2]:4s} src={r[3]} hist={r[4]} "
              f"hz={r[5]} lag={r[6]} enabled={r[7]} w={r[8]}", flush=True)
    out["registry"] = [list(map(str, r)) for r in reg]

    cov = c.execute(text("""
        SELECT factor_id, count(*) AS n, min(trade_date)::text, max(trade_date)::text,
               count(raw_value) AS nn_raw, count(z_value) AS nn_z
        FROM l2_adj.factor_value GROUP BY factor_id ORDER BY factor_id
    """)).all()
    print(f"\n=== FACTOR_VALUE COVERAGE ({len(cov)} factors) ===", flush=True)
    for r in cov:
        n, nn_raw, nn_z = r[1], r[4], r[5]
        ratio = round(nn_raw / n * 100, 1) if n else 0
        print(f"  {r[0]:22s} n={n:7d} {r[2]} -> {r[3]} "
              f"raw非空={nn_raw}({ratio}%) z非空={nn_z}", flush=True)
    out["coverage"] = [list(map(str, r)) for r in cov]

json.dump(out, open("/tmp/probe_factors.json", "w"),
          ensure_ascii=False, indent=1, default=str)
engine.dispose()
print("\nsaved /tmp/probe_factors.json", flush=True)

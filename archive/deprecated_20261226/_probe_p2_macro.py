#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 前置探针：l0_raw.macro_china 覆盖度 / 时效（只读）。

判定 macro 月度低频能否作 regime 过滤候选，须对齐：
  * §13 已判 B3 无 regime 依赖、C 护栏维持待命；
  * §8.9 已证朴素 regime 自适应减仓是反向选择器，任何开关须重走 WF 真盈亏校验。
若数据点太少 / 发布时点滞后，则连「有意义的 regime 分档」都不成立，更不该启动。

临时脚本 _*.py（gitignore）。运行：docker exec -u root ... PYTHONPATH=/tmp/aeq python ...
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
    cols = c.execute(text(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema='l0_raw' AND table_name='macro_china' ORDER BY ordinal_position"
    )).all()
    out["columns"] = [[r[0], r[1]] for r in cols]
    inds = c.execute(text(
        "SELECT indicator, count(*), min(period_date)::text, max(period_date)::text, "
        "min(value)::text, max(value)::text FROM l0_raw.macro_china "
        "GROUP BY indicator ORDER BY 2 DESC"
    )).all()
    out["indicators"] = [[str(x) for x in r] for r in inds]
    yr = c.execute(text(
        "SELECT extract(year from period_date)::int AS y, count(*) "
        "FROM l0_raw.macro_china GROUP BY 1 ORDER BY 1"
    )).all()
    out["rows_per_year"] = [[int(r[0]), int(r[1])] for r in yr]
    # created_at 相对 period_date 的最小/最大滞后（采集回填，仅供参考，不代表真实发布时点）
    try:
        lag = c.execute(text(
            "SELECT (created_at::date - period_date) AS lag_days, count(*) "
            "FROM l0_raw.macro_china GROUP BY 1 ORDER BY 1"
        )).all()
        out["created_minus_period_dist"] = [[str(r[0]), int(r[1])] for r in lag[:20]]
    except Exception as e:
        out["created_minus_period_dist"] = f"ERR:{e}"

json.dump(out, open("/tmp/probe_p2_macro.json", "w"),
          ensure_ascii=False, indent=1, default=str)
engine.dispose()
print(json.dumps(out, ensure_ascii=False, indent=1, default=str), flush=True)
print("\nsaved /tmp/probe_p2_macro.json", flush=True)

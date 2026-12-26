#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""五期 P1 前置探针（只读）：确认合约乘数/保证金率能否支撑绝对金额折算。

  Q1 l3_ref.dim_variety / public.futures_symbol 的列 + 样本行（代码形态、是否有值）。
  Q2 B3 涉及品种（base8+ext5，共 26 个品种码）的 multiplier / margin_rate 覆盖率。
  Q3 l3_ref.cfg_symbol_margin 是否带时间维度（历史保证金率能否按日对齐，还是静态当前值）。
  Q4 public.futures_rule 是否有按日期的保证金率。
输出 /tmp/probe_p5_margin.json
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

OUT = "/tmp/probe_p5_margin.json"
VARIETIES = ["RB", "HC", "M", "RM", "Y", "P", "TA", "MA", "FG", "SA",
             "J", "JM", "PP", "L", "AU", "AG", "FU", "SC", "SF", "SM",
             "C", "CS", "CU", "ZN", "NI", "SS"]


def main():
    settings = get_settings()
    engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
    s = sessionmaker(bind=engine)()
    rep = {}

    def cols(label, schema, table):
        r = s.execute(text("""
            SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema = :s AND table_name = :t ORDER BY ordinal_position
        """), {"s": schema, "t": table}).all()
        rep[label + "_columns"] = [[a, b] for a, b in r]
        print(f"[{label}_columns]", [a for a, _ in r], flush=True)
        return [a for a, _ in r]

    def samples(label, sql, n=4):
        try:
            r = s.execute(text(sql)).mappings().all()
            rep[label] = [dict(x) for x in r[:n]]
            print(f"[{label}] n={len(r)}", flush=True)
            for x in r[:n]:
                print("   ", {k: str(v) for k, v in dict(x).items()}, flush=True)
            return r
        except Exception as e:
            print(f"[{label}] ERROR {e}", flush=True)
            rep[label] = [{"ERROR": str(e)}]
            return []

    c1 = cols("dim_variety_l3", "l3_ref", "dim_variety")
    samples("dim_variety_sample", "SELECT * FROM l3_ref.dim_variety LIMIT 4")
    c2 = cols("futures_symbol_pub", "public", "futures_symbol")
    samples("futures_symbol_sample", "SELECT * FROM public.futures_symbol LIMIT 3")
    c3 = cols("cfg_symbol_margin", "l3_ref", "cfg_symbol_margin")
    samples("cfg_margin_sample", "SELECT * FROM l3_ref.cfg_symbol_margin LIMIT 4")
    c4 = cols("futures_rule", "public", "futures_rule")
    samples("futures_rule_sample", "SELECT * FROM public.futures_rule LIMIT 4")

    # ---- Q2 覆盖率：尝试用常见代码列匹配 ----
    # 先找出 dim_variety 里像「品种代码」的列
    for tbl, sch in (("dim_variety", "l3_ref"), ("futures_symbol", "public")):
        cc = cols(tbl + "_" + sch, sch, tbl)
        codelike = [c for c in cc if any(k in c.lower() for k in
                    ("symbol", "variety", "product", "code"))]
        print(f"[{tbl}.{sch}] codelike={codelike}", flush=True)
        if not codelike:
            continue
        code = codelike[0]
        for col in ("multiplier", "margin_rate_long", "margin_rate_short",
                    "margin_per_lot_long", "tick_size"):
            if col not in cc:
                continue
            try:
                r = s.execute(text(f"""
                    SELECT count(*) AS n,
                           count(*) FILTER (WHERE "{col}" IS NOT NULL) AS n_val,
                           min("{col}") AS mn, max("{col}") AS mx
                    FROM {sch}.{tbl}
                    WHERE UPPER("{code}") IN ({','.join("'" + v + "'" for v in VARIETIES)})
                """)).one()
                rep.setdefault("coverage", {})[f"{sch}.{tbl}.{col}"] = [str(x) for x in r]
                print(f"  coverage {col}: n={r[0]} n_val={r[1]} range=[{r[2]},{r[3]}]", flush=True)
            except Exception as e:
                print(f"  coverage {col} ERROR {e}", flush=True)
        # 列出 B3 品种命中行
        try:
            sel = ", ".join(['"' + code + '"'] +
                            ['"' + c + '"' for c in ("multiplier", "margin_rate_long",
                             "margin_rate_short", "tick_size") if c in cc])
            r = s.execute(text(f"""
                SELECT {sel} FROM {sch}.{tbl}
                WHERE UPPER("{code}") IN ({','.join("'" + v + "'" for v in VARIETIES)})
                ORDER BY "{code}"
            """)).mappings().all()
            rep[f"{sch}.{tbl}_b3_rows"] = [dict(x) for x in r]
            print(f"  [{tbl}] B3 命中 {len(r)}/{len(VARIETIES)} 品种", flush=True)
            for x in r:
                print("     ", {k: str(v) for k, v in dict(x).items()}, flush=True)
        except Exception as e:
            print(f"  [{tbl}] rows ERROR {e}", flush=True)

    Path(OUT).write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str),
                         encoding="utf-8")
    print(f"saved {OUT}", flush=True)


if __name__ == "__main__":
    main()

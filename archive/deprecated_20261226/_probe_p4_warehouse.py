#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""四期 P0 前置探针：l0_raw.warehouse_receipt 粒度/覆盖度/时效（纪律6，只读）。

回答 5 个问题，先于任何信号构造：
  Q1 多仓库明细聚合到「品种×日」后的粒度、空/零值率、是否连续。
  Q2 每品种有效天数与上市时间，短样本品种会不会造成横截面偏差。
  Q3 与主连 888 的交集；warehouse_receipt(888口径) 与 inventory(品种码口径) 差异。
  Q4 change_qty 是否与自算 sum(receipt) 日差分一致（决定用现成变化量还是自算）。
  Q5 report_date 星期分布 + created_at 是否批量回填（决定发布时点能否无前视对齐）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.config import get_settings
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

OUT = "/tmp/probe_p4_warehouse.json"


def main():
    settings = get_settings()
    engine = create_engine(settings.db_url, pool_size=4, max_overflow=8)
    s = sessionmaker(bind=engine)()
    rep = {}

    def q(label, sql, limit_print=8):
        try:
            rows = s.execute(text(sql)).all()
            print(f"[{label}] n_rows={len(rows)}", flush=True)
            return rows
        except Exception as e:
            print(f"[{label}] ERROR {e}", flush=True)
            return []

    # ---- Q1 总体规模 + 空/零值 ----
    r = s.execute(text("""
        SELECT count(*) AS n,
               count(*) FILTER (WHERE receipt_qty IS NULL) AS n_null_qty,
               count(*) FILTER (WHERE receipt_qty = 0) AS n_zero_qty,
               count(*) FILTER (WHERE change_qty IS NULL) AS n_null_chg,
               count(DISTINCT report_date) AS n_dates,
               count(DISTINCT symbol) AS n_symbols,
               min(report_date) AS dmin, max(report_date) AS dmax,
               count(DISTINCT src) AS n_src,
               min(created_at) AS cr_min, max(created_at) AS cr_max,
               count(DISTINCT created_at::date) AS n_cr_dates
        FROM l0_raw.warehouse_receipt
    """)).mappings().one()
    rep["overall"] = {k: str(v) for k, v in dict(r).items()}
    print("[overall]", rep["overall"], flush=True)

    # ---- Q1 每「品种×日」的仓库数分布 ----
    rows = q("warehouses_per_symbol_day", """
        SELECT n_wh, count(*) AS n FROM (
          SELECT report_date, symbol, count(*) AS n_wh
          FROM l0_raw.warehouse_receipt GROUP BY report_date, symbol
        ) t GROUP BY n_wh ORDER BY n_wh
    """)
    rep["warehouses_per_symbol_day_dist"] = [[int(a), int(b)] for a, b in rows]
    print("  ", rep["warehouses_per_symbol_day_dist"][:12], "...",
          "total_groups=", sum(b for _, b in rep["warehouses_per_symbol_day_dist"]), flush=True)

    # ---- Q2 每品种覆盖度 ----
    rows = q("per_symbol_coverage", """
        SELECT symbol, count(DISTINCT report_date) AS n_days,
               min(report_date) AS dmin, max(report_date) AS dmax,
               sum(receipt_qty) AS tot, avg(receipt_qty) AS avg_qty,
               count(*) FILTER (WHERE receipt_qty = 0 OR receipt_qty IS NULL) AS n_zero_rows
        FROM l0_raw.warehouse_receipt
        GROUP BY symbol ORDER BY n_days DESC
    """)
    cov = [{"symbol": x[0], "n_days": int(x[1]), "dmin": str(x[2]), "dmax": str(x[3]),
            "tot": int(x[4] or 0), "avg_qty": round(float(x[5] or 0), 1),
            "n_zero_rows": int(x[6] or 0)} for x in rows]
    rep["per_symbol_coverage"] = cov
    print("  n_symbols=", len(cov), flush=True)
    print("  longest :", [(c["symbol"], c["n_days"], c["dmin"]) for c in cov[:8]], flush=True)
    print("  shortest:", [(c["symbol"], c["n_days"], c["dmin"], c["dmax"]) for c in cov[-10:]], flush=True)
    # 起止齐全度：n_days >= 800 视为长样本
    rep["n_symbols_ge800days"] = sum(1 for c in cov if c["n_days"] >= 800)
    rep["n_symbols_lt400days"] = sum(1 for c in cov if c["n_days"] < 400)

    # ---- Q3 与主连 888 交集 ----
    main_syms = set(x.symbol for x in settings.main_contracts)
    wr_syms = set(c["symbol"] for c in cov)
    rep["intersection_main"] = sorted(wr_syms & main_syms)
    rep["n_intersection"] = len(wr_syms & main_syms)
    rep["wr_only"] = sorted(wr_syms - main_syms)
    rep["main_only"] = sorted(main_syms - wr_syms)
    print("[intersection] n=", rep["n_intersection"],
          "wr_only=", rep["wr_only"], "main_only=", rep["main_only"], flush=True)

    # ---- Q4 change_qty vs 自算 sum(receipt) 日差分（取多品种核对）----
    checks = {}
    for sym in ("CU888", "RB888", "M888", "AU888"):
        agg = s.execute(text("""
            SELECT report_date, sum(receipt_qty) AS tot, sum(change_qty) AS chg
            FROM l0_raw.warehouse_receipt WHERE symbol=:sym
            GROUP BY report_date ORDER BY report_date
        """), {"sym": sym}).all()
        diffs, prev = [], None
        for d, tot, chg in agg:
            if prev is not None:
                diffs.append((str(d), int((tot or 0)) - int(prev), int(chg or 0)))
            prev = tot
        match = sum(1 for _, a, b in diffs if a == b)
        checks[sym] = {"n": len(diffs), "match": match,
                       "match_pct": round(100 * match / len(diffs), 2) if diffs else None,
                       "sample_first5": diffs[:5]}
    rep["change_vs_diff"] = checks
    print("[change_vs_diff]", {k: (v["n"], v["match_pct"]) for k, v in checks.items()}, flush=True)

    # ---- Q4 聚合时序样例（CU888 最近 20 天）----
    rows = s.execute(text("""
        SELECT report_date, sum(receipt_qty) AS tot, sum(change_qty) AS chg, count(*) AS n_wh
        FROM l0_raw.warehouse_receipt WHERE symbol='CU888'
        GROUP BY report_date ORDER BY report_date DESC LIMIT 20
    """)).all()
    rep["sample_CU888_recent"] = [[str(x[0]), int(x[1] or 0), int(x[2] or 0), int(x[3])] for x in rows]
    print("[sample CU888 recent]", rep["sample_CU888_recent"][:6], flush=True)

    # ---- Q5 report_date 星期分布（0=周日,6=周六）----
    rows = q("report_date_dow", """
        SELECT extract(dow FROM report_date) AS dow, count(DISTINCT report_date) AS n
        FROM l0_raw.warehouse_receipt GROUP BY dow ORDER BY dow
    """)
    rep["report_date_dow_dist"] = [[int(a), int(b)] for a, b in rows]
    print("  dow_dist(0=Sun..6=Sat)=", rep["report_date_dow_dist"], flush=True)

    # ---- Q5 created_at vs report_date 滞后（确认批量回填，不可作发布时点）----
    rows = s.execute(text("""
        SELECT symbol,
               min((created_at::date - report_date)) AS lag_min,
               max((created_at::date - report_date)) AS lag_max,
               round(avg(created_at::date - report_date)) AS lag_avg
        FROM l0_raw.warehouse_receipt
        GROUP BY symbol ORDER BY lag_min LIMIT 12
    """)).all()
    rep["created_minus_report_sample"] = [
        [x[0], int(x[1]), int(x[2]), float(x[3])] for x in rows]
    print("[created_minus_report sample]", rep["created_minus_report_sample"][:6], flush=True)

    Path(OUT).write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str),
                         encoding="utf-8")
    print(f"\nsaved {OUT}", flush=True)
    s.close()
    engine.dispose()


if __name__ == "__main__":
    main()

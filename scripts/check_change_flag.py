# -*- coding: utf-8 -*-
"""查 main_contract_map.change_flag 覆盖率 —— G2 真源是否具备数据基础。"""
import sys

from sqlalchemy import text

from app.core.db import session_scope

sys.stdout.reconfigure(encoding="utf-8")

with session_scope() as s:
    print("== main_contract_map 概况 ==")
    for r in s.execute(text(
            "SELECT count(*) AS rows, count(DISTINCT product) AS products, "
            "min(trade_date), max(trade_date), "
            "count(*) FILTER (WHERE change_flag) AS flagged "
            "FROM main_contract_map")).fetchall():
        print("   行数=%s 品种=%s 日期=%s..%s change_flag=True 的行=%s"
              % (r[0], r[1], r[2], r[3], r[4]))

    print()
    print("== change_flag 列的类型与取值分布 ==")
    for r in s.execute(text(
            "SELECT change_flag, count(*) FROM main_contract_map "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 8")).fetchall():
        print("   %-10s %s" % (repr(r[0]), r[1]))

    print()
    print("== MA / RB 的 change 点 ==")
    for p in ("MA", "RB"):
        rows = s.execute(text(
            "SELECT trade_date, main_symbol, underlying, change_flag "
            "FROM main_contract_map WHERE upper(product)=:p ORDER BY trade_date DESC LIMIT 5"),
            {"p": p}).fetchall()
        print("   %s: 共 %s 行，最近 5 行:" % (
            p, s.execute(text("SELECT count(*) FROM main_contract_map "
                              "WHERE upper(product)=:p"), {"p": p}).scalar()))
        for r in rows:
            print("      %s main=%s underlying=%s flag=%s" % (r[0], r[1], r[2], r[3]))

    print()
    print("== underlying / main_symbol 是否有值（关系到 contract_code 能否回填）==")
    for r in s.execute(text(
            "SELECT count(*) AS n, "
            "count(underlying) FILTER (WHERE underlying IS NOT NULL) AS has_u, "
            "count(main_symbol) FILTER (WHERE main_symbol IS NOT NULL) AS has_m "
            "FROM main_contract_map")).fetchall():
        print("   总行=%s 有 underlying=%s 有 main_symbol=%s" % (r[0], r[1], r[2]))

# -*- coding: utf-8 -*-
"""CL-20261223-01 方案A：按需调取影子层映射表，临时创建基于盘立方的移仓换月规则。

本工具**只读** l3_ref.plf_mi_map / l3_ref.v_plf_mi_roll_events；
仅在显式指定 --temp-table 且 --apply 时，才在 l3_ref 建一张 UNLOGGED 临时表
（表名必须以 tmp_plf_roll_ 开头，供当次研究会话使用，--drop-temp 清理）。

绝不变动生产 888、l0_raw / l1_mkt / l2_adj、V5X 回测或任何生产调度。

用法
----
    # 默认：输出全部换月事件 CSV 到 stdout
    python scripts/ops/plf_mi_roll_rule.py --start 2026-01-01 --end 2026-12-23

    # 指定品种、输出 JSON
    python scripts/ops/plf_mi_roll_rule.py --products MA,EG --format json

    # 输出每日跟随合约（而非仅换月事件）
    python scripts/ops/plf_mi_roll_rule.py --mode daily --products MA --start 2026-12-01

    # 临时物化一张换月规则表供本次研究使用，用完删除
    python scripts/ops/plf_mi_roll_rule.py --start 2026-01-01 --temp-table tmp_plf_roll_20261223 --apply
    python scripts/ops/plf_mi_roll_rule.py --drop-temp tmp_plf_roll_20261223 --apply
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from pathlib import Path

import psycopg2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pgconn import add_conn_args, conn_from_args  # noqa: E402

TEMP_PREFIX = "tmp_plf_roll_"


def main() -> int:
    ap = argparse.ArgumentParser(description="按需调取盘立方影子对齐层移仓换月规则")
    ap.add_argument("--mode", choices=["roll", "daily"], default="roll",
                    help="roll=换月事件；daily=每日跟随合约（默认 roll）")
    ap.add_argument("--start", default=None, help="起始交易日 YYYY-MM-DD")
    ap.add_argument("--end", default=None, help="截止交易日 YYYY-MM-DD")
    ap.add_argument("--products", default=None, help="逗号分隔品种，默认全部")
    ap.add_argument("--format", choices=["csv", "json", "table"], default="csv")
    ap.add_argument("--out", default=None, help="输出文件路径（默认 stdout）")
    ap.add_argument("--temp-table", default=None,
                    help=f"物化 UNLOGGED 临时表（须以 {TEMP_PREFIX} 开头，需 --apply）")
    ap.add_argument("--drop-temp", default=None, help="删除由本工具创建的临时表（需 --apply）")
    ap.add_argument("--apply", action="store_true", help="允许建/删临时表")
    add_conn_args(ap)
    a = ap.parse_args()

    conn = psycopg2.connect(**conn_from_args(a))
    conn.autocommit = False
    cur = conn.cursor()
    try:
        if a.drop_temp:
            if not a.drop_temp.startswith(TEMP_PREFIX):
                raise SystemExit(f"只允许清理 {TEMP_PREFIX}* 临时表")
            if not a.apply:
                raise SystemExit("清理临时表须显式 --apply")
            cur.execute(f'DROP TABLE IF EXISTS l3_ref."{a.drop_temp}"')
            conn.commit()
            print(f"[plf_mi_roll_rule] 已清理临时表 l3_ref.{a.drop_temp}")
            return 0

        where, params = [], []
        if a.start:
            where.append("trade_date >= %s::date")
            params.append(a.start)
        if a.end:
            where.append("trade_date <= %s::date")
            params.append(a.end)
        if a.products:
            products = [p.strip() for p in a.products.split(",") if p.strip()]
            where.append("product = ANY(%s)")
            params.append(products)
        clause = (" WHERE " + " AND ".join(where)) if where else ""

        if a.mode == "roll":
            sql = ("SELECT trade_date, product, from_contract, to_contract, from_date, "
                   "signal_vol_max, rule_k, rule_version "
                   "FROM l3_ref.v_plf_mi_roll_events" + clause + " ORDER BY trade_date, product")
            cols = ["trade_date", "product", "from_contract", "to_contract", "from_date",
                    "signal_vol_max", "rule_k", "rule_version"]
        else:
            sql = ("SELECT trade_date, product, plf_contract, signal_vol_max, change_flag, rule_version "
                   "FROM l3_ref.plf_mi_map" + clause + " ORDER BY trade_date, product")
            cols = ["trade_date", "product", "plf_contract", "signal_vol_max",
                    "change_flag", "rule_version"]
        cur.execute(sql, params)
        rows = cur.fetchall()

        if a.temp_table:
            if not a.temp_table.startswith(TEMP_PREFIX):
                raise SystemExit(f"临时表名须以 {TEMP_PREFIX} 开头，避免误认为生产表")
            if not a.apply:
                raise SystemExit("建临时表须显式 --apply")
            cur.execute("DROP TABLE IF EXISTS l3_ref.\"" + a.temp_table + "\"")
            cur.execute(f'CREATE UNLOGGED TABLE l3_ref."{a.temp_table}" AS SELECT * FROM ({sql}) t', params)
            conn.commit()
            print(f"[plf_mi_roll_rule] 临时表 l3_ref.{a.temp_table} 已建，行数={len(rows)}；"
                  f"仅影子口径，不接入生产。用 --drop-temp {a.temp_table} --apply 清理",
                  file=sys.stderr)

        data = [dict(zip(cols, [str(v) if v is not None else "" for v in r])) for r in rows]
        if a.format == "json":
            text = json.dumps({"caliber": "shadow_plf_mi_vol_max_k2_v1",
                               "mode": a.mode, "count": len(data), "rows": data},
                              ensure_ascii=False, indent=2)
        elif a.format == "table":
            lines = ["\t".join(cols)] + ["\t".join(str(r[c]) for c in cols) for r in data]
            text = "\n".join(lines)
        else:
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=cols)
            w.writeheader()
            w.writerows(data)
            text = buf.getvalue()

        if a.out:
            Path(a.out).write_text(text, encoding="utf-8")
            print(f"[plf_mi_roll_rule] 已输出 {len(data)} 行到 {a.out}（影子口径，不接入生产）",
                  file=sys.stderr)
        else:
            sys.stdout.write(text)
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

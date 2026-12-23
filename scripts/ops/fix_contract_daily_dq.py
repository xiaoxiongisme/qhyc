# -*- coding: utf-8 -*-
"""CL-20261223-02：l0_raw.contract_daily 年份错标与别名重复行——单列工单并修复源表。

问题实证（全量 1,874,952 行，2026-12-23）
------------------------------------------
1. 年份/月份错标 10,392 行（9 品种 / 88 合约码）：
   tqsdk 与 csv_tq_20261106 历史回填把郑商所 3 位码年份十位误写成 2
   （如 2017 年 MA2705 实为 MA1705、2025 年 FG1601 实为 FG2601），
   导致同一 symbol 跨年重复、并与规范 4 位码行同价同量冲突。
2. 别名重复 12,167 组 / 24,334 行：郑商所 5 位短码（UR701）与 6 位规范码
   （UR2701）同日成对，每组都有规范码；203 组短码 OHLCV 不一致（0 量占位/滞后价）。

分类与处置（保守、确定性、幂等）
--------------------------------
* contract_year_mismatch（删除 8,853 行）：月份非法、过期 >3 年、未来 >3 年，
  或未来 =3 年且存在同日同品种同 OHLCV/量/持仓的规范年份镜像行。
* contract_year_suspect（仅工单、保留 1,539 行）：未来 =3 年且无同价镜像，
  实测全为 SC 原油真实挂牌 3 年远月（成交 1~18 手），不删以免误伤。
* contract_alias_duplicate（删除 12,167 行）：同 (product, trade_date, norm4)
  组内 5 位短码别名（且组内存在 6 位规范码），删短码保留规范码。

所有待删行先原样落入 l0_raw.contract_daily_dq_quarantine 隔离表，
三类均单列写入追加型工单表 l0_raw.data_quality_flag，再删源表行，可回滚。

用法
----
    python scripts/ops/fix_contract_daily_dq.py --dry-run   # 只统计（默认）
    python scripts/ops/fix_contract_daily_dq.py --ticket    # 只写工单，不改源表
    python scripts/ops/fix_contract_daily_dq.py --apply     # 工单 + 隔离 + 删除（事务）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pgconn import add_conn_args, conn_from_args  # noqa: E402

TABLE = "l0_raw.contract_daily"
FLAG_TABLE = "l0_raw.data_quality_flag"
QUARANTINE = "l0_raw.contract_daily_dq_quarantine"
R_YEAR = "contract_year_mismatch"
R_SUSPECT = "contract_year_suspect"
R_ALIAS = "contract_alias_duplicate"
EXPIRED_SAFE_GAP = 3
FUTURE_SAFE_GAP = 3
NUM_SUFFIX = re.compile(r"(\d{3,4})$")
EXCLUDE_SUFFIX = re.compile(r"(888|9998|9999)$")


def norm4(symbol: str, td: date) -> str | None:
    """郑商所 3 位码按交易日十位补年份（201x/202x），4 位码原样保留。"""
    if not isinstance(symbol, str):
        return None
    m = NUM_SUFFIX.search(symbol)
    if not m or EXCLUDE_SUFFIX.search(symbol):
        return None
    digits = m.group(1)
    if len(digits) == 3:
        digits = str((td.year // 10) % 10) + digits
    return symbol[:m.start()] + digits


def scan(cur) -> tuple[dict, list[tuple], list[tuple]]:
    """一次服务端游标扫描，返回 (统计, 工单行, 待删原始行)。"""
    cur.execute(f"""
        SELECT symbol, product, exchange, trade_date, open, high, low, close, settle,
               volume, oi, src, version
        FROM {TABLE}
    """)
    by_px: dict[tuple, list[dict]] = defaultdict(list)
    by_norm: dict[tuple, list[dict]] = defaultdict(list)
    rows: list[dict] = []
    total = 0

    for symbol, product, exchange, td, o, h, l, c, s, vol, oi, src, ver in cur:
        total += 1
        norm = norm4(symbol, td)
        if not norm:
            continue
        yy = int(norm[-4:-2]) + 2000
        mm = int(norm[-2:])
        bad = not (1 <= mm <= 12) or yy > td.year + 2 or yy < td.year - EXPIRED_SAFE_GAP
        d = {
            "symbol": symbol, "product": product, "exchange": exchange, "trade_date": td,
            "open": o, "high": h, "low": l, "close": c, "settle": s,
            "volume": vol, "oi": oi, "src": src, "version": ver,
            "norm": norm, "yy": yy, "mm": mm, "bad": bad,
        }
        rows.append(d)
        px_key = (product, td, o, h, l, c, vol, oi)
        by_px[px_key].append(d)
        by_norm[(product, td, norm)].append(d)

    tickets: dict[tuple, tuple] = {}
    deletions: list[tuple] = []
    stats = Counter()

    def add_ticket(d: dict, reason: str, action: str, evidence: str) -> None:
        key = (TABLE, d["symbol"], d["trade_date"], reason)
        detail = json.dumps({
            "norm4": d["norm"], "close": str(d["close"]), "volume": d["volume"],
            "oi": d["oi"], "src": d["src"], "version": d["version"],
            "action": action, "evidence": evidence, "change_id": "CL-20261223-02",
        }, ensure_ascii=False, sort_keys=True)
        tickets[key] = (TABLE, d["symbol"], d["trade_date"], reason, detail)

    def quarantine_row(d: dict, reason: str) -> tuple:
        """与 QUARANTINE 列顺序一致；symbol/trade_date/version 同时作源表删除主键。"""
        return (d["symbol"], d["product"], d["exchange"], d["trade_date"],
                d["open"], d["high"], d["low"], d["close"], d["settle"],
                d["volume"], d["oi"], d["src"], d["version"], reason)

    for d in rows:
        if not d["bad"]:
            continue
        px_key = (d["product"], d["trade_date"], d["open"], d["high"],
                  d["low"], d["close"], d["volume"], d["oi"])
        has_good_mirror = any(not x["bad"] for x in by_px[px_key])
        gap = d["yy"] - d["trade_date"].year
        strong = (
            not (1 <= d["mm"] <= 12)
            or d["yy"] < d["trade_date"].year - EXPIRED_SAFE_GAP
            or d["yy"] > d["trade_date"].year + FUTURE_SAFE_GAP
            or (gap == 3 and has_good_mirror)
        )
        if strong:
            reason = R_YEAR
            action = "quarantine_and_delete"
            ev = f"yy={d['yy']} mm={d['mm']} td={d['trade_date']} gap={gap} good_mirror={has_good_mirror}"
            stats["year_mismatch"] += 1
            deletions.append(quarantine_row(d, reason))
        else:
            reason = R_SUSPECT
            action = "keep_for_review"
            ev = f"future_gap={gap} no_good_px_mirror (real far-month listing)"
            stats["year_suspect"] += 1
        add_ticket(d, reason, action, ev)

    for key, group in by_norm.items():
        good = [x for x in group if not x["bad"]]
        short = [x for x in group if not x["bad"] and len(x["symbol"]) == 5]
        full = [x for x in good if len(x["symbol"]) == 6]
        if short and full:
            for d in short:
                stats["alias_duplicate"] += 1
                add_ticket(d, R_ALIAS, "quarantine_and_delete",
                           f"norm4={d['norm']} 5-digit alias of 6-digit {full[0]['symbol']}")
                deletions.append(quarantine_row(d, R_ALIAS))

    stats["total_rows"] = total
    stats["parsed_rows"] = len(rows)
    stats["ticket_rows"] = len(tickets)
    stats["delete_rows"] = len(deletions)
    return dict(stats), list(tickets.values()), deletions


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库（默认）")
    ap.add_argument("--ticket", action="store_true", help="只写 data_quality_flag 工单")
    ap.add_argument("--apply", action="store_true", help="工单 + 隔离 + 删除源表脏行（事务）")
    add_conn_args(ap)
    a = ap.parse_args()
    do_ticket = a.ticket or a.apply
    do_apply = a.apply

    conn = psycopg2.connect(**conn_from_args(a))
    conn.autocommit = False
    cur = conn.cursor()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(2026122302)")
        stats, tickets, deletions = scan(cur)
        print(f"[cd_dq] {dict(stats)} ticket={do_ticket} apply={do_apply}")
        if do_ticket and tickets:
            execute_values(cur, f"""
                INSERT INTO {FLAG_TABLE} (table_name, symbol, trade_date, reason, detail)
                VALUES %s
                ON CONFLICT (table_name, symbol, trade_date, reason) DO NOTHING
            """, tickets, page_size=2000)
        if do_apply and deletions:
            execute_values(cur, f"""
                INSERT INTO {QUARANTINE}
                    (symbol, product, exchange, trade_date, open, high, low, close, settle,
                     volume, oi, src, version, reason)
                VALUES %s
            """, deletions, page_size=2000)
            execute_values(cur, f"""
                DELETE FROM {TABLE} AS d
                USING (VALUES %s) AS t(sym, td, ver)
                WHERE d.symbol = t.sym
                  AND d.trade_date = t.td::date
                  AND d.version = t.ver
            """, [(x[0], x[3], x[12]) for x in deletions], page_size=2000)
        if do_ticket or do_apply:
            conn.commit()
            print(f"[cd_dq] 已提交：工单 {len(tickets)} 条、隔离并删除 {len(deletions)} 行")
        else:
            conn.rollback()
            print("[cd_dq] dry-run 未写库")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

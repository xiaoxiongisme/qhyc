#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 5 批细项 6：真实净值 / 持仓 CSV 导入独立影子表 `ledger_*_shadow`（绝不写实盘表）。

安全边界（硬约束，测试 AST 强制）：
  * 只允许写两张影子表：``public.ledger_account_equity_shadow``、``public.ledger_position_shadow``；
  * 绝不触碰 ``account_equity``、``portfolio_equity``、``execution_position``、``cfg_feature_switch``；
  * 所有 CSV 行先在 Python 侧全量解析校验，任何一行非法即整文件失败回滚（原子性）；
  * 持仓 CSV 按 ``(account, channel, trade_date)`` 视为收盘全量快照整组替换，空文件拒绝导入防误清空。

用法（容器内）
--------------
  # 券商权益 CSV（支持 UTF-8 BOM、中文表头、千分位逗号、YYYY-MM-DD / YYYY/MM/DD / YYYYMMDD）
  python scripts/ops/import_ledger_shadow.py --equity-csv /path/equity.csv --dry-run
  python scripts/ops/import_ledger_shadow.py --equity-csv /path/equity.csv

  # 券商持仓 CSV（列：account,trade_date,symbol,lots,direction[,avg_price,channel]；direction 支持 多/空/LONG/SHORT）
  python scripts/ops/import_ledger_shadow.py --position-csv /path/pos.csv

  # 手工录入一行当日权益
  python scripts/ops/import_ledger_shadow.py --manual-equity --account 创元5 --trade-date 2026-12-26 \
      --equity 512345.67 --available 300000 --margin-used 200000
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text

_TABLE_EQUITY = "public.ledger_account_equity_shadow"
_TABLE_POSITION = "public.ledger_position_shadow"
CHANNELS = ("BROKER", "SIM")

_ALIASES: dict[str, set[str]] = {
    "account": {"account", "账户", "资金账号", "客户号", "客户编号", "交易账号"},
    "trade_date": {"trade_date", "日期", "交易日期", "结算日期"},
    "equity": {"equity", "权益", "动态权益", "客户权益", "期末权益", "账户权益", "期末结存"},
    "available": {"available", "可用资金", "可用", "期末可用"},
    "margin_used": {"margin_used", "margin", "保证金", "保证金占用", "占用保证金"},
    "channel": {"channel", "渠道"},
    "symbol": {"symbol", "合约", "合约代码", "合约编码"},
    "lots": {"lots", "手数", "持仓手数", "持仓量"},
    "direction": {"direction", "方向", "多空", "持仓方向"},
    "avg_price": {"avg_price", "开仓均价", "持仓均价", "均价"},
}


def _norm_header(h: str) -> str:
    h = (h or "").strip().lower()
    h = re.sub(r"[（(].*?[)）]", "", h)  # 去掉表头单位，如「动态权益(元)」
    return h.replace(" ", "").strip()


def _resolve_columns(fieldnames: list[str] | None, required: list[str], optional: list[str]) -> dict[str, str]:
    if not fieldnames:
        raise ValueError("CSV 缺少表头行")
    norm_map = {_norm_header(h): h for h in fieldnames}
    out: dict[str, str] = {}
    for key in required + optional:
        hit = next((norm_map[_norm_header(a)] for a in _ALIASES[key]
                    if _norm_header(a) in norm_map), None)
        if hit is not None:
            out[key] = hit
    missing = [k for k in required if k not in out]
    if missing:
        raise ValueError(f"CSV 缺少必填列 {missing}；支持表头别名示例：{required}")
    return out


def parse_trade_date(raw: str, *, today: date | None = None) -> date:
    s = (raw or "").strip()
    if not s:
        raise ValueError("trade_date 为空")
    parsed = None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            parsed = datetime.strptime(s, fmt).date()
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError(f"无法解析交易日期: {raw!r}（支持 YYYY-MM-DD / YYYY/MM/DD / YYYYMMDD）")
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if parsed > today:
        raise ValueError(f"交易日期 {parsed} 晚于今天 {today}（拒绝未来日期净值）")
    return parsed


def parse_decimal(raw: str | None, field: str, *, positive: bool = False,
                  nonnegative: bool = False, integer: bool = False) -> Decimal:
    s = (raw or "").strip().replace(",", "").replace("¥", "")
    if not s:
        raise ValueError(f"{field} 为空")
    try:
        v = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"{field} 非合法数字: {raw!r}") from exc
    if not v.is_finite():
        raise ValueError(f"{field} 不能是 NaN 或 Inf: {raw!r}")
    if integer and v != v.to_integral_value():
        raise ValueError(f"{field} 必须为整数手数: {raw!r}")
    if positive and v <= 0:
        raise ValueError(f"{field} 必须 > 0（总权益含本金，不能为 0 或负值）: {raw!r}")
    if nonnegative and v < 0:
        raise ValueError(f"{field} 不能为负: {raw!r}")
    return int(v) if integer else v


def parse_direction(raw: str) -> str:
    s = (raw or "").strip().upper()
    if s in ("LONG", "多", "多头"):
        return "LONG"
    if s in ("SHORT", "空", "空头"):
        return "SHORT"
    raise ValueError(f"持仓方向必须为 LONG/SHORT/多/空（拒绝含糊的「买/卖」）: {raw!r}")


def parse_channel(raw: str | None, default_channel: str) -> str:
    s = (raw or "").strip().upper() or default_channel.upper()
    if s not in CHANNELS:
        raise ValueError(f"channel 只能是 BROKER 或 SIM: {s!r}")
    return s


def _clean_account(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        raise ValueError("account 为空")
    return s


def _is_summary_account(raw: str) -> bool:
    return (raw or "").strip() in ("合计", "总计", "汇总", "TOTAL", "Total", "total")


def parse_equity_csv(text_csv: str, *, default_channel: str = "BROKER",
                     source: str | None = None, today: date | None = None) -> dict:
    f = io.StringIO(text_csv.lstrip("\ufeff"))
    reader = csv.DictReader(f)
    cols = _resolve_columns(
        reader.fieldnames, ["account", "trade_date", "equity"],
        ["available", "margin_used", "channel"])
    rows: list[dict] = []
    seen: dict[tuple, Decimal] = {}
    summary_skipped = 0
    default_src = (source or "manual_csv").strip()
    for lineno, rec in enumerate(reader, start=2):
        raw_acc = rec.get(cols["account"], "") or ""
        if all(not (v or "").strip() for v in rec.values()):
            continue
        if _is_summary_account(raw_acc):
            summary_skipped += 1
            continue
        try:
            acc = _clean_account(raw_acc)
            td = parse_trade_date(rec.get(cols["trade_date"], ""), today=today)
            ch = parse_channel(rec.get(cols["channel"], "") if "channel" in cols else "",
                               default_channel)
            eq = parse_decimal(rec.get(cols["equity"], ""), "equity", positive=True)
            avail = (parse_decimal(rec.get(cols["available"], ""), "available")
                     if "available" in cols and (rec.get(cols["available"], "") or "").strip()
                     else None)
            mu = (parse_decimal(rec.get(cols["margin_used"], ""), "margin_used", nonnegative=True)
                  if "margin_used" in cols and (rec.get(cols["margin_used"], "") or "").strip()
                  else None)
        except ValueError as exc:
            raise ValueError(f"第 {lineno} 行校验失败：{exc}") from exc
        key = (acc, ch, td)
        if key in seen and seen[key] != eq:
            raise ValueError(f"第 {lineno} 行与同文件前序记录同日权益冲突: {key} {seen[key]} vs {eq}")
        seen[key] = eq
        rows.append({"account": acc, "channel": ch, "trade_date": td, "equity": eq,
                     "available": avail, "margin_used": mu, "source": default_src})
    if not rows:
        raise ValueError("权益 CSV 无有效数据行（拒绝空导入）")
    return {"rows": rows, "summary_rows_skipped": summary_skipped}


def parse_position_csv(text_csv: str, *, default_channel: str = "BROKER",
                       source: str | None = None, today: date | None = None) -> dict:
    f = io.StringIO(text_csv.lstrip("\ufeff"))
    reader = csv.DictReader(f)
    cols = _resolve_columns(
        reader.fieldnames, ["account", "trade_date", "symbol", "lots", "direction"],
        ["avg_price", "channel"])
    rows: list[dict] = []
    seen: set[tuple] = set()
    summary_skipped = 0
    default_src = (source or "manual_csv").strip()
    for lineno, rec in enumerate(reader, start=2):
        raw_acc = rec.get(cols["account"], "") or ""
        if all(not (v or "").strip() for v in rec.values()):
            continue
        if _is_summary_account(raw_acc):
            summary_skipped += 1
            continue
        try:
            acc = _clean_account(raw_acc)
            td = parse_trade_date(rec.get(cols["trade_date"], ""), today=today)
            ch = parse_channel(rec.get(cols["channel"], "") if "channel" in cols else "",
                               default_channel)
            sym = (rec.get(cols["symbol"], "") or "").strip().upper()
            if not sym:
                raise ValueError("symbol 为空")
            lots = parse_decimal(rec.get(cols["lots"], ""), "lots", nonnegative=True, integer=True)
            d = parse_direction(rec.get(cols["direction"], ""))
            ap = (parse_decimal(rec.get(cols["avg_price"], ""), "avg_price", positive=True)
                  if "avg_price" in cols and (rec.get(cols["avg_price"], "") or "").strip()
                  else None)
        except ValueError as exc:
            raise ValueError(f"第 {lineno} 行校验失败：{exc}") from exc
        key = (acc, ch, td, sym, d)
        if key in seen:
            raise ValueError(f"第 {lineno} 行持仓主键重复（同一合约同一方向多行请先在源表合并）: {key}")
        seen.add(key)
        rows.append({"account": acc, "channel": ch, "trade_date": td, "symbol": sym,
                     "direction": d, "lots": int(lots), "avg_price": ap, "source": default_src})
    if not rows:
        raise ValueError("持仓 CSV 无有效数据行（空快照导入会清空当日持仓，已拒绝以防误清）")
    return {"rows": rows, "summary_rows_skipped": summary_skipped}


def upsert_equity_rows(conn, rows: list[dict]) -> int:
    sql = text(f"""
        INSERT INTO {_TABLE_EQUITY}
            (account, channel, trade_date, equity, available, margin_used, source, note, updated_at)
        VALUES
            (:account, :channel, :trade_date, :equity, :available, :margin_used, :source, :note, now())
        ON CONFLICT (account, channel, trade_date) DO UPDATE SET
            equity = EXCLUDED.equity,
            available = EXCLUDED.available,
            margin_used = EXCLUDED.margin_used,
            source = EXCLUDED.source,
            note = EXCLUDED.note,
            updated_at = now()
    """)
    params = [dict(r, note=r.get("note")) for r in rows]
    conn.execute(sql, params)
    return len(rows)


def replace_position_snapshots(conn, rows: list[dict]) -> dict:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["account"], r["channel"], r["trade_date"])].append(r)
    del_sql = text(f"""
        DELETE FROM {_TABLE_POSITION}
        WHERE account = :account AND channel = :channel AND trade_date = :trade_date
    """)
    ins_sql = text(f"""
        INSERT INTO {_TABLE_POSITION}
            (account, channel, trade_date, symbol, direction, lots, avg_price, source)
        VALUES
            (:account, :channel, :trade_date, :symbol, :direction, :lots, :avg_price, :source)
    """)
    for key in sorted(groups):
        a, c, d = key
        conn.execute(del_sql, {"account": a, "channel": c, "trade_date": d})
        conn.execute(ins_sql, groups[key])
    return {"dates_replaced": len(groups), "rows_written": len(rows)}


def _read_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8-sig")


def _json_safe(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    raise TypeError(type(obj).__name__)


def main() -> int:
    ap = argparse.ArgumentParser(description="导入真实净值/持仓到独立影子表（不写 account_equity/portfolio_equity）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--equity-csv", help="券商权益 CSV 文件路径")
    g.add_argument("--position-csv", help="券商持仓 CSV 文件路径（按日全量快照）")
    g.add_argument("--manual-equity", action="store_true", help="手工录入一行权益")
    ap.add_argument("--default-channel", default="BROKER", choices=CHANNELS,
                    help="CSV 未带 channel 列时的默认通道（实盘结算单默认 BROKER）")
    ap.add_argument("--source", default="", help="来源标识（留证），默认 broker_csv:<文件名> 或 manual_entry")
    ap.add_argument("--dry-run", action="store_true", help="完整解析校验并演练写库，最后 ROLLBACK 不落库")
    # 手工模式参数
    ap.add_argument("--account", default="")
    ap.add_argument("--trade-date", default="")
    ap.add_argument("--equity", default="")
    ap.add_argument("--available", default="")
    ap.add_argument("--margin-used", default="")
    ap.add_argument("--note", default="")
    args = ap.parse_args()

    src_name = Path(args.equity_csv or args.position_csv).name if (args.equity_csv or args.position_csv) else ""
    source = args.source or (f"broker_csv:{src_name}" if src_name else "manual_entry")

    try:
        if args.equity_csv:
            parsed = parse_equity_csv(_read_text(args.equity_csv),
                                      default_channel=args.default_channel, source=source)
            mode = "equity_csv"
        elif args.position_csv:
            parsed = parse_position_csv(_read_text(args.position_csv),
                                        default_channel=args.default_channel, source=source)
            mode = "position_csv"
        else:
            rows = [{
                "account": _clean_account(args.account),
                "channel": parse_channel(None, args.default_channel),
                "trade_date": parse_trade_date(args.trade_date),
                "equity": parse_decimal(args.equity, "equity", positive=True),
                "available": parse_decimal(args.available, "available") if args.available else None,
                "margin_used": parse_decimal(args.margin_used, "margin_used", nonnegative=True) if args.margin_used else None,
                "source": source, "note": args.note or None,
            }]
            parsed = {"rows": rows, "summary_rows_skipped": 0}
            mode = "manual_equity"
    except (ValueError, OSError) as exc:
        print(f"导入拒绝（未写库）：{exc}", file=sys.stderr)
        return 2

    from app.core.db import get_engine
    eng = get_engine()
    with eng.connect() as conn:
        trans = conn.begin()
        try:
            if mode in ("equity_csv", "manual_equity"):
                n = upsert_equity_rows(conn, parsed["rows"])
                stat = {"mode": mode, "rows_upserted": n}
            else:
                stat = {"mode": mode, **replace_position_snapshots(conn, parsed["rows"])}
            stat["summary_rows_skipped"] = parsed["summary_rows_skipped"]
            if args.dry_run:
                trans.rollback()
                stat["dry_run"] = True
            else:
                trans.commit()
                stat["dry_run"] = False
        except Exception:
            if trans.is_active:
                trans.rollback()
            raise
    import json
    print(json.dumps({**stat, "ok": True}, ensure_ascii=False, default=_json_safe))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""S2 双轨归因（CL-20261226-07）：覆盖后续所有已收盘计划的 T+1 自动归因。

职责
----
读取 ``ops.s2_dual_track_recon`` 的三口径对账结果，把 ``MISSING_FILL`` 拆成
「订单回报缺失」与「bar 缺失」等具体原因，把 ``WARN/ALERT`` 归因到
「signal_close 代理价偏离 / next_open 跳空滑点」，旁路落
``ops.s2_dual_attribution``，不反写 ``public.*`` 交易主表，也不改动
``ops.s2_dual_track_recon`` 的 ``recon_status`` 与三口径 PnL。

与 ``scripts/ops/s2_dual_track_recon.py`` 同一 T+1 作业
（``cron_s2_dual_track_recon`` 每日 09:40）内调用，因此后续所有计划均自动归因。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

SH = ZoneInfo("Asia/Shanghai")
_SIG_RE = re.compile(r"^5M-S2:([A-Z0-9]+):(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")

_ORDER_SQL = text(
    "SELECT id, status, channel, filled_lots, avg_fill_price, price, fee, "
    "       fee_source, last_error, retry_count "
    "FROM public.execution_order WHERE id = :id"
)
_PLAN_SQL = text(
    "SELECT open_order_id, close_order_id FROM public.five_min_exit_plan "
    "WHERE id = :pid"
)
_BAR_SQL = text(
    "SELECT open, close FROM l1_mkt.bar_5m "
    "WHERE symbol = :symbol AND bucket = :bucket"
)
_UPSERT_SQL = text(
    "INSERT INTO ops.s2_dual_attribution "
    " (plan_id, recon_status, missing_reason, attribution_code, "
    "  entry_order_status, exit_order_status, entry_fee_source, "
    "  exit_fee_source, evidence) "
    "VALUES (:plan_id, :recon_status, :missing_reason, :attribution_code, "
    "        :entry_order_status, :exit_order_status, :entry_fee_source, "
    "        :exit_fee_source, CAST(:evidence AS jsonb)) "
    "ON CONFLICT (plan_id) DO UPDATE SET "
    " recon_status = EXCLUDED.recon_status, "
    " missing_reason = EXCLUDED.missing_reason, "
    " attribution_code = EXCLUDED.attribution_code, "
    " entry_order_status = EXCLUDED.entry_order_status, "
    " exit_order_status = EXCLUDED.exit_order_status, "
    " entry_fee_source = EXCLUDED.entry_fee_source, "
    " exit_fee_source = EXCLUDED.exit_fee_source, "
    " evidence = EXCLUDED.evidence, attributed_at = now()"
)
_SET_MISSING_SQL = text(
    "UPDATE ops.s2_dual_track_recon SET missing_reason = :missing_reason "
    "WHERE plan_id = :plan_id"
)


def _bucket(ts: datetime) -> datetime:
    return ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)


def _signal_dt(signal_id: str | None) -> datetime | None:
    m = _SIG_RE.match(signal_id or "")
    if not m:
        return None
    return datetime.strptime(m.group(2), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SH)


def _order(session: Session, oid) -> dict | None:
    if oid is None:
        return None
    row = session.execute(_ORDER_SQL, {"id": oid}).first()
    return dict(row._mapping) if row else None


def _bar(session: Session, symbol: str, bucket: datetime | None) -> bool:
    if not symbol or bucket is None:
        return False
    return session.execute(
        _BAR_SQL, {"symbol": symbol, "bucket": bucket}
    ).first() is not None


def attribute_plan(session: Session, rec: dict) -> dict:
    """为单条对账记录生成归因证据。"""
    pid = rec["plan_id"]
    status = rec["recon_status"]
    plan = session.execute(_PLAN_SQL, {"pid": pid}).first()
    oid, cid = (plan[0], plan[1]) if plan else (None, None)
    o, c = _order(session, oid), _order(session, cid)

    sdt = _signal_dt(rec.get("signal_id"))
    closed_at = rec.get("closed_at")
    ex_dt = closed_at.astimezone(SH) if closed_at else None
    sig_b = _bucket(sdt) if sdt else None
    ex_b = _bucket(ex_dt) if ex_dt else None
    sym = rec.get("symbol_continuous") or ""
    bars = {
        "signal_bar": _bar(session, sym, sig_b),
        "signal_next_bar": _bar(session, sym, sig_b + timedelta(minutes=5)) if sig_b else False,
        "exit_bar": _bar(session, sym, ex_b),
        "exit_next_bar": _bar(session, sym, ex_b + timedelta(minutes=5)) if ex_b else False,
    }

    missing: list[str] = []
    if o is None:
        missing.append("ORDER_OPEN_MISSING")
    if c is None:
        missing.append("ORDER_CLOSE_MISSING")
    if not (rec.get("entry_signal_close_px") is not None
            and rec.get("exit_signal_close_px") is not None):
        missing.append("BAR_SIGNAL_OR_EXIT_MISSING")
    if rec.get("entry_next_open_px") is None:
        missing.append("BAR_NEXT_OPEN_MISSING")
    if rec.get("exit_next_open_px") is None:
        missing.append("BAR_EXIT_NEXT_OPEN_MISSING")
    if not rec.get("r_unit") or not rec.get("multiplier"):
        missing.append("R_UNIT_OR_MULT_MISSING")

    missing_reason = None
    if status == "MISSING_FILL":
        missing_reason = (
            "+".join(missing) if len(missing) > 1
            else (missing[0] if missing else "UNCLASSIFIED_MISSING")
        )
        code = missing_reason
    elif status == "MATCH":
        code = "CALIBER_ALIGNED"
    else:
        d_sc = abs(float(rec.get("diff_live_vs_signal_close") or 0))
        d_no = abs(float(rec.get("diff_live_vs_next_open") or 0))
        code = ("PROXY_SIGNAL_CLOSE_GAP" if d_sc >= d_no
                else "NEXT_OPEN_GAP_OR_SLIPPAGE")

    evidence = {
        "open_order_id": oid, "close_order_id": cid,
        "open_order": {k: str(o[k]) if o[k] is not None else None
                       for k in ("status", "channel", "filled_lots",
                                 "avg_fill_price", "price", "fee",
                                 "fee_source", "last_error", "retry_count")} if o else None,
        "close_order": {k: str(c[k]) if c[k] is not None else None
                        for k in ("status", "channel", "filled_lots",
                                  "avg_fill_price", "price", "fee",
                                  "fee_source", "last_error", "retry_count")} if c else None,
        "bars": bars,
        "max_dev_r": rec.get("max_dev_r"),
        "diff_live_vs_signal_close": rec.get("diff_live_vs_signal_close"),
        "diff_live_vs_next_open": rec.get("diff_live_vs_next_open"),
        "is_baseline": rec.get("is_baseline"),
    }
    out = {
        "plan_id": pid,
        "recon_status": status,
        "missing_reason": missing_reason,
        "attribution_code": code,
        "entry_order_status": (o or {}).get("status"),
        "exit_order_status": (c or {}).get("status"),
        "entry_fee_source": (o or {}).get("fee_source"),
        "exit_fee_source": (c or {}).get("fee_source"),
        "evidence": json.dumps(evidence, ensure_ascii=False, default=str),
    }
    session.execute(_UPSERT_SQL, out)
    session.execute(
        _SET_MISSING_SQL, {"missing_reason": missing_reason, "plan_id": pid}
    )
    return out


def attribute_plans(
    session: Session, plan_ids: list[int] | None = None
) -> dict:
    """T+1 覆盖归因：默认处理全部尚未归因的对账记录，也可指定 plan_id 列表。"""
    if plan_ids is not None:
        if not plan_ids:
            return {"n": 0, "by_code": {}}
        ids = ",".join(str(int(x)) for x in plan_ids)
        rows = session.execute(text(
            "SELECT * FROM ops.s2_dual_track_recon WHERE plan_id IN (" + ids + ") "
            "ORDER BY plan_id"
        )).all()
    else:
        rows = session.execute(text(
            "SELECT r.* FROM ops.s2_dual_track_recon r "
            "LEFT JOIN ops.s2_dual_attribution a ON a.plan_id = r.plan_id "
            "WHERE a.plan_id IS NULL ORDER BY r.plan_id"
        )).all()
    by_code: dict[str, int] = {}
    for row in rows:
        rec = dict(row._mapping)
        out = attribute_plan(session, rec)
        by_code[out["attribution_code"]] = by_code.get(out["attribution_code"], 0) + 1
    return {"n": len(rows), "by_code": by_code}


__all__ = ["attribute_plan", "attribute_plans"]

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""S2 实盘-回测双轨口径对账（CL-20261226-01）。

为什么需要
----------
``app/research/s2_manual_portfolio.py`` 模块头明示：实盘代理成交价
``signal_close``（信号 bar 收盘价）与回测默认 ``next_open``（下一根 5m 开盘价）
不同，是**已知且必须披露**的口径差异（CL-20261206-14）。此前只有研究侧文档
声明，没有 T+1 自动对账的机器证据。

本脚本建立旁路影子对账（参照 ``ops.model_shadow_pred`` 范式）：
* 三口径分列，绝不混写：``live_fill``（execution_order 真实/模拟成交）、
  ``signal_close``、``next_open``；
* 仅写 ``ops.s2_dual_track_recon`` 旁路表，**绝不反写 public.* 交易表**；
* 三口径共用同一 lots / multiplier / 成本，保证偏离只来自成交价口径；
* 事前锁定阈值：单笔偏离 >= ``--warn-r``(0.5R) 记 WARN，>= ``--alert-r``(1.0R)
  记 ALERT；不触策略参数、不下单；
* 默认只处理近 ``--lookback-days``(2) 天且尚未对账的已收盘计划（T+1 语义）；
  历史回放必须显式 ``--all --baseline``，并标 ``is_baseline=true``，不计入切换门槛。

用法
----
    python scripts/ops/s2_dual_track_recon.py --dry-run          # 只读回放，不写库
    python scripts/ops/s2_dual_track_recon.py --all --baseline --dry-run
    python scripts/ops/s2_dual_track_recon.py                    # T+1 增量对账
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
from app.core.db import session_scope  # noqa: E402

SH = ZoneInfo("Asia/Shanghai")
_SIG_RE = re.compile(r"^5M-S2:([A-Z0-9]+):(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _num(v) -> float | None:
    return None if v is None else float(v)


def _bucket(ts: datetime) -> datetime:
    """向下对齐到 5m 终点标签（无秒微秒）。"""
    return ts.replace(minute=(ts.minute // 5) * 5, second=0, microsecond=0)


def _bar_px(session, symbol: str, bucket: datetime) -> tuple[float | None, float | None]:
    row = session.execute(text(
        "SELECT open, close FROM l1_mkt.bar_5m "
        "WHERE symbol = :symbol AND bucket = :bucket"),
        {"symbol": symbol, "bucket": bucket}).first()
    return (_num(row[0]), _num(row[1])) if row else (None, None)


def _pnl(entry, exit_, sign: int, lots: int, mult: float, fee: float) -> float | None:
    if entry is None or exit_ is None or mult is None:
        return None
    return (exit_ - entry) * sign * lots * mult - fee


def _signal_dt(signal_id: str) -> datetime | None:
    m = _SIG_RE.match(signal_id or "")
    if not m:
        return None
    return datetime.strptime(m.group(2), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SH)


def reconcile(session, *, lookback_days: int, all_plans: bool, baseline: bool,
              dry_run: bool, warn_r: float, alert_r: float) -> dict:
    where = ["p.status = 'CLOSED'"]
    params: dict = {}
    if not all_plans:
        where.append("p.closed_at >= now() - make_interval(days => :days)")
        params["days"] = lookback_days
    if not baseline:
        where.append("NOT EXISTS (SELECT 1 FROM ops.s2_dual_track_recon r "
                     "WHERE r.plan_id = p.id)")
    sql = f"""
        SELECT p.id, p.signal_id, p.symbol_continuous, p.real_symbol, p.direction,
               p.lots, p.open_order_id, p.close_order_id, p.r_unit, p.closed_at
        FROM public.five_min_exit_plan p
        WHERE {' AND '.join(where)}
        ORDER BY p.id
    """
    plans = session.execute(text(sql), params).all()
    out: list[dict] = []
    for p in plans:
        (plan_id, signal_id, sym, real, direction, lots,
         oid, cid, r_unit, closed_at) = p
        o = session.execute(text(
            "SELECT avg_fill_price, price, fee, multiplier FROM public.execution_order "
            "WHERE id = :id"), {"id": oid}).first() if oid else None
        c = session.execute(text(
            "SELECT avg_fill_price, price, fee, multiplier FROM public.execution_order "
            "WHERE id = :id"), {"id": cid}).first() if cid else None
        base_rec = {
            "plan_id": plan_id, "signal_id": signal_id,
            "symbol_continuous": sym, "real_symbol": real,
            "direction": direction, "lots": lots, "multiplier": None,
            "r_unit": float(r_unit or 0), "entry_bar_ts": _signal_dt(signal_id),
            "closed_at": closed_at,
            "entry_live_px": None, "exit_live_px": None, "live_fee": None,
            "live_pnl": None, "entry_signal_close_px": None,
            "exit_signal_close_px": None, "signal_close_pnl": None,
            "entry_next_open_px": None, "exit_next_open_px": None,
            "next_open_pnl": None, "diff_live_vs_signal_close": None,
            "diff_live_vs_next_open": None, "max_dev_r": None,
            "recon_status": "MISSING_FILL", "caliber_disclosed": True,
            "is_baseline": baseline,
            "note": ("open/close execution_order 缺失；三口径不可对账"
                     + ("（baseline 回放）" if baseline else "")),
        }
        if not o or not c:
            out.append(base_rec)
            continue
        entry_live = _num(o[0]) if o[0] is not None else _num(o[1])
        exit_live = _num(c[0]) if c[0] is not None else _num(c[1])
        fee = float(o[2] or 0) + float(c[2] or 0)
        mult_row = session.execute(text(
            "SELECT multiplier FROM l3_ref.dim_variety WHERE variety_code = :v"),
            {"v": sym[:-3] if sym.endswith("888") else sym}).first()
        mult = float(mult_row[0]) if mult_row and mult_row[0] else float(o[3] or c[3] or 0)
        sign = 1 if direction == "LONG" else -1

        sdt = _signal_dt(signal_id)
        exit_dt = closed_at.astimezone(SH) if closed_at else None
        entry_sc = exit_sc = entry_no = exit_no = None
        if sdt and exit_dt:
            sig_b = _bucket(sdt)
            ex_b = _bucket(exit_dt)
            entry_sc, _ = _bar_px(session, sym, sig_b)
            _, exit_sc = _bar_px(session, sym, ex_b)
            entry_no, _ = _bar_px(session, sym, sig_b + timedelta(minutes=5))
            exit_no, _ = _bar_px(session, sym, ex_b + timedelta(minutes=5))

        p_live = _pnl(entry_live, exit_live, sign, lots, mult, fee)
        p_sc = _pnl(entry_sc, exit_sc, sign, lots, mult, fee)
        p_no = _pnl(entry_no, exit_no, sign, lots, mult, fee)
        denom = float(r_unit or 0) * lots * mult
        d_sc = (p_live - p_sc) if (p_live is not None and p_sc is not None) else None
        d_no = (p_live - p_no) if (p_live is not None and p_no is not None) else None
        devs = [abs(x) / denom for x in (d_sc, d_no) if x is not None and denom > 0]
        max_dev_r = max(devs) if devs else None
        if p_live is None or p_sc is None or p_no is None:
            status = "MISSING_FILL"
        elif max_dev_r is not None and max_dev_r >= alert_r:
            status = "ALERT"
        elif max_dev_r is not None and max_dev_r >= warn_r:
            status = "WARN"
        else:
            status = "MATCH"

        rec = {
            "plan_id": plan_id, "signal_id": signal_id,
            "symbol_continuous": sym, "real_symbol": real,
            "direction": direction, "lots": lots, "multiplier": mult,
            "r_unit": float(r_unit or 0), "entry_bar_ts": sdt, "closed_at": closed_at,
            "entry_live_px": entry_live, "exit_live_px": exit_live,
            "live_fee": fee, "live_pnl": p_live,
            "entry_signal_close_px": entry_sc, "exit_signal_close_px": exit_sc,
            "signal_close_pnl": p_sc,
            "entry_next_open_px": entry_no, "exit_next_open_px": exit_no,
            "next_open_pnl": p_no,
            "diff_live_vs_signal_close": d_sc, "diff_live_vs_next_open": d_no,
            "max_dev_r": max_dev_r, "recon_status": status,
            "caliber_disclosed": True, "is_baseline": baseline,
            "note": ("baseline 历史口径回放，不计入切换门槛" if baseline else
                     "live_fill / signal_close / next_open 三口径分列；成本同取真实腿"),
        }
        out.append(rec)

    if not dry_run and out:
        cols = list(out[0].keys())
        placeholders = ", ".join(f":{c}" for c in cols)
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != "plan_id")
        session.execute(text(
            "INSERT INTO ops.s2_dual_track_recon (" + ", ".join(cols) + ") "
            "VALUES (" + placeholders + ") "
            "ON CONFLICT (plan_id) DO UPDATE SET " + updates), out)

    # CL-20261226-07：与对账同一 T+1 作业内自动归因，覆盖后续所有已收盘计划；
    # 同时补齐历史尚未归因的记录，dry_run 不写归因旁路表。
    attribution: dict = {"n": 0, "by_code": {}}
    if not dry_run:
        from app.ops.s2_dual_attribution import attribute_plans

        attribution = attribute_plans(session, [r["plan_id"] for r in out])
        backlog = attribute_plans(session)
        attribution["n"] += backlog["n"]
        for k, v in backlog["by_code"].items():
            attribution["by_code"][k] = attribution["by_code"].get(k, 0) + v

    by_status: dict[str, int] = {}
    for r in out:
        by_status[r["recon_status"]] = by_status.get(r["recon_status"], 0) + 1
    summary = {
        "n_plans": len(out), "by_status": by_status,
        "attribution": attribution,
        "dry_run": dry_run, "baseline": baseline,
        "thresholds_r": {"warn": warn_r, "alert": alert_r},
        "sum_live_pnl": round(sum(r.get("live_pnl") or 0 for r in out), 2),
        "sum_signal_close_pnl": round(sum(r.get("signal_close_pnl") or 0 for r in out), 2),
        "sum_next_open_pnl": round(sum(r.get("next_open_pnl") or 0 for r in out), 2),
        "records": out,
    }
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", action="store_true", help="全量回放（需配合 --baseline）")
    ap.add_argument("--baseline", action="store_true", help="标记历史回填，不计入切换门槛")
    ap.add_argument("--lookback-days", type=int, default=2)
    ap.add_argument("--warn-r", type=float, default=0.5)
    ap.add_argument("--alert-r", type=float, default=1.0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    with session_scope() as s:
        res = reconcile(s, lookback_days=a.lookback_days, all_plans=a.all,
                        baseline=a.baseline, dry_run=a.dry_run,
                        warn_r=a.warn_r, alert_r=a.alert_r)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

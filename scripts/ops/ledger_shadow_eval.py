#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 5 批细项 6：`ledger_*_shadow` 影子净值上的 `brake_scalar` 实验组计算与旧曲线对拍（只读 DB）。

设计要点（对应「更深而非规模」影子硬判据）：
  * **实验组而非复现组**：生产 ``portfolio_brake_enabled`` 当前关闭，若直接用 `load_brake_config().enabled`
    跑 `brake_scalar` 只会得到恒 1.0（复现空转）。本脚本在内存中构造 ``BrakeConfig(enabled=True, ...)``
    评估候选刹车规则作用于真实导入净值曲线的结果；**绝不修改库内开关**。
  * **对照组**：用同一候选阈值对旧参考曲线 `portfolio_equity` 计算标量；仅在**重叠交易日非空且足够**
    时比较，重叠样本 < 20 天显式标 ``overlap_insufficient=True``，杜绝 0 分母假等价。
  * **样本门槛**：有效交易日 < `EQUITY_MIN_DAYS`（20）一律为 ``COLLECTING``，满 20 也只给
    ``SAMPLE_MET_AWAITING_USER_DECISION``，激活真实熔断永远由用户拍板。
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import date
from decimal import Decimal
from typing import Iterable

from sqlalchemy import text

from app.risk.portfolio_brake import (
    BrakeConfig,
    EQUITY_MIN_DAYS,
    brake_scalar,
    current_drawdown,
    load_brake_config,
)


def _to_date(d) -> date:
    if isinstance(d, date):
        return d
    return date.fromisoformat(str(d)[:10])


def _f(v) -> float:
    return float(v)


def compute_shadow_report(
    equity_points: Iterable[tuple],
    legacy_points: Iterable[tuple] = (),
    *,
    base_cfg: BrakeConfig | None = None,
    position_summary: dict | None = None,
    min_days: int = EQUITY_MIN_DAYS,
) -> dict:
    base = base_cfg or BrakeConfig()
    cand_cfg = BrakeConfig(enabled=True, dd_warn=base.dd_warn,
                           dd_stop=base.dd_stop, lookback=base.lookback)
    pts = sorted((_to_date(d), _f(e)) for d, e in equity_points)
    for d, e in pts:
        if not math.isfinite(e) or e <= 0:
            raise ValueError(f"影子权益曲线含非正或非有限值: {d}={e}")

    lpts = sorted((_to_date(d), _f(e)) for d, e in legacy_points)
    lmap = dict(lpts)
    lcurve = [e for _, e in lpts]

    if not pts:
        return {
            "state": "NO_DATA",
            "n_rows": 0,
            "min_days": min_days,
            "sample_ready": False,
            "shadow_scalar_now": None,
            "legacy_scalar_now": round(brake_scalar(lcurve, cand_cfg), 4) if lcurve else None,
            "activation": "NOT_ACTIVATED_SHADOW_ONLY",
        }

    curve = [e for _, e in pts]
    dd_now = current_drawdown(curve, cand_cfg.lookback)
    dd_finite = math.isfinite(dd_now)
    sc_now = brake_scalar(curve, cand_cfg)

    n_full = n_half = n_stop = 0
    first_half_idx = first_stop_idx = None
    peak = curve[0]
    max_dd = 0.0
    daily_series: list[tuple[date, float]] = []
    for i, (d, _) in enumerate(pts):
        win_start = max(0, i + 1 - cand_cfg.lookback) if cand_cfg.lookback > 0 else 0
        win = curve[win_start:i + 1]
        pk = max(win)
        cur_dd = (pk - win[-1]) / pk if pk > 0 else float("inf")
        if math.isfinite(cur_dd) and cur_dd > max_dd:
            max_dd = cur_dd
        if pk > 0:
            if cur_dd >= cand_cfg.dd_stop:
                sc = 0.0
                n_stop += 1
                if first_stop_idx is None:
                    first_stop_idx = i
            elif cur_dd >= cand_cfg.dd_warn:
                sc = 0.5
                n_half += 1
                if first_half_idx is None:
                    first_half_idx = i
            else:
                sc = 1.0
                n_full += 1
        else:
            sc = 1.0  # brake_scalar 对 peak<=0 降级返回 1.0
        daily_series.append((d, sc))

    # 与旧参考曲线在重叠交易日对拍（同样使用候选阈值实验组口径）
    by_idx = {d: daily_series[i][1] for i, (d, _) in enumerate(pts)}
    overlap_dates = sorted(d for d, _ in lpts if d in by_idx)
    # 预计算 legacy 曲线每日标量（同候选阈值）
    legacy_daily: dict[date, float] = {}
    for i, (d, _) in enumerate(lpts):
        if d in by_idx:
            win = lcurve[:i + 1]
            legacy_daily[d] = brake_scalar(win, cand_cfg)
    div_days = sum(1 for d in overlap_dates if abs(by_idx[d] - legacy_daily[d]) > 1e-9)
    n_overlap = len(overlap_dates)

    n_rows = len(pts)
    sample_ready = n_rows >= min_days and dd_finite
    if n_rows < min_days:
        state = "COLLECTING"
    elif not dd_finite:
        state = "EQUITY_CURVE_INVALID"
    else:
        state = "SAMPLE_MET_AWAITING_USER_DECISION"

    rep = {
        "state": state,
        "n_rows": n_rows,
        "min_days": min_days,
        "sample_ready": sample_ready,
        "start_date": pts[0][0].isoformat(),
        "end_date": pts[-1][0].isoformat(),
        "latest_equity": round(curve[-1], 4),
        "current_drawdown": round(dd_now, 6) if dd_finite else None,
        "dd_finite": dd_finite,
        "max_drawdown_in_window": round(max_dd, 6),
        "thresholds": {"dd_warn": cand_cfg.dd_warn, "dd_stop": cand_cfg.dd_stop, "lookback": cand_cfg.lookback},
        "shadow_scalar_now": sc_now,
        "shadow_scalar_dist": {"1.0": n_full, "0.5": n_half, "0.0": n_stop},
        "first_half_trigger_date": pts[first_half_idx][0].isoformat() if first_half_idx is not None else None,
        "first_stop_trigger_date": pts[first_stop_idx][0].isoformat() if first_stop_idx is not None else None,
        "legacy_ref": {
            "n_rows": len(lpts),
            "latest_date": lpts[-1][0].isoformat() if lpts else None,
            "legacy_scalar_now_same_thresholds": round(brake_scalar(lcurve, cand_cfg), 4) if lcurve else None,
            "overlap_days": n_overlap,
            "divergence_days": div_days,
            "overlap_insufficient": n_overlap < min_days,
        },
        "activation": "NOT_ACTIVATED_SHADOW_ONLY",
    }
    if position_summary is not None:
        pos_dates = [ _to_date(d) for d in position_summary.get("dates", []) ]
        eq_dates = {d for d, _ in pts}
        missing_eq = sorted(d.isoformat() for d in pos_dates if d not in eq_dates)
        rep["position_snapshot"] = {
            "latest_date": position_summary.get("latest_date"),
            "open_rows": position_summary.get("open_rows", 0),
            "total_lots": position_summary.get("total_lots", 0),
            "position_dates_without_equity": missing_eq[:10],
            "n_position_dates_without_equity": len(missing_eq),
        }
    return rep


def _json_default(obj):
    if isinstance(obj, (Decimal, date)):
        return str(obj)
    raise TypeError(type(obj).__name__)


def main() -> int:
    ap = argparse.ArgumentParser(description="影子净值 brake_scalar 实验组评估（只读，不改任何开关或实盘表）")
    ap.add_argument("--account", default="")
    ap.add_argument("--channel", default="BROKER", choices=["BROKER", "SIM"])
    ap.add_argument("--list-accounts", action="store_true")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    from app.core.db import get_engine
    eng = get_engine()
    with eng.connect() as c:
        if args.list_accounts:
            rows = c.execute(text("""
                SELECT account, channel, count(*), min(trade_date), max(trade_date)
                FROM public.ledger_account_equity_shadow
                GROUP BY account, channel ORDER BY 1, 2
            """)).fetchall()
            print(json.dumps([{"account": r[0], "channel": r[1], "n_rows": r[2],
                               "min_date": str(r[3]), "max_date": str(r[4])} for r in rows],
                             ensure_ascii=False))
            return 0
        if not args.account.strip():
            ap.error("--account 不能为空（或用 --list-accounts 查看已导入账户）")
        eq_rows = c.execute(text("""
            SELECT trade_date, equity FROM public.ledger_account_equity_shadow
            WHERE account = :a AND channel = :c ORDER BY trade_date
        """), {"a": args.account.strip(), "c": args.channel}).fetchall()
        legacy_rows = c.execute(text("""
            SELECT trade_date, equity FROM public.portfolio_equity
            WHERE equity IS NOT NULL ORDER BY trade_date
        """)).fetchall()
        pos_agg = c.execute(text("""
            SELECT max(trade_date),
                   count(*) FILTER (WHERE trade_date = (SELECT max(trade_date) FROM public.ledger_position_shadow
                                                     WHERE account=:a AND channel=:c)),
                   coalesce(sum(lots) FILTER (WHERE trade_date = (SELECT max(trade_date) FROM public.ledger_position_shadow
                                                                 WHERE account=:a AND channel=:c)), 0),
                   array_agg(DISTINCT trade_date)
            FROM public.ledger_position_shadow
            WHERE account = :a AND channel = :c
        """), {"a": args.account.strip(), "c": args.channel}).fetchone()

    pos_summary = {
        "latest_date": str(pos_agg[0]) if pos_agg and pos_agg[0] else None,
        "open_rows": int(pos_agg[1] or 0) if pos_agg else 0,
        "total_lots": int(pos_agg[2] or 0) if pos_agg else 0,
        "dates": list(pos_agg[3] or []) if pos_agg else [],
    }
    rep = compute_shadow_report(
        [(r[0], r[1]) for r in eq_rows],
        [(r[0], r[1]) for r in legacy_rows],
        base_cfg=load_brake_config(env_fallback=True),
        position_summary=pos_summary,
    )
    rep.update({"account": args.account.strip(), "channel": args.channel})
    out = json.dumps(rep, ensure_ascii=False, indent=2, default=_json_default)
    if args.json_out:
        from pathlib import Path
        Path(args.json_out).write_text(out, encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""流畅趋势策略意图层：双硬门禁，默认不产生任何可下单意图（CL-20261223-05）。

裁决继承（2026-12-21《流畅段值得抓吗》）
----------------------------------------
段内有超额收益（段内信号 PF 1.83~2.70），但**事前无法识别**——8 种事前过滤器
无一转正。因此本层在 ``require_pre_entry_proof=True``（默认）下，对所有候选
一律输出 ``BLOCKED``，只供研究与仿真评估；即便参数显式放开，也仍须通过
``EXECUTION_ENABLED`` 与 ``FLOW_EXECUTION_ENABLED`` 两道执行门禁。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Sequence

from app.strategies.flow.params import FlowParams, margin_rate_of
from app.strategies.flow.roll_overlay import (
    AdjustedSegment,
    in_blackout,
    tier_window_days,
)


@dataclass(frozen=True)
class FlowIntent:
    """面向实盘程序化交易的策略意图（与 five_min.runner 意图同形）。"""

    status: str                 # READY / BLOCKED
    product: str
    symbol_continuous: str
    side: int
    entry_px: float
    lots: int
    risk_r: float
    margin_rate: float
    signal_id: str
    pool_id: str
    reason: str = ""
    extra: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_intents(
    adjusted: Sequence[AdjustedSegment],
    roll_events_by_product: dict[str, Any],
    trading_days: Sequence[date],
    gap_profile: dict[str, float],
    params: FlowParams,
    *,
    margin_overrides: dict[str, float] | None = None,
) -> list[FlowIntent]:
    """把 A/B 叠加后的段转成受门禁约束的意图列表。

    手数按统一资金口径：``lots = floor(risk_per_trade / |entry_px − 初损| / mult)``；
    由于流畅段尚未定义初损，``mult`` 由调用方显式传入（``multiplier_by_product``）
    或本函数只产 ``lots=0`` 的只读意图。当前默认门禁全关，不会输出 READY。
    """
    td = sorted(set(trading_days))
    out: list[FlowIntent] = []
    gate_reason = ""
    if params.paper_only or not params.execution_enabled:
        gate_reason = (
            "FLOW-EXEC-GATE: 默认隔离（execution_enabled=False / paper_only=True），"
            "仅研究与仿真，禁止实盘下单")
    elif params.require_pre_entry_proof:
        gate_reason = (
            "PRE-ENTRY-UNPROVEN: 事前信号关未通过（'段值得抓但事前抓不到'裁决未解除）")

    for a in adjusted:
        seg = a.segment
        prod = seg.product
        mr = margin_rate_of(prod, margin_overrides)
        w = tier_window_days(gap_profile.get(prod), params.gap_tiers)
        sig_id = f"FLOW:{prod}:{seg.start_ts}:{seg.end_ts}:{seg.side}"
        extra = {
            "start_ts": str(seg.start_ts), "end_ts": str(seg.end_ts),
            "real_return_pct": a.real_return_pct,
            "path_a_adj_pp": a.path_a_adj_pp,
            "window_days": w,
            "er": seg.er, "rolling_er": seg.rolling_er,
            "valuation_basis": "ideal_segment",
        }
        reason = gate_reason
        if not reason and params.path_b_enabled and w > 0:
            roll_dates = [e.trade_date for e in roll_events_by_product.get(prod, ())]
            s_date = _date_of(seg.start_ts)
            if s_date and in_blackout(s_date, roll_dates, w, td):
                reason = f"PATH_B_BLACKOUT: 换月 ±{w} 交易日窗口内禁开新仓"
        out.append(FlowIntent(
            status="BLOCKED" if reason else "READY",
            product=prod,
            symbol_continuous=f"{prod}888",
            side=seg.side,
            entry_px=seg.start_px,
            lots=0,
            risk_r=params.risk_per_trade,
            margin_rate=mr,
            signal_id=sig_id,
            pool_id=params.pool_id,
            reason=reason,
            extra=extra,
        ))
    return out


def _date_of(v: Any) -> date | None:
    from datetime import datetime
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None

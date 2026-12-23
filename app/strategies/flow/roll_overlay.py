# -*- coding: utf-8 -*-
"""路径 A（当日移仓价差纠偏）+ 路径 B（分档空仓窗口）叠加层（CL-20261223-05）。

叠加顺序（与 2026-12-23 双源实测一致）
--------------------------------------
1. **先 B 过滤机会**：按品种换月价差 90 分位分档确定 W（交易日），
   段覆盖区间与任一换月日 ±W 交易日相交 → 该段不参与（换月窗口内不开新仓）。
2. **再 A 纠偏净值**：对保留段中每一次换月，按
   ``真实段收益 = 拼接价段收益 − Σ[方向 × (新合约收盘−旧合约收盘) ÷ 段起点价 ÷ 保证金率]``
   重算权益。

数据源：``l3_ref.v_plf_mi_roll_events``（由影子层 ``l3_ref.plf_mi_map`` 派生，
纯事前 vol_max K=2，与盘立方 1,331 次换月一一对应）；新旧合约收盘价取
``l0_raw.contract_daily``。禁止用未来换月日历，禁止把 B0 拼接价净值当实盘净值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Sequence

from app.strategies.flow.params import FlowParams, margin_rate_of
from app.strategies.flow.segments import FlowSegment


@dataclass(frozen=True)
class RollEvent:
    """一次换月事件（含新旧合约当日收盘价，用于路径 A 价差计算）。"""

    trade_date: date
    product: str
    from_contract: str
    to_contract: str
    from_close: float | None = None
    to_close: float | None = None
    rule_version: str = "plf_vol_max_k2_v2"

    @property
    def gap_pct(self) -> float | None:
        """原始价差 (新收−旧收)/旧收；正负按真实升贴水保留，不取绝对值。"""
        if self.from_close is None or self.to_close is None or self.from_close <= 0:
            return None
        return float((self.to_close - self.from_close) / self.from_close)


@dataclass(frozen=True)
class AdjustedSegment:
    """经路径 A 纠偏后的段（含审计字段）。"""

    segment: FlowSegment
    margin_rate: float
    base_return_pct: float
    path_a_adj_pp: float
    real_return_pct: float
    roll_count: int
    window_days: int
    gap_p90: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "product": self.segment.product,
            "start": self.segment.start,
            "end": self.segment.end,
            "side": self.segment.side,
            "start_ts": str(self.segment.start_ts),
            "end_ts": str(self.segment.end_ts),
            "margin_rate": self.margin_rate,
            "base_return_pct": self.base_return_pct,
            "path_a_adj_pp": self.path_a_adj_pp,
            "real_return_pct": self.real_return_pct,
            "roll_count": self.roll_count,
            "window_days": self.window_days,
            "gap_p90": self.gap_p90,
        }


@dataclass
class OverlayResult:
    """A/B 叠加结果；所有净值口径均为 ideal_segment，不是可实盘净值。"""

    adjusted: list[AdjustedSegment] = field(default_factory=list)
    #: 对全部输入段独立计算的路径 A 纠偏（不受路径 B 过滤影响），供四象限对照
    a_only_adjusted: list[AdjustedSegment] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)
    valuation_basis: str = "ideal_segment"

    @property
    def kept(self) -> list[FlowSegment]:
        return [a.segment for a in self.adjusted]


def tier_window_days(
    gap_p90: float | None,
    tiers: Sequence[tuple[float, int]] = ((0.05, 3), (0.01, 2), (0.0, 1)),
) -> int:
    """按品种换月价差 90 分位返回空仓窗口 W（交易日）。缺失时取最严档（fail-closed）。"""
    if gap_p90 is None:
        return max((w for _, w in tiers), default=3)
    for thr, w in sorted(tiers, key=lambda x: -x[0]):
        if gap_p90 >= thr:
            return int(w)
    return max((w for _, w in tiers), default=3)


def path_a_adjust_return(
    segment_return_pct: float,
    side: int,
    start_px: float,
    margin_rate: float,
    events: Sequence[RollEvent],
) -> tuple[float, float]:
    """路径 A：按段内换月价差重算真实保证金收益率。

    返回 ``(真实收益率, 纠偏量 pp)``（均为小数，如 0.15 = 15%）。
    **缺新旧合约收盘价即 fail-loud**，绝不用拼接价差近似代替。
    """
    if start_px <= 0 or not 0 < margin_rate < 1:
        raise ValueError(f"[fail-loud] 段起点价/保证金率非法: {start_px}/{margin_rate}")
    if side not in (1, -1):
        raise ValueError(f"[fail-loud] side 必须 ±1，收到 {side}")
    adj = 0.0
    for ev in events:
        if ev.from_close is None or ev.to_close is None:
            raise ValueError(
                f"[fail-loud] {ev.product}@{ev.trade_date} 缺新旧合约收盘价，"
                "无法按路径 A 纠偏；请先补齐 l0_raw.contract_daily")
        adj += side * (ev.to_close - ev.from_close) / start_px / margin_rate
    return float(segment_return_pct - adj), float(adj)


def _as_date(v: Any) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def in_blackout(
    trade_date: date,
    roll_dates: Sequence[date],
    w: int,
    trading_days: Sequence[date],
) -> bool:
    """判定 ``trade_date`` 是否落在任一换月日的 ±W **交易日**窗口内。

    ``trading_days`` 为全集有序交易日；非交易日按 fail-closed 禁开。
    """
    td = sorted(set(trading_days))
    try:
        idx = td.index(trade_date)
    except ValueError:
        return True
    for rd in roll_dates:
        try:
            ridx = td.index(rd)
        except ValueError:
            continue                      # 换月日不在日历中属数据异常，由新鲜度守卫另报
        if abs(idx - ridx) <= int(w):
            return True
    return False


def _dates_between(trading_days: Sequence[date], start: date, end: date) -> list[date]:
    return [d for d in trading_days if start <= d <= end]


def overlay_segments(
    segments: Sequence[FlowSegment],
    roll_events_by_product: dict[str, Sequence[RollEvent]],
    trading_days: Sequence[date],
    gap_profile: dict[str, float],
    params: FlowParams,
    *,
    margin_overrides: dict[str, float] | None = None,
    fail_closed_on_missing_price: bool = False,
) -> OverlayResult:
    """先 B 过滤、再 A 纠偏的叠加主入口（纯函数）。

    ``gap_profile``: product -> 换月价差 90 分位（小数，如 0.0504 = 5.04%）。
    ``trading_days``: 全局有序交易日（用于 ±W 交易日窗口，非自然日）。
    """
    td = sorted(set(trading_days))
    if not td:
        raise ValueError("[fail-loud] trading_days 为空，无法计算换月窗口")
    res = OverlayResult()
    w_by_product: dict[str, int] = {}
    for seg in segments:
        prod = seg.product
        if prod not in w_by_product:
            w_by_product[prod] = tier_window_days(gap_profile.get(prod), params.gap_tiers)
        w = w_by_product[prod]
        events = [e for e in roll_events_by_product.get(prod, ()) if e.product == prod]
        roll_dates = [e.trade_date for e in events]
        s_date, e_date = _as_date(seg.start_ts), _as_date(seg.end_ts)
        if s_date is None or e_date is None or e_date < s_date:
            res.blocked.append({
                "segment": seg.as_dict(), "reason": "MISSING_SEGMENT_DATES",
                "window_days": w})
            continue
        seg_days = _dates_between(td, s_date, e_date)
        # ---- 路径 A：对全部段独立按真实价差纠偏（四象限 A_only 需要它）----
        in_seg = [e for e in events if s_date < e.trade_date <= e_date]
        if (fail_closed_on_missing_price and params.path_a_enabled and in_seg
                and any(e.from_close is None or e.to_close is None for e in in_seg)):
            # 缺新旧合约收盘价：不臆造价差，fail-closed 剔除该段（B0 基准仍保留）
            res.blocked.append({
                "segment": seg.as_dict(), "reason": "ROLL_PRICE_MISSING",
                "window_days": w,
                "missing_events": [f"{e.product}@{e.trade_date}" for e in in_seg
                                   if e.from_close is None or e.to_close is None]})
            continue
        mr = margin_rate_of(prod, margin_overrides)
        base_ret = seg.return_pct
        real_ret, adj = base_ret, 0.0
        if params.path_a_enabled and in_seg:
            real_ret, adj = path_a_adjust_return(base_ret, seg.side, seg.start_px, mr, in_seg)
        a_rec = AdjustedSegment(
            segment=seg,
            margin_rate=mr,
            base_return_pct=base_ret,
            path_a_adj_pp=adj,
            real_return_pct=real_ret,
            roll_count=len(in_seg),
            window_days=w if params.path_b_enabled else 0,
            gap_p90=gap_profile.get(prod),
        )
        res.a_only_adjusted.append(a_rec)
        # ---- 路径 B：换月窗口内不开新仓（叠加顺序：先 B 过滤、再 A 生效）----
        if params.path_b_enabled and w > 0:
            if any(in_blackout(d, roll_dates, w, td) for d in seg_days):
                res.blocked.append({
                    "segment": seg.as_dict(), "reason": "PATH_B_BLACKOUT",
                    "window_days": w,
                    "gap_p90": gap_profile.get(prod)})
                continue
        res.adjusted.append(a_rec)
    return res

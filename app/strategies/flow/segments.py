# -*- coding: utf-8 -*-
"""流畅段纯函数核心：因果 ZigZag 切段 + ER/滚动 ER/回撤门槛（CL-20261223-05）。

严格因果（无前视）
------------------
* :func:`zigzag_pivots` 只读取 ``closes[:i+1]``；一个极值点只有在价格反向
  超过 ``reversal_pct`` 之后才被标记为 ``confirmed=True``。
* :func:`scan_flow_segments` 默认只返回**两端均已确认**的段，因此实时调用时
  末尾未走完的段不会产生意图（研究全历史扫描的已确认段与实时口径同源）。
* 所有计算是纯函数：不读时钟、不碰数据库，便于研究与实盘程序化交易共用一份逻辑。

口径出处
--------
2026-12-23《盘立方主连标识与服务器数据一致性核验》锁定基准：
0.5% 反转 + 收益≥15%（0.15×保证金率）+ 整段 ER≥0.7
+ 任意连续 20H 滚动 ER≥0.3 + 时长≤80H + 最大回撤≤3%。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Sequence

import numpy as np

from app.strategies.flow.params import FlowParams, margin_rate_of


@dataclass(frozen=True)
class FlowSegment:
    """一段已确认的流畅走势。"""

    product: str
    start: int
    end: int
    side: int                   # +1 多 / -1 空
    start_px: float
    end_px: float
    bars: int
    amp_pct: float              # 价格幅度（小数，如 0.0225 = 2.25%）
    return_pct: float           # 保证金收益率（小数，如 0.15 = 15%）
    er: float                   # 整段效率比
    rolling_er: float           # 段内最小滚动窗口 ER
    max_dd: float               # 段内最大回撤（小数）
    confirmed: bool = True
    start_ts: Any = None
    end_ts: Any = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def er_of(closes: Sequence[float]) -> float:
    """效率比 ER = |终点−起点| ÷ Σ|相邻收盘价差|（收盘价口径）。"""
    a = np.asarray(closes, dtype=float)
    if a.size < 2:
        return 0.0
    path = float(np.abs(np.diff(a)).sum())
    if path <= 1e-12:
        return 0.0
    return float(abs(a[-1] - a[0]) / path)


def rolling_er_min_of(closes: Sequence[float], window: int) -> float:
    """段内所有连续 ``window`` 根 bar 子窗口 ER 的最小值；段长不足窗口时取整段 ER。

    与锁定基准 b103 ``roll_min(pr, win=20) = min(er_of(pr[i:i+win]))`` 同口径：
    ``window`` 是 bar 根数（对应 ``window-1`` 个相邻价差）。
    """
    a = np.asarray(closes, dtype=float)
    n = a.size
    if n < 2:
        return 0.0
    w = max(2, int(window) - 1)
    if n <= w:
        return er_of(a)
    diffs = np.abs(np.diff(a))
    # 前缀和：子窗口 [i, i+w] 含 w 个价差，位置 i..i+w 共 w+1 根 bar
    csum = np.r_[0.0, np.cumsum(diffs)]
    path = csum[w:] - csum[:-w]
    net = np.abs(a[w:] - a[:-w])
    with np.errstate(divide="ignore", invalid="ignore"):
        er = np.where(path > 1e-12, net / path, 0.0)
    return float(er.min()) if er.size else er_of(a)


def max_drawdown_of(closes: Sequence[float], side: int) -> float:
    """按持仓方向计算段内峰谷最大不利回撤（小数）。"""
    a = np.asarray(closes, dtype=float)
    if a.size < 2:
        return 0.0
    if side > 0:
        peak = np.maximum.accumulate(a)
        dd = np.where(peak > 1e-12, (peak - a) / peak, 0.0)
    else:
        trough = np.minimum.accumulate(a)
        dd = np.where(trough > 1e-12, (a - trough) / trough, 0.0)
    return float(dd.max())


def zigzag_pivots(
    closes: Sequence[float],
    reversal_pct: float,
    *,
    timestamps: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """因果百分比反转 ZigZag；返回按时间排序的 pivot 列表。

    pivot 形如 ``{index, price, kind: 'H'|'L', confirmed, ts}``。
    最后一个 pivot 通常是 ``confirmed=False``（当前待确认极值），仅供状态观测，
    不参与已确认段构造。
    """
    a = np.asarray(closes, dtype=float)
    n = a.size
    if n == 0:
        return []
    rev = float(reversal_pct)
    if not 0 < rev < 1:
        raise ValueError(f"[fail-loud] reversal_pct 越界: {rev}")
    ts = list(timestamps) if timestamps is not None else [None] * n

    def _pivot(idx: int, kind: str, confirmed: bool) -> dict[str, Any]:
        return {"index": idx, "price": float(a[idx]), "kind": kind,
                "confirmed": confirmed, "ts": ts[idx] if idx < len(ts) else None}

    pivots: list[dict[str, Any]] = []
    ext_idx = 0
    ext_px = float(a[0])
    trend = 0                       # +1 上升 / -1 下降 / 0 待定
    pending_kind: str | None = None

    for i in range(1, n):
        c = float(a[i])
        if trend == 0:
            if c >= ext_px * (1.0 + rev):
                # 起点是低点，已确认；当前 i 成为待确认高点
                pivots.append(_pivot(ext_idx, "L", True))
                ext_idx, ext_px, trend, pending_kind = i, c, 1, "H"
            elif c <= ext_px * (1.0 - rev):
                pivots.append(_pivot(ext_idx, "H", True))
                ext_idx, ext_px, trend, pending_kind = i, c, -1, "L"
            else:
                # 尚未选定方向：起点锚定在 index 0，不随每根 bar 漂移，
                # 否则单边每根涨幅 < reversal_pct 时永远无法确认初始方向。
                continue

        if trend == 1:
            if c > ext_px:
                ext_idx, ext_px = i, c                      # 继续创新高
            elif (ext_px - c) / ext_px >= rev:
                pivots.append(_pivot(ext_idx, "H", True))   # 高点确认
                ext_idx, ext_px, trend, pending_kind = i, c, -1, "L"
        else:
            if c < ext_px:
                ext_idx, ext_px = i, c                      # 继续创新低
            elif (c - ext_px) / ext_px >= rev:
                pivots.append(_pivot(ext_idx, "L", True))   # 低点确认
                ext_idx, ext_px, trend, pending_kind = i, c, 1, "H"

    if pending_kind is not None:
        pivots.append(_pivot(ext_idx, pending_kind, False))
    return pivots


def scan_flow_segments(
    closes: Sequence[float],
    params: FlowParams,
    product: str,
    *,
    margin_rate: float | None = None,
    margin_overrides: dict[str, float] | None = None,
    timestamps: Sequence[Any] | None = None,
    include_pending: bool = False,
) -> list[FlowSegment]:
    """扫描满足流畅定义的已确认段（因果纯函数）。

    ``margin_rate`` 优先；否则按 :func:`margin_rate_of` 从用户快照取值。
    ``include_pending=True`` 仅用于离线诊断，实盘/仿真一律保持 False。
    """
    a = np.asarray(closes, dtype=float)
    if a.size < 2:
        return []
    mr = float(margin_rate if margin_rate is not None else margin_rate_of(product, margin_overrides))
    if not 0 < mr < 1:
        raise ValueError(f"[fail-loud] 保证金率非法: {mr}")
    pivots = zigzag_pivots(a, params.reversal_pct, timestamps=timestamps)
    if not include_pending:
        pivots = [p for p in pivots if p["confirmed"]]
    out: list[FlowSegment] = []
    amp_floor = (params.return_target * mr) if params.use_margin_target else params.return_target
    ts = list(timestamps) if timestamps is not None else None

    for left, right in zip(pivots, pivots[1:]):
        s, e = int(left["index"]), int(right["index"])
        if (e - s) < 2 or (e - s) > params.max_bars:
            continue
        seg = a[s:e + 1]
        side = 1 if a[e] > a[s] else -1
        amp = side * (a[e] - a[s]) / a[s]
        ret = amp / mr
        er = er_of(seg)
        r_er = rolling_er_min_of(seg, params.rolling_er_window)
        dd = max_drawdown_of(seg, side)
        if (amp >= amp_floor and er >= params.er_min
                and r_er >= params.rolling_er_min and dd <= params.max_dd_pct):
            out.append(FlowSegment(
                product=product, start=s, end=e, side=side,
                start_px=float(a[s]), end_px=float(a[e]), bars=int(e - s),
                amp_pct=float(amp), return_pct=float(ret),
                er=er, rolling_er=r_er, max_dd=dd,
                confirmed=bool(left["confirmed"] and right["confirmed"]),
                start_ts=(ts[s] if ts and s < len(ts) else left["ts"]),
                end_ts=(ts[e] if ts and e < len(ts) else right["ts"]),
            ))
    return out


def causal_flow_state(
    closes: Sequence[float],
    params: FlowParams,
    product: str,
    *,
    margin_rate: float | None = None,
    margin_overrides: dict[str, float] | None = None,
    timestamps: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """实时因果状态（供盘中观测/仿真；不代表事前可预测性）。

    返回最后一个已确认段、待确认 pivot 与增益门槛；**不产生下单建议**。
    """
    segs = scan_flow_segments(
        closes, params, product, margin_rate=margin_rate,
        margin_overrides=margin_overrides, timestamps=timestamps)
    pivots = zigzag_pivots(closes, params.reversal_pct, timestamps=timestamps)
    mr = float(margin_rate if margin_rate is not None else margin_rate_of(product, margin_overrides))
    return {
        "product": product,
        "margin_rate": mr,
        "amp_floor": params.return_target * mr if params.use_margin_target else params.return_target,
        "last_confirmed_segment": segs[-1].as_dict() if segs else None,
        "pending_pivot": pivots[-1] if pivots and not pivots[-1]["confirmed"] else None,
        "n_confirmed_segments": len(segs),
        "causal": True,
        "pre_entry_proven": False,   # 裁决未解除：仅为已实现段的事后确认
    }

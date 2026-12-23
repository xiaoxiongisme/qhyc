# -*- coding: utf-8 -*-
"""研究评估器：段级/叠加级统计，强制标注理想口径（CL-20261223-05）。

⚠️ 本模块所有累计收益率是「等权单利、段可能重叠、未扣手续费滑点」的
**理想抓段口径**（``valuation_basis='ideal_segment'``），仅用于比较路径 A/B
相对基准的盈亏变化，**不是可实盘净值**。任何对外输出必须携带该标签。
"""

from __future__ import annotations

from typing import Any, Sequence

import numpy as np

from app.strategies.flow.roll_overlay import AdjustedSegment, OverlayResult
from app.strategies.flow.segments import FlowSegment


def evaluate_segments(
    segments: Sequence[FlowSegment] | Sequence[AdjustedSegment],
    *,
    total_bars: int | None = None,
    label: str = "",
) -> dict[str, Any]:
    """按理想抓段口径计算统计（单利累加）。"""
    if segments and isinstance(segments[0], AdjustedSegment):
        rets = np.array([float(a.real_return_pct) for a in segments], dtype=float)
    else:
        rets = np.array([float(s.return_pct) for s in segments], dtype=float)  # type: ignore[attr-defined]
    n = int(rets.size)
    cum = float(rets.sum())
    cov = (float(sum(s.segment.bars for s in segments) / total_bars)
           if total_bars and segments and isinstance(segments[0], AdjustedSegment)
           else (float(sum(s.bars for s in segments) / total_bars)
                 if total_bars and segments else None))
    # 等权单利下的逐段权益回撤（非真实连续持仓回撤）
    equity = np.r_[0.0, np.cumsum(rets)]
    peak = np.maximum.accumulate(equity)
    dd = float((peak - equity).max() / max(1.0, peak.max())) if n else 0.0
    return {
        "label": label,
        "valuation_basis": "ideal_segment",
        "n": n,
        "cum_return_pct": cum * 100.0,
        "mean_return_pct": float(rets.mean() * 100.0) if n else 0.0,
        "median_return_pct": float(np.median(rets) * 100.0) if n else 0.0,
        "win_rate": float((rets > 0).mean()) if n else 0.0,
        "max_single_pct": float(rets.max() * 100.0) if n else 0.0,
        "min_single_pct": float(rets.min() * 100.0) if n else 0.0,
        "equity_drawdown_ratio": dd,
        "coverage": cov,
    }


def compare_paths(
    baseline: Sequence[FlowSegment],
    overlay: OverlayResult,
    *,
    total_bars: int | None = None,
) -> dict[str, Any]:
    """B0 基准 / A 纠偏 / B 过滤 / A+B 叠加四象限对照。"""
    b0 = evaluate_segments(baseline, total_bars=total_bars, label="B0_baseline")
    only_b = evaluate_segments(overlay.kept, total_bars=total_bars, label="B_filter_only")
    only_a = _recompute_a(baseline, overlay, total_bars)
    ab = evaluate_segments(overlay.adjusted, total_bars=total_bars, label="A_plus_B")
    return {
        "valuation_basis": "ideal_segment",
        "B0": b0,
        "A_only": only_a,
        "B_only": only_b,
        "A_plus_B": ab,
        "blocked_by_B": len(overlay.blocked),
        "delta_ab_pp": ab["cum_return_pct"] - b0["cum_return_pct"],
    }


def _recompute_a(
    baseline: Sequence[FlowSegment],
    overlay: OverlayResult,
    total_bars: int | None,
) -> dict[str, Any]:
    """A-only：保留全部基准段并独立按路径 A 纠偏（不受路径 B 过滤影响）。

    当路径 B 窗口 W>=1 时，B 保留段天然不跨换月，故 A+B 与 B_only 相同是数学必然；
    路径 A 的净值纠偏贡献必须通过本列单独度量。
    """
    if overlay.a_only_adjusted:
        rets = np.array([a.real_return_pct for a in overlay.a_only_adjusted], dtype=float)
    else:
        rets = np.array([float(s.return_pct) for s in baseline], dtype=float)
    n = int(rets.size)
    cum = float(rets.sum())
    return {
        "label": "A_only",
        "valuation_basis": "ideal_segment",
        "n": n,
        "cum_return_pct": cum * 100.0,
        "mean_return_pct": float(rets.mean() * 100.0) if n else 0.0,
        "median_return_pct": float(np.median(rets) * 100.0) if n else 0.0,
        "win_rate": float((rets > 0).mean()) if n else 0.0,
        "max_single_pct": float(rets.max() * 100.0) if n else 0.0,
        "min_single_pct": float(rets.min() * 100.0) if n else 0.0,
        "equity_drawdown_ratio": None,
        "coverage": (float(sum(s.bars for s in baseline) / total_bars)
                     if total_bars and n else None),
    }

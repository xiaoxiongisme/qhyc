# -*- coding: utf-8 -*-
"""研究回测通用指标原语（CL-20261205-09）。

只集中「算法」，不统一不同研究的业务口径：
- ``profit_factor`` / ``win_rate`` 直接接收逐笔净盈亏；
- ``max_drawdown`` 接收累计净额序列，返回绝对回撤金额；
- ``max_drawdown_pct`` 接收净值曲线，返回百分比回撤。

调用方仍负责交易过滤、成本、年化方式与输出字段，避免把 V3.4、V5X、A/B 的
不同业务语义误合并。
"""
from __future__ import annotations

import math
from typing import Iterable, Sequence


def _finite(values: Iterable[float]) -> list[float]:
    out: list[float] = []
    for value in values:
        v = float(value)
        if math.isfinite(v):
            out.append(v)
    return out


def profit_factor(values: Iterable[float]) -> float | None:
    """总盈利 / 总亏损；无亏损时返回 None（不伪装成无限大）。"""
    pnl = _finite(values)
    pos = sum(v for v in pnl if v > 0)
    neg = -sum(v for v in pnl if v < 0)
    return pos / neg if neg > 0 else None


def win_rate(values: Iterable[float]) -> float | None:
    """正盈亏笔数 / 全部笔数；空样本返回 None。"""
    pnl = _finite(values)
    return sum(v > 0 for v in pnl) / len(pnl) if pnl else None


def max_drawdown(equity: Sequence[float]) -> float:
    """累计净额序列的最大绝对回撤（峰值 - 谷值）。"""
    peak = 0.0
    dd = 0.0
    for value in _finite(equity):
        peak = max(peak, value)
        dd = max(dd, peak - value)
    return dd


def max_drawdown_pct(equity: Sequence[float]) -> float:
    """净值曲线的最大百分比回撤（0–100）。"""
    peak = 0.0
    dd = 0.0
    for value in _finite(equity):
        peak = max(peak, value)
        if peak > 0:
            dd = max(dd, (peak - value) / peak * 100.0)
    return dd


__all__ = ["profit_factor", "win_rate", "max_drawdown", "max_drawdown_pct"]

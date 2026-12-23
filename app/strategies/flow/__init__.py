# -*- coding: utf-8 -*-
"""流畅趋势 + 路径 A/B 叠加策略族（CL-20261223-05）。

定位
----
面向「后续取代 S2 作为交易策略，并用于实盘程序化交易」的**模块准备**，
把 2026-12-23 已锁定的研究口径工程化，避免研究与实盘各自实现一套而漂移：

* 流畅定义（盘立方 MI 基准，15% 门槛）：0.5% 反转切段 + 收益≥15%（0.15×保证金率）
  + 整段 ER≥0.7 + 任意连续 20H 滚动 ER≥0.3 + 时长≤80H + 最大回撤≤3%；
  基准 19,475 段 / 覆盖 33.41%（20% 门槛 12,608 段 / 24.31%）。
* 路径 A（当日移仓价差纠偏）：按盘立方换月事件把拼接价段收益改为真实移仓权益。
* 路径 B（分档空仓窗口）：按品种换月价差 90 分位分档，换月 ±W 交易日不开新仓。
  高 ≥5% → ±3 日；中 1%~5% → ±2 日；低 <1% → ±1 日。
* 叠加顺序：先 B 过滤机会，再 A 纠偏保留段（见 roll_overlay.overlay_segments）。

⚠️ 生产边界（不可回退）
------------------------
* 本策略族**默认不接实盘下单**（FlowParams.execution_enabled=False, paper_only=True），
  S2 / five_min / v5x / execution 主链路 / 调度字典 / 生产 888 全部零改动。
* 当前「段值得抓、但事前抓不到」的裁决尚未解除；本模块产出的段级净值一律标注
  ``valuation_basis='ideal_segment'``，**不得**当作可实盘净值。
* 保证金率以用户桌面 xlsx 快照（2026-12-04，38 品种，AO 用 12% 兜底）为准，
  不用统一 10% 假设，也不混用数据库多空分开均值。
"""

from app.strategies.flow.params import (
    FlowParams,
    MARGIN_RATE_SNAPSHOT_20261204,
    MARGIN_SNAPSHOT_DATE,
    MARGIN_SNAPSHOT_SOURCE,
    PRESET_FLOW_15_PLF,
    PRESET_FLOW_15_SERVER,
    PRESET_FLOW_20_PLF,
    PRESET_FLOW_40_CAPITAL,
)
from app.strategies.flow.segments import (
    FlowSegment,
    causal_flow_state,
    er_of,
    rolling_er_min_of,
    scan_flow_segments,
    zigzag_pivots,
)
from app.strategies.flow.roll_overlay import (
    OverlayResult,
    RollEvent,
    in_blackout,
    overlay_segments,
    path_a_adjust_return,
    tier_window_days,
)

__all__ = [
    "FlowParams", "MARGIN_RATE_SNAPSHOT_20261204", "MARGIN_SNAPSHOT_DATE",
    "MARGIN_SNAPSHOT_SOURCE", "PRESET_FLOW_15_PLF", "PRESET_FLOW_15_SERVER",
    "PRESET_FLOW_20_PLF", "PRESET_FLOW_40_CAPITAL",
    "FlowSegment", "causal_flow_state", "er_of", "rolling_er_min_of",
    "scan_flow_segments", "zigzag_pivots",
    "OverlayResult", "RollEvent", "in_blackout", "overlay_segments",
    "path_a_adjust_return", "tier_window_days",
]

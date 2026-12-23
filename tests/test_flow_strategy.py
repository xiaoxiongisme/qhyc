# -*- coding: utf-8 -*-
"""CL-20261223-05：流畅趋势 + 路径 A/B 叠加模块的纯函数回归测试。

不依赖数据库；钉死因果性、路径 A/B 公式、叠加顺序与实盘门禁。
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pytest

from app.strategies.flow.adapter import assert_execution_allowed, to_execution_order_intent
from app.strategies.flow.params import (
    FlowParams, MARGIN_RATE_SNAPSHOT_20261204, PRESET_FLOW_15_PLF,
    margin_rate_of,
)
from app.strategies.flow.roll_overlay import (
    RollEvent, in_blackout, overlay_segments, path_a_adjust_return, tier_window_days,
)
from app.strategies.flow.segments import (
    causal_flow_state, er_of, rolling_er_min_of, scan_flow_segments, zigzag_pivots,
)
from app.strategies.flow.signal import build_intents


def test_margin_snapshot_caliber():
    m = MARGIN_RATE_SNAPSHOT_20261204
    assert len(m) == 38
    assert m["AO"] == 0.12
    assert abs(np.mean(list(m.values())) - 0.1460526315789474) < 1e-6
    assert margin_rate_of("MA") == 0.15
    with pytest.raises(KeyError, match="fail-loud"):
        margin_rate_of("XX")          # 禁止静默回退统一 10%


def test_execution_gate_default_isolated():
    p = PRESET_FLOW_15_PLF
    assert p.execution_enabled is False and p.paper_only is True
    assert p.require_pre_entry_proof is True
    with pytest.raises(RuntimeError, match="FLOW-EXEC-GATE"):
        assert_execution_allowed(p)
    with pytest.raises(ValueError, match="冲突"):
        FlowParams(execution_enabled=True, paper_only=True)
    with pytest.raises(ValueError, match="事前信号关"):
        FlowParams(execution_enabled=True, paper_only=False, require_pre_entry_proof=True)


def test_er_and_rolling_er():
    assert abs(er_of([100, 110, 120]) - 1.0) < 1e-9
    assert abs(er_of([100, 105, 100, 105, 100]) - 0.0) < 1e-9
    assert abs(rolling_er_min_of([100, 110, 120, 130], 3) - 1.0) < 1e-9
    # 头尾很直、中间 20H 横盘 → 滚动 ER 应显著低于整段 ER
    zig = [100 + 1.0 * i for i in range(5)] + [105, 105.1, 104.9, 105.0, 105.1] \
          + [105 + 1.0 * i for i in range(1, 6)]
    assert er_of(zig) > rolling_er_min_of(zig, 5)


def test_zigzag_is_causal():
    """改动末尾未来价格，不得改变已确认 pivot。"""
    px = [100, 101, 102, 101, 99, 97, 99, 101, 103, 105]
    piv_a = zigzag_pivots(px, 0.02)
    px_b = px + [999.0, 1200.0]
    piv_b = zigzag_pivots(px_b, 0.02)
    conf_a = [p for p in piv_a if p["confirmed"]]
    conf_b = [p for p in piv_b if p["confirmed"]]
    assert conf_a == conf_b[:len(conf_a)]
    # 最后一段必然未确认（因果性）
    assert piv_a[-1]["confirmed"] is False


def test_scan_flow_segments_and_causal_state():
    # 构造 30 根几乎直线的上涨 + 之后 0.5% 反转确认
    up = [100.0 * (1 + 0.004 * i) for i in range(31)]
    px = up + [up[-1] * 0.985, up[-1] * 0.970]
    p = FlowParams(return_target=0.10, reversal_pct=0.005, er_min=0.70,
                   rolling_er_min=0.30, max_bars=80, max_dd_pct=0.03)
    segs = scan_flow_segments(px, p, "MA", margin_rate=0.15)
    assert len(segs) == 1
    s = segs[0]
    assert s.side == 1 and s.confirmed is True
    assert s.amp_pct >= 0.015 and abs(s.return_pct - s.amp_pct / 0.15) < 1e-9
    assert s.er > 0.99 and s.max_dd < 0.001
    st = causal_flow_state(px, p, "MA", margin_rate=0.15)
    assert st["causal"] is True and st["pre_entry_proven"] is False
    assert st["last_confirmed_segment"]["end"] == s.end


def test_path_a_formula_and_fail_loud():
    ev = RollEvent(date(2026, 1, 10), "MA", "MA2601", "MA2605", 2400.0, 2460.0)
    real, adj = path_a_adjust_return(0.30, 1, 2000.0, 0.15, [ev])
    assert abs(adj - 60.0 / 2000.0 / 0.15) < 1e-9   # 0.20
    assert abs(real - 0.10) < 1e-9
    bad = RollEvent(date(2026, 1, 10), "MA", "MA2601", "MA2605", None, None)
    with pytest.raises(ValueError, match="fail-loud"):
        path_a_adjust_return(0.30, 1, 2000.0, 0.15, [bad])


def test_path_b_tiers_and_trading_day_window():
    assert tier_window_days(0.0504) == 3
    assert tier_window_days(0.02) == 2
    assert tier_window_days(0.0048) == 1
    assert tier_window_days(None) == 3          # fail-closed
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(10)]
    roll = [days[5]]
    assert in_blackout(days[4], roll, 1, days) is True
    assert in_blackout(days[7], roll, 2, days) is True
    assert in_blackout(days[8], roll, 2, days) is False
    assert in_blackout(date(2025, 12, 31), roll, 1, days) is True   # 非交易日 fail-closed


def test_overlay_order_and_gate():
    """先 B 过滤、再 A 纠偏；默认门禁下所有意图 BLOCKED。"""
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(20)]
    # 段 1：远离换月（保留并纠偏）；段 2：紧贴换月（B 拦下）
    from app.strategies.flow.segments import FlowSegment
    seg1 = FlowSegment("MA", 0, 10, 1, 2000.0, 2060.0, 10, 0.03, 0.20,
                       0.98, 0.90, 0.001, True, days[0], days[10])
    seg2 = FlowSegment("MA", 11, 18, 1, 2100.0, 2160.0, 7, 0.0286, 0.19,
                       0.98, 0.90, 0.001, True, days[11], days[18])
    ev = RollEvent(days[15], "MA", "MA2601", "MA2605", 2400.0, 2460.0)
    res = overlay_segments(
        [seg1, seg2], {"MA": [ev]}, days, {"MA": 0.0504}, PRESET_FLOW_15_PLF,
        margin_overrides={"MA": 0.15})
    assert len(res.adjusted) == 1 and res.adjusted[0].segment is seg1
    assert len(res.blocked) == 1 and res.blocked[0]["reason"] == "PATH_B_BLACKOUT"
    # A_only 独立对全部段纠偏，不受 B 过滤影响
    assert len(res.a_only_adjusted) == 2
    assert abs(res.a_only_adjusted[1].path_a_adj_pp - 60.0 / 2100.0 / 0.15) < 1e-9
    assert res.valuation_basis == "ideal_segment"
    intents = build_intents(res.adjusted, {"MA": [ev]}, days,
                            {"MA": 0.0504}, PRESET_FLOW_15_PLF,
                            margin_overrides={"MA": 0.15})
    assert len(intents) == 1 and intents[0].status == "BLOCKED"
    assert "FLOW-EXEC-GATE" in intents[0].reason
    with pytest.raises(ValueError, match="非 READY"):
        to_execution_order_intent(intents[0], "MA2601", "CZCE")


def test_overlay_fail_closed_on_missing_roll_price():
    """CL-20261223-06：缺新旧合约收盘价时默认 fail-loud，显式 exclude 才 fail-closed 剔除段。"""
    from app.strategies.flow.segments import FlowSegment
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(20)]
    seg = FlowSegment("MA", 0, 10, 1, 2000.0, 2060.0, 10, 0.03, 0.20,
                      0.98, 0.90, 0.001, True, days[0], days[10])
    bad = RollEvent(days[5], "MA", "MA2601", "MA2605", None, 2460.0)
    with pytest.raises(ValueError, match="fail-loud"):
        overlay_segments([seg], {"MA": [bad]}, days, {"MA": 0.0504},
                         PRESET_FLOW_15_PLF, margin_overrides={"MA": 0.15})
    res = overlay_segments([seg], {"MA": [bad]}, days, {"MA": 0.0504},
                           PRESET_FLOW_15_PLF, margin_overrides={"MA": 0.15},
                           fail_closed_on_missing_price=True)
    assert len(res.a_only_adjusted) == 0 and len(res.adjusted) == 0
    assert len(res.blocked) == 1 and res.blocked[0]["reason"] == "ROLL_PRICE_MISSING"

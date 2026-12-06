# -*- coding: utf-8 -*-
"""CL-20261206-06 人工口径组合回测纯函数测试。"""
from __future__ import annotations

from datetime import date

import numpy as np

try:
    from app.research import s2_manual_portfolio as mod
    from app.research.s2_manual_portfolio import EntryEvent, SymbolSeries, run_portfolio, load_market_data
except ImportError:  # 研究文件以 /tmp 单文件注入容器时
    import s2_manual_portfolio as mod
    from s2_manual_portfolio import EntryEvent, SymbolSeries, run_portfolio, load_market_data


class FakeCosts:
    def leg(self, symbol, action, on_date, price, *, contract=None):
        return {"fee": 1.0, "tick": 1.0, "mult": 1.0,
                "contract": contract or f"{symbol}C", "action": action,
                "fee_as_of": str(on_date), "requested_date": str(on_date),
                "fell_back_to_current": False}


def _series(symbol, closes, opens=None):
    dt = np.array(["2026-01-05T09:00", "2026-01-05T09:05",
                   "2026-01-05T09:10", "2026-01-05T09:15",
                   "2026-01-05T09:20"], dtype="datetime64[ns]")
    return SymbolSeries(symbol, dt, np.array(opens or closes, dtype=float),
                        np.array(closes, dtype=float), np.ones(len(dt)))


def _event(symbol, signal_index=0, fill_index=1, hist_atr=0.2):
    dt = np.datetime64("2026-01-05T09:00") + np.timedelta64(5 * fill_index, "m")
    sig_dt = np.datetime64("2026-01-05T09:00") + np.timedelta64(5 * signal_index, "m")
    return EntryEvent(symbol, signal_index, fill_index, sig_dt, dt, 1,
                      hist_atr, 1.0, 100.0)


def _run(series, events, **kwargs):
    params = dict(capital=50_000.0, risk_budget=100.0, margin_cap=20_000.0,
                  max_open=1, slip_ticks=1.0, margin_mode="constant",
                  constant_margin_rate=0.10,
                  selection="symbol")
    params.update(kwargs)
    return run_portfolio(series, events, FakeCosts(), {},
                         {s.replace("888", ""): 0.10 for s in series}, **params)


def test_risk_budget_includes_fees_and_slippage_and_never_forces_one_lot():
    series = {"A888": _series("A888", [100, 100, 101, 101, 101])}
    result = _run(series, [_event("A888")], risk_budget=4.0)
    assert result["trades"] == []
    assert result["stats"]["skipped"]["risk_or_margin_below_one_lot"] == 1

    result = _run(series, [_event("A888")], risk_budget=100.0)
    trade = result["trades"][0]
    # 1.75 初损 + 2 元手续费 + 2 元滑点 = 5.75 元/手。
    assert trade["lots"] == 17
    assert trade["planned_risk"] <= 100.0


def test_margin_cap_reduces_lots_and_strict_missing_blocks():
    series = {"A888": _series("A888", [100, 100, 101, 101, 101])}
    result = _run(series, [_event("A888")], margin_cap=10.0)
    assert result["trades"][0]["lots"] == 1
    assert result["trades"][0]["margin_at_entry"] == 10.0

    result = _run(series, [_event("A888")], margin_mode="strict")
    assert result["trades"] == []
    assert result["stats"]["skipped"]["margin_missing"] == 1


def test_max_open_blocks_overlap_and_releases_after_exit():
    series = {
        "A888": _series("A888", [100, 100, 97, 97, 97], [100, 100, 96, 97, 97]),
        "B888": _series("B888", [100, 100, 100, 100, 100]),
    }
    events = [_event("A888"), _event("B888"),
              EntryEvent("B888", 2, 3, np.datetime64("2026-01-05T09:10"),
                         np.datetime64("2026-01-05T09:15"), 1, 0.3, 1.0, 100.0)]
    result = _run(series, events)
    assert [t["symbol"] for t in result["trades"]] == ["A888", "B888"]
    assert result["trades"][0]["exit_dt"].startswith("2026-01-05T09:10")
    assert result["trades"][1]["entry_dt"].startswith("2026-01-05T09:15")
    assert result["stats"]["skipped"]["max_open_block"] == 1


def test_adverse_gap_fills_at_open_not_stop_and_can_breach_budget():
    series = {"A888": _series("A888", [100, 100, 97, 97, 97], [100, 100, 96, 97, 97])}
    result = _run(series, [_event("A888")])
    trade = result["trades"][0]
    assert trade["reason"] == "TRAIL_GAP"
    assert trade["exit_px"] == 96.0
    assert trade["net"] < -trade["risk_budget"]
    assert result["stats"]["n_loss_over_budget"] == 1


def test_gap_stop_releases_margin_before_same_timestamp_entry():
    series = {
        "A888": _series("A888", [100, 100, 97, 97, 97], [100, 100, 96, 97, 97]),
        "B888": _series("B888", [100, 100, 100, 100, 100]),
    }
    events = [_event("A888"),
              EntryEvent("B888", 1, 2, np.datetime64("2026-01-05T09:05"),
                         np.datetime64("2026-01-05T09:10"), 1, 0.3, 1.0, 100.0)]
    result = _run(series, events)
    assert [t["symbol"] for t in result["trades"]] == ["A888", "B888"]
    assert result["trades"][0]["reason"] == "TRAIL_GAP"
    assert result["trades"][1]["entry_dt"].startswith("2026-01-05T09:10")


def test_entry_price_mode_is_explicit_and_conservative_by_default():
    """CL-20261206-14：成交价口径必须显式、默认 next_open 保守、非法模式拒绝。"""
    import inspect

    sig = inspect.signature(mod.load_market_data)
    assert sig.parameters["entry_price_mode"].default == "next_open", \
        "默认必须是含跳空的保守口径，不能静默用偏乐观的收盘价"
    # 两种口径同一 bar 序列成交价不同：收盘 i vs 下一根开盘 i+1。
    item = _series("A888", [100, 101, 101, 101, 101], [100, 105, 101, 101, 101])
    i = 0
    close_px = float(item.close[i])
    next_open_px = float(item.open[i + 1])
    assert (close_px, next_open_px) == (100.0, 105.0), "夹具须让两口径价不同"
    # 非法模式 fail-loud（不连 DB，直接校验参数校验分支）。
    try:
        mod.load_market_data(None, date(2026, 1, 1), date(2026, 1, 2),
                             entry_price_mode="bogus")
    except ValueError as exc:
        assert "entry_price_mode" in str(exc)
    else:
        raise AssertionError("非法 entry_price_mode 未 fail-loud")


def test_same_timestamp_selection_is_deterministic_and_uses_known_signal_strength():
    series = {
        "A888": _series("A888", [100, 100, 101, 101, 101]),
        "B888": _series("B888", [100, 100, 101, 101, 101]),
    }
    events = [_event("A888", hist_atr=0.2), _event("B888", hist_atr=0.5)]
    by_symbol = _run(series, events, selection="symbol")
    by_strength = _run(series, events, selection="hist_atr")
    assert by_symbol["trades"][0]["symbol"] == "A888"
    assert by_strength["trades"][0]["symbol"] == "B888"

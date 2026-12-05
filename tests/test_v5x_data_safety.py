# -*- coding: utf-8 -*-
"""V5X 数据安全：官方日历、会员 z 年龄、live fail-closed（CL-20261206-04）。"""
from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.strategies.v5x.context import V5XMarketData, assign_td, build_ctx
from app.strategies.v5x.engine import CostCfg, DailyCtx, SymbolEngine, V5XConfig
from app.strategies.v5x.live import _live_cfg


def _days(*values):
    return np.array([np.datetime64(v, "D") for v in values])


def test_assign_td_night_uses_next_official_open_day():
    buckets = pd.Series(pd.to_datetime(["2026-12-04 23:00", "2026-12-07 09:00"]))
    got = assign_td(buckets, _days("2026-12-03", "2026-12-04", "2026-12-07"))
    assert got.tolist() == [np.datetime64("2026-12-07", "D"),
                            np.datetime64("2026-12-07", "D")]


def test_assign_td_missing_next_day_fails_loud_instead_of_clipping():
    buckets = pd.Series(pd.to_datetime(["2026-12-04 23:00"]))
    with pytest.raises(ValueError, match="夜盘下一交易日"):
        assign_td(buckets, _days("2026-12-03", "2026-12-04"))


def test_assign_td_day_bars_do_not_require_calendar():
    buckets = pd.Series(pd.to_datetime(["2026-12-05 15:00"]))
    assert assign_td(buckets, _days())[0] == np.datetime64("2026-12-05", "D")


def _md(report_day="2026-12-04"):
    md = V5XMarketData(src="bar_60m_ba", open_days=_days(
        "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04",
        "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"))
    md.member_z = {"RB888": (_days(report_day), np.array([1.5]))}
    return md


def test_member_z_accepts_previous_trading_day_not_calendar_days():
    ctx = build_ctx(_md(), "RB888", date(2026, 12, 7), member_z_max_lag_td=1)
    assert ctx.member_z_ok and ctx.member_z_asof == date(2026, 12, 4)
    assert ctx.member_z == 1.5


def test_member_z_stale_report_is_unknown_not_silently_reused():
    ctx = build_ctx(_md("2026-12-03"), "RB888", date(2026, 12, 7),
                    member_z_max_lag_td=1)
    assert not ctx.member_z_ok
    assert ctx.member_z_asof == date(2026, 12, 3)
    assert np.isnan(ctx.member_z)


def test_member_z_missing_report_is_unknown():
    ctx = build_ctx(_md(), "CU888", date(2026, 12, 7))
    assert not ctx.member_z_ok and np.isnan(ctx.member_z)


def _engine(cfg):
    eng = SymbolEngine("RB888", cfg, CostCfg({}, 0.0, 10.0, 1.0))
    eng.ctx = DailyCtx(td=date(2026, 12, 7))
    return eng


def test_live_config_cannot_disable_fail_closed():
    with pytest.raises(ValueError, match="M5_FAIL_CLOSED"):
        _live_cfg({"M5_FAIL_CLOSED": False})
    with pytest.raises(ValueError, match="M5_MAX_LAG_TD"):
        _live_cfg({"M5_MAX_LAG_TD": 99})


def test_live_config_rejects_string_boolean_instead_of_coercion():
    with pytest.raises(ValueError, match="M5_FAIL_CLOSED"):
        _live_cfg({"M5_FAIL_CLOSED": "False"})
    with pytest.raises(ValueError, match="M5_MAX_LAG_TD"):
        _live_cfg({"M5_MAX_LAG_TD": "1"})
    cfg = _live_cfg({"M5_FAIL_CLOSED": True, "M5_MAX_LAG_TD": 1})
    assert cfg.M5_FAIL_CLOSED is True and cfg.M5_MAX_LAG_TD == 1


def test_m5_fail_closed_blocks_unknown_z_but_allows_valid_strong_z():
    eng = _engine(V5XConfig(M5_FAIL_CLOSED=True))
    assert eng._regime_pass(1, 0, 1, 1, 1, 1, 1) is False
    eng.ctx = DailyCtx(td=date(2026, 12, 7), member_z=1.5, member_z_ok=True)
    assert eng._regime_pass(1, 0, 1, 1, 1, 1, 1) is True
    eng.ctx = DailyCtx(td=date(2026, 12, 7), member_z=0.2, member_z_ok=True)
    assert eng._regime_pass(1, 0, 1, 1, 1, 1, 1) is False


def test_historical_default_keeps_nan_fail_open():
    eng = _engine(V5XConfig())
    assert eng.ctx.member_z_ok is False
    assert eng._regime_pass(1, 0, 1, 1, 1, 1, 1) is True

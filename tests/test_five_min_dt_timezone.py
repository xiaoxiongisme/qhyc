# -*- coding: utf-8 -*-
"""CL-20261130-02 · 5m 时间戳时区口径回归测试。

生产 ``barstore.load`` 经 ``pd.read_sql`` 把 timestamptz 归一成 UTC-aware，
研究脚本用 ``tz_localize(None)`` 得北京墙钟。两边直接取 ``.dt.hour`` 会差
8 小时，导致「白盘 9–15」在生产实际扫北京 17–23 的 bar。本文件钉死：

  * aware UTC → 北京墙钟 naive；naive（研究侧）逐字不变；
  * 白盘时段门按北京小时判定（15:00 / 21:00 都排除，14:55 保留）；
  * 扫描当下不是白盘时，不产生订单意图。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from app.strategies.five_min.indicators import (
    DEFAULT_CFG, attach_indicators, beijing_naive, trading_date,
)
from app.strategies.five_min.runner import session_now_ok
from app.strategies.five_min.signals import scan_signals


def test_beijing_naive_converts_utc_but_keeps_naive():
    aware = pd.Series(pd.to_datetime([
        "2026-11-27 07:00:00+00:00",   # 北京 15:00
        "2026-11-27 13:00:00+00:00",   # 北京 21:00
    ]))
    out = beijing_naive(aware)
    assert not isinstance(out.dtype, pd.DatetimeTZDtype)
    assert out.dt.hour.tolist() == [15, 21]
    assert out.iloc[0] == pd.Timestamp("2026-11-27 15:00:00")

    naive = pd.Series(pd.to_datetime(["2026-11-27 14:55:00", "2026-11-27 09:05:00"]))
    assert beijing_naive(naive).equals(naive)


def _one_cross_ctx(last_utc: str) -> pd.DataFrame:
    """造一根 close 上穿 EMA21 的 bar（UTC-aware dt），放在 last_utc。"""
    end = pd.Timestamp(last_utc)
    dts = [end - pd.Timedelta(minutes=5 * k) for k in range(5, -1, -1)]
    close = np.array([100.0, 100.0, 100.0, 100.0, 100.0, 101.0])
    n = len(close)
    return pd.DataFrame({
        "dt": dts, "open": close, "high": close + 0.5, "low": close - 0.5,
        "close": close, "ema_f": np.full(n, 100.5), "ema_s": np.full(n, 99.0),
        "dif": np.full(n, 0.2), "dea": np.zeros(n), "hist": np.full(n, 0.5),
        "atr": np.full(n, 1.0), "daily_dir": np.ones(n),
    })


def test_session_gate_uses_beijing_hour_even_with_utc_ctx():
    # UTC 06:55 = 北京 14:55（当日倒数第二根）→ 允许
    sigs = scan_signals(_one_cross_ctx("2026-11-27 06:55:00+00:00"), DEFAULT_CFG)
    assert len(sigs) == 1 and sigs[0].side == 1
    assert str(sigs[0].dt) == "2026-11-27 14:55:00"
    # UTC 07:00 = 北京 15:00（当日最后一根，next_open 落夜盘）→ 排除
    assert scan_signals(_one_cross_ctx("2026-11-27 07:00:00+00:00"), DEFAULT_CFG) == []
    # UTC 13:00 = 北京 21:00（夜盘）→ 排除；这正是 CL-20261129-09 想排除的 15:00
    assert scan_signals(_one_cross_ctx("2026-11-27 13:00:00+00:00"), DEFAULT_CFG) == []


def test_attach_indicators_normalizes_dt_and_trading_date():
    dts = pd.to_datetime([
        "2026-11-27 14:50:00+00:00", "2026-11-27 14:55:00+00:00",
        "2026-11-27 15:00:00+00:00",
    ])
    bars = pd.DataFrame({
        "dt": dts, "open": [10.0, 10.0, 10.0], "high": [11.0, 11.0, 11.0],
        "low": [9.0, 9.0, 9.0], "close": [10.0, 10.0, 10.0],
        "volume": [1, 1, 1], "oi": [0, 0, 0],
    })
    daily = pd.DataFrame({"date": pd.to_datetime(["2026-11-26"]),
                          "close": [10.0]})
    ctx = attach_indicators(bars, daily, DEFAULT_CFG)
    assert ctx["dt"].dt.tz is None
    assert ctx["dt"].iloc[-1] == pd.Timestamp("2026-11-27 23:00:00")
    # 北京 09:05 不能被 UTC 小时 <3 的规则归到前一交易日
    assert trading_date(pd.Timestamp("2026-11-27 01:05:00+00:00")) == \
        pd.Timestamp("2026-11-27")


def test_session_now_ok_uses_beijing_clock():
    assert session_now_ok(datetime(2026, 11, 30, 9, 5)) is True
    assert session_now_ok(datetime(2026, 11, 30, 14, 55)) is True
    assert session_now_ok(datetime(2026, 11, 30, 15, 0)) is False
    assert session_now_ok(datetime(2026, 11, 30, 21, 5)) is False
    # aware UTC 01:05 = 北京 09:05 → 允许
    assert session_now_ok(datetime(2026, 11, 30, 1, 5, tzinfo=timezone.utc)) is True
    assert session_now_ok(datetime(2026, 11, 30, 13, 5, tzinfo=timezone.utc)) is False
    # 自定义 session 半开区间同样生效
    assert session_now_ok(datetime(2026, 11, 30, 21, 5), {"session": (20, 23)}) is True


def test_guard_5m_dt_beijing_caliber_wired():
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "scripts" / "ops"))
    import guard_invariants as gi

    class Ctx:
        def scalar(self, sql, **params):
            if "to_char" in sql:
                return 23   # DB 侧北京小时
            return pd.Timestamp("2026-11-27 23:00:00+08:00")

    ok, label, obs, detail = gi._c_5m_dt_beijing_caliber(Ctx())
    assert ok, f"{label}: {obs} {detail}"
    assert "db_bucket_beijing=Y" in obs

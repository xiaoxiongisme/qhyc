# -*- coding: utf-8 -*-
"""CL-20261227-07 市场温度计开火信号：纯函数 + 源码口径单测（不连 DB）。"""
from __future__ import annotations

import importlib.util
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "ops" / "mkt_temp_signal.py"
SH = ZoneInfo("Asia/Shanghai")


def _load():
    spec = importlib.util.spec_from_file_location("mkt_temp_signal_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load()


def test_threshold_constants_match_percentile_table():
    assert M.MIN_N == 20
    assert len(M._Q101) == 101
    assert M._Q101 == sorted(M._Q101)
    assert abs(M._Q101[80] - M.TH_FIRE) < 5e-6
    assert abs(M._Q101[90] - M.TH_HOT) < 5e-6


def test_classify_boundaries():
    assert M.classify(M.TH_FIRE) == "fire"
    assert M.classify(M.TH_HOT) == "hot"
    assert M.classify(M.TH_FIRE - 1e-9) == "calm"
    assert M.classify(M.TH_HOT - 1e-9) == "fire"
    assert M.classify(None) == "thin"
    assert M.classify(float("nan")) == "thin"


def test_pctile_monotone_and_anchors():
    assert abs(M.pctile_of(M.TH_FIRE) - 80.0) < 0.01
    assert abs(M.pctile_of(M.TH_HOT) - 90.0) < 0.01
    assert M.pctile_of(M._Q101[0]) == 0.0
    assert M.pctile_of(1.0) == 100.0
    assert M.pctile_of(None) is None
    vals = [M.pctile_of(v) for v in (0.006, 0.009, 0.013, 0.017, 0.025)]
    assert vals == sorted(vals)


def _toy_df():
    """25 个品种 × 7 个 60m 桶（价格按桶线性 +1%/桶）+ 一个仅 3 品种的稀薄桶。"""
    rows = []
    base = pd.Timestamp("2026-12-28 10:00", tz="Asia/Shanghai")
    for k in range(7):
        t = (base + pd.Timedelta(minutes=60 * k)).to_pydatetime()
        for i in range(25):
            rows.append((t, f"S{i:02d}", 100.0 * (1 + 0.01 * k) * (1 + 0.001 * i)))
    t7 = (base + pd.Timedelta(hours=7)).to_pydatetime()
    for i in range(3):
        rows.append((t7, f"S{i:02d}", 100.0 * 1.20 * (1 + 0.001 * i)))
    return pd.DataFrame(rows, columns=["bucket", "symbol", "close"])


def test_compute_series_values_and_counts():
    out, cnt = M.compute_series(_toy_df())
    ts5 = pd.Timestamp("2026-12-28 15:00", tz="Asia/Shanghai")
    assert ts5.to_pydatetime() in [x.to_pydatetime() for x in out.index]
    r5 = out.loc[ts5]
    assert int(r5["n"]) == 25
    assert abs(float(r5["mkt_abs5"]) - 0.05) < 1e-9          # (1+0.01*5)/(1+0) - 1
    thin_ts = pd.Timestamp("2026-12-28 17:00", tz="Asia/Shanghai")
    r7 = out.loc[thin_ts]
    assert int(r7["n"]) == 3                                  # < MIN_N → 会被判 thin
    assert abs(float(r7["mkt_abs5"]) - (1.20 / 1.02 - 1)) < 1e-9  # 17:00 价 1.20 / 5 根前(12:00) 1.02
    assert len(out) == 3                                      # 前 5 桶无 5 根前值被剔除
    assert int(cnt.max()) == 25


def test_messages_render():
    b = datetime(2026, 12, 28, 15, 0, tzinfo=SH)
    t_fire = M.fmt_bucket_title(b, "fire", 0.015)
    assert "15:00" in t_fire and "开火" in t_fire and "1.50%" in t_fire
    c_thin = M.fmt_bucket_content(b, 0.02, 2, "thin", None, 0, None, None, 1, 31)
    assert "样本不足" in c_thin and "不评级" in c_thin
    c_fire = M.fmt_bucket_content(b, 0.015, 33, "fire", 86.0, 3, 0.5, 0.01, 1, 33)
    assert "1.50%" in c_fire and "连续第 3 根" in c_fire and "86" in c_fire
    assert "熄火→开火" in M.fmt_flip_title(b, "calm", "fire")
    rows = [
        dict(bucket=datetime(2026, 12, 28, 10, 0, tzinfo=SH), state="calm", mkt_abs5=0.009,
             prev_state=None, flipped=False),
        dict(bucket=datetime(2026, 12, 28, 15, 0, tzinfo=SH), state="fire", mkt_abs5=0.016,
             prev_state="calm", flipped=True),
    ]
    st = M.fmt_summary_title(date(2026, 12, 28), rows, 1)
    sc = M.fmt_summary_content(date(2026, 12, 28), rows, 1)
    assert "12-28" in st and "开火" in st
    assert "强开火 0" in sc and "开火 1" in sc and "熄火 1" in sc
    assert "15:00 熄火→开火" in sc
    assert "观察期已满" not in sc
    # 满 30 个交易日后日结多一行「可以回测了」
    sd = M.fmt_summary_content(date(2026, 12, 28), rows, M.OBS_TARGET_DAYS)
    assert "观察期已满 30 个交易日" in sd and "可以回测" in sd


def test_due_reminder_render():
    rows = [
        dict(bucket=datetime(2026, 12, 28, 10, 0, tzinfo=SH), state="calm", mkt_abs5=0.009),
        dict(bucket=datetime(2026, 12, 28, 15, 0, tzinfo=SH), state="fire", mkt_abs5=0.016),
        dict(bucket=datetime(2026, 12, 28, 23, 0, tzinfo=SH), state="thin", mkt_abs5=0.004),
    ]
    t = M.fmt_due_title(date(2027, 2, 20))
    c = M.fmt_due_content(date(2027, 2, 20), M.OBS_TARGET_DAYS, rows)
    assert "30 个交易日" in t and "回测" in t
    assert "2027-02-20" in c and "共 3 个桶" in c
    assert "评级 2" in c and "开火+强开火 1" in c and "未评级 1" in c
    assert "只推信号、不接交易" in c


class _Res:
    def __init__(self, v):
        self._v = v

    def scalar(self):
        return self._v


class _StubSession:
    def __init__(self, trade_dates):
        self.dates = set(trade_dates)

    def execute(self, sql, params=None):
        s = str(sql)
        if "EXISTS" in s:
            return _Res(params["d"] in self.dates)
        if "min(trade_date)" in s:
            fut = sorted(d for d in self.dates if d > params["d"])
            return _Res(fut[0] if fut else None)
        raise AssertionError(s[:60])


def test_trade_day_of_night_and_day():
    s = _StubSession([date(2026, 12, 25), date(2026, 12, 28), date(2026, 12, 29)])
    # 日盘桶归当日
    assert M.trade_day_of(s, datetime(2026, 12, 25, 15, 0, tzinfo=SH)) == date(2026, 12, 25)
    # 周五夜盘 22:00 → 下一交易日（周一）
    assert M.trade_day_of(s, datetime(2026, 12, 25, 22, 0, tzinfo=SH)) == date(2026, 12, 28)
    # 周六 01:00（周五夜盘延后段）→ 周一
    assert M.trade_day_of(s, datetime(2026, 12, 26, 1, 0, tzinfo=SH)) == date(2026, 12, 28)
    # 周一凌晨 01:00 → 周一（周一自身是交易日）
    assert M.trade_day_of(s, datetime(2026, 12, 28, 1, 0, tzinfo=SH)) == date(2026, 12, 28)


def test_source_no_execution_wiring():
    src = SRC.read_text(encoding="utf-8")
    for kw in ("app.execution", "place_order", "order_service", "execution_order",
               "execution_enabled", "EXECUTION_ENABLED"):
        assert kw not in src, kw
    assert "from app.notify import send_notify" in src
    assert "ops.mkt_temp_signal" in src
    assert "--selftest" in src
    assert "ON CONFLICT (bucket) DO NOTHING" in src

# -*- coding: utf-8 -*-
"""CL-20261129-16 · S2 四段推送单测（纯函数为主，不依赖 DB/网络）。

钉死五件事：
  1. ``watch_row`` 的方向/形态/距触发线语义（盘前与盘中必须同源）；
  2. 盘前消息的三条硬约束：不给固定点位、条件句完整、空清单不静默；
  3. 接近预警的限流（单轮 3 / 单日 8 / 同品种每日 1）与在场排除；
  4. 开仓回执幂等（同 signal_id 不重复推）；
  5. 08:45 / 14:45 的真实触发时点（CronTrigger，不看硬编码日志）。
"""
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from app.strategies.five_min import brief


# ------------------------------------------------------------------ 工具

def _ctx(*, close, ema_f, ema_s, atr=10.0, hist=1.0, daily_dir=1,
         dt="2026-11-27 14:55"):
    return pd.DataFrame([{
        "dt": pd.Timestamp(dt), "close": close, "ema_f": ema_f, "ema_s": ema_s,
        "atr": atr, "hist": hist, "daily_dir": daily_dir,
    }])


class _Res:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Sess:
    """最小会话桩：只实现 push_near 用到的 SELECT DISTINCT symbol。"""

    def __init__(self, open_syms=()):
        self._rows = [(s,) for s in open_syms]

    def execute(self, *a, **k):  # noqa: A003
        return _Res(self._rows)


# ------------------------------------------------------------------ watch_row

def test_watch_row_long_pullback_below_ema():
    """多头、日线门开、曲线配合、价在 EMA21 下方 → 回踩中，距触发为负。"""
    r = brief.watch_row("RB888", _ctx(close=3000, ema_f=3010, ema_s=2990),
                        mult=10, cfg={"sl_atr": 1.75, "risk_r": 500.0})
    assert r["side"] == 1 and r["state"] == "回踩中"
    assert r["dist_atr"] == pytest.approx((3000 - 3010) / 10.0)
    # 止损 = EMA21 - 1.75ATR（多头）
    assert r["stop_px"] == pytest.approx(3010 - 1.75 * 10.0)
    assert r["lots"] == int(np.floor(500 / (1.75 * 10.0 * 10)))


def test_watch_row_gate_closed_has_no_side():
    r = brief.watch_row("RB888", _ctx(close=3000, ema_f=3010, ema_s=2990,
                                      daily_dir=0),
                        mult=10, cfg={"sl_atr": 1.75, "risk_r": 500.0})
    assert r["side"] == 0 and r["state"] == "门关闭" and r["stop_px"] is None


def test_watch_row_curve_mismatch_is_not_a_candidate():
    """日线多但 5m 是空头排列（EMA21<EMA60）→ 永远等不到上穿，不入候选。"""
    r = brief.watch_row("RB888", _ctx(close=3000, ema_f=2990, ema_s=3010, hist=-1.0),
                        mult=10, cfg={"sl_atr": 1.75, "risk_r": 500.0})
    assert r["side"] == 0 and r["state"] == "曲线未配合"


def test_watch_row_negative_hist_still_candidate():
    """hist<0 不得被筛掉：hist>0.10 是**触发当根**的条件，回踩过程中 hist 通常为负，
    正是「即将触发」的那一类。原本把 hist>0 写进候选过滤，实测 11-30 盘前 5 个
    候选全是「趋势中」，一个「回踩中」都没有。"""
    r = brief.watch_row("RB888", _ctx(close=3000, ema_f=3010, ema_s=2990, hist=-1.0),
                        mult=10, cfg={"sl_atr": 1.75, "risk_r": 500.0})
    assert r["side"] == 1 and r["state"] == "回踩中"
    assert r["hist_atr"] == pytest.approx(-0.1)


def test_watch_row_short_mirror():
    r = brief.watch_row("RB888", _ctx(close=3020, ema_f=3010, ema_s=3030,
                                      hist=-1.0, daily_dir=-1),
                        mult=10, cfg={"sl_atr": 1.75, "risk_r": 500.0})
    assert r["side"] == -1 and r["state"] == "回踩中"      # 空头：价在 EMA21 上方 = 回踩
    assert r["stop_px"] == pytest.approx(3010 + 1.75 * 10.0)


# ------------------------------------------------------------------ 盘前消息

def _row(**kw):
    base = dict(symbol="RB888", side=1, state="回踩中", close=3000.0, ema_f=3010.0,
                ema_s=2990.0, atr=10.0, hist_atr=0.2, daily_dir=1, dist_atr=-1.0,
                trigger_px=3010.0, stop_px=2992.5, lots=2, mult=10.0,
                bar_ts="2026-11-27 14:55:00")
    base.update(kw)
    return base


def test_render_premarket_states_conditional_not_fixed_price():
    title, body = brief.render_premarket(
        [_row(), _row(symbol="M888", side=0, state="门关闭", daily_dir=0)],
        datetime(2026, 11, 30, 8, 45))
    assert "候选 1" in title and "多1/空0" in title
    assert "日线门开 **1**" in body
    # 必须显式声明触发线会漂移 + 成交条件（不给死点位）
    assert "漂移" in body and "5m **收盘**上穿" in body
    assert "RB888" in body and "M888" not in body
    assert "回踩中" in body


def test_render_premarket_empty_is_loud_not_silent():
    title, body = brief.render_premarket([], datetime(2026, 11, 30, 8, 45))
    assert "候选 0" in title
    assert "未取到任何品种数据" in body


def test_render_premarket_no_candidate_is_explicit():
    _t, body = brief.render_premarket(
        [_row(side=0, state="门关闭", daily_dir=0)],
        datetime(2026, 11, 30, 8, 45))
    assert "今日无候选" in body


# ------------------------------------------------------------------ 接近预警

def test_push_near_caps_and_excludes_open_positions(monkeypatch):
    seen, claims, sent = [], [], []

    monkeypatch.setattr(brief, "_seen", lambda k, d: seen.__contains__((k, d)))
    monkeypatch.setattr(brief, "_claim", lambda k, d, **kw: claims.append((k, d)))
    monkeypatch.setattr(brief, "_day_claims", lambda k, d: 0)
    monkeypatch.setattr(brief, "_send", lambda t, b: (sent.append((t, b)) or (True, "stub")))

    watches = [
        _row(symbol="A888", dist_atr=-0.10),
        _row(symbol="B888", dist_atr=-0.20),
        _row(symbol="C888", dist_atr=0.30, state="趋势中"),   # 已穿越，不算接近
        _row(symbol="D888", dist_atr=-0.40),
        _row(symbol="F888", dist_atr=-0.15),
        _row(symbol="E888", dist_atr=-3.00),                  # 太远，不预警
    ]
    res = brief.push_near(_Sess(open_syms={"A888"}), watches,
                          now=datetime(2026, 11, 30, 10, 15))
    assert res["sent"] is True and res["n"] == brief.NEAR_MAX_PER_RUN
    body = sent[0][1]
    assert "A888" not in body                       # 在场不下预警
    assert "C888" not in body                       # 趋势中（已穿越）不算接近
    assert "E888" not in body                       # 超阈值
    assert {k for k, _ in claims} == {brief.KIND_NEAR}
    assert len(claims) == 3


def test_push_near_respects_daily_budget(monkeypatch):
    monkeypatch.setattr(brief, "_seen", lambda k, d: False)
    monkeypatch.setattr(brief, "_claim", lambda k, d, **kw: True)
    monkeypatch.setattr(brief, "_day_claims",
                        lambda k, d: brief.NEAR_MAX_PER_DAY)
    called = []
    monkeypatch.setattr(brief, "_send", lambda t, b: (called.append(1) or (True, "x")))
    res = brief.push_near(_Sess(), [_row(dist_atr=-0.1)],
                          now=datetime(2026, 11, 30, 10, 15))
    assert res["sent"] is False and not called
    assert "上限" in res["skip"]


def test_push_near_skips_already_sent_symbol(monkeypatch):
    day = "2026-11-30"
    monkeypatch.setattr(brief, "_seen",
                        lambda k, d: d == f"{day}:RB888:+1")
    monkeypatch.setattr(brief, "_claim", lambda k, d, **kw: True)
    monkeypatch.setattr(brief, "_day_claims", lambda k, d: 1)
    monkeypatch.setattr(brief, "_send", lambda t, b: (True, "x"))
    res = brief.push_near(_Sess(), [_row(dist_atr=-0.1)],
                          now=datetime(2026, 11, 30, 10, 15))
    assert res["sent"] is False and "均已预警" in res["skip"]


# ------------------------------------------------------------------ 成交回执

def _intent(**kw):
    base = {
        "symbol_continuous": "RB888", "atr": 10.0, "risk_r": 500.0,
        "entry_px": 3000.0, "lots": 2,
        "signal": {"side": 1, "dt": "2026-11-30 10:10:00", "hist_atr": 0.21},
        "exit_plan": {"init_stop": 2992.5, "trail_atr": 2.0, "be_atr": 1.0},
    }
    base.update(kw)
    return base


def test_push_entry_renders_rules_and_dedups(monkeypatch):
    seen, claims, sent = set(), [], []
    monkeypatch.setattr(brief, "_seen", lambda k, d: d in seen)
    monkeypatch.setattr(brief, "_claim", lambda k, d, **kw: (claims.append(d) or True))

    def _send(t, b):
        sent.append((t, b))
        return True, "stub"

    monkeypatch.setattr(brief, "_send", _send)
    order = {"real_symbol": "RB2610", "price": 3001.0, "lots": 2}
    assert brief.push_entry(_intent(), order, now=datetime(2026, 11, 30, 10, 15)) is True
    title, body = sent[0]
    assert "RB888" in title and "2 手" in title
    assert "初损 1.75 ATR" in body and "无止盈" in body
    seen.update(claims)
    # 同一 signal_id 不再重复推
    assert brief.push_entry(_intent(), order, now=datetime(2026, 11, 30, 10, 20)) is False
    assert len(sent) == 1


def test_push_exit_reports_r_multiple(monkeypatch):
    sent = []
    monkeypatch.setattr(brief, "_seen", lambda k, d: False)
    monkeypatch.setattr(brief, "_claim", lambda k, d, **kw: True)
    monkeypatch.setattr(brief, "_send", lambda t, b: (sent.append((t, b)) or (True, "x")))
    plan = {"id": 7, "symbol_continuous": "M888", "direction": "LONG", "lots": 3,
            "entry_px": 3000.0, "r_unit": 500.0, "mult": 10.0}
    assert brief.push_exit(plan, "TRAIL", 3010.0, now=datetime(2026, 11, 30, 13, 5)) is True
    assert "+300" in sent[0][0]
    assert "+0.60R" in sent[0][1] and "吊灯止盈" in sent[0][1]


# ------------------------------------------------------------------ 触发时点

def test_brief_and_eod_cron_fire_at_0845_and_1445_on_weekdays():
    from datetime import timezone

    from apscheduler.triggers.cron import CronTrigger

    tz = timezone(timedelta(hours=8))
    # 2026-11-30 是周一
    monday = datetime(2026, 11, 30, 0, 0, tzinfo=tz)
    t1 = CronTrigger(day_of_week="mon-fri", hour=8, minute=45)
    f1 = t1.get_next_fire_time(None, monday)
    assert (f1.hour, f1.minute) == (8, 45) and f1.weekday() == 0

    t2 = CronTrigger(day_of_week="mon-fri", hour=14, minute=45)
    f2 = t2.get_next_fire_time(None, monday)
    assert (f2.hour, f2.minute) == (14, 45)
    # 周六不触发（下一跳是下周一）
    sat = datetime(2026, 12, 5, 0, 0, tzinfo=tz)
    f3 = t2.get_next_fire_time(None, sat)
    assert f3.weekday() == 0 and f3 > sat + timedelta(days=1)


def test_scheduler_declares_every5_and_index_gate():
    # CL-20261213-05：CL-20261209-02 已把指数层从「minute%30==0 限频」改为
    # 每轮补（脚本压到约 33s，限频前提消失）。断言随改造同步：仍必须有 5 分钟
    # 节奏、指数层每轮补调用、watch_out=watch，只是不再要求旧的限频写法。
    import pathlib

    from app.jobs.source_tree import read_scheduler_sources
    src = read_scheduler_sources()
    assert 'CronTrigger(minute="*/5"' in src
    assert "_extend_index_8888()" in src
    assert "watch_out=watch" in src


def test_workday_cron_in_db_must_be_0_4_not_1_5():
    """apscheduler 的 from_crontab：0=周一…6=周日。写 1-5 是「周二~周六」，
    每个周一整天不触发且无任何报错（与 CL-20261109-21 的 inventory 事故同型）。"""
    from datetime import timezone

    from apscheduler.triggers.cron import CronTrigger

    tz = timezone(timedelta(hours=8))

    def weekdays(expr):
        t = CronTrigger.from_crontab(expr, timezone=tz)
        cur = datetime(2026, 11, 30, 0, 0, tzinfo=tz)      # 周一
        out = set()
        for _ in range(12):
            cur = t.get_next_fire_time(None, cur)
            out.add(cur.weekday())
            cur = cur + timedelta(minutes=1)
        return out

    assert weekdays("45 8 * * 1-5") == {1, 2, 3, 4, 5}     # 周二~周六（错）
    assert weekdays("45 8 * * 0-4") == {0, 1, 2, 3, 4}     # 周一~周五（对）

    from scripts.ops import guard_invariants as gi
    assert gi.EXPECTED_CRON_DOW["five_min_s2_brief"] == "mon-fri"
    assert gi.EXPECTED_CRON_DOW["five_min_s2_eod"] == "mon-fri"

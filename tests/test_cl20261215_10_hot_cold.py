# -*- coding: utf-8 -*-
"""CL-20261215-10：5m 热/冷分层（闭合桶等待、热合约采集、冷层窗口）单测。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.ingest import trading_window as tw

_REPO = Path(__file__).resolve().parents[1]


def _bj(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=tw._SH_TZ)


def test_cold_layer_window_three_windows():
    # 02:30 夜盘最后闭合桶仍热路径；冷层 02:45 起（与热桶错开）
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 2, 29))
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 2, 30))
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 2, 44))
    assert tw.is_cold_layer_window(_bj(2026, 12, 15, 2, 45))
    assert tw.is_cold_layer_window(_bj(2026, 12, 15, 8, 49))
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 8, 50))
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 11, 59))
    assert tw.is_cold_layer_window(_bj(2026, 12, 15, 12, 0))
    assert tw.is_cold_layer_window(_bj(2026, 12, 15, 12, 59))
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 13, 0))
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 15, 59))
    assert tw.is_cold_layer_window(_bj(2026, 12, 15, 16, 0))
    assert tw.is_cold_layer_window(_bj(2026, 12, 15, 19, 59))
    assert not tw.is_cold_layer_window(_bj(2026, 12, 15, 20, 0))
    # 周五夜盘延续到周六 02:30：06:30 仍在冷窗口（不看交易日历）
    assert tw.is_cold_layer_window(_bj(2026, 12, 19, 6, 30))


def test_bucket_close_boundary_only_real_session_closes():
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 9, 0)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 9, 5)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 10, 15)) is True
    # 10:16-10:30 源无分钟（小节休息），10:20/10:30 不是桶边界
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 10, 20)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 10, 30)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 10, 35)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 11, 30)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 11, 35)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 13, 30)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 13, 35)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 15, 0)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 15, 5)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 20, 55)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 21, 5)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 23, 55)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 16, 0, 0)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 16, 2, 30)) is True
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 16, 2, 35)) is False
    assert tw.is_bucket_close_boundary(_bj(2026, 12, 15, 9, 7)) is False


class _Ctx:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def rows(self, sql, **params):
        return self._rows

    def scalar(self, sql, **params):
        if callable(self._scalar):
            return self._scalar(sql)
        return self._scalar


def _load_guard():
    import sys
    sys.path.insert(0, str(_REPO / "scripts" / "ops"))
    import guard_invariants as gi
    return gi


def test_scan_timing_guard_pins_wiring_and_task_dict():
    gi = _load_guard()
    ctx = _Ctx(rows=[
        ("cron_fetch_contract_hot", "*/5 * * * *", True,
         "docker exec qhyc-api python scripts/fetch_contract_1min.py --hot --workers 6"),
        ("cron_fetch_1min", "*/15 * * * *", True,
         "docker exec qhyc-api python scripts/fetch_contract_1min.py "
         "--cold-only --with-index --workers 8"),
    ])
    ok, label, obs, detail = gi._c_5m_scan_timing_wired(ctx)
    assert ok, f"{label}: {obs} {detail}"
    assert "db_hot_task=Y" in obs and "db_cold_task=Y" in obs
    assert "s2_gate_wired=Y" in obs and "exit_gate_wired=Y" in obs
    assert "mb_no_inline_extend=Y" in obs


def test_data_cadence_guard_reflects_cold_index_split():
    gi = _load_guard()
    ctx = _Ctx(rows=[
        ("minute_and_bars", "*/5 * * * *"),
        ("five_min_s2_scan", "*/5 * * * *"),
    ])
    ok, label, obs, detail = gi._c_5m_data_cadence(ctx)
    assert ok, f"{label}: {obs} {detail}"
    assert "hot_no_index_extend=Y" in obs
    assert "cold_index_wired=Y" in obs


def test_closed_bar_lag_guard_passes_and_catches_stuck(monkeypatch):
    gi = _load_guard()
    monkeypatch.setattr(tw, "is_collection_window", lambda *_a, **_k: True)
    now = datetime(2026, 12, 15, 9, 10, 20)
    good_rows = [("EB888", datetime(2026, 12, 15, 9, 10), datetime(2026, 12, 15, 9, 10))]
    ok, _label, obs, detail = gi._c_5m_closed_bar_lag(
        _Ctx(rows=good_rows, scalar=now))
    assert ok, f"{obs} {detail}"

    # 期望桶 09:10 已收盘 130s，bar 仍停在 09:05 → FAIL
    late_now = datetime(2026, 12, 15, 9, 12, 10)
    bad_rows = [("EB888", datetime(2026, 12, 15, 9, 10), datetime(2026, 12, 15, 9, 5))]
    ok, _label, obs, detail = gi._c_5m_closed_bar_lag(
        _Ctx(rows=bad_rows, scalar=late_now))
    assert not ok and "EB888" in detail, f"{obs} {detail}"

    # 刚收盘 40s 内允许在途/未完成，不误报
    ok, _l, _o, _d = gi._c_5m_closed_bar_lag(
        _Ctx(rows=bad_rows, scalar=datetime(2026, 12, 15, 9, 10, 40)))
    assert ok


def test_require_fresh_safe_allows_in_progress_with_complete_bucket(monkeypatch):
    from app.data import bar5m_gate as gate
    from datetime import timedelta, timezone

    tz = timezone(timedelta(hours=8))
    mm = {"FG888": datetime(2026, 11, 21, 14, 32, tzinfo=tz)}
    bm = {"FG888": datetime(2026, 11, 21, 14, 35, tzinfo=tz)}
    now = datetime(2026, 11, 21, 14, 35, tzinfo=tz)

    # 无 session：旧语义保持不变（IN_PROGRESS 仍拒绝）
    allowed, rows = gate.require_fresh_safe(mm, mm, bm, now=now, max_age_min=None)
    assert allowed == [] and rows[0].status == "IN_PROGRESS"

    monkeypatch.setattr(gate, "bucket_minute_status", lambda *_a, **_k: "OK")
    allowed, rows = gate.require_fresh_safe(
        mm, mm, bm, now=now, max_age_min=None, session=object())
    assert allowed == ["FG888"] and rows[0].status == "OK" and rows[0].ok

    monkeypatch.setattr(gate, "bucket_minute_status",
                        lambda *_a, **_k: "MINUTE_SET_MISSING")
    allowed, rows = gate.require_fresh_safe(
        mm, mm, bm, now=now, max_age_min=None, session=object())
    assert allowed == [] and rows[0].status == "MINUTE_SET_MISSING"
    assert not rows[0].ok

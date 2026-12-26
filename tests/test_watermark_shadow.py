# -*- coding: utf-8 -*-
"""S5 5m 水位影子实验组单测：休市不进 WATCHING、超时记 skipped、达标只旁路写库、绝不下单。"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.jobs import watermark_shadow as ws

SH = ZoneInfo("Asia/Shanghai")


def test_lunch_and_close_boundaries_never_enter_watching():
    # 11:30 午休收盘、10:15 小节休市、15:00 收盘、02:30 夜盘收盘均不是 trading bucket
    for dt in [(11, 30), (10, 15), (15, 0), (2, 30)]:
        assert ws.is_trading_bucket(datetime(2026, 12, 28, dt[0], dt[1], tzinfo=SH)) is False
    # 午休段内与开盘瞬间也不进
    assert ws.is_trading_bucket(datetime(2026, 12, 28, 11, 35, tzinfo=SH)) is False
    assert ws.is_trading_bucket(datetime(2026, 12, 28, 9, 0, tzinfo=SH)) is False
    # 普通交易中 5m 桶（周一 09:25、11:25、13:35）为 True
    for dt in [(9, 25), (11, 25), (13, 35)]:
        assert ws.is_trading_bucket(datetime(2026, 12, 28, dt[0], dt[1], tzinfo=SH)) is True


def test_idle_non_trading_bucket_zero_sql(monkeypatch):
    monkeypatch.setattr(ws, "_switch_on", lambda *a, **k: True)
    ws._DONE_BUCKETS.clear()
    calls = []

    monkeypatch.setattr(ws, "session_scope", lambda: calls.append("session") or _DummyCtx())
    monkeypatch.setattr(ws, "probe_watermark",
                        lambda s, tb, syms: calls.append("probe") or _probe(False, 0.5))
    assert ws.run_shadow_tick(datetime(2026, 12, 28, 11, 30, 5, tzinfo=SH)) == "idle_non_trading_bucket"
    assert calls == []  # 非交易桶完全零 SQL
    assert ws.run_shadow_tick(datetime(2026, 12, 28, 9, 25, 1, tzinfo=SH)) == "watching"
    assert calls == ["session", "probe"]  # 合法交易桶正常探针


def _probe(ready: bool, cov: float = 0.96):
    return {"probe_ms": 1.2, "ready_syms": 23, "expected_syms": 24, "coverage": cov,
            "watermark_reached": ready, "covered_until": None, "ready": ready}


def test_deadline_timeout_records_skipped_not_failed_and_streak(monkeypatch):
    monkeypatch.setattr(ws, "_switch_on", lambda *a, **k: True)
    ws._DONE_BUCKETS.clear()
    rec = []
    monkeypatch.setattr(ws, "probe_watermark", lambda s, tb, syms: _probe(False, 0.5))
    monkeypatch.setattr(ws, "session_scope", lambda: _DummyCtx())
    monkeypatch.setattr(ws, "_shadow_scan_snapshot",
                        lambda tb, now: (_ for _ in ()).throw(AssertionError("超时桶不得跑信号扫描")))
    monkeypatch.setattr(ws, "_record_result", lambda tb, now, st, rs, p, sn: rec.append((st, rs)))

    # 周一 09:25 桶，09:26:31（91s > 日盘 deadline 90s）
    assert ws.run_shadow_tick(datetime(2026, 12, 28, 9, 26, 31, tzinfo=SH)) == "skipped_watermark_timeout"
    assert rec == [("skipped", "watermark_timeout")]
    assert ws.run_shadow_tick(datetime(2026, 12, 28, 9, 26, 33, tzinfo=SH)) == "already_done"


def test_ready_bucket_records_triggered_and_shadow_scan_only(monkeypatch):
    monkeypatch.setattr(ws, "_switch_on", lambda *a, **k: True)
    ws._DONE_BUCKETS.clear()
    rec = []
    monkeypatch.setattr(ws, "probe_watermark", lambda s, tb, syms: _probe(True, 1.0))
    monkeypatch.setattr(ws, "session_scope", lambda: _DummyCtx())
    monkeypatch.setattr(ws, "_shadow_scan_snapshot", lambda tb, now: {"mode": "s2_readonly_scan", "count": 0, "intents": []})
    monkeypatch.setattr(ws, "_record_result", lambda tb, now, st, rs, p, sn: rec.append((st, rs, sn["mode"])))
    # 09:25 桶 09:25:04 达标（远早于墙钟 +75s 旧等待）
    assert ws.run_shadow_tick(datetime(2026, 12, 28, 9, 25, 4, tzinfo=SH)) == "triggered_watermark_ready"
    assert rec == [("triggered", "watermark_ready", "s2_readonly_scan")]


def test_source_never_calls_order_submission():
    src = open(ws.__file__, encoding="utf-8").read()
    # 注释/文档之外，代码体内无 submit_sim_order 调用
    code_lines = [l for l in src.splitlines() if not l.strip().startswith("#")]
    body = "\n".join(code_lines).split('"""', 2)[2]
    assert "submit_sim_order(" not in body
    assert "_submit_five_min_sim_order(" not in body


class _DummyCtx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

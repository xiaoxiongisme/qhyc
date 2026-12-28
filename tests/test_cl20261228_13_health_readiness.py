# -*- coding: utf-8 -*-
"""CL-20261228-13：/health readiness 时间剪枝，防 S2 回执探针超时。"""
from __future__ import annotations

from datetime import date, timedelta

from app.api.routers import health as health_mod


class _FakeConn:
    def __init__(self):
        self.sql = ""
        self.params = {}

    def execute(self, stmt, params=None):
        self.sql = str(stmt)
        self.params = params or {}
        return self

    def one(self):
        return (53, date.today() - timedelta(days=3))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeEngine:
    def __init__(self):
        self.rec = _FakeConn()

    def connect(self):
        return self.rec


def test_readiness_uses_time_pruning(monkeypatch):
    eng = _FakeEngine()
    monkeypatch.setattr(health_mod, "get_engine", lambda: eng)
    rd = health_mod._readiness()
    assert "trade_date >= :cutoff" in eng.rec.sql
    assert "symbol = ANY(:targets)" in eng.rec.sql
    assert "IN :targets" not in eng.rec.sql
    assert isinstance(eng.rec.params["cutoff"], date)
    assert eng.rec.params["cutoff"] <= date.today() - timedelta(days=14)
    assert rd["ready_symbols"] == 53

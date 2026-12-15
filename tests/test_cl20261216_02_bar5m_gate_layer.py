# -*- coding: utf-8 -*-
"""CL-20261216-02：bar5m_gate 指数层分钟分层取值 + 盘中时段跨零点判据单测。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from app.data.bar5m_gate import load_minute_max

_REPO = Path(__file__).resolve().parents[1]


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self):
        self.calls = []

    def execute(self, stmt, params):
        sql = str(stmt)
        self.calls.append((sql, dict(params)))
        if "layer = 'index'" in sql:
            return _Result([("RB8888", datetime(2026, 12, 15, 15, 0))])
        return _Result([("RB888", datetime(2026, 12, 16, 0, 5))])


def test_load_minute_max_splits_index_and_continuous():
    s = _FakeSession()
    out = load_minute_max(s, ["RB888", "RB8888", "AU8888"])
    assert len(s.calls) == 2
    index_calls = [c for c in s.calls if "layer = 'index'" in c[0]]
    cont_calls = [c for c in s.calls if "layer = 'index'" not in c[0]]
    assert len(index_calls) == 1 and len(cont_calls) == 1
    assert sorted(index_calls[0][1]["syms"]) == ["AU8888", "RB8888"]
    assert sorted(cont_calls[0][1]["syms"]) == ["RB888"]
    assert "l0_raw.minute_bar" in index_calls[0][0]
    assert "public.minute_bar" in cont_calls[0][0]
    assert out["RB8888"] == datetime(2026, 12, 15, 15, 0)
    assert out["RB888"] == datetime(2026, 12, 16, 0, 5)
    assert "AU8888" not in out


def test_session_window_wrap_fix_wired():
    src = (_REPO / "app" / "ingest" / "synthesizer.py").read_text(encoding="utf-8")
    assert "(st <= _now < et) if et > st" in src
    assert "nd and (_now >= st or _now < et)" in src

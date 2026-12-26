"""CL-20261226-24：权益同步 noop 分类与盘前门持仓/权益 fail-closed 契约测试。"""
from __future__ import annotations

from datetime import date, timedelta

from app.risk import preopen_gate as pg
from scripts.ops import upsert_equity as ue


def test_classify_sync_rows_distinguishes_noop_and_delta():
    d1, d2 = date(2026, 10, 26), date(2026, 10, 27)
    rows = [(d1, 30000.0, "acct", "M"), (d2, 30120.0, "acct", "M")]
    cls = ue._classify_sync_rows(rows, {d1: 30000.0, d2: 30000.0})
    assert cls["new_dates"] == []
    assert cls["changed_dates"] == [d2]
    assert cls["unchanged_dates"] == [d1]
    assert cls["is_noop"] is False

    noop = ue._classify_sync_rows(rows, {d1: 30000.0, d2: 30120.0})
    assert noop["is_noop"] is True
    assert noop["max_source_date"] == d2

    fresh = ue._classify_sync_rows([(d2, 30120.0, "acct", "M")], {})
    assert fresh["new_dates"] == [d2] and fresh["is_noop"] is False


class _Res:
    def first(self):
        return None

    def scalar(self):
        return None

    def all(self):
        return []


class _FakeSession:
    def execute(self, *a, **kw):
        return _Res()


def _patch_gate(monkeypatch, *, eq_date: date, snap_date: date | None):
    td = date(2026, 12, 26)
    monkeypatch.setattr(pg, "load_equity", lambda s, a, d: {
        "trade_date": eq_date, "equity": 100000.0, "available": 80000.0,
        "margin_used": 20000.0, "source": "MANUAL"})
    monkeypatch.setattr(pg, "load_positions", lambda s, a, d: [])
    monkeypatch.setattr(pg, "load_position_snapshot_date", lambda s, a, d: snap_date)
    monkeypatch.setattr(pg, "load_rules", lambda s, d, syms: ({}, td - timedelta(days=1)))
    monkeypatch.setattr(pg, "_latest_rule_day", lambda s, d: td - timedelta(days=1))
    monkeypatch.setattr(pg, "margin_rate_history", lambda s, d, p: {})
    monkeypatch.setattr(pg, "notice_changes", lambda s, d, p: [])
    monkeypatch.setattr(pg, "main_contract_mismatch", lambda s, d, syms: [])


def _run(td: date) -> dict:
    return pg.run_gate(_FakeSession(), account="acctA", trade_date=td, session_kind="day")


def _check(res: dict, key: str) -> dict:
    return next(c for c in res["checks"] if c["key"] == key)


def test_missing_snapshot_is_unknown_not_empty_ok(monkeypatch):
    td = date(2026, 12, 26)
    _patch_gate(monkeypatch, eq_date=td, snap_date=None)
    r = _run(td)
    assert _check(r, "positions")["ok"] is False
    assert r["verdict"] == "UNKNOWN"


def test_stale_snapshot_is_unknown(monkeypatch):
    td = date(2026, 12, 26)
    _patch_gate(monkeypatch, eq_date=td, snap_date=td - timedelta(days=20))
    r = _run(td)
    assert _check(r, "positions")["ok"] is False
    assert r["verdict"] == "UNKNOWN"


def test_fresh_snapshot_with_zero_legs_is_true_empty_ok(monkeypatch):
    td = date(2026, 12, 26)
    _patch_gate(monkeypatch, eq_date=td, snap_date=td)
    r = _run(td)
    assert _check(r, "positions")["ok"] is True
    assert _check(r, "positions")["level"] == "OK"
    assert r["verdict"] == "GREEN"


def test_equity_severely_stale_is_unknown_and_moderate_is_yellow(monkeypatch):
    td = date(2026, 12, 26)
    _patch_gate(monkeypatch, eq_date=td - timedelta(days=60), snap_date=td)
    r = _run(td)
    assert _check(r, "equity_fresh")["level"] == "RED"
    assert r["verdict"] == "UNKNOWN"

    _patch_gate(monkeypatch, eq_date=td - timedelta(days=5), snap_date=td)
    r2 = _run(td)
    assert _check(r2, "equity_fresh")["level"] == "YELLOW"
    assert r2["verdict"] == "YELLOW"

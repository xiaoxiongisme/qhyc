# -*- coding: utf-8 -*-
"""CL-20261227-03：fail-open rollback 与 HTTP 拉取事务边界的反向证伪单测。"""
from __future__ import annotations

from datetime import datetime, timezone

from app.ingest import contract_minute_collector as cmc
from app.ingest.l0_write_guard import filter_cross_src_occupied


class PendingRollbackError(Exception):
    """模拟 SQLAlchemy PendingRollbackError。"""


class _Session:
    def __init__(self, fail=False, events=None):
        self.fail = fail
        self.events = events if events is not None else []
        self.rollback_calls = 0
        self.in_tx = False

    def rollback(self):
        self.rollback_calls += 1
        self.in_tx = False
        self.events.append("rollback")

    def execute(self, stmt, params=None):
        self.in_tx = True
        if self.fail:
            raise PendingRollbackError(
                "This Session's transaction has been rolled back due to a previous exception")
        return _EmptyResult()

    def commit(self):
        self.in_tx = False
        self.events.append("commit")


class _EmptyResult:
    def all(self):
        return []


def _rows():
    return [{"symbol": "RB888",
             "ts": datetime(2026, 12, 27, 9, 0, tzinfo=timezone.utc)}]


def test_fail_open_clears_broken_transaction():
    s = _Session(fail=True)
    kept, skipped, failed = filter_cross_src_occupied(s, _rows(), "akshare_1min")
    assert failed is True and skipped == 0 and len(kept) == 1
    assert s.rollback_calls >= 1, "坏事务未回滚，后续 INSERT 必抛 PendingRollbackError"


def test_http_fetch_runs_after_rollback_outside_transaction(monkeypatch):
    events: list[str] = []
    s = _Session(events=events)

    def fake_fetch(spec):
        events.append("fetch" if not s.in_tx else "fetch_IN_TX")
        return spec["symbol"], _rows(), None

    monkeypatch.setattr(cmc, "_fetch_one", fake_fetch)
    st = cmc.ContractMinuteCollector(s, workers=1).collect(
        [{"symbol": "RB888"}], dry_run=True
    )
    assert st["failed"] == 0 and st["rows_fetched"] == 1
    assert events[0] == "rollback"
    assert "fetch" in events and "fetch_IN_TX" not in events

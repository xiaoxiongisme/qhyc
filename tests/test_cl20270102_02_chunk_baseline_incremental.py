# -*- coding: utf-8 -*-
"""CL-20270102-02：压缩块增量基线审计与守卫接线行为级单测。

覆盖：① 仅审计未登记压缩块并逐块物理表校验；② 脏行 fail-loud 且零登记；
③ 只读模式不写库；④ DATA-CHUNK-BASELINE-PINNED 对 cron 缺失/过期如实 FAIL。
"""
from __future__ import annotations

import contextlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.ops import audit_chunk_baseline as ac  # noqa: E402
from scripts.ops.guards.data import _c_data_chunk_baseline_pinned  # noqa: E402


class _Res:
    def __init__(self, rows):
        self._rows = rows

    def scalar(self):
        return self._rows[0][0] if self._rows else None

    def fetchall(self):
        return self._rows


class _FakeSession:
    """按 SQL 语义分派的最小会话：记录脏行校验目标与基线登记。"""

    def __init__(self, chunks, dirty_targets=(), syms=("MA888",)):
        self.chunks = chunks          # [(hs, ht, cs, cn), ...] 已压缩未登记块
        self.dirty_targets = set(dirty_targets)
        self.syms = syms
        self.checked = []
        self.registered = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        params = params or {}
        if "SET LOCAL statement_timeout" in sql:
            return _Res([])
        if "l3_ref.tradable_variety" in sql:
            return _Res([(s,) for s in self.syms])
        if "timescaledb_information.chunks ch" in sql:
            return _Res([(cs, cn) for hs, ht, cs, cn in self.chunks
                         if hs == params["hs"] and ht == params["ht"]])
        if "timescaledb_information.chunks" in sql:
            return _Res([(cs, cn) for hs, ht, cs, cn in self.chunks
                         if hs == params["hs"] and ht == params["ht"]])
        if "INSERT INTO ops.dq_chunk_baseline" in sql:
            self.registered.append((params["hs"], params["ht"], params["ct"],
                                    params["cs"], params["cn"], params["ref"]))
            return _Res([])
        if "SELECT 1 FROM" in sql and "WHERE" in sql:
            target = sql.split("SELECT 1 FROM", 1)[1].split("WHERE", 1)[0].strip()
            self.checked.append(target)
            return _Res([(1,)] if target in self.dirty_targets else [])
        raise AssertionError(f"未预期 SQL: {sql[:160]}")


class _Ctx:
    def __init__(self, rows_by_sql, scalars=None):
        self.rows_by_sql = rows_by_sql
        self.scalars = scalars or {}

    def scalar(self, sql, **params):
        for key, val in self.scalars.items():
            if key in sql:
                return val
        return None

    def rows(self, sql, **params):
        for key, val in self.rows_by_sql.items():
            if key in sql:
                return val
        return []


def _patch_session(monkeypatch, sess):
    @contextlib.contextmanager
    def _scope():
        yield sess
    monkeypatch.setattr(ac, "session_scope", _scope)


def _run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["audit_chunk_baseline.py", *args])
    ac.main()


def test_incremental_audits_only_new_chunks_and_registers(monkeypatch, capsys):
    chunks = [("l1_mkt", "bar_5m", "_timescaledb_internal", "_hyper_68_7034_chunk")]
    sess = _FakeSession(chunks)
    _patch_session(monkeypatch, sess)
    _run_cli(monkeypatch, "--incremental", "--apply", "--only", "volume_nonneg")
    out = capsys.readouterr().out
    assert '"audited_new_chunks": 1' in out
    assert '"incremental": true' in out
    assert sess.checked == ["_timescaledb_internal._hyper_68_7034_chunk"]
    assert len(sess.registered) == 1
    assert sess.registered[0][5] == ac.INCREMENTAL_CL_REF


def test_incremental_dirty_chunk_fail_loud_no_registration(monkeypatch):
    chunks = [("l1_mkt", "bar_5m", "_timescaledb_internal", "_hyper_68_7034_chunk")]
    sess = _FakeSession(chunks, dirty_targets={"_timescaledb_internal._hyper_68_7034_chunk"})
    _patch_session(monkeypatch, sess)
    with pytest.raises(RuntimeError, match="FAIL-LOUD"):
        _run_cli(monkeypatch, "--incremental", "--apply", "--only", "volume_nonneg")
    assert sess.registered == []


def test_incremental_readonly_does_not_register(monkeypatch):
    chunks = [("l1_mkt", "bar_15m", "_timescaledb_internal", "_hyper_69_4220_chunk")]
    sess = _FakeSession(chunks)
    _patch_session(monkeypatch, sess)
    _run_cli(monkeypatch, "--incremental", "--only", "volume_nonneg")
    assert len(sess.checked) == 1
    assert sess.registered == []


def test_guard_fails_when_incremental_cron_disabled():
    ctx = _Ctx({
        "timescaledb_information.chunks ch": [],
        "ops.scheduled_task": [("false", "crontab")],
        "ops.scheduled_task_run": [],
    }, {"information_schema.tables": 1})
    ok, _label, _obs, detail = _c_data_chunk_baseline_pinned(ctx)
    assert not ok
    assert "cron_audit_chunk_baseline" in detail


def test_guard_fails_when_last_success_stale():
    ctx = _Ctx({
        "timescaledb_information.chunks ch": [],
        "ops.scheduled_task": [("true", "crontab")],
        "ops.scheduled_task_run": [("2026-12-26 03:34:00+08", 0, "success")],
    }, {"information_schema.tables": 1,
        "extract(epoch FROM now() - CAST(:ts AS timestamptz))/60.0": 9999.0})
    ok, _label, _obs, detail = _c_data_chunk_baseline_pinned(ctx)
    assert not ok
    assert "120min" in detail


def test_guard_passes_when_cron_wired_and_fresh():
    ctx = _Ctx({
        "timescaledb_information.chunks ch": [],
        "ops.scheduled_task": [("true", "crontab")],
        "ops.scheduled_task_run": [("2027-01-02 21:15:00+08", 0, "success")],
    }, {"information_schema.tables": 1,
        "extract(epoch FROM now() - CAST(:ts AS timestamptz))/60.0": 5.0})
    ok, _label, obs, detail = _c_data_chunk_baseline_pinned(ctx)
    assert ok, detail
    assert "增量cron=fresh" in obs

# -*- coding: utf-8 -*-
"""S4：task_runner PG advisory lock / skipped / rc 透传 / 降级与 SQL 注入防护单测。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "task_runner_s4_under_test", _REPO / "scripts" / "ops" / "task_runner.py")
tr = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(tr)


def _patch_common(monkeypatch):
    runs = []
    monkeypatch.setattr(tr, "_dict_enabled", lambda tid: (True, "enabled"))
    monkeypatch.setattr(tr, "_host_cron_spec", lambda tid: None)
    monkeypatch.setattr(tr, "_psql_query", lambda sql, vars=None, timeout=30: (runs.append((sql, vars)) or (True, "INSERT 0 1")))
    return runs


def test_lock_busy_records_skipped_and_exits_zero(monkeypatch):
    runs = _patch_common(monkeypatch)
    monkeypatch.setattr(tr, "_PgSessionLock", type("L", (), {
        "__init__": lambda self, key: None,
        "acquire": lambda self, timeout=15.0: False,
        "close": lambda self: None,
    }))
    monkeypatch.setattr(tr.sys, "argv", ["task_runner.py", "--task-id", "t_busy",
                                        "--shell-cmd", "exit 99"])
    assert tr.main() == 0
    assert len(runs) == 1
    sql, vars = runs[0]
    assert vars["status"] == "skipped"
    assert vars["exit_code"] == "0"
    assert "reason=locked" in vars["message"]
    assert '"reason": "locked"' in vars["payload"]


def test_lock_acquired_passthrough_exit_code_and_releases(monkeypatch):
    runs = _patch_common(monkeypatch)
    closed = []

    class _FakeLock:
        def __init__(self, key):
            self.key = key

        def acquire(self, timeout=15.0):
            return True

        def close(self):
            closed.append(self.key)

    monkeypatch.setattr(tr, "_PgSessionLock", _FakeLock)
    monkeypatch.setattr(tr, "_FlockFallback", type("F", (), {
        "__init__": lambda self, k: (_ for _ in ()).throw(AssertionError("不应降级")),
    }))
    monkeypatch.setattr(tr.sys, "argv", ["task_runner.py", "--task-id", "t_fail",
                                        "--shell-cmd", "exit 7"])
    assert tr.main() == 7
    assert closed == ["qhyc_tr:t_fail"]
    sql, vars = runs[-1]
    assert vars["status"] == "failed" and vars["exit_code"] == "7"
    assert "NULLIF(:'exit_code', '')::integer" in sql


def test_pg_backend_failure_degrades_to_flock(monkeypatch):
    runs = _patch_common(monkeypatch)
    monkeypatch.setattr(tr, "_PgSessionLock", type("L", (), {
        "__init__": lambda self, k: None,
        "acquire": lambda self, timeout=15.0: (_ for _ in ()).throw(RuntimeError("db down")),
    }))
    fb_closed = []

    class _FakeFlock:
        def __init__(self, k):
            pass

        def acquire(self):
            return True

        def close(self):
            fb_closed.append(1)

    monkeypatch.setattr(tr, "_FlockFallback", _FakeFlock)
    monkeypatch.setattr(tr.sys, "argv", ["task_runner.py", "--task-id", "t_deg",
                                        "--shell-cmd", "true"])
    assert tr.main() == 0
    assert fb_closed == [1]
    _, vars = runs[-1]
    assert vars["status"] == "success"
    assert "mutex_degraded" in vars["message"]
    assert '"lock_backend": "flock_fallback"' in vars["payload"]


def test_invalid_task_id_and_mutex_key_rejected(monkeypatch):
    monkeypatch.setattr(tr.sys, "argv", ["task_runner.py", "--task-id", "a'; DROP TABLE x--", "--shell-cmd", "true"])
    assert tr.main() == 2
    monkeypatch.setattr(tr.sys, "argv", ["task_runner.py", "--task-id", "ok", "--mutex-key", "x';SELECT 1", "--shell-cmd", "true"])
    assert tr.main() == 2


def test_dict_autocreate_uses_crontab_executor(monkeypatch):
    captured = []

    def fake_q(sql, vars=None, timeout=30):
        captured.append((sql, vars))
        if sql.strip().startswith("SELECT"):
            return True, ""
        return True, "INSERT 0 1"

    monkeypatch.setattr(tr, "_psql_query", fake_q)
    ok, why = tr._dict_enabled("new_cron_task")
    assert ok and why == "unregistered_autocreated"
    assert "'crontab', 'unknown'" in captured[1][0]
    assert "'manual'" not in captured[1][0]


def test_static_contract_for_guard():
    src = (_REPO / "scripts" / "ops" / "task_runner.py").read_text(encoding="utf-8")
    for needle in ("def _host_cron_spec(", 'payload["host_cron"]',
                   "CAST(:'payload' AS jsonb)", "pg_try_advisory_lock(hashtextextended(",
                   "APP_NAME = \"qhyc_task_runner\""):
        assert needle in src

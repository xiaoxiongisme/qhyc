# -*- coding: utf-8 -*-
"""CL-20261216-21：补数作业不得把慢查询关在全局分钟管线锁里。

2026-12-16 21:53 实证：continuous_gap_backfill 持锁 214.8s（正常 0.46s），
minute_and_bars 从 21:55 起等待。本测试钉死加固四件套：锁外同口径预检、
锁内 statement_timeout、持锁时长告警、流水留痕。
"""
from __future__ import annotations
from scripts.ops.guards.aggregate import guard_source

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SCHED = _REPO / "app" / "scheduler.py"
_GUARD = _REPO / "scripts" / "ops" / "guard_invariants.py"


def _job() -> str:
    src = _SCHED.read_text(encoding="utf-8")
    return src.split("def _continuous_gap_backfill_job", 1)[1].split("\ndef ", 1)[0]


def _sql(name: str) -> str:
    """直接取模块运行时 TextClause 的 SQL 文本（CL-20261226-20）。

    不再按源码赋值前缀切分（漏掉 f 前缀会切空返回全文），直接读运行时 SQL 对象，
    其文本恰好包含插值后的真实 SQL 口径且不受换行影响。
    """
    import app.scheduler as sch
    return getattr(sch, name).text


def test_detect_runs_before_lock():
    job = _job()
    assert "_CONTINUOUS_GAP_DETECT_SQL).first()" in job
    assert job.find("_CONTINUOUS_GAP_DETECT_SQL") < job.find(
        "with minute_pipeline_lock()"), "预检必须在加锁之前"


def test_detect_caliber_matches_write():
    detect = _sql("_CONTINUOUS_GAP_DETECT_SQL")
    write = _sql("_CONTINUOUS_GAP_SQL")
    for marker in (
        "bool_or(layer = 'contract') AS hc",
        "bool_or(layer = 'continuous') AS h888",
        "WHERE hc AND NOT h888",
    ):
        assert marker in detect, f"预检缺口径 {marker}"
    assert "SELECT v, ts FROM m WHERE hc AND NOT h888" in write


def test_locked_statement_has_timeout():
    job = _job()
    assert "SET LOCAL statement_timeout" in job
    assert "_GAP_BACKFILL_TIMEOUT_SEC" in job
    assert "SET LOCAL jit = off" in job


def test_lock_hold_is_observable():
    job = _job()
    assert "_GAP_LOCK_WARN_SEC" in job and "logger.warning" in job
    assert "lock_held_sec" in job
    assert "time.monotonic()" in job


def test_guard_registers_key():
    src = guard_source()
    assert '"OPS-GAP-BACKFILL-LOCK-GUARD"' in src
    assert "def _c_gap_backfill_lock_guard" in src

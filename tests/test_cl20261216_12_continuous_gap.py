# -*- coding: utf-8 -*-
"""CL-20261216-12：主连分钟缺口自愈作业 + MINUTE-CONTINUOUS-CONTINUITY 守卫。"""
from __future__ import annotations
from scripts.ops.guards.aggregate import guard_source

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def _src(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8")


def test_guard_registered_and_gate_aligned_with_job():
    guard = guard_source()
    assert '"MINUTE-CONTINUOUS-CONTINUITY"' in guard
    fn = guard.split("def _c_minute_continuous_continuity", 1)[1].split("\ndef ", 1)[0]
    from app.jobs.source_tree import read_scheduler_sources
    sched = read_scheduler_sources(_REPO)
    job = sched.split("_CONTINUOUS_GAP_SQL = text", 1)[1].split('"""', 2)[1]
    # 守卫与自愈作业必须对拍同式：contract 有而 continuous 无、1 天窗口
    for tok in ("bool_or(layer = 'contract')", "bool_or(layer = 'continuous')",
                "interval '1 day'", "hc AND NOT h888"):
        assert tok in fn, tok
        assert tok in job, tok
    assert "continuous_gap_backfill" in fn
    assert "n >= 10" in fn  # ≥2 个自愈周期才 FAIL


def test_self_heal_job_registered_and_migration_present():
    from app.jobs.source_tree import has_registered_job, read_scheduler_sources
    sched = read_scheduler_sources(_REPO)
    assert "def _continuous_gap_backfill_job" in sched
    assert has_registered_job(_REPO, "continuous_gap_backfill")
    assert "minute=\"3,8,13,18,23,28,33,38,43,48,53,58\"" in sched
    assert "minute_pipeline_lock()" in sched
    from app.scheduler_jobs import build_job_registry
    assert "continuous_gap_backfill" in {j.job_id for j in build_job_registry()}
    mig = _src("migrations/117_continuous_gap_backfill_scheduled_20261216.sql")
    assert "'continuous_gap_backfill'" in mig
    assert "apscheduler" in mig

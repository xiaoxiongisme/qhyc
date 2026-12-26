"""S1：JobCatalog 骨架 + 统一调度源码/AST 入口（app.jobs.source_tree）单测。"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.jobs.catalog import JobCatalog, JobDef, build_job_catalog
from app.jobs.source_tree import (
    find_function_def,
    find_function_file,
    find_job_declaration,
    get_function_source,
    get_job_decl_source,
    has_registered_job,
    job_decl_id,
    read_scheduler_sources,
    trigger_of_decl,
)

_REPO = Path(__file__).resolve().parents[1]


def test_job_catalog_rejects_duplicate_job_ids():
    j1 = JobDef("dup_job", "app.scheduler:_five_min_scan_job", object())
    j2 = JobDef("dup_job", "app.scheduler:_five_min_s2_scan_job", object())
    with pytest.raises(ValueError, match="重复"):
        JobCatalog((j1, j2))


def test_job_catalog_rejects_retired_fusion_scan():
    j = JobDef("fusion_scan", "app.scheduler:_five_min_scan_job", object())
    with pytest.raises(ValueError, match="退役"):
        JobCatalog((j,))


def test_job_def_add_kwargs_preserves_positional_args_and_trigger():
    trig = object()
    jd = JobDef("ingest_demo", "app.scheduler:_ingest_job", trig, job_args=("pre",), misfire_grace_time=300)
    kw = jd.add_kwargs()
    assert kw["id"] == "ingest_demo" and kw["trigger"] is trig
    assert kw["args"] == ["pre"] and kw["misfire_grace_time"] == 300
    assert kw["max_instances"] == 1 and kw["coalesce"] is True


def test_source_tree_ignores_comment_strings_and_scans_jobs_dir(tmp_path):
    (tmp_path / "app" / "jobs").mkdir(parents=True)
    (tmp_path / "app" / "scheduler.py").write_text(
        '# fake declaration in comment: id="ghost_job"\n'
        'NOTE = \'id="also_ghost"\'\n'
        'def _top_job():\n    return 1\n',
        encoding="utf-8",
    )
    (tmp_path / "app" / "jobs" / "alpha.py").write_text(
        'from apscheduler.triggers.cron import CronTrigger\n'
        'def _moved_job():\n    return 42\n'
        'DECL = JobDef("real_moved_job", "app.jobs.alpha:_moved_job", CronTrigger(minute="*/5"))\n',
        encoding="utf-8",
    )
    assert has_registered_job(tmp_path, "real_moved_job") is True
    assert has_registered_job(tmp_path, "ghost_job") is False
    assert has_registered_job(tmp_path, "also_ghost") is False
    assert find_function_def(tmp_path, "_moved_job") is not None
    assert find_function_file(tmp_path, "_moved_job").name == "alpha.py"
    assert "return 42" in get_function_source(tmp_path, "_moved_job")
    seg = get_job_decl_source(tmp_path, "real_moved_job")
    assert seg.startswith("JobDef(") and 'minute="*/5"' in seg
    # 拼接文本仍是合法 AST，且函数位置不破坏 ast.get_source_segment
    combined = read_scheduler_sources(tmp_path)
    tree = ast.parse(combined)
    assert any(isinstance(n, ast.FunctionDef) and n.name == "_moved_job" for n in ast.walk(tree))


def test_real_catalog_declarations_cover_key_guard_targets():
    for jid in ("l0_eod_reconcile", "five_min_exit_scan", "five_min_s2_scan",
                "v5x_close_scan", "v5x_backfill", "v5x_snapshot", "kpi_daily_snapshot",
                "reap_stale_running_periodic", "continuous_gap_backfill", "roll_segment_build",
                "s2_manual_tick", "s2_manual_plan", "s2_manual_review"):
        assert has_registered_job(_REPO, jid), f"catalog 缺作业 {jid}"
    assert not has_registered_job(_REPO, "fusion_scan")
    assert find_function_def(_REPO, "_continuous_gap_backfill_job") is not None
    assert find_function_def(_REPO, "_reap_stale_running_periodic") is not None
    trig = trigger_of_decl(find_job_declaration(_REPO, "v5x_close_scan"))
    assert isinstance(trig, ast.Call) and getattr(trig.func, "id", None) == "OrTrigger"
    fb = trigger_of_decl(find_job_declaration(_REPO, "factor_value_b_daily"))
    kw = {k.arg: k.value.value for k in fb.keywords if k.arg in ("hour", "minute")}
    assert kw == {"hour": 19, "minute": 15}
    assert job_decl_id(find_job_declaration(_REPO, "s2_manual_tick")) == "s2_manual_tick"


def test_build_job_catalog_cloud_sync_mode_returns_only_sync_job():
    class _Env:
        TZ = "Asia/Shanghai"

    class _S:
        env = _Env()
        cron_specs = ()

    cat = build_job_catalog(settings=_S(), switch_on=lambda k, e=None, d=False: False, cloud_sync_mode=True)
    assert cat.mode == "cloud_sync" and cat.job_ids == {"cloud_local_sync"}

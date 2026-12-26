# -*- coding: utf-8 -*-
"""S2（CL-20261226-34）scheduler 薄壳与 catalog 投影结构契约测试（不冻结业务代码文本）。"""
from __future__ import annotations

import inspect
import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_scheduler_thin_shell_and_jobs_module_sizes():
    sched_lines = (REPO / "app/scheduler.py").read_text(encoding="utf-8").splitlines()
    assert len(sched_lines) < 400, f"app/scheduler.py 仍有 {len(sched_lines)} 行（须 <400）"
    for p in sorted((REPO / "app/jobs").glob("*.py")):
        if p.name == "__init__.py":
            continue
        n = len(p.read_text(encoding="utf-8").splitlines())
        assert n < 600, f"{p.relative_to(REPO)} 为 {n} 行（须 <600）"


def test_catalog_handlers_resolve_and_reexport_identity():
    import app.scheduler as sched
    from app.jobs.catalog import build_job_catalog, resolve_handler

    cat = build_job_catalog()
    assert len(cat) > 0
    for jd in cat:
        fn = resolve_handler(jd.handler)
        assert callable(fn)
        assert inspect.getsource(fn)
        if jd.handler.startswith("app.jobs.") and ":" in jd.handler:
            mod_name, func_name = jd.handler.split(":", 1)
            assert fn.__module__ == mod_name, f"{jd.job_id} handler 模块与声明不符"
            # app.scheduler 显式 re-export 与定义模块指向同一函数对象（外部打桩/import 兼容）
            assert getattr(sched, func_name) is fn, f"scheduler re-export 漂移: {func_name}"


def test_file_relative_paths_keep_app_root_after_move():
    import app
    from app.jobs.notify_format import _CAL_PATH
    from app.jobs.runtime import _scripts_dir

    app_root = Path(app.__file__).resolve().parents[1]
    assert _scripts_dir() == app_root / "scripts"
    assert _scripts_dir().is_dir(), f"脚本目录不存在: {_scripts_dir()}"
    assert _CAL_PATH == str(app_root / "runtime" / "trade_calendar.json")


def test_job_registry_projects_catalog_and_monitored_invariant():
    from app.jobs.catalog import build_job_catalog
    from app.scheduler_jobs import build_job_registry, monitored_jobs

    cat = build_job_catalog()
    reg = build_job_registry()
    assert monitored_jobs() == [j for j in reg if j.task_run_based and j.active]

    expected_keys = set()
    monitored_expected = {}
    for jd in cat:
        if jd.task_run_based:
            monitored_expected[jd.job_id] = (jd.task_type, jd.label)
            expected_keys.add(jd.job_id)
        for key, tt, lb in jd.extra_task_runs:
            expected_keys.add(key)
            if jd.task_run_based and jd.default_enabled:
                monitored_expected[key] = (tt, lb)

    # 所有写 task_run 的目录作业及其 extra_task_runs 流水键均须被心跳监控覆盖（分母非空）
    assert monitored_expected, "monitored_jobs 期望分母为空（拒绝空集假一致）"
    got = {j.job_id: (j.task_type, j.label) for j in monitored_jobs()}
    assert got == monitored_expected
    assert expected_keys.issubset({j.job_id for j in reg})

    # data_selfcheck_daily 不再硬编码 active=False：在目录里时按其声明投影
    dc = cat.by_id("data_selfcheck_daily")
    if dc is not None:
        dspec = next(j for j in reg if j.job_id == "data_selfcheck_daily")
        assert dspec.active is bool(dc.default_enabled)
        assert dspec.task_run_based is False


def test_retired_fusion_scan_job_removed_everywhere():
    from app.jobs.catalog import RETIRED_JOB_IDS
    from app.jobs.source_tree import find_function_def, has_registered_job

    assert "fusion_scan" in RETIRED_JOB_IDS
    assert find_function_def(REPO, "_fusion_scan_job") is None
    assert not has_registered_job(REPO, "fusion_scan")

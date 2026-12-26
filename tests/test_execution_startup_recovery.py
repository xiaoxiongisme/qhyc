# -*- coding: utf-8 -*-
"""CL-20261205-06：启动恢复按角色接线，SIM 不得跨进程回查。"""
from __future__ import annotations

from app.execution import execution_runtime


def test_api_sim_skips_recovery(monkeypatch):
    monkeypatch.setattr(execution_runtime, "broker_mode", lambda: "sim")
    monkeypatch.setattr(
        execution_runtime, "recover_on_boot",
        lambda: (_ for _ in ()).throw(AssertionError("API 不应查询 scheduler 的 SIM 订单簿")),
    )
    assert execution_runtime.recover_on_startup(role="api") == 0


def test_scheduler_sim_runs_recovery(monkeypatch):
    monkeypatch.setattr(execution_runtime, "broker_mode", lambda: "sim")
    monkeypatch.setattr(execution_runtime, "recover_on_boot", lambda: 7)
    assert execution_runtime.recover_on_startup(role="scheduler") == 7


def test_api_real_broker_runs_recovery(monkeypatch):
    monkeypatch.setattr(execution_runtime, "broker_mode", lambda: "http")
    monkeypatch.setattr(execution_runtime, "recover_on_boot", lambda: 3)
    assert execution_runtime.recover_on_startup(role="api") == 3


def test_startup_entrypoints_are_wired():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    from app.jobs.source_tree import read_scheduler_sources
    scheduler = read_scheduler_sources(root)
    assert "recover_on_startup(role=settings.env.ROLE or \"api\")" in main
    assert "recover_on_startup(role=settings.env.ROLE or \"scheduler\")" in scheduler
    assert main.index("recover_on_startup(role=") < main.index("    yield")
    assert scheduler.index("recover_on_startup(role=") < scheduler.index("        sched.start()")

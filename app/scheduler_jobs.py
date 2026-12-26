# -*- coding: utf-8 -*-
"""周期性作业注册清单（从 JobCatalog 投影，不再手工双写）。

历史背景（2026-10-13 整改）：心跳巡检 `_check_job_heartbeat` 原先从 `task_run` 历史反推
作业清单，因命名分类不全反复误报；改为读调度器注册清单 `monitored_jobs()`。
S2（CL-20261226-34）后，唯一事实源进一步收敛为 `app/jobs/catalog.py::build_job_catalog()`：
本模块只做 `JobDef -> JobSpec` 投影（含 `extra_task_runs` 如 ingest 联动写的 `predict_<lbl>`
流水键），删除原手工列表中 `data_selfcheck_daily` 硬编码 `active=False` 等镜像漂移。

契约：
- `JobSpec` 字段与 `key` 属性保持不变，`monitored_jobs()` 返回 `task_run_based and active` 的作业。
- 新增/退役/改频作业只改 `app/jobs/catalog.py`，心跳清单与调度注册自动同源。
"""
from __future__ import annotations

from dataclasses import dataclass

_GAP_DAILY = 3
_GAP_INVENTORY = 4
_GAP_WEEKLY = 9
_GAP_MONTHLY = 40


@dataclass(frozen=True)
class JobSpec:
    """一个已注册的周期作业（与 JobDef 心跳契约字段一一对应）。"""

    job_id: str
    task_type: str
    label: str
    expected_gap_days: int
    active: bool
    task_run_based: bool

    @property
    def key(self) -> str:
        return f"{self.task_type}:{self.label}" if self.label else self.task_type


def build_job_registry() -> list[JobSpec]:
    """由当前配置下的 JobCatalog 投影全部作业心跳契约；catalog 不可用时返回空表不抛错。"""
    try:
        from app.jobs.catalog import build_job_catalog
        catalog = build_job_catalog()
    except Exception:  # noqa: BLE001 —— 配置异常时不拖垮调度器启动
        return []

    jobs: list[JobSpec] = []
    for jd in catalog:
        gap = jd.heartbeat_gap_days if jd.heartbeat_gap_days is not None else _GAP_DAILY
        active = bool(jd.default_enabled)
        jobs.append(JobSpec(jd.job_id, jd.task_type, jd.label, gap, active, bool(jd.task_run_based)))
        for key, task_type, label in jd.extra_task_runs:
            jobs.append(JobSpec(key, task_type, label, gap, active, True))
    return jobs


def monitored_jobs() -> list[JobSpec]:
    """心跳巡检实际监控的作业（写 task_run 且当前配置激活）。"""
    return [j for j in build_job_registry() if j.task_run_based and j.active]

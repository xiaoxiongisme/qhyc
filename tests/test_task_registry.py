"""app/ops/task_registry 契约测试（2026-10-14，迁移 043 配套）。

覆盖四类防静默失效纪律（本项目头号缺陷类型）：
  1. 字典表不可读 → task_enabled 按 default 放行且绝不抛错；
  2. task_id 未登记 → task_enabled 按 default 放行（WARNING 一次）；
  3. 流水记录前**同事务自动补字典行**——未登记任务的运行证据不得因外键丢失；
  4. record_execution 异常记 failed 并**原样重抛**（不掩盖真实错误）；
  5. 字典禁用的 apscheduler 作业被移除；运行流水监听装上 4 类事件。

全 fake 内存库，不需要真实 Postgres（对齐 tests/test_scheduler_switch.py 的注入法）。
"""
from __future__ import annotations

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.ops import task_registry as tr


# -----------------------------------------------------------
# 内存 fake（模拟 ops 两张表的最小行为）
# -----------------------------------------------------------
class _Result:
    def __init__(self, scalar=None, scalars=None, rows=None):
        self._scalar = scalar
        self._scalars = scalars or []
        self._rows = rows or []

    def scalar(self):
        return self._scalar

    def scalars(self):
        return iter(self._scalars)

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, store: dict):
        self.store = store  # {"tasks": {...}, "runs": [...], "raise_on": set()}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        pass

    def execute(self, stmt, params=None):
        sql = str(stmt)
        p = params or {}
        tasks = self.store["tasks"]
        runs = self.store["runs"]

        if "SELECT enabled FROM ops.scheduled_task" in sql:
            row = tasks.get(p.get("id"))
            return _Result(scalar=None if row is None else row["enabled"])
        if "SELECT 1 FROM ops.scheduled_task" in sql:
            return _Result(scalar=1 if p.get("id") in tasks else None)
        if sql.strip() == "SELECT task_id, schedule, enabled FROM ops.scheduled_task":
            return _Result(rows=[(k, v.get("schedule", "unknown"), v.get("enabled", True))
                                 for k, v in tasks.items()])
        if "SELECT task_id FROM ops.scheduled_task" in sql and "enabled = false" in sql:
            return _Result(scalars=[k for k, v in tasks.items() if v.get("enabled") is False])
        if "INSERT INTO ops.scheduled_task " in sql:
            tasks[p["id"]] = {
                "enabled": True, "executor": p.get("executor"),
                "schedule": p.get("schedule", "unknown"),
                "purpose": p.get("purpose", ""),
            }
            return _Result()
        if "INSERT INTO ops.scheduled_task_run" in sql and "RETURNING id" in sql:
            run = {"id": len(runs) + 1, "task_id": p["task_id"], "status": p.get("status", "running")}
            runs.append(run)
            return _Result(scalar=run["id"])
        if "UPDATE ops.scheduled_task_run" in sql:
            for r in runs:
                if r["id"] == p.get("id"):
                    r["status"] = p["status"]
                    r["message"] = p.get("message")
            return _Result()
        raise AssertionError(f"fake 未覆盖的 SQL: {sql[:120]}")


class _FakeFactory:
    def __init__(self, store: dict):
        self.store = store

    def __call__(self):
        return _FakeSession(self.store)


@pytest.fixture
def store():
    return {"tasks": {}, "runs": []}


@pytest.fixture(autouse=True)
def _patch(monkeypatch, store, tmp_path):
    monkeypatch.setattr("app.core.db.get_session_factory", lambda: _FakeFactory(store))
    monkeypatch.setenv("QHYC_REGISTRY_SNAPSHOT", str(tmp_path / "registry_snapshot.json"))
    monkeypatch.setattr(tr, "LAST_REGISTRY_DEGRADED", False)
    tr._CONFIG_ERRORS.clear()
    tr._reset_warn_once()


# -----------------------------------------------------------
# task_enabled
# -----------------------------------------------------------
def test_enabled_true_from_dict(store):
    store["tasks"]["t1"] = {"enabled": True, "executor": "apscheduler"}
    assert tr.task_enabled("t1", default=False) is True


def test_enabled_false_from_dict(store):
    store["tasks"]["t1"] = {"enabled": False, "executor": "apscheduler"}
    assert tr.task_enabled("t1", default=True) is False


def test_unregistered_falls_back_to_default(store):
    assert tr.task_enabled("nope", default=True) is True
    assert tr.task_enabled("nope", default=False) is False


def test_table_unavailable_never_raises(monkeypatch):
    def _boom():
        raise RuntimeError("relation ops.scheduled_task does not exist")

    monkeypatch.setattr("app.core.db.get_session_factory", _boom)
    # fail-open：表不可读按调用方 default 放行，且绝不抛错
    assert tr.task_enabled("t1", default=False) is False
    assert tr.task_enabled("t1", default=True) is True


def test_disabled_apscheduler_jobs_cross_executor(store):
    """S3（CL-20261226-36）：禁用集合跨 executor 只按 task_id，不再被 manual/crontab 标签绕过。"""
    store["tasks"].update({
        "a": {"enabled": False, "executor": "apscheduler"},
        "b": {"enabled": True, "executor": "apscheduler"},
        "c": {"enabled": False, "executor": "crontab"},
        "v5x_scan": {"enabled": False, "executor": "manual"},   # 旧 bug：manual 标签假禁真跑
    })
    assert tr.disabled_apscheduler_jobs() == {"a", "c", "v5x_scan"}


# -----------------------------------------------------------
# 流水记录：自动补字典行（FK 防丢证据）
# -----------------------------------------------------------
def test_record_start_autocreates_task_row(store):
    run_id = tr.record_start("brand_new_job", payload={"k": 1})
    assert run_id == 1
    assert "brand_new_job" in store["tasks"]           # 自动补行
    assert "待补录" in store["tasks"]["brand_new_job"]["purpose"]
    assert store["runs"][0]["status"] == "running"


def test_record_run_full(store):
    store["tasks"]["t"] = {"enabled": True}
    tr.record_run("t", "success", exit_code=0, message="ok")
    assert len(store["runs"]) == 1
    assert store["runs"][0]["status"] == "success"


def test_record_finish_updates_status(store):
    store["tasks"]["t"] = {"enabled": True}
    rid = tr.record_start("t")
    tr.record_finish(rid, "failed", message="boom")
    assert store["runs"][0]["status"] == "failed"
    assert store["runs"][0]["message"] == "boom"


def test_record_finish_none_run_id_noop(store):
    tr.record_finish(None, "success")   # 不得抛错
    assert store["runs"] == []


def test_record_start_db_failure_returns_none(monkeypatch):
    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr("app.core.db.get_session_factory", _boom)
    assert tr.record_start("t") is None   # 记账失败绝不外抛


# -----------------------------------------------------------
# record_execution
# -----------------------------------------------------------
def test_record_execution_success(store):
    store["tasks"]["sp_x"] = {"enabled": True}
    with tr.record_execution("sp_x"):
        pass
    assert store["runs"][0]["status"] == "success"


def test_record_execution_failed_reraises(store):
    store["tasks"]["sp_x"] = {"enabled": True}
    with pytest.raises(ValueError, match="boom"):
        with tr.record_execution("sp_x"):
            raise ValueError("boom")
    assert store["runs"][0]["status"] == "failed"
    assert "boom" in store["runs"][0]["message"]


# -----------------------------------------------------------
# APScheduler 集成
# -----------------------------------------------------------
def test_apply_registry_removes_disabled_jobs(store):
    store["tasks"].update({
        "job_on":  {"enabled": True, "executor": "apscheduler"},
        "job_off": {"enabled": False, "executor": "apscheduler"},
    })
    sched = BlockingScheduler()
    sched.add_job(lambda: None, trigger=IntervalTrigger(seconds=60), id="job_on")
    sched.add_job(lambda: None, trigger=IntervalTrigger(seconds=60), id="job_off")
    tr.apply_registry_to_scheduler(sched)
    ids = {j.id for j in sched.get_jobs()}
    assert ids == {"job_on"}


def test_apply_registry_table_unavailable_keeps_all(monkeypatch):
    def _boom():
        raise RuntimeError("no table")

    monkeypatch.setattr("app.core.db.get_session_factory", _boom)
    sched = BlockingScheduler()
    sched.add_job(lambda: None, trigger=IntervalTrigger(seconds=60), id="job_any")
    tr.apply_registry_to_scheduler(sched)   # 不得抛错
    assert {j.id for j in sched.get_jobs()} == {"job_any"}


def test_install_run_recorder_registers_four_listeners():
    sched = BlockingScheduler()
    assert tr.install_run_recorder(sched) is True
    assert len(sched._listeners) == 4


# -----------------------------------------------------------
# S3（CL-20261226-36）：跨 executor 禁用、manual 显式语义、快照降级、幂等
# -----------------------------------------------------------

def _add_cron_job(sched, job_id, minute="5"):
    from apscheduler.triggers.cron import CronTrigger
    sched.add_job(lambda: None, trigger=CronTrigger(minute=minute, timezone=sched.timezone), id=job_id)


def test_cross_executor_removes_manual_labeled_job_never_adds_crontab(store):
    store["tasks"].update({
        "v5x_scan": {"enabled": False, "executor": "manual", "schedule": "5,35 * * * *"},
        "job_on": {"enabled": True, "executor": "manual", "schedule": "7 * * * *"},
        "cron_only_host_task": {"enabled": False, "executor": "crontab", "schedule": "0 1 * * *"},
        "scheduler_resync": {"enabled": False, "executor": "apscheduler", "schedule": "*/30 * * * *"},
    })
    sched = BlockingScheduler()
    _add_cron_job(sched, "v5x_scan", "5,35")
    _add_cron_job(sched, "job_on", "0")
    _add_cron_job(sched, "scheduler_resync", "*/30")

    tr.apply_registry_to_scheduler(sched)
    ids = {j.id for j in sched.get_jobs()}
    # manual 标签禁用的 v5x_scan 真被移除；job_on 保留且改期为字典 '7 * * * *'；
    # crontab 专属 id 绝不 add_job 混进 APScheduler；SYSTEM_JOBS 防自我关停不被移除。
    assert ids == {"job_on", "scheduler_resync"}
    assert "cron_only_host_task" not in ids
    job_on = sched.get_job("job_on")
    assert str(job_on.trigger).startswith("cron[") and "minute='7'" in str(job_on.trigger)


def test_resync_cross_executor_and_idempotent_interval(store):
    store["tasks"].update({
        "v5x_scan": {"enabled": False, "executor": "manual", "schedule": "5,35 * * * *"},
        "reap_stale_running_periodic": {"enabled": True, "executor": "apscheduler", "schedule": "interval:1800"},
        "not_in_sched_new": {"enabled": True, "executor": "apscheduler", "schedule": "0 1 * * *"},
    })
    sched = BlockingScheduler()
    sched.add_job(lambda: None, trigger=IntervalTrigger(minutes=30), id="reap_stale_running_periodic")
    _add_cron_job(sched, "v5x_scan", "5,35")

    calls = []
    orig_resched = sched.reschedule_job
    def _spy(jid, **kw):
        calls.append(jid)
        return orig_resched(jid, **kw)
    sched.reschedule_job = _spy  # type: ignore[method-assign]

    tr.resync_jobs_from_db(sched)
    tr.resync_jobs_from_db(sched)
    tr.resync_jobs_from_db(sched)
    ids = {j.id for j in sched.get_jobs()}
    assert ids == {"reap_stale_running_periodic"}
    assert "not_in_sched_new" not in ids
    assert calls == [], f"IntervalTrigger 已同步却仍重复 reschedule（抖动）: {calls}"
    sig = tr._trigger_sig(sched.get_job("reap_stale_running_periodic").trigger)
    assert sig == "interval[0:30:00]"

    store["tasks"]["reap_stale_running_periodic"]["schedule"] = "interval:600"
    tr.resync_jobs_from_db(sched)
    assert calls == ["reap_stale_running_periodic"]
    assert tr._trigger_sig(sched.get_job("reap_stale_running_periodic").trigger) == "interval[0:10:00]"
    calls.clear()
    tr.resync_jobs_from_db(sched)
    assert calls == []


def test_manual_schedule_on_catalog_job_is_config_error(store):
    store["tasks"]["v5x_backfill"] = {
        "enabled": True, "executor": "manual", "schedule": "manual",
    }
    sched = BlockingScheduler()
    _add_cron_job(sched, "v5x_backfill", "50")
    before = repr(sched.get_job("v5x_backfill").trigger)

    tr._reregister_schedules_from_db(sched)
    assert "v5x_backfill" in tr.registry_config_errors()
    assert repr(sched.get_job("v5x_backfill").trigger) == before  # 不把 manual 当 cron 强解

    store["tasks"]["v5x_backfill"]["schedule"] = "50 8 * * 0-4"
    tr._reregister_schedules_from_db(sched)
    assert "v5x_backfill" not in tr.registry_config_errors()


def test_non_cron_or_trigger_label_keeps_trigger_untouched(store):
    store["tasks"]["v5x_close_scan"] = {
        "enabled": True, "executor": "apscheduler", "schedule": "non-cron:or_trigger",
    }
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.combining import OrTrigger
    sched = BlockingScheduler()
    ot = OrTrigger([CronTrigger(hour=0, minute=0, second=10),
                    CronTrigger(hour=1, minute=0, second=10)])
    sched.add_job(lambda: None, trigger=ot, id="v5x_close_scan")
    before = repr(sched.get_job("v5x_close_scan").trigger)
    tr._reregister_schedules_from_db(sched)
    tr.resync_jobs_from_db(sched)
    assert repr(sched.get_job("v5x_close_scan").trigger) == before


def test_snapshot_fallback_degraded_when_db_down(store, monkeypatch):
    store["tasks"]["v5x_scan"] = {"enabled": False, "executor": "manual", "schedule": "5,35 * * * *"}
    assert tr.disabled_apscheduler_jobs() == {"v5x_scan"}
    assert tr.LAST_REGISTRY_DEGRADED is False

    def _boom():
        raise RuntimeError("db connection refused")
    monkeypatch.setattr("app.core.db.get_session_factory", _boom)
    tr._reset_warn_once()
    assert tr.disabled_apscheduler_jobs() == {"v5x_scan"}  # 本地快照兜底
    assert tr.LAST_REGISTRY_DEGRADED is True

    # 无快照且 DB 挂 → 返回 None（保持原 fail-open 纪律）
    import os
    os.remove(os.environ["QHYC_REGISTRY_SNAPSHOT"])
    assert tr.disabled_apscheduler_jobs() is None


def test_record_start_autocreate_scheduler_executor(store):
    rid = tr.record_start("brand_new_aps_job", executor="apscheduler")
    assert rid == 1
    assert store["tasks"]["brand_new_aps_job"]["executor"] == "apscheduler"


def test_switch_job_consistency_explicit_values_guard():
    from scripts.ops.guards.ops_schedule import _c_switch_job_consistency

    class _C:
        def __init__(self, rows):
            self._rows = rows
            self.sql = ""

        def rows(self, sql, **kw):
            self.sql = sql
            return self._rows

    # internal sw=True tk=False → 假开必须 FAIL
    c1 = _C([("five_min_scan", "five_min_sim_scan_enabled", "internal", True, False)])
    ok1, _, _, _ = _c_switch_job_consistency(c1)
    assert not ok1 and "VALUES" in c1.sql and "replace(" not in c1.sql

    # registration sw=True tk=NULL（字典缺行）→ FAIL
    c2 = _C([("factor_v1v6_daily", "factor_v1v6_enabled", "registration", True, None)])
    assert not _c_switch_job_consistency(c2)[0]

    # internal sw=False tk=True（常驻注册内部开关空转）→ PASS
    c3 = _C([("v5x_snapshot", "v5x_live_enabled", "internal", False, True)])
    assert _c_switch_job_consistency(c3)[0]

    # 空分母 → 拒绝真空 PASS
    c4 = _C([])
    assert not _c_switch_job_consistency(c4)[0]

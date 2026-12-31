# -*- coding: utf-8 -*-
"""定时任务字典与运行流水（2026-10-14 用户需求落地）。

背景
----
用户 2026-10-14 要求：把所有定时任务（数据库内跑的 TimescaleDB 作业、crontab
系统任务、APScheduler 作业、systemd 常驻服务）和存储过程统一登记到数据库字典表
``ops.scheduled_task``，后期定时任务通过字典表控制；每次运行的成败记录落
``ops.scheduled_task_run``，供查询对账。DDL 见 ``migrations/043_scheduled_task_registry.sql``。

本模块是代码侧唯一入口，提供四类能力：

1. **注册门** :func:`task_enabled` —— APScheduler 注册前查字典 ``enabled``；
   字典明确禁用则不注册（日志显式说明，绝不静默）。
2. **流水记录** :func:`record_run` / :func:`record_execution` —— 每次执行的
   start/finish/成败落 ``ops.scheduled_task_run``。
3. **存储过程执行记录** :func:`call_sp_recorded` / :func:`sp_enabled` ——
   CALL 存储过程同样过字典门并记流水（用户要求"存储过程也需要"）。
4. **APScheduler 监听** :func:`apply_registry_to_scheduler` —— 统一给调度器
   挂：① 字典禁用的作业跨 executor 移除（只按 task_id 求交）；② 按字典 ``schedule`` 列（5 段 cron 或 ``interval:<秒>``）重注册作业
   触发时间，使 DB 成为频率单一真相、覆盖代码硬编码 cron；③ 全部作业的
   SUBMITTED/EXECUTED/ERROR/MISSED 事件落流水（不依赖各作业自己写 task_run）。
5. **周期再同步** :func:`resync_jobs_from_db` —— 由内置 ``scheduler_resync`` 作业
   定时调用，把 ``ops.scheduled_task`` 的频率/禁用变更**即时**应用到运行中的作业，
   免去 ``docker restart qhyc-api`` 才重载的限制（启动时的 ``apply_registry_to_scheduler``
   只跑一次）。已知限制：仅处理"已注册作业"，DB 新增/重新启用作业仍需重启。

防静默失效纪律（本项目头号缺陷类型）
----------------------------------
* 字典表不存在（迁移未应用）→ :func:`task_enabled` 按调用方默认值放行并
  **一次性 WARNING**；记录类调用跳过并 WARNING，绝不把作业搞挂。
* task_id 未登记 → 记录前**自动补一行最小字典行**（purpose='待补录'）再写
  流水，宁可留下显眼的"待补录"痕迹，也不让运行证据因外键静默丢失。
* 所有记录函数**任何异常只记日志不外抛**——记账失败不能拖垮生产作业。
"""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import text

from app.core.logging import logger

#: 字典/流水不可用时的告警只发一次（避免每作业每次执行都刷屏）
_WARNED: set[str] = set()
_WARN_LOCK = threading.Lock()

#: 系统/运维类作业：永不被字典禁用逻辑移除（避免"自我关停"再同步等基础设施）。
#: 这些作业的"启用"由代码保证，但频率仍可由 DB schedule 调。
SYSTEM_JOBS: set[str] = {"scheduler_resync"}

#: DB 字典最近一次读取是否走了本地快照降级（degraded）与配置错误集合（可观测）。
LAST_REGISTRY_DEGRADED: bool = False
_CONFIG_ERRORS: set[str] = set()


def registry_config_errors() -> set[str]:
    return set(_CONFIG_ERRORS)


def _snapshot_file() -> Path:
    env = os.environ.get("QHYC_REGISTRY_SNAPSHOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "runtime" / "task_registry_snapshot.json"


def _save_snapshot(db: dict[str, dict[str, Any]]) -> None:
    """持久化最近一次成功读取的字典覆盖层快照（内容未变不写盘，异常不影响调度）。"""
    try:
        fp = _snapshot_file()
        payload = json.dumps({"saved_at": datetime.now(timezone.utc).isoformat(), "tasks": db},
                             ensure_ascii=False, sort_keys=True)
        if fp.is_file() and fp.read_text(encoding="utf-8") == payload:
            return
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_suffix(fp.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, fp)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[task_registry] 写本地字典快照失败（不影响本次调度）: {exc}")


def _load_snapshot() -> dict[str, dict[str, Any]] | None:
    try:
        fp = _snapshot_file()
        if not fp.is_file():
            return None
        obj = json.loads(fp.read_text(encoding="utf-8"))
        tasks = obj.get("tasks")
        if not isinstance(tasks, dict):
            return None
        return {
            str(k): {
                "schedule": "" if v.get("schedule") is None else str(v.get("schedule")),
                "enabled": bool(v.get("enabled")),
            }
            for k, v in tasks.items() if isinstance(v, dict)
        }
    except Exception as exc:  # noqa: BLE001
        _warn_once("snapshot_unreadable", f"[task_registry] 本地字典快照不可读: {exc}")
        return None


def _load_overrides_from_db() -> dict[str, dict[str, Any]] | None:
    """读取字典覆盖层（task_id -> schedule/enabled），**不按 executor 过滤**。

    失败时回退最近一次成功快照并置 ``LAST_REGISTRY_DEGRADED=True``（degraded 降级）；
    无快照可用才返回 ``None``。绝不从字典 ``add_job``（调用方只与运行中 job 求交）。
    """
    global LAST_REGISTRY_DEGRADED
    try:
        from app.core.db import get_session_factory

        factory = get_session_factory()
        with factory() as s:
            rows = s.execute(
                text("SELECT task_id, schedule, enabled FROM ops.scheduled_task")
            ).all()
        db = {
            str(r[0]): {
                "schedule": ("" if r[1] is None else str(r[1])),
                "enabled": bool(r[2]),
            }
            for r in rows
        }
        LAST_REGISTRY_DEGRADED = False
        _save_snapshot(db)
        return db
    except Exception as exc:  # noqa: BLE001
        snap = _load_snapshot()
        if snap is not None:
            LAST_REGISTRY_DEGRADED = True
            _warn_once(
                "registry_degraded_snapshot",
                f"[task_registry] 读取 DB 字典失败，启用本地快照降级 degraded=True（{len(snap)} 条）: {exc}",
            )
            return snap
        LAST_REGISTRY_DEGRADED = False
        return None


def _warn_once(key: str, msg: str) -> None:
    with _WARN_LOCK:
        if key not in _WARNED:
            _WARNED.add(key)
            logger.warning(msg)


def _reset_warn_once() -> None:
    """测试用：重置"只警告一次"的去重状态。"""
    with _WARN_LOCK:
        _WARNED.clear()


# ---------------------------------------------------------------------------
# 字典读取（注册门）
# ---------------------------------------------------------------------------

def task_enabled(task_id: str, default: bool = True) -> bool:
    """字典总闸：返回该任务是否启用。

    语义（与迁移 043 注释 D2/D3 一致）：
      * 字典表不存在 / 查询失败 → 返回 ``default``（fail-open，保证不因记账
        基础设施故障全线停摆），并一次性 WARNING；
      * 行存在 → 返回其 ``enabled``；
      * 行不存在 → 返回 ``default``（未登记任务按代码既有行为跑），WARNING 一次。
    """
    from app.core.db import get_session_factory

    try:
        factory = get_session_factory()
        with factory() as s:
            row = s.execute(
                text("SELECT enabled FROM ops.scheduled_task WHERE task_id = :id"),
                {"id": task_id},
            ).scalar()
    except Exception as exc:  # noqa: BLE001 —— 表未建/库不可用都不该拖垮调用方
        _warn_once(
            "registry_unavailable",
            f"[task_registry] ops.scheduled_task 不可读（迁移 043 未应用？）：{exc}；"
            f"task_enabled 全部按代码默认放行",
        )
        return default

    if row is None:
        _warn_once(
            f"unregistered:{task_id}",
            f"[task_registry] task_id={task_id!r} 未登记于 ops.scheduled_task，"
            f"按代码默认 enabled={default} 执行；请在 ops.scheduled_task 中补录 name/purpose/schedule",
        )
        return default
    return bool(row)


def disabled_apscheduler_jobs() -> set[str] | None:
    """返回字典中 ``enabled=false`` 的作业 id 集合（**跨 executor**，只看 task_id 匹配）。

    S3（CL-20261226-36）根因修复：旧版 ``WHERE executor = 'apscheduler'`` 让误标
    ``manual`` 的 APScheduler job（如 ``v5x_scan``）绕过禁用门。executor 只描述归属，
    不参与禁用过滤。调用方仅对 ``sched.get_jobs()`` 现有 id 求交移除，**绝不从字典 add_job**，
    故 ``crontab``/``tsdb_job``/``systemd`` 行不可能被混进 APScheduler。

    表与快照均不可用返回 ``None``（调用方按"无禁用"处理）。
    """
    db = _load_overrides_from_db()
    if db is None:
        _warn_once(
            "registry_unavailable_disabled",
            "[task_registry] 读取禁用清单失败且无本地快照；不移除任何作业",
        )
        return None
    return {tid for tid, rec in db.items() if not rec["enabled"]}


# ---------------------------------------------------------------------------
# 流水记录
# ---------------------------------------------------------------------------

def _ensure_task_row(session: Any, task_id: str, *, executor: str = "manual") -> None:
    """在**同一会话/事务**内确保字典行存在：缺则补一行最小行（fail-loud 留痕）。

    没有这一步，未登记 task_id 的流水会因外键直接插入失败——运行证据静默丢失，
    正是本项目头号缺陷类型。宁可留下显眼的"待补录"痕迹，也不丢证据。
    """
    exists = session.execute(
        text("SELECT 1 FROM ops.scheduled_task WHERE task_id = :id"),
        {"id": task_id},
    ).scalar()
    if exists:
        return
    session.execute(
        text(
            "INSERT INTO ops.scheduled_task "
            "(task_id, name, purpose, executor, schedule) "
            "VALUES (:id, :id, :purpose, :executor, 'unknown') "
            "ON CONFLICT (task_id) DO NOTHING"
        ),
        {
            "id": task_id,
            "executor": executor,
            "purpose": "待补录：由运行记录自动创建，请补全 name/purpose/schedule "
                       "并跑 scripts/ops/sync_task_registry.py",
        },
    )
    logger.warning(
        f"[task_registry] task_id={task_id!r} 未登记，已自动补最小字典行（purpose=待补录）；"
        f"请尽快补全登记信息"
    )


def record_run(
    task_id: str,
    status: str,
    *,
    trigger: str = "auto",
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    duration_s: float | None = None,
    exit_code: int | None = None,
    message: str | None = None,
    payload: dict | None = None,
    host: str | None = None,
) -> int | None:
    """写一条运行流水（一次性记录完整结果）。返回 run id；失败返回 None。

    绝不外抛：记账失败只记日志（生产作业成败不能被记账拖垮）。
    """
    from app.core.db import get_session_factory

    msg = (message or "")[:500] or None
    try:
        factory = get_session_factory()
        with factory() as s:
            _ensure_task_row(s, task_id)
            run_id = s.execute(
                text(
                    "INSERT INTO ops.scheduled_task_run "
                    "(task_id, status, trigger, started_at, finished_at, duration_s, "
                    " exit_code, message, payload, host) "
                    "VALUES (:task_id, :status, :trigger, :started_at, :finished_at, "
                    "        :duration_s, :exit_code, :message, "
                    "        CAST(:payload AS jsonb), :host) "
                    "RETURNING id"
                ),
                {
                    "task_id": task_id,
                    "status": status,
                    "trigger": trigger,
                    "started_at": started_at or datetime.now(timezone.utc),
                    "finished_at": finished_at or datetime.now(timezone.utc),
                    "duration_s": duration_s,
                    "exit_code": exit_code,
                    "message": msg,
                    "payload": _json_dumps(payload or {}),
                    "host": host,
                },
            ).scalar()
            s.commit()
        return int(run_id) if run_id is not None else None
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[task_registry] record_run 失败 task_id={task_id}: {exc}")
        return None


def record_start(
    task_id: str,
    *,
    trigger: str = "auto",
    payload: dict | None = None,
    host: str | None = None,
    executor: str = "manual",
) -> int | None:
    """插入一条 running 流水，返回 run id（供 :func:`record_finish` 更新）。

    CL-20261214-12：按 ``payload.scheduled_run_time`` **幂等**。APScheduler 线程池
    先 ``submit`` 到池、后派发 ``EVENT_JOB_SUBMITTED``，极快作业的 EXECUTED 可能先到
    → 监听器会先补一条终态行；此处若再插一条 running，就会出现「同一次调度两行、
    其中一行永挂 running」。故同一 (task_id, scheduled_run_time) 已有行时直接返回
    None（调用方不再入队），让那次调度只留一条流水。
    """
    from app.core.db import get_session_factory

    srt = (payload or {}).get("scheduled_run_time")
    try:
        factory = get_session_factory()
        with factory() as s:
            _ensure_task_row(s, task_id, executor=executor)
            if srt:
                dup = s.execute(
                    text(
                        "SELECT id FROM ops.scheduled_task_run "
                        "WHERE task_id = :t "
                        "  AND payload->>'scheduled_run_time' = :srt "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"t": task_id, "srt": str(srt)},
                ).scalar()
                if dup is not None:
                    logger.info(
                        f"[task_registry] 同一次调度已有流水，跳过重复 insert "
                        f"task={task_id} srt={srt} run={dup}")
                    return None
            run_id = s.execute(
                text(
                    "INSERT INTO ops.scheduled_task_run "
                    "(task_id, status, trigger, started_at, payload, host) "
                    "VALUES (:task_id, 'running', :trigger, now(), "
                    "        CAST(:payload AS jsonb), :host) "
                    "ON CONFLICT DO NOTHING RETURNING id"
                ),
                {
                    "task_id": task_id,
                    "trigger": trigger,
                    "payload": _json_dumps(payload or {}),
                    "host": host,
                },
            ).scalar()
            s.commit()
        if run_id is None and srt:
            # 唯一索引兜住并发（SUBMITTED/EXECUTED 两个线程同时到达）
            logger.info(
                f"[task_registry] 同一次调度已有流水（唯一索引拦截重复） "
                f"task={task_id} srt={srt}")
        return int(run_id) if run_id is not None else None
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[task_registry] record_start 失败 task_id={task_id}: {exc}")
        return None


def record_finish(
    run_id: int | None,
    status: str,
    *,
    message: str | None = None,
    exit_code: int | None = None,
    payload: dict | None = None,
) -> None:
    """把 running 流水更新为终态。绝不外抛。"""
    if run_id is None:
        return
    from app.core.db import get_session_factory

    msg = (message or "")[:500] or None
    try:
        factory = get_session_factory()
        with factory() as s:
            s.execute(
                text(
                    "UPDATE ops.scheduled_task_run SET "
                    "status = :status, finished_at = now(), "
                    "duration_s = EXTRACT(EPOCH FROM (now() - started_at)), "
                    "exit_code = :exit_code, message = COALESCE(:message, message), "
                    "payload = payload || CAST(:payload AS jsonb) "
                    "WHERE id = :id"
                ),
                {
                    "id": run_id,
                    "status": status,
                    "message": msg,
                    "exit_code": exit_code,
                    "payload": _json_dumps(payload or {}),
                },
            )
            s.commit()
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[task_registry] record_finish 失败 run_id={run_id}: {exc}")


@contextmanager
def record_execution(
    task_id: str,
    *,
    trigger: str = "auto",
    payload: dict | None = None,
    host: str | None = None,
    ensure_registered: bool = True,
) -> Iterator[None]:
    """包住一段执行：进入插 running 行，正常退出记 success，异常记 failed 并重抛。

    ``record_start`` 内部会自动确保字典行存在（缺行补"待补录"最小行），
    ``ensure_registered`` 参数保留仅为兼容旧调用签名，无额外行为。

    用法::

        with record_execution("sp_build_l2_back_adjusted", payload={"freq": f}):
            s.execute(text("CALL l2_adj.sp_build_l2_back_adjusted(:f)"), {"f": f})
    """
    run_id = record_start(task_id, trigger=trigger, payload=payload, host=host)
    try:
        yield
    except Exception as exc:  # noqa: BLE001 —— 记账后原样抛出，不掩盖真实错误
        record_finish(run_id, "failed", message=_exc_tail(exc))
        raise
    record_finish(run_id, "success")


def call_sp_recorded(
    session: Any,
    sql: str,
    params: dict | None = None,
    *,
    task_id: str,
    payload: dict | None = None,
) -> None:
    """在调用方 session 上执行存储过程 SQL，并把成败记入流水。

    与 :func:`record_execution` 的区别：SQL 由调用方给出（含 CALL 语句），
    执行仍在调用方事务内（失败随事务回滚），但流水写独立 session——失败证据
    不随回滚丢失。异常原样抛出。
    """
    with record_execution(task_id, payload=payload or {"sql": sql[:200]}):
        session.execute(text(sql), params or {})


def sp_enabled(task_id: str, default: bool = True) -> bool:
    """存储过程的字典门（与 :func:`task_enabled` 同源，单独命名强调用途）。"""
    return task_enabled(task_id, default=default)


# ---------------------------------------------------------------------------
# APScheduler 集成
# ---------------------------------------------------------------------------

def _parse_db_cron(expr: Any, tz: Any) -> Any | None:
    """把 ``ops.scheduled_task.schedule`` 的 5 段 cron 字符串解析为 CronTrigger。

    仅当字符串为合法 cron（恰好 5 字段、可被 APScheduler 解析）时返回 trigger；
    否则返回 ``None``（调用方沿用代码内硬编码的默认 cron，绝不抛错）。这样即使
    schedule 列仍是早期"目录说明"文本也不会破坏调度。
    """
    if expr is None:
        return None
    expr = str(expr).strip()
    if not expr:
        return None
    # 合法 cron 必须恰好 5 字段（分 时 日 月 周）；否则视为说明文本，忽略
    if len(expr.split()) != 5:
        return None
    try:
        from apscheduler.triggers.cron import CronTrigger

        return CronTrigger.from_crontab(expr, timezone=tz)
    except Exception as exc:  # noqa: BLE001
        _warn_once(
            f"bad_schedule:{expr}",
            f"[task_registry] schedule 列值 {expr!r} 不是合法 cron（已忽略，沿用代码默认）: {exc}",
        )
        return None


def _parse_db_trigger(expr: Any, tz: Any) -> Any | None:
    """解析 DB schedule：支持合法 5 段 cron 与 ``interval:<秒>``；其余返回 ``None``。

    ``manual``、``non-cron:...`` 等说明性文本返回 ``None``（不重写现有触发器），
    但 ``manual`` 在 ``_check_manual_schedule_errors`` 中显式判配置错误告警，绝不静默放过。
    """
    if expr is None:
        return None
    text_expr = str(expr).strip()
    if text_expr.lower().startswith("interval:"):
        raw_sec = text_expr.split(":", 1)[1].strip()
        try:
            sec = float(raw_sec)
            if sec <= 0:
                raise ValueError("interval seconds must be positive")
            from apscheduler.triggers.interval import IntervalTrigger
            return IntervalTrigger(seconds=sec, timezone=tz)
        except Exception as exc:  # noqa: BLE001
            _warn_once(
                f"bad_interval:{text_expr}",
                f"[task_registry] schedule 列 interval 值 {text_expr!r} 非法（忽略）: {exc}",
            )
            return None
    return _parse_db_cron(expr, tz)


def _job_crontab(trigger: Any) -> str | None:
    """返回触发器的稳定签名串，用于与 DB 重算结果做幂等比较。

    直接复用 ``CronTrigger.__repr__``（含 minute/hour/day/month/day_of_week 与
    timezone，字段顺序固定）：两个**同源解析**出的 trigger 其 repr 必相等 → 已同步则
    跳过、不抖动；非 CronTrigger（如 IntervalTrigger）返回 None。
    """
    try:
        from apscheduler.triggers.cron import CronTrigger
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(trigger, CronTrigger):
        return None
    try:
        return repr(trigger)
    except Exception:  # noqa: BLE001
        return None


def _trigger_sig(trigger: Any) -> str | None:
    """跨 CronTrigger / IntervalTrigger 的稳定比较签名（消除 Interval 每 5min 重排抖动）。"""
    c = _job_crontab(trigger)
    if c is not None:
        return c
    try:
        from apscheduler.triggers.interval import IntervalTrigger
        if isinstance(trigger, IntervalTrigger):
            return str(trigger)
    except Exception:  # noqa: BLE001
        return None
    return None


def _check_manual_schedule_errors(db: dict[str, dict[str, Any]], live_ids: set[str]) -> None:
    """DB 写 ``schedule='manual'`` 但代码 ``JobDef`` 非 manual（且已注册运行）→ 配置错误告警。

    绝不把 ``manual`` 当作「静默保留代码 cron 的合法理由」；显式记入
    ``registry_config_errors()`` 并打 ERROR 日志（不抛错搞挂调度器）。
    """
    try:
        from app.jobs.catalog import build_job_catalog
        catalog_ids = {jd.job_id for jd in build_job_catalog() if jd.job_id != "scheduler_resync"}
    except Exception as exc:  # noqa: BLE001
        _warn_once("catalog_import_for_manual_check", f"[task_registry] 读取 JobCatalog 失败: {exc}")
        catalog_ids = set()
    current: set[str] = set()
    for tid in sorted(live_ids):
        rec = db.get(tid)
        if not rec:
            continue
        expr = rec["schedule"].strip().lower()
        if expr == "manual" and tid in catalog_ids:
            current.add(tid)
            if tid not in _CONFIG_ERRORS:
                logger.error(
                    f"[task_registry][CONFIG_ERROR] 作业 {tid} 在 JobCatalog 非 manual，"
                    f"但 DB schedule='manual'（配置错误，请改为真实 5 段 cron 或显式 "
                    f"interval:/non-cron: 规格）"
                )
    _CONFIG_ERRORS.clear()
    _CONFIG_ERRORS.update(current)


def _reregister_schedules_from_db(sched: Any) -> None:
    """按字典 ``schedule`` 列重注册运行中作业触发时间（跨 executor，只与 sched.get_jobs() 求交）。

    DB 为运行时覆盖层：合法 5 段 cron 或 ``interval:<秒>`` 生效；其余保留代码默认
    （其中 ``manual`` 判配置错误并告警）。从不从字典 ``add_job``。
    """
    tz = getattr(sched, "timezone", None)
    db = _load_overrides_from_db()
    if db is None:
        _warn_once(
            "registry_unavailable_schedule",
            "[task_registry] 读取 schedule 列失败（沿用代码默认 cron）",
        )
        return

    jobs = sched.get_jobs()
    _check_manual_schedule_errors(db, {j.id for j in jobs})
    for job in jobs:
        rec = db.get(job.id)
        if not rec:
            continue
        expr = rec["schedule"]
        if not expr or expr.strip().lower() == "manual":
            continue
        trigger = _parse_db_trigger(expr, tz)
        if trigger is None:
            continue
        try:
            cur = _trigger_sig(job.trigger)
            new = _trigger_sig(trigger)
            if cur is not None and cur == new:
                continue
            sched.reschedule_job(job.id, trigger=trigger)
            logger.info(
                f"[task_registry] 作业 {job.id} 触发时间已按字典 schedule={expr!r} 重注册"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"[task_registry] 作业 {job.id} 按 schedule 重注册失败（沿用默认）: {exc}"
            )


def resync_jobs_from_db(sched: Any) -> None:
    """周期再同步：把 DB 的 schedule/enabled 变更应用到运行中的作业（跨 executor）。

    匹配键只用 ``task_id``（去掉旧版 ``WHERE executor='apscheduler'`` 过滤）：
      * enabled=false 且作业当前在跑 → ``remove_job``（:data:`SYSTEM_JOBS` 除外）；
      * 合法 5 段 cron 或 ``interval:<秒>`` 且签名不同 → ``reschedule_job``；
      * **绝不从字典 ``add_job``**：crontab/tsdb_job 行不可能混进 APScheduler，字典新增行
        也不会热插进进程（需进程重启加载代码 handler，这是显式写明的架构限制）；
      * 已按 DB 同步的作业不做任何动作（含 IntervalTrigger 签名比较，幂等无抖动）。
    任何异常只记日志，绝不拖垮调度器。
    """
    tz = getattr(sched, "timezone", None)
    db = _load_overrides_from_db()
    if db is None:
        _warn_once(
            "registry_unavailable_resync",
            "[task_registry] 周期再同步读取失败（跳过本次）",
        )
        return

    jobs = sched.get_jobs()
    _check_manual_schedule_errors(db, {j.id for j in jobs})
    for job in jobs:
        rec = db.get(job.id)
        if rec is None:
            continue  # 纯代码作业（不在字典）：不动，交给代码默认
        if not rec["enabled"] and job.id not in SYSTEM_JOBS:
            try:
                sched.remove_job(job.id)
                logger.info(
                    f"[task_registry] 周期再同步：作业 {job.id} 字典已禁用，已移除"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[task_registry] 周期再同步移除作业 {job.id} 失败: {exc}"
                )
            continue
        expr = rec["schedule"]
        if not expr or expr.strip().lower() == "manual":
            continue
        trigger = _parse_db_trigger(expr, tz)
        if trigger is None:
            continue
        try:
            cur = _trigger_sig(job.trigger)
            new = _trigger_sig(trigger)
        except Exception:  # noqa: BLE001
            cur = new = None
        if cur is not None and cur == new:
            continue
        try:
            sched.reschedule_job(job.id, trigger=trigger)
            logger.info(
                f"[task_registry] 周期再同步：作业 {job.id} 触发时间已更新为 "
                f"schedule={expr!r}"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"[task_registry] 周期再同步作业 {job.id} 失败（沿用当前）: {exc}"
            )


def apply_registry_to_scheduler(sched: Any) -> None:
    """给调度器应用字典控制：① 移除 enabled=false 的作业；② 按 schedule 列重注册
    触发时间；③ 挂运行流水监听。

    在 ``_build_scheduler`` 返回前调用（scheduler.py 与 pipeline/worker.py 均已接）。
    任何失败只记日志，不影响调度器启动。
    """
    try:
        disabled = disabled_apscheduler_jobs()
        if disabled:
            for job in sched.get_jobs():
                if job.id in disabled and job.id not in SYSTEM_JOBS:
                    try:
                        sched.remove_job(job.id)
                        logger.info(
                            f"[task_registry] 作业 {job.id} 被字典禁用"
                            f"（ops.scheduled_task.enabled=false），已移除不注册"
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[task_registry] 移除作业 {job.id} 失败: {exc}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[task_registry] 字典门应用失败（按原样注册）: {exc}")

    # ② 按字典 schedule 列重注册触发时间（DB 成为频率单一真相，覆盖硬编码 cron）
    try:
        _reregister_schedules_from_db(sched)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[task_registry] schedule 重注册失败（沿用代码默认 cron）: {exc}")

    install_run_recorder(sched)


def _srt_key(dt: Any) -> str | None:
    """``scheduled_run_time`` → 秒级 UTC 键。

    CL-20261214-12：SUBMITTED 事件给的是 ``scheduled_run_times``（列表）、
    EXECUTED/ERROR 给的是 ``scheduled_run_time``（单个）。两侧可能带不同 tzinfo
    或触发微秒差异，故统一折算到 UTC 秒级再作键，保证同一轮调度两侧算出同一个键。
    """
    if dt is None:
        return None
    try:
        if getattr(dt, "tzinfo", None) is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def _find_open_run(task_id: str, scheduled_run_time: Any = None) -> int | None:
    """EVENT 配对丢失时的 DB 兜底：按 task_id（优先按 srt）反查仍在 running 的流水。

    CL-20261115-03：install_run_recorder 用进程内字典把 SUBMITTED 与 EXECUTED
    配对，字典条目一旦丢失（进程重启 / 同名覆盖 / 线程竞态），_on_done 拿到
    None，record_finish 直接 return，那条 running 就永久不收尾。这里按 task_id
    反查，只认近 6 小时，避免把几天前的老僵尸误配给刚结束的这次执行；
    查不到返回 None，交由周期 reaper 按超时语义收尾。

    CL-20261214-12：**优先按 scheduled_run_time 精确匹配**。按「最近一条 running」
    兜底会在「某轮 EXECUTED 先于 SUBMITTED 到达」时收尾错行——上一轮的行被当成
    这一轮收掉，此后每次完成都错位一轮，duration 恒等于调度间隔（实测
    five_min_exit_scan 0.9s 的作业全部记 300.0s）。
    """
    from app.core.db import get_session_factory

    srt = None
    if scheduled_run_time is not None:
        try:
            srt = scheduled_run_time.isoformat()
        except Exception:  # noqa: BLE001
            srt = None
    try:
        with get_session_factory()() as s:
            if srt:
                rid = s.execute(text(
                    "SELECT id FROM ops.scheduled_task_run "
                    "WHERE task_id = :t AND status = 'running' "
                    "  AND payload->>'scheduled_run_time' = :srt "
                    "ORDER BY id DESC LIMIT 1"
                ), {"t": task_id, "srt": srt}).scalar()
                if rid is not None:
                    return int(rid)
            rid = s.execute(text(
                "SELECT id FROM ops.scheduled_task_run "
                "WHERE task_id = :t AND status = 'running' "
                "  AND started_at > now() - interval '6 hours' "
                "ORDER BY started_at DESC LIMIT 1"
            ), {"t": task_id}).scalar()
        return int(rid) if rid is not None else None
    except Exception as exc:  # noqa: BLE001 —— 记账兜底失败绝不拖垮作业
        logger.warning(
            f"[task_registry] DB 兜底查找 running 失败 task={task_id}: {exc}")
        return None


_REC_LOCK = threading.Lock()


def _serialized(fn: Any) -> Any:
    """把运行流水事件回调串行化（CL-20261214-12 补）。

    SUBMITTED（调度线程）与 EXECUTED/ERROR（worker 线程）可能同一瞬间到达：
    「先查后插」在并发下不是原子的。实测 2026-12-14 22:50 five_min_exit_scan 一次
    调度留下两行（event_first 0.06s + 300.03s，srt 完全相同）。本锁把三个回调串成
    单线程，配合 ops_scheduled_task_run_srt_uniq 唯一索引做双层保险。
    """
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with _REC_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def install_run_recorder(sched: Any) -> bool:
    """挂 APScheduler 事件监听：全部作业的成败落 ops.scheduled_task_run。

    事件配对：SUBMITTED 插 running 行 → EXECUTED/ERROR 更新为终态；
    MISSED 直接插一条 missed 行（无 SUBMITTED）。绝不外抛。

    ★ 2026-11-15（CL-20261115-03）：配对字典由 dict[str,int] 改为带锁的
    FIFO 队列，并在配对丢失时走 :func:`_find_open_run` 的 DB 兜底；
    周期 reaper 另加超时收尾，形成不依赖事件的两层保险。

    ★ 2026-12-14（CL-20261214-12）：FIFO 改为按 ``(job_id, scheduled_run_time)``
    精确配对。原因是 APScheduler 线程池**先 submit 到池、后派发 SUBMITTED**，
    极快作业（实测 five_min_exit_scan 单轮 0.9s）的 EXECUTED 会先到；旧 FIFO 在
    run_id=None 时静默 return，那个 run_id 永久滞留在队首，此后每次完成都收尾
    上一轮的行 → duration 恒等于调度间隔（0.9s 的作业全记 300.0s），且每作业常驻
    一条 running 僵尸。现在：srt 命中即精确收尾；未命中先按 srt 查 DB；
    仍无行（EXECUTED 先到）则直接补一条终态流水（record_start 按 srt 幂等，不重复）。
    """
    try:
        from apscheduler.events import (
            EVENT_JOB_ERROR,
            EVENT_JOB_EXECUTED,
            EVENT_JOB_MISSED,
            EVENT_JOB_SUBMITTED,
        )
    except Exception as exc:  # noqa: BLE001 —— apscheduler 版本不符就放弃监听
        logger.warning(f"[task_registry] apscheduler 事件导入失败，运行流水监听未安装: {exc}")
        return False

    # (job_id, scheduled_run_time) -> run_id（带锁）。
    # CL-20261214-12：原先按 job_id 的 FIFO 队列 + 「最近一条 running」兜底，
    # 在「某轮 EXECUTED 先于 SUBMITTED 到达」时会错位：那个 run_id 永久滞留在队首，
    # 此后每次完成都收尾上一轮的行 → duration 恒等于调度间隔（实测 five_min_exit_scan
    # 实耗 0.9s 却记 300.0s），且每作业常驻一条 running 僵尸。改按 srt 精确配对。
    pending: dict[str, int] = {}
    pending_lock = threading.Lock()

    def _key(job_id: str, sched_time: Any) -> str | None:
        k = _srt_key(sched_time)
        return f"{job_id}|{k}" if k else None

    @_serialized
    def _on_submitted(event: Any) -> None:
        job_id = str(getattr(event, "job_id", ""))
        if not job_id:
            return
        sched_times = getattr(event, "scheduled_run_times", None) or []
        payload: dict[str, Any] = {}
        key = None
        if sched_times:
            try:
                payload["scheduled_run_time"] = sched_times[0].isoformat()
            except Exception as exc:  # noqa: BLE001
                logger.opt(exception=True).warning(f"[silent-swallow] 异常被静默忽略（此处原本为 pass）: {exc}")
            key = _key(job_id, sched_times[0])
        run_id = record_start(job_id, trigger="auto", payload=payload, executor="apscheduler")
        if run_id is not None and key:
            with pending_lock:
                pending[key] = run_id

    @_serialized
    def _on_done(event: Any, status: str) -> None:
        job_id = str(getattr(event, "job_id", ""))
        srt = getattr(event, "scheduled_run_time", None)
        key = _key(job_id, srt)
        run_id = None
        if key:
            with pending_lock:
                run_id = pending.pop(key, None)
        if run_id is None:
            # 事件配对丢失（进程重启/字典丢失）→ 先按 srt 精确反查，再退化为
            # 「最近一条 running」；查不到则由周期 reaper 超时兜底。
            run_id = _find_open_run(job_id, srt)
            if run_id is not None:
                logger.warning(
                    f"[task_registry] EVENT 配对丢失，DB 兜底收尾 job={job_id} run={run_id}")
        if status == "success":
            retval = getattr(event, "retval", None)
            # CL-20261231-03：repr(None) 会落成字符串 'None'，让守卫与人工排障
            # 无法区分「预期跳过」与「静默异常早退」。空返回值一律写空消息，
            # 由 record_run/record_finish 统一落 DB NULL，绝不写字符串 'None'。
            message = "" if retval is None else _truncate(repr(retval))
        else:
            exc = getattr(event, "exception", None)
            tb = getattr(event, "traceback", None)
            message = _truncate(f"{type(exc).__name__}: {exc}" if exc else str(tb or ""))
        if run_id is None:
            # 极快作业的 EXECUTED 可能先于 SUBMITTED：直接补一条终态流水，
            # 绝不因「行还没插」而丢掉这次记账（随后到的 SUBMITTED 会被
            # record_start 的 srt 幂等挡住，不会产生第二行）。
            payload: dict[str, Any] = {}
            if srt is not None:
                payload["scheduled_run_time"] = _iso(srt)
            payload["event_first"] = True
            started = _as_utc(srt) if srt is not None else None
            dur = None
            if started is not None:
                try:
                    ref = started if started.tzinfo else started.replace(
                        tzinfo=timezone.utc)
                    dur = max(0.0, (datetime.now(timezone.utc) - ref).total_seconds())
                except Exception:  # noqa: BLE001
                    dur = 0.0
            record_run(
                job_id,
                status,
                trigger="auto",
                started_at=started,
                duration_s=dur,
                message=message,
                payload=payload,
            )
            return
        record_finish(run_id, status, message=message)

    def _on_error(event: Any) -> None:
        _on_done(event, "failed")

    def _on_executed(event: Any) -> None:
        _on_done(event, "success")

    def _on_missed(event: Any) -> None:
        job_id = str(getattr(event, "job_id", ""))
        if not job_id:
            return
        sched_time = getattr(event, "scheduled_run_time", None)
        record_run(
            job_id,
            "missed",
            trigger="auto",
            started_at=_as_utc(sched_time),
            message="错过调度窗口（misfire_grace_time 内未执行）",
            payload={"scheduled_run_time": _iso(sched_time)},
        )

    try:
        sched.add_listener(_on_submitted, EVENT_JOB_SUBMITTED)
        sched.add_listener(_on_executed, EVENT_JOB_EXECUTED)
        sched.add_listener(_on_error, EVENT_JOB_ERROR)
        sched.add_listener(_on_missed, EVENT_JOB_MISSED)
        logger.info("[task_registry] 运行流水监听已安装（SUBMITTED/EXECUTED/ERROR/MISSED）")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[task_registry] 运行流水监听安装失败: {exc}")
        return False


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _json_dumps(obj: Any) -> str:
    import json

    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return "{}"


def _truncate(s: str, n: int = 500) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 3] + "..."


def _exc_tail(exc: BaseException, n: int = 500) -> str:
    return _truncate(f"{type(exc).__name__}: {exc}", n)


def _as_utc(dt: Any) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    try:
        if getattr(dt, "tzinfo", None) is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        return datetime.now(timezone.utc)


def _iso(dt: Any) -> str | None:
    try:
        return dt.isoformat() if dt is not None else None
    except Exception:  # noqa: BLE001
        return None


__all__ = [
    "task_enabled",
    "sp_enabled",
    "disabled_apscheduler_jobs",
    "record_run",
    "record_start",
    "record_finish",
    "record_execution",
    "call_sp_recorded",
    "apply_registry_to_scheduler",
    "install_run_recorder",
    "resync_jobs_from_db",
    "registry_config_errors",
]

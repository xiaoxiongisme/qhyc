"""声明式作业目录 JobCatalog（全系统「什么任务在什么条件下该跑」的唯一代码事实源）。

第 3 批 S1 契约：
- 所有代码内注册项在此声明为不可变 `JobDef`；`scheduler.py::_build_scheduler` 只负责
  调用 `build_job_catalog(...)` 生成目录并循环 `register_catalog_jobs(...)`。
- `JobDef.handler` 使用 `"module:qualname"` 字符串（S2 已指向真实定义模块 `app.jobs.<domain>:*`，
  `app.scheduler` 仅作兼容 re-export，不再承载 handler 定义）。
- DB `ops.scheduled_task` 是运行时覆盖层（enabled / schedule 覆盖），不参与目录结构定义；
  心跳巡检清单后续也由本目录导出，不再手工双写 `scheduler_jobs.py`。
"""
from __future__ import annotations

import importlib
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core.logging import logger

# 期望空档默认值（天），与旧 scheduler_jobs.py 常量一致；DB expected_gap_days 仍可覆盖
_GAP_DAILY = 3
_GAP_INVENTORY = 4
_GAP_WEEKLY = 9
_GAP_MONTHLY = 40

# 硬退役作业名单：JobCatalog 永不生成（守卫亦反向断言）
RETIRED_JOB_IDS: frozenset[str] = frozenset({"fusion_scan"})


@dataclass(frozen=True)
class JobDef:
    """一个进程内 APScheduler 周期作业的不可变声明。"""

    job_id: str
    handler: str                                   # "app.jobs.models_fusion:_lstm_weekly_job"
    trigger: Any                                   # APScheduler TriggerBase 实例
    tz: str = "Asia/Shanghai"
    executor_kind: str = "in_process"              # 只描述归属，不参与禁用过滤
    default_enabled: bool = True
    switch_key: str | None = None                  # 显式绑定 cfg_feature_switch（禁名字拼接）
    switch_mode: str = "internal"                  # "registration"=控制注册；"internal"=函数内自检
    mutex_key: str | None = None                   # S4 PG advisory lock key
    timeout_s: int = 600
    drain_class: str = "normal"                    # "critical_exit" / "normal" / "batch"
    task_type: str = ""
    label: str = ""
    heartbeat_gap_days: int | None = None
    task_run_based: bool = False
    # 额外以其他 job_id 名义写 task_run 的流水键：(task_run_dict_key, task_type, label)
    # 典型：ingest_<lbl> 内部同步调 _predict_job 写 ("predict", lbl) 流水。
    extra_task_runs: tuple[tuple[str, str, str], ...] = ()
    job_args: tuple[Any, ...] = ()
    scheduler_arg: bool = False                    # add_job(args=[sched]) 绑定调度器自身
    misfire_grace_time: int | None = None
    log_message: str = ""
    watermark: dict[str, Any] | None = None

    def add_kwargs(self, sched: Any = None) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "trigger": self.trigger,
            "id": self.job_id,
            "replace_existing": True,
            "max_instances": 1,
            "coalesce": True,
        }
        args = list(self.job_args)
        if self.scheduler_arg:
            args = [sched]
        if args:
            kw["args"] = args
        if self.misfire_grace_time is not None:
            kw["misfire_grace_time"] = self.misfire_grace_time
        return kw


@dataclass(frozen=True)
class JobCatalog:
    jobs: tuple[JobDef, ...] = field(default_factory=tuple)
    mode: str = "default"                          # "default" | "cloud_sync"

    def __post_init__(self) -> None:
        ids = [j.job_id for j in self.jobs]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ValueError(f"JobCatalog 存在重复 job_id: {dup}")
        bad = sorted(RETIRED_JOB_IDS.intersection(ids))
        if bad:
            raise ValueError(f"JobCatalog 含已退役作业: {bad}")

    def __iter__(self) -> Iterator[JobDef]:
        return iter(self.jobs)

    def __len__(self) -> int:
        return len(self.jobs)

    @property
    def job_ids(self) -> set[str]:
        return {j.job_id for j in self.jobs}

    def by_id(self, job_id: str) -> JobDef | None:
        return next((j for j in self.jobs if j.job_id == job_id), None)


def resolve_handler(handler: str) -> Callable:
    """把 "module:qualname" 解析为可调用对象（支持嵌套属性逐级 getattr）。"""
    mod_name, _, qual = handler.partition(":")
    if not mod_name or not qual:
        raise ValueError(f"非法 handler 路径（须 module:qualname）: {handler!r}")
    obj: Any = importlib.import_module(mod_name)
    for part in qual.split("."):
        obj = getattr(obj, part)
    if not callable(obj):
        raise TypeError(f"handler 不可调用: {handler}")
    return obj


def register_catalog_jobs(sched: Any, catalog: JobCatalog) -> list[str]:
    """从 JobCatalog 循环注册 APScheduler 作业；返回实际注册成功的 job_id 列表。"""
    registered: list[str] = []
    for jd in catalog:
        fn = resolve_handler(jd.handler)
        sched.add_job(fn, **jd.add_kwargs(sched))
        registered.append(jd.job_id)
        if jd.log_message:
            logger.info(jd.log_message)
    return registered


def build_job_catalog(settings: Any = None, *, switch_on: Callable[..., bool] | None = None,
                      cloud_sync_mode: bool | None = None) -> JobCatalog:
    """生成当前配置下的完整 JobCatalog（触发器与条件与原 `_build_scheduler` 完全一致）。"""
    if settings is None:
        from app.core.config import get_settings
        settings = get_settings()
    tz = settings.env.TZ
    if cloud_sync_mode is None:
        cloud_sync_mode = os.getenv("CLOUD_SYNC_ENABLED") == "1"

    def _sw(key: str, env_name: str | None = None, default: bool = False) -> bool:
        if switch_on is not None:
            return bool(switch_on(key, env_name, default))
        from app.jobs.runtime import _switch_on
        return bool(_switch_on(key, env_name, default))

    jobs: list[JobDef] = []

    # CLOUD_SYNC_ENABLED=1：仅注册云地同步作业（与原逻辑完全一致）
    if cloud_sync_mode:
        sh = int(os.getenv("CLOUD_SYNC_CRON_HOUR", "3"))
        sm = int(os.getenv("CLOUD_SYNC_CRON_MINUTE", "15"))
        jobs.append(JobDef(
            job_id="cloud_local_sync", handler="app.jobs.risk_ops:_sync_cloud_local_job",
            trigger=CronTrigger(hour=sh, minute=sm, timezone=tz), misfire_grace_time=1800,
            task_type="", label="",
            log_message=f"[scheduler] SYNC-ONLY mode: registered cloud_local_sync at {sh:02d}:{sm:02d} (CLOUD_SYNC_ENABLED)",
        ))
        return JobCatalog(tuple(jobs), mode="cloud_sync")

    # ---- 采集 cron_specs：ingest_<label> 内部联动写 predict_<label> task_run ----------------
    for spec in settings.cron_specs:
        lbl = str(spec.label)
        jobs.append(JobDef(
            job_id=f"ingest_{lbl}", handler="app.jobs.ingest_bars:_ingest_job",
            trigger=CronTrigger(hour=spec.hour, minute=spec.minute, timezone=tz),
            job_args=(lbl,), task_type="ingest", label=lbl, heartbeat_gap_days=_GAP_DAILY,
            task_run_based=True, extra_task_runs=((f"predict_{lbl}", "predict", lbl),),
            log_message=f"[scheduler] registered cron {spec.hour:02d}:{spec.minute:02d} ({lbl})",
        ))

    jobs.extend([
        JobDef("lstm_weekly_retrain", "app.jobs.models_fusion:_lstm_weekly_job",
               CronTrigger(day_of_week="sat", hour=6, minute=0, timezone=tz),
               task_type="lstm_train", label="weekly", heartbeat_gap_days=_GAP_WEEKLY, task_run_based=True,
               log_message="[scheduler] registered cron sat 06:00 (lstm_weekly_retrain)"),
        JobDef("transmission_weekly_recalc", "app.jobs.models_fusion:_transmission_weekly_job",
               CronTrigger(day_of_week="sat", hour=6, minute=30, timezone=tz),
               task_type="transmission_calc", label="weekly", heartbeat_gap_days=_GAP_WEEKLY, task_run_based=True,
               log_message="[scheduler] registered cron sat 06:30 (transmission_weekly_recalc)"),
        JobDef("backtest_weekly", "app.jobs.models_fusion:_backtest_weekly_job",
               CronTrigger(day_of_week="sat", hour=7, minute=0, timezone=tz),
               task_type="backtest", label="weekly", heartbeat_gap_days=_GAP_WEEKLY, task_run_based=True,
               log_message="[scheduler] registered cron sat 07:00 (backtest_weekly)"),
        JobDef("weights_monthly_update", "app.jobs.models_fusion:_weights_monthly_job",
               CronTrigger(day=1, hour=6, minute=30, timezone=tz),
               task_type="weights_update", label="monthly", heartbeat_gap_days=_GAP_MONTHLY, task_run_based=True,
               log_message="[scheduler] registered cron day1 06:30 (weights_monthly_update)"),
        JobDef("archive_nontradable", "app.jobs.factors_fund:_archive_nontradable_job",
               CronTrigger(day=1, hour=3, minute=20, timezone=tz), misfire_grace_time=7200,
               log_message="[scheduler] registered cron day1 03:20 (archive_nontradable)"),
        JobDef("five_min_scan", "app.jobs.five_min:_five_min_scan_job",
               CronTrigger(minute="5,35", timezone=tz), switch_key="five_min_sim_scan_enabled",
               drain_class="normal", task_type="five_min_scan", label="sim", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered five_min_scan at :05/:35 (sim only, switch-gated)"),
        JobDef("five_min_s2_scan", "app.jobs.five_min:_five_min_s2_scan_job",
               CronTrigger(minute="*/5", timezone=tz), switch_key="five_min_s2_sim_enabled",
               drain_class="critical_exit", task_type="five_min_s2_scan", label="sim", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered five_min_s2_scan every 5min (sim, S2, switch-gated)"),
        # S5（CL-20261226-41）：5m 数据水位影子实验组。2s 心跳但 IDLE/已完成桶零 SQL；
        # 只写 ops.shadow_watermark_log，绝不替换本生产 five_min_s2_scan、绝不下单。
        JobDef("five_min_s2_watermark_shadow", "app.jobs.watermark_shadow:_five_min_s2_watermark_shadow_job",
               IntervalTrigger(seconds=2, timezone=tz), switch_key="five_min_s2_watermark_shadow_enabled",
               switch_mode="internal", drain_class="batch", task_type="five_min_watermark_shadow",
               label="shadow", misfire_grace_time=5,
               watermark={"mode": "shadow_only", "expected_ratio": 0.95, "day_deadline_s": 90, "night_deadline_s": 120},
               log_message="[scheduler] registered five_min_s2_watermark_shadow (2s shadow-only, no order, no prod write)"),
        JobDef("five_min_exit_scan", "app.jobs.five_min_exit:_five_min_exit_job",
               CronTrigger(minute="*/5", timezone=tz), switch_key="five_min_exit_sim_enabled",
               drain_class="critical_exit", task_type="five_min_exit_scan", label="exit", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered five_min_exit_scan every 5min (sim, switch-gated)"),
        JobDef("five_min_s2_brief", "app.jobs.five_min_exit:_five_min_s2_brief_job",
               CronTrigger(day_of_week="mon-fri", hour=8, minute=45, timezone=tz), misfire_grace_time=900,
               switch_key="five_min_s2_push_enabled",
               task_type="five_min_s2_brief", label="brief", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered five_min_s2_brief at 08:45 mon-fri (push-gated)"),
        JobDef("five_min_s2_eod", "app.jobs.five_min_exit:_five_min_s2_eod_job",
               CronTrigger(day_of_week="mon-fri", hour=14, minute=45, timezone=tz), misfire_grace_time=300,
               switch_key="five_min_s2_push_enabled",
               task_type="five_min_s2_eod", label="eod", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered five_min_s2_eod at 14:45 mon-fri (push-gated)"),
        JobDef("s2_manual_tick", "app.jobs.s2_manual:_s2_manual_tick_job",
               CronTrigger(minute="*/5", timezone=tz), misfire_grace_time=120,
               drain_class="critical_exit", task_type="s2_manual_tick", label="tick", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered S2 manual tick/plan/review (default OFF)"),
        JobDef("s2_manual_plan", "app.jobs.s2_manual:_s2_manual_plan_job",
               CronTrigger(day_of_week="mon-fri", hour="8,20", minute=45, timezone=tz), misfire_grace_time=900,
               task_type="s2_manual_plan", label="plan", heartbeat_gap_days=_GAP_DAILY),
        JobDef("s2_manual_review", "app.jobs.s2_manual:_s2_manual_review_job",
               CronTrigger(day_of_week="mon-fri", hour=15, minute=15, timezone=tz), misfire_grace_time=300,
               task_type="s2_manual_review", label="review", heartbeat_gap_days=_GAP_DAILY),
    ])
    logger.info("[scheduler] V3.4 fusion_scan 已退役（不注册调度），生产推送源为 S2")

    # ---- V5X（常量惰性导入，与原实现同源）------------------------------------------
    from app.strategies.v5x.live import CLOSE_HM as _V5X_CLOSE_HM
    from app.strategies.v5x.live import SCAN_MINUTES as _V5X_MINUTES
    from app.strategies.v5x.live import SCAN_SECOND as _V5X_SCAN_SECOND
    from apscheduler.triggers.combining import OrTrigger

    jobs.extend([
        JobDef("v5x_scan", "app.jobs.v5x:_v5x_scan_job",
               CronTrigger(minute=",".join(str(m) for m in _V5X_MINUTES), timezone=tz), misfire_grace_time=1800,
               switch_key="v5x_live_enabled", drain_class="normal",
               task_type="v5x_scan", label="daily", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered v5x_scan at "
                           + "/".join(f":{m:02d}" for m in _V5X_MINUTES)
                           + " hourly (switch v5x_live_enabled)"),
        JobDef("v5x_close_scan", "app.jobs.v5x:_v5x_close_scan_job",
               OrTrigger([CronTrigger(hour=hh, minute=mm, second=_V5X_SCAN_SECOND, timezone=tz)
                          for hh, mm in _V5X_CLOSE_HM]), misfire_grace_time=120,
               switch_key="v5x_live_enabled", drain_class="critical_exit",
               task_type="v5x_close_scan", label="close", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered v5x_close_scan at "
                           + "/".join(f"{hh:02d}:{mm:02d}:{_V5X_SCAN_SECOND:02d}" for hh, mm in _V5X_CLOSE_HM)
                           + " (switch v5x_live_enabled)"),
        JobDef("v5x_hourly_brief", "app.jobs.v5x:_v5x_hourly_brief_job",
               CronTrigger(minute=0, second=0, timezone=tz), misfire_grace_time=300,
               switch_key="v5x_live_enabled",
               task_type="v5x_hourly_brief", label="hourly", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered v5x_hourly_brief at 0 * * * * (trading-hours gated)"),
        JobDef("reap_stale_running_periodic", "app.jobs.runtime:_reap_stale_running_periodic",
               IntervalTrigger(minutes=30), misfire_grace_time=120,
               log_message="[scheduler] registered reap_stale_running_periodic every 30min "
                           "(boot-time prior-process zombies + >2h timeout orphan runs)"),
        JobDef("v5x_snapshot", "app.jobs.v5x:_v5x_snapshot_job",
               CronTrigger(day_of_week="mon-fri", hour=15, minute=20, timezone=tz), misfire_grace_time=1800,
               switch_key="v5x_live_enabled", task_type="v5x_snapshot", label="daily", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered v5x_snapshot at 15:20 mon-fri"),
        JobDef("v5x_backfill", "app.jobs.v5x:_v5x_backfill_job",
               CronTrigger(day_of_week="mon-fri", hour=8, minute=50, timezone=tz), misfire_grace_time=1800,
               switch_key="v5x_live_enabled", task_type="v5x_backfill", label="daily", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered v5x_backfill at 08:50 mon-fri (近7日补扫,只落库)"),
    ])

    # ---- 分钟管线 / 仓单 / 排名 / 后复权 / 换月段 -------------------------------------
    rp = settings.yaml.rank_position
    jobs.append(JobDef(
        "rank_position", "app.jobs.ingest_bars:_rank_job",
        CronTrigger(hour=rp.run_hour, minute=rp.run_minute, timezone=tz),
        task_type="rank_position", label="daily", heartbeat_gap_days=_GAP_DAILY,
        log_message=f"[scheduler] registered cron {rp.run_hour:02d}:{rp.run_minute:02d} (rank_position)",
    ))

    wrc = settings.yaml.warehouse_receipt
    if wrc.enabled:
        jobs.append(JobDef(
            "warehouse_receipt", "app.jobs.ingest_bars:_warehouse_receipt_job",
            CronTrigger(hour=wrc.run_hour, minute=wrc.run_minute, timezone=tz),
            task_type="warehouse_receipt", label="daily", heartbeat_gap_days=_GAP_DAILY,
            log_message=f"[scheduler] registered cron {wrc.run_hour:02d}:{wrc.run_minute:02d} (warehouse_receipt)",
        ))
    else:
        logger.info("[scheduler] warehouse_receipt 按配置关闭（warehouse_receipt.enabled=false）")

    hcfg = settings.hourly_config
    if hcfg.enabled:
        jobs.append(JobDef(
            "hourly_collect", "app.jobs.ingest_bars:_hourly_job",
            CronTrigger(minute=hcfg.minute, hour="*", timezone=tz),
            task_type="hourly_collect", label="collect", heartbeat_gap_days=_GAP_DAILY,
            log_message=f"[scheduler] registered hourly collect every :{hcfg.minute:02d}",
        ))
    else:
        logger.info("[scheduler] hourly collect disabled (config)")

    jobs.extend([
        JobDef("minute_and_bars", "app.jobs.ingest_bars:_minute_and_bars_job",
               CronTrigger(minute="*/5", timezone=tz), misfire_grace_time=900,
               task_type="minute_and_bars", label="pipeline", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered minute_and_bars every 5min "
                           "(minute-first hot pipeline; index layer moved to cold window)"),
        JobDef("continuous_gap_backfill", "app.jobs.bars_derived:_continuous_gap_backfill_job",
               CronTrigger(minute="3,8,13,18,23,28,33,38,43,48,53,58", timezone=tz), misfire_grace_time=300,
               task_type="continuous_gap", label="backfill", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered continuous_gap_backfill at :03/:08/.../:58 "
                           "(every 5min; contract->continuous gap self-heal)"),
        JobDef("l0_eod_reconcile", "app.jobs.ingest_bars:_l0_eod_reconcile_job",
               CronTrigger(hour=15, minute=20, timezone=tz), misfire_grace_time=3600,
               log_message="[scheduler] registered l0_eod_reconcile at 15:20 (CL-20261112-09)"),
        JobDef("back_adjusted_rebuild", "app.jobs.bars_derived:_back_adjusted_job",
               CronTrigger(hour="2,11,15", minute="55", timezone=tz), misfire_grace_time=900,
               task_type="back_adjusted", label="rebuild", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered back_adjusted_rebuild at 02:55/11:55/15:55 "
                           "(post bars; depends roll_segment + bar_*)"),
        JobDef("roll_segment_build", "app.jobs.bars_derived:_roll_segment_build_job",
               CronTrigger(minute="2,7,12,17,22,27,32,37,42,47,52,57", timezone=tz), misfire_grace_time=300,
               task_type="roll_segment", label="build", heartbeat_gap_days=_GAP_DAILY,
               log_message="[scheduler] registered roll_segment_build at :02/:07/.../:57 "
                           "(every 5min; precheck-gated roll_segment + BA cascade)"),
    ])

    inv = settings.inventory_config
    if inv.enabled:
        jobs.append(JobDef(
            "inventory_weekly", "app.jobs.factors_fund:_inventory_job",
            CronTrigger(day_of_week=inv.run_day, hour=inv.run_hour, minute=inv.run_minute, timezone=tz),
            task_type="inventory", label="weekly", heartbeat_gap_days=_GAP_INVENTORY, task_run_based=True,
            log_message=f"[scheduler] registered inventory weekly dow={inv.run_day} "
                        f"{inv.run_hour:02d}:{inv.run_minute:02d}",
        ))

    sbc = settings.spot_basis_config
    if sbc.enabled:
        jobs.append(JobDef(
            "spot_basis_daily", "app.jobs.factors_fund:_spot_basis_job",
            CronTrigger(hour=sbc.run_hour, minute=sbc.run_minute, timezone=tz),
            task_type="spot_basis", label="daily", heartbeat_gap_days=_GAP_DAILY, task_run_based=True,
            log_message=f"[scheduler] registered spot_basis daily {sbc.run_hour:02d}:{sbc.run_minute:02d}",
        ))

    jobs.append(JobDef(
        "daily_futures_refresh", "app.jobs.ingest_bars:_daily_futures_refresh_job",
        CronTrigger(hour=18, minute=10, timezone=tz), misfire_grace_time=1800,
        task_type="daily_futures_refresh", label="refresh", heartbeat_gap_days=_GAP_DAILY,
        log_message="[scheduler] registered cron 18:10 daily_futures_refresh "
                    "(①contract_daily ②main_contract_map；本地同步实例不注册)",
    ))

    # ---- 因子层（显式 switch_key 绑定）------------------------------------------------
    if _sw("factor_v1v6_enabled", "FACTOR_COMPUTE_ENABLED", True):
        jobs.append(JobDef("factor_v1v6_daily", "app.jobs.factors_fund:_factor_v1v6_job",
                           CronTrigger(hour=16, minute=20, timezone=tz), misfire_grace_time=3600,
                           switch_key="factor_v1v6_enabled", switch_mode="registration",
                           task_type="factor_v1v6", label="daily", heartbeat_gap_days=_GAP_DAILY,
                           log_message="[scheduler] registered cron 16:20 (factor_v1v6_daily)"))
    if _sw("factor_ic_monitor_enabled", "FACTOR_IC_MONITOR_ENABLED", True):
        jobs.append(JobDef("factor_ic_monitor_daily", "app.jobs.factors_fund:_factor_ic_monitor_job",
                           CronTrigger(hour=16, minute=45, timezone=tz), misfire_grace_time=3600,
                           switch_key="factor_ic_monitor_enabled", switch_mode="registration",
                           task_type="factor_ic_monitor", label="daily", heartbeat_gap_days=_GAP_DAILY,
                           log_message="[scheduler] registered cron 16:45 (factor_ic_monitor_daily)"))
    if _sw("factor_value_enabled", "FACTOR_VALUE_ENABLED", True):
        jobs.append(JobDef("factor_value_daily", "app.jobs.factors_fund:_factor_value_job",
                           CronTrigger(hour=16, minute=35, timezone=tz), misfire_grace_time=3600,
                           switch_key="factor_value_enabled", switch_mode="registration",
                           task_type="factor_value", label="daily", heartbeat_gap_days=_GAP_DAILY,
                           log_message="[scheduler] registered cron 16:35 (factor_value_daily / A 组)"))
    if _sw("member_rank_summary_enabled", "MEMBER_RANK_SUMMARY_ENABLED", True):
        jobs.append(JobDef("collect_member_rank_summary_daily", "app.jobs.factors_fund:_collect_member_rank_summary_job",
                           CronTrigger(hour=17, minute=45, timezone=tz), misfire_grace_time=1800,
                           switch_key="member_rank_summary_enabled", switch_mode="registration",
                           task_type="member_rank_summary", label="daily", heartbeat_gap_days=_GAP_DAILY,
                           log_message="[scheduler] registered cron 17:45 (collect_member_rank_summary_daily)"))
    if _sw("factor_value_enabled", "FACTOR_VALUE_ENABLED", True):
        jobs.append(JobDef("factor_value_b_daily", "app.jobs.factors_fund:_factor_value_b_job",
                           CronTrigger(hour=19, minute=15, timezone=tz), misfire_grace_time=3600,
                           switch_key="factor_value_enabled", switch_mode="registration",
                           task_type="factor_value_b", label="daily", heartbeat_gap_days=_GAP_DAILY,
                           log_message="[scheduler] registered cron 19:15 (factor_value_b_daily / B+C 组，在 roll_yield 之后)"))
    if _sw("factor_freshness_enabled", "FACTOR_FRESHNESS_ENABLED", True):
        ffh = int(os.getenv("FACTOR_FRESHNESS_CRON_HOUR", "19"))
        ffm = int(os.getenv("FACTOR_FRESHNESS_CRON_MINUTE", "30"))
        jobs.append(JobDef("factor_freshness_daily", "app.jobs.factors_fund:_factor_freshness_job",
                           CronTrigger(hour=ffh, minute=ffm, timezone=tz), misfire_grace_time=3600,
                           switch_key="factor_freshness_enabled", switch_mode="registration",
                           task_type="factor_freshness", label="daily", heartbeat_gap_days=_GAP_DAILY,
                           log_message=f"[scheduler] registered cron {ffh:02d}:{ffm:02d} "
                                       "(factor_freshness_daily / 因子级巡检+自动补算)"))
    if _sw("data_selfcheck_enabled", "DATA_SELFCHECK_ENABLED", False):
        jobs.append(JobDef("data_selfcheck_daily", "app.jobs.risk_ops:_data_selfcheck_job",
                           CronTrigger(hour=17, minute=35, timezone=tz), misfire_grace_time=3600,
                           switch_key="data_selfcheck_enabled", switch_mode="registration",
                           task_type="data_selfcheck", label="daily", heartbeat_gap_days=_GAP_DAILY,
                           log_message="[scheduler] registered cron 17:35 (data_selfcheck_daily)"))
    else:
        logger.info("[scheduler] data_selfcheck 停用（DATA_SELFCHECK_ENABLED!=1）")

    # ---- 运维层（保留原 try/except 不拖垮调度器语义）------------------------------------
    try:
        bcfg = backup_config_from_env_safe()
        if bcfg.enabled:
            jobs.append(JobDef("ops_backup_daily", "app.jobs.risk_ops:_backup_daily_job",
                               CronTrigger(hour=bcfg.run_hour, minute=bcfg.run_minute, timezone=tz),
                               misfire_grace_time=3600, task_type="ops_backup", label="daily",
                               heartbeat_gap_days=_GAP_DAILY,
                               log_message=f"[scheduler] registered backup daily {bcfg.run_hour:02d}:{bcfg.run_minute:02d} → {bcfg.dir}"))
        else:
            logger.info("[scheduler] ops backup 停用（BACKUP_ENABLED!=1）")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] backup 作业注册失败: {e}")

    try:
        from app.ops import alert_config_from_env as _ace
        acfg = _ace()
        if acfg.enabled:
            jobs.append(JobDef("ops_alert_check", "app.jobs.risk_ops:_alert_check_job",
                               IntervalTrigger(minutes=max(1, int(acfg.interval_min))), misfire_grace_time=600,
                               log_message=f"[scheduler] registered alert check every {acfg.interval_min}min"))
        else:
            logger.info("[scheduler] alerting 停用（ALERT_ENABLED!=1）")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] 告警作业注册失败: {e}")

    try:
        jobs.append(JobDef("push_spool_replay", "app.jobs.risk_ops:_push_spool_replay_job",
                           CronTrigger(minute="2,12,22,32,42,52", timezone=tz), misfire_grace_time=600,
                           log_message="[scheduler] registered push_spool_replay at :02/:12/… "
                                       "（全部通道失败的消息落盘后定期补发，CL-20261129-11）"))
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] spool 重放作业注册失败: {e}")

    try:
        from app.ops.task_registry import resync_jobs_from_db
        jobs.append(JobDef("scheduler_resync", f"{resync_jobs_from_db.__module__}:{resync_jobs_from_db.__qualname__}",
                           CronTrigger.from_crontab("*/5 * * * *", timezone=tz), misfire_grace_time=300,
                           scheduler_arg=True,
                           log_message="[scheduler] registered scheduler_resync (every 5min, DB-driven)"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[scheduler] scheduler_resync 注册失败: {e}")

    try:
        from app.risk.preopen_gate import GateConfig as _GateCfg
        if _GateCfg().enabled:
            accts = [x.strip() for x in (os.getenv("PREOPEN_ACCOUNTS", "") or "").split(",") if x.strip()]
            if not accts:
                logger.warning("[scheduler] PREOPEN_GATE_ENABLED=1 但 PREOPEN_ACCOUNTS 为空，跳过盘前门注册")
            else:
                for hm, kind in (("08:30", "day"), ("12:55", "day"), ("20:30", "night")):
                    h, mi = (int(x) for x in hm.split(":"))
                    jobs.append(JobDef(f"preopen_gate_{kind}_{hm.replace(':', '')}",
                                       "app.jobs.risk_ops:_preopen_gate_job",
                                       CronTrigger(hour=h, minute=mi, timezone=tz), misfire_grace_time=600,
                                       job_args=(accts, kind),
                                       log_message=("" if hm != "08:30" else
                                                    f"[scheduler] registered preopen_gate 08:30/12:55/20:30 for {len(accts)} account(s)")))
        else:
            logger.info("[scheduler] preopen_gate 停用（PREOPEN_GATE_ENABLED!=1）")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] preopen_gate 注册失败: {e}")

    srh = os.getenv("SEED_RULE_CRON_HOURS", "8,19,20,21,22,23")
    srm = os.getenv("SEED_RULE_CRON_MINUTES", "0,15,25,45")
    jobs.extend([
        JobDef("seed_futures_rule", "app.jobs.factors_fund:_seed_futures_rule_job",
               CronTrigger(hour=srh, minute=srm, timezone=tz), misfire_grace_time=1800,
               task_type="seed_futures_rule", label="daily", heartbeat_gap_days=_GAP_DAILY,
               log_message=f"[scheduler] registered seed_futures_rule at hours={srh} minutes={srm} "
                           "(08:xx 须早于盘前门 08:30；19–23:xx 覆盖夜盘次日规则)"),
        JobDef("kpi_daily_snapshot", "app.jobs.risk_ops:_kpi_daily_snapshot_job",
               CronTrigger(hour=8, minute=55, second=0, timezone=tz), misfire_grace_time=1800,
               log_message="[scheduler] registered kpi_daily_snapshot at 08:55 (before 09:10 invariant guard)"),
    ])

    ryh = int(os.getenv("ROLL_YIELD_CRON_HOUR", "19"))
    rym = int(os.getenv("ROLL_YIELD_CRON_MINUTE", "10"))
    sch = int(os.getenv("SYNC_COST_CRON_HOUR", "3"))
    scm = int(os.getenv("SYNC_COST_CRON_MINUTE", "20"))
    scd = os.getenv("SYNC_COST_CRON_DOW", "sun")
    rdh = int(os.getenv("REBUILD_DICT_CRON_HOUR", "3"))
    rdm = int(os.getenv("REBUILD_DICT_CRON_MINUTE", "40"))
    rdd = os.getenv("REBUILD_DICT_CRON_DOW", "sun")
    jobs.extend([
        JobDef("collect_roll_yield", "app.jobs.factors_fund:_collect_roll_yield_job",
               CronTrigger(hour=ryh, minute=rym, timezone=tz), misfire_grace_time=3600,
               task_type="collect_roll_yield", label="daily", heartbeat_gap_days=_GAP_DAILY,
               log_message=f"[scheduler] registered collect_roll_yield at {ryh:02d}:{rym:02d} "
                           "(停更 27 天治理；从 max(report_date)+1 续跑)"),
        JobDef("sync_trading_cost", "app.jobs.factors_fund:_sync_trading_cost_job",
               CronTrigger(day_of_week=scd, hour=sch, minute=scm, timezone=tz), misfire_grace_time=3600,
               task_type="sync_trading_cost", label="weekly", heartbeat_gap_days=_GAP_WEEKLY,
               log_message=f"[scheduler] registered sync_trading_cost at {scd} {sch:02d}:{scm:02d} "
                           "(dim_trading_cost 停更 19 天治理)"),
        JobDef("rebuild_dict_dryrun", "app.jobs.factors_fund:_rebuild_dict_dryrun_job",
               CronTrigger(day_of_week=rdd, hour=rdh, minute=rdm, timezone=tz), misfire_grace_time=3600,
               task_type="rebuild_dict_dryrun", label="weekly", heartbeat_gap_days=_GAP_WEEKLY,
               log_message=f"[scheduler] registered rebuild_dict_dryrun at {rdd} {rdh:02d}:{rdm:02d} "
                           "(只做漂移检测，不 --apply)"),
    ])
    return JobCatalog(tuple(jobs), mode="default")


def backup_config_from_env_safe():
    from app.ops import backup_config_from_env
    return backup_config_from_env()

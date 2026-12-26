"""APScheduler 调度入口薄壳（S2 后 <400 行：装配、启动/停机、脚本自检与显式 re-export）。

所有作业 handler 与辅助函数已按域纯搬运至 `app/jobs/*.py`（JobCatalog 声明于 app/jobs/catalog.py），
本模块保留显式 re-export 以兼容外部 `from app.scheduler import ...` 与 `inspect.getsource`。
"""

from __future__ import annotations

import os
import signal
import time
from apscheduler.schedulers.blocking import BlockingScheduler
from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import logger, setup_logging
from app.ops import alert_config_from_env, install_scheduler_listener

from app.jobs.bars_derived import (
    _CONTINUOUS_GAP_DETECT_SQL,
    _CONTINUOUS_GAP_SQL,
    _GAP_BACKFILL_TIMEOUT_SEC,
    _GAP_DETECT_TIMEOUT_SEC,
    _GAP_LOCK_WARN_SEC,
    _GAP_TS_WINDOW_CLAUSE,
    _ROLL_SEGMENT_FREQS,
    _back_adjusted_job,
    _continuous_gap_backfill_job,
    _roll_segment_build_job,
    _roll_segment_pending_candidates,
)
from app.jobs.factors_fund import (
    _archive_nontradable_job,
    _collect_member_rank_summary_job,
    _collect_roll_yield_job,
    _factor_freshness_job,
    _factor_ic_monitor_job,
    _factor_v1v6_job,
    _factor_value_b_job,
    _factor_value_job,
    _inventory_job,
    _rebuild_dict_dryrun_job,
    _seed_futures_rule_job,
    _spot_basis_job,
    _sync_trading_cost_job,
)
from app.jobs.five_min import (
    _five_min_s2_scan_job,
    _five_min_scan_job,
    _submit_five_min_sim_order,
)
from app.jobs.five_min_exit import (
    _five_min_exit_job,
    _five_min_s2_brief_job,
    _five_min_s2_eod_job,
)
from app.jobs.watermark_shadow import (  # noqa: F401  S5 影子 job re-export（保持外部打桩同址）
    _five_min_s2_watermark_shadow_job,
)
from app.jobs.ingest_bars import (
    _daily_futures_refresh_job,
    _extend_index_8888,
    _hourly_job,
    _ingest_job,
    _l0_eod_reconcile_job,
    _minute_and_bars_job,
    _predict_job,
    _rank_job,
    _warehouse_receipt_job,
)
from app.jobs.models_fusion import (
    _backtest_weekly_job,
    _fusion_params,
    _lstm_weekly_job,
    _transmission_weekly_job,
    _weights_monthly_job,
)
from app.jobs.notify_format import (
    OFFHOURS_STALE_MINUTES,
    _CAL_PATH,
    _CLOSE_LABELS,
    _DEC_CACHE,
    _DEC_WARNED,
    _HARVEST_LAG_MIN,
    _MULT_CACHE,
    _MULT_WARNED,
    _decimals,
    _effective_stale_minutes,
    _fmt_money,
    _fmt_num,
    _heartbeat_rows,
    _in_trading_session,
    _is_at,
    _last_close_before,
    _load_trade_calendar,
    _multiplier,
    _nm,
    _norm_hm,
    _pnl_yuan,
    _px_of,
    _side_tag,
    _tick_decimals,
    in_push_window,
    is_trading_day,
)
from app.jobs.notify_push import (
    _PUSH_GATE,
    _collect_hourly_settled,
    _deliver,
    _format_push,
    _fusion_action,
    _push_startup_notice,
    _row_line,
)
from app.jobs.risk_ops import (
    _BRAKE_IDLE_ALERT_KEY,
    _alert_check_job,
    _alert_portfolio_brake_idle,
    _apply_portfolio_brake,
    _backup_daily_job,
    _data_selfcheck_job,
    _kpi_daily_snapshot_job,
    _preopen_gate_job,
    _push_spool_replay_job,
    _sync_cloud_local_job,
)
from app.jobs.runtime import (
    SUBPROCESS_SCRIPTS,
    _SCHEDULER_BOOT_AT,
    _SH_TZ,
    _push_on,
    _reap_stale_running,
    _reap_stale_running_periodic,
    _require_subprocess_success,
    _scripts_dir,
    _switch_on,
)
from app.jobs.s2_manual import (
    _s2_manual_plan_job,
    _s2_manual_review_job,
    _s2_manual_tick_job,
)
from app.jobs.v5x import (
    _tradable_scan_pool,
    _v5x_backfill_job,
    _v5x_close_scan_job,
    _v5x_hourly_brief_job,
    _v5x_scan_job,
    _v5x_snapshot_job,
)

def _verify_script_assets() -> None:
    """启动自检：subprocess 脚本必须存在且可读，否则 ERROR 级告警（不阻断启动）。

    不阻断是因为：同步专用实例也可能不需要全部脚本；但必须**看得见**——
    旧行为是 `if not script.exists(): logger.error(...)` 埋在作业内部，
    只有到点触发时才报一行，等于静默。
    """
    d = _scripts_dir()
    missing = [n for n in SUBPROCESS_SCRIPTS if not (d / n).is_file()]
    if missing:
        logger.error(
            f"[scheduler][ASSET] scripts 目录={d} 缺失生产脚本 {missing} "
            f"—— 相关作业将全部失败（典型原因：.dockerignore 排除 / 镜像未 COPY）")
    else:
        logger.info(f"[scheduler][ASSET] 生产脚本自检通过 {len(SUBPROCESS_SCRIPTS)} 个 ({d})")


def _verify_lookahead_guard() -> None:
    """T16 启动守卫：因子计算的「前视防护」必须有效，否则 ERROR 级告警（fail-loud）。

    历史教训（2026-09-27）：新增开关型参数没被纳入惰性计算触发条件 → 系统不报错，
    只让参数「看起来生效实则无效」（静默退化）。前视防护 `hm < "15:00"` 一旦被
    误删，当日 15:00 巨量会泄漏进量比 → 与未来收益机械相关（虚假 IC）。因此启动
    时用合成数据验证防护仍生效；失效则**大声报错**，不让它带着 bug 静默跑。
    """
    try:
        import importlib.util
        import sys
        sd = _scripts_dir()
        mod_path = sd / "compute_factor_v1v6.py"
        if not mod_path.is_file():
            logger.warning("[scheduler][GUARD] compute_factor_v1v6.py 不在 scripts 目录，跳过前视守卫")
            return
        if str(sd) not in sys.path:
            sys.path.insert(0, str(sd))
        spec = importlib.util.spec_from_file_location("__la_guard__", mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        ok = bool(mod.has_lookahead_guard())
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[scheduler][GUARD] 前视守卫自检异常（未阻断启动）：{e}")
        return
    if ok:
        logger.info("[scheduler][GUARD] 前视防护自检通过（hm<15:00 仍有效）")
    else:
        # 红线失效但绝不静默：ERROR 级，运维必见
        logger.error(
            "[scheduler][GUARD] ⚠️ 前视防护疑似失效：15:00 之后 bar 已泄漏进当日量比！"
            " 请立即检查 compute_factor_v1v6.build_v_factors 的 `hm < DECISION_HM` 过滤。")


def _build_scheduler() -> BlockingScheduler:
    """装配 APScheduler：作业声明唯一事实源在 app/jobs/catalog.py（JobCatalog）。

    第 3 批 S1 起不再在本函数内散写 50 处 add_job 硬编码；循环从 JobCatalog 取
    JobDef 注册，随后由 ops.scheduled_task 字典覆盖 enabled 与 5 段 cron schedule。
    """
    settings = get_settings()
    sched = BlockingScheduler(timezone=settings.env.TZ)
    _verify_script_assets()
    _verify_lookahead_guard()

    from app.jobs.catalog import build_job_catalog, register_catalog_jobs

    catalog = build_job_catalog(settings=settings, switch_on=_switch_on)
    register_catalog_jobs(sched, catalog)

    # 告警事件监听：与原逻辑一致，仅在 ops_alert_check 作业启用注册时挂载
    if "ops_alert_check" in catalog.job_ids:
        try:
            install_scheduler_listener(sched, alert_config_from_env())
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[scheduler] 安装调度告警监听器失败: {e}")

    _apply_task_registry(sched)
    return sched


def _apply_task_registry(sched: BlockingScheduler) -> None:
    """把 ops.scheduled_task 字典控制应用到调度器（2026-10-14，迁移 043）。

    ① 字典 enabled=false 的作业移除（不注册，日志显式说明——绝不静默）；
    ② 挂运行流水监听：全部作业的 SUBMITTED/EXECUTED/ERROR/MISSED 落
       ops.scheduled_task_run（不依赖各作业自己写 task_run）。

    字典表不可用（迁移未应用/库不通）时按原样注册并 WARNING，不阻断启动。
    """
    try:
        from app.ops.task_registry import apply_registry_to_scheduler

        apply_registry_to_scheduler(sched)
    except Exception as e:  # noqa: BLE001 —— 记账/字典基础设施故障不得拖垮调度器
        logger.warning(f"[scheduler] task_registry 应用失败（按原样注册）: {e}")


def _ensure_hourly_uniq_index() -> None:
    """G5：为 hourly_bar 补 (symbol, trade_datetime, src) 唯一约束（幂等、失败不阻断启动）。

    单表混存 csv/akshare 多 src，靠 src 过滤隔离；若历史已存在同主键重复行，
    建索引会失败——此时跳过并告警（重复行需先清洗），不阻断调度启动。
    """
    from sqlalchemy import text

    from app.core.db import get_engine

    ddl = (
        "CREATE UNIQUE INDEX IF NOT EXISTS hourly_bar_uniq "
        "ON hourly_bar (symbol, trade_datetime, src)"
    )
    try:
        with get_engine().begin() as conn:
            conn.execute(text(ddl))
        logger.info("[scheduler] hourly_bar unique index ensured")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[scheduler] hourly_bar unique index skipped (可能已存在重复行，需清洗): {e}")


def main() -> None:
    setup_logging()
    settings = get_settings()
    logger.info(f"[scheduler] starting role={settings.env.ROLE}")

    sched = _build_scheduler()

    # ★ 2026-11-07：启动自愈——收尾上一进程遗留的 running 僵尸记录（见函数 docstring）。
    #   必须在本进程任何作业开跑之前执行，故置于 sched.start() 之前。
    if settings.env.ROLE != "api":  # 仅调度器进程收尾，API 容器不动记账
        _reap_stale_running()

    # ★ P2-2 / CL-20261108-10：启动参数快照（在本进程任何作业开跑之前）。
    #   放在 _reap_stale_running 之后、sched.start() 之前，保证快照对应的是
    #   「这一轮进程真正生效的参数」。失败只告警，由守卫兜底可见。
    try:
        from app.core.config_snapshot import record_config_snapshot
        with session_scope() as s:
            record_config_snapshot(s, role=settings.env.ROLE or "scheduler")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[scheduler] 启动参数快照写入失败（守卫会报 FAIL）：{exc}")

    # CL-20261205-06：scheduler 是 SIM 进程内订单簿的持有者，必须在任何作业
    # 开跑前恢复未终态订单；真实网关也在此统一回查。失败必须留痕，不静默跳过。
    if settings.env.ROLE != "api":
        try:
            from app.execution.execution_runtime import recover_on_startup

            recovered = recover_on_startup(role=settings.env.ROLE or "scheduler")
            logger.info(f"[scheduler] execution startup recovery processed={recovered}")
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"[scheduler] 启动订单恢复失败（未重下，需人工核对）：{exc}")

    def _shutdown(*_):
        logger.info("[scheduler] shutdown signal received")
        try:
            sched.shutdown(wait=False)
        except Exception as exc:
            logger.opt(exception=True).warning(f"[silent-swallow] 异常被静默忽略（此处原本为 pass）: {exc}")
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    # 启动时立刻执行一次（方便调试），由 RUN_ON_BOOT=0 关闭。
    # 同步专用模式（CLOUD_SYNC_ENABLED=1，跑在 CB 裸机、不经 docker 服务名）不连本地
    # timescaledb，跳过 boot 作业与 hourly 索引检查，避免无害报错噪声。
    if os.getenv("CLOUD_SYNC_ENABLED") != "1" and os.getenv("RUN_ON_BOOT", "1") == "1":
        time.sleep(3)  # 等 DB ready
        _ensure_hourly_uniq_index()
        _ingest_job("boot")

    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        _shutdown()

if __name__ == "__main__":
    main()

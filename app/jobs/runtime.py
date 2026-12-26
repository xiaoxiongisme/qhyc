"""调度运行时叶子基础：时区、开关读取、脚本目录与僵尸任务回收（无内部跨模块依赖）。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from sqlalchemy import text
from app.core.logging import logger
from app.core.db import get_engine


_SH_TZ = ZoneInfo("Asia/Shanghai")


def _require_subprocess_success(proc, label: str,
                                tolerated: tuple[int, ...] = ()) -> None:
    """subprocess 作业非 0 退出必须让作业抛异常（CL-20261107-19）。

    ``ops.scheduled_task_run`` 的 success 判据是 apscheduler 的
    ``EVENT_JOB_EXECUTED``——**只要作业函数没抛异常就记 success**。所以
    ``logger.warning`` 记下 stderr 毫无用处：2026-11-07 的 pgconn.py 误删事故里
    9 个脚本连续 ImportError，流水仍是 11 次全绿。

    ``tolerated`` 只给「非 0 = 业务状态而非脚本崩溃」的作业（如
    factor_freshness 的 exit=1 = 有因子仍断供、脚本内部已发硬告警）。
    调用方的 ``except Exception`` 必须重新 raise，否则这里抛了也会被自己吞掉。
    """
    rc = proc.returncode
    if rc == 0 or rc in tolerated:
        return
    tail = ((proc.stderr or "") + "\n" + (proc.stdout or ""))[-1200:]
    raise RuntimeError(f"[scheduler] {label} 非 0 退出 rc={rc}: {tail}")


def _switch_on(switch_key: str, env_name: str | None = None, default: bool = False) -> bool:
    """读功能开关：优先 cfg_feature_switch（迁移 008），表缺失/异常时回退 env。

    迁移 008 应用后由数据库控制；迁移前（表不存在）行为与现在完全一致（env 为准）。
    回退路径绝不抛错，避免熔断误杀。
    """
    try:
        with get_engine().connect() as conn:
            row = conn.execute(
                text("SELECT enabled FROM cfg_feature_switch WHERE switch_key = :k"),
                {"k": switch_key}).scalar()
            if row is not None:
                return bool(row)
    except Exception as exc:  # noqa: BLE001  表不存在 / 连接失败 → 回退
        logger.opt(exception=True).warning(f"[silent-swallow] 异常被静默忽略（此处原本为 pass）: {exc}")
    if env_name is not None:
        return os.getenv(env_name, "1" if default else "0") == "1"
    return default


def _push_on() -> bool:
    """S2 推送总开关（CL-20261129-16）。关掉后四段推送全静默，交易逻辑不受影响。"""
    return _switch_on("five_min_s2_push_enabled", "QH_FIVE_MIN_S2_PUSH", default=False)


SUBPROCESS_SCRIPTS = (
    "sync_cloud_local.py",
    # Phase 4（因子层）：缺任一都会在 16:20/16:45 静默失败，故一并纳入启动自检
    "compute_factor_v1v6.py",
    "factor_ic_monitor.py",
    # Phase 4/6（准入裁决 / 迁移执行）：人工与部署入口
    "admit_factors.py",
    "db_apply_migrations.py",
    # R3：仓单日报采集（scrapling 浏览器版，四所）；依赖镜像 WITH_SCRAPLING=1 装好 scrapling+chromium
    "collect_warehouse_receipt.py",
    # 2026-10-27：futures_rule（保证金率/涨跌停/合约乘数）此前**没有任何调度**，纯靠人工播种；
    # 最后一次 2026-10-08 人工执行后停更 19 天，导致盘前门"规则过期"判 UNKNOWN 阻塞、
    # G4 交易日历退化为二义判定。脚本自带 max(trade_date)+1 续跑且按日幂等，故纳入每日调度
    # + 启动自检，杜绝再次静默停滞。
    "seed_futures_rule.py",
    # 2026-10-28 同类排查（"还有没有第二个 futures_rule"）：按数据新鲜度扫全库，
    # daily_bar/contract_daily/hourly_bar/spot_basis/warehouse_receipt/inventory 全部新鲜
    # （10-27/10-28），唯独字典与采集类中 3 张滞后，且均无调度、与 futures_rule 同属
    # "纯手工家族"：
    #   roll_yield     最新 2026-09-30，停更 27 天  -> collect_roll_yield.py（每日补采）
    #   dim_trading_cost 最新 updated_at 2026-10-08，停更 19 天（与 futures_rule 同一时刻停摆）
    #                                                -> sync_cost_from_exchange.py（每周 --apply）
    #   dim_variety_tick_history 由 rebuild_dict_from_akshare.py 写入（每周 dry-run 漂移检测，
    #                                                刻意不 --apply，理由见作业 docstring）
    "collect_roll_yield.py",
    "sync_cost_from_exchange.py",
    "rebuild_dict_from_akshare.py",
    # CL-20261107-01 S5：月度归档（子目录，路径相对 scripts/）。
    # 缺了不会报错、只会每月静默少一份归档，所以同样纳入启动自检。
    "ops/archive_nontradable.py",
    # CL-20261215-03：每日 KPI 快照（08:55）。曾因作业内路径漏 ops/ 子目录
    # 从未自动成功过；纳入启动自检，路径错在启动时即暴露而非到点才报一行。
    "ops/kpi_daily_snapshot.py",
)


def _scripts_dir() -> Path:
    """容器内 /app/scripts（__file__=/app/app/scheduler.py → parents[1]=/app）。"""
    return Path(__file__).resolve().parents[2] / "scripts"


def _reap_stale_running() -> None:
    """启动自愈：把上一进程遗留的 ``status='running'`` 记录收尾为 ``aborted``。

    ★ 2026-11-07 新增（实测缺陷）。进程被 restart 打断时，正在执行的作业来不及
      走 ``TaskRepository.finish()`` / 监听器的 EXECUTED 事件，``ops.scheduled_task_run``
      会**永远**留下 ``status='running' / finished_at=NULL`` 的僵尸行。
      实测（2026-11-07 21:50）：33/9065 条，最早 11-05，分布
      scheduler_resync 28 / fusion_scan 3 / hourly_collect 2，且每次重启恰好新增一条
      （11-06 22:30 resync ↔ 22:31 重启；11-07 14:00 resync ↔ 14:04 重启）。

    危害是**监控数据污染**：任何「查 running 任务判断是否卡住」的诊断都会被误导
    （2026-11-07 审计时曾据此误判"有任务 hang 住"）。

    为何语义铁定成立：本函数在 ``sched.start()`` **之前**执行，此刻进程内还没有
    任何作业实例在跑 ⇒ 库里所有 running 必然是上一进程（已被 kill）的遗物。

    只改记录不动业务；任何异常都不阻断启动。
    """
    from sqlalchemy import text as _text

    try:
        from app.core.db import get_session_factory

        with get_session_factory()() as s:
            n = s.execute(_text(
                "UPDATE ops.scheduled_task_run SET "
                "  status = 'aborted', "
                "  finished_at = COALESCE(finished_at, now()), "
                "  message = COALESCE(message, '') || ' [reaped: 上一进程重启遗留]' "
                "WHERE status = 'running'"
            )).rowcount
            s.commit()
        if n:
            logger.warning(
                f"[scheduler] 启动自愈：{n} 条上一进程遗留的 running 记录已置 aborted"
                f"（进程重启打断正在执行的作业所致，非任务故障）")
    except Exception as e:  # noqa: BLE001 —— 记账清理失败绝不阻断启动
        logger.warning(f"[scheduler] 启动自愈清理 running 记录失败（忽略，不阻断启动）: {e}")


_SCHEDULER_BOOT_AT = datetime.now(timezone.utc)


def _reap_stale_running_periodic() -> None:
    """周期自愈（CL-20261111-02 / CL-20261115-03）：收尾两类和尚 running 流水。

    ① 启动前遗留：``_reap_stale_running`` 只在启动时跑一次，依赖「启动瞬间本进程
    尚无活作业 ⇒ 库里 running 全是上一进程遗物」的不变式。周期 reaper 每 30 分钟
    再扫一遍 ``started_at`` 早于本进程启动时刻的记录，零误伤活作业。

    ② **超时兜底（2026-11-15 新增，CL-20261115-03）**：11-15 实测 20 条僵尸
    running 全部始于本进程启动之后（scheduler 启于 11-13 19:58，僵尸始于
    11-13 20:00），① 完全够不着。根因是 ``install_run_recorder`` 的进程内配对
    字典偶发丢失，record_finish(None) 静默 return。故补一层**不依赖 EVENT 事件**
    的收尾：running 超 2 小时即按 reaped 语义置 aborted（与
    OPS-REAPED-ABORT-ONLY 的僵尸判据同阈值），message 明标疑似原因。

    ★ 这只是**记账收尾**，不会杀作业：真卡死的作业仍由既有心跳断言
    OPS-JOBHB-CRON-AWARE / OPS-REAPED-ABORT-ONLY 的「aborted 必须带 reaped」
    判据发现，日志同时列出 task_id 供运维追溯，绝不静默掩盖。
    """
    from sqlalchemy import text as _text

    try:
        from app.core.db import get_session_factory
        with get_session_factory()() as s:
            n = s.execute(_text(
                "UPDATE ops.scheduled_task_run SET "
                "  status = 'aborted', "
                "  finished_at = COALESCE(finished_at, now()), "
                "  message = COALESCE(message, '') || ' [reaped: 周期自愈-启动前遗留]' "
                "WHERE status = 'running'"
                "  AND started_at < :boot"
            ), {"boot": _SCHEDULER_BOOT_AT}).rowcount
            stale_tasks = [str(r[0]) for r in s.execute(_text(
                "SELECT DISTINCT task_id FROM ops.scheduled_task_run "
                "WHERE status = 'running'"
                "  AND started_at < now() - interval '2 hours' "
                "ORDER BY task_id"
            )).fetchall()]
            m = s.execute(_text(
                "UPDATE ops.scheduled_task_run SET "
                "  status = 'aborted', "
                "  finished_at = COALESCE(finished_at, now()), "
                "  message = COALESCE(message, '') || "
                "    ' [reaped: 周期自愈-超时未收尾，疑似 EVENT 配对丢失或作业卡死]' "
                "WHERE status = 'running'"
                "  AND started_at < now() - interval '2 hours'"
            )).rowcount
            s.commit()
        if n:
            logger.warning(
                f"[scheduler] 周期自愈：{n} 条启动前遗留 running 记录已置 aborted"
                f"（上一进程崩溃残留，非任务故障）")
        if m:
            logger.warning(
                f"[scheduler] 周期自愈：{m} 条超时 running 已按 reaped 收尾 "
                f"task_id={stale_tasks}（仅记账收尾，不杀作业；"
                f"真卡死由作业心跳与 aborted 归因断言发现）")
    except Exception as e:  # noqa: BLE001 —— 记账清理失败绝不阻断调度
        logger.warning(f"[scheduler] 周期自愈清理 running 记录失败（忽略）: {e}")

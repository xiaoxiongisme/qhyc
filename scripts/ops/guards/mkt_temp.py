# -*- coding: utf-8 -*-
"""市场温度计开火信号守卫（CL-20261227-07）。"""
from __future__ import annotations

from pathlib import Path

# 与其他域模块一致：把 __file__ 重映射到入口脚本，保持 parents[2] 语义不变
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT  # noqa: F401

_OBS_START = "2026-12-28 00:00+08"
_FORBIDDEN = ("app.execution", "order_service", "place_order", "execution_order",
              "execution_enabled", "EXECUTION_ENABLED")


def _c_mkt_temp_signal_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261227-07：市场温度计开火信号（观察期）——表在、在跟行情、只推信号不接交易、调度一致。"""
    try:
        tbl = c.scalar(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='ops' AND table_name='mkt_temp_signal'")
        if not tbl:
            return False, "ops.mkt_temp_signal 存在", "表缺失", "应用 migrations/145_mkt_temp_signal.sql"
        src_path = _REPO_ROOT / "scripts/ops/mkt_temp_signal.py"
        if not src_path.is_file():
            return False, "信号脚本存在", f"缺 {src_path.name}", "补齐 scripts/ops/mkt_temp_signal.py"
        src = src_path.read_text(encoding="utf-8", errors="ignore")
        hits = [k for k in _FORBIDDEN if k in src]
        if hits:
            return False, "只推信号、不接交易（脚本不引用任何下单/执行模块）", f"出现禁用引用 {hits}", \
                "温度计信号不得接入执行层；若确需交易须另立 CL 并过事前信号关"
        # 调度：字典行 enabled + schedule 与宿主 crontab（task_runner 回填的 host_cron）一致
        d = c.rows("SELECT enabled::text, schedule FROM ops.scheduled_task "
                   "WHERE task_id='cron_mkt_temp_signal'")
        if not d:
            return False, "任务字典行存在", "缺 cron_mkt_temp_signal", "补 ops.scheduled_task 行"
        enabled, sched = d[0]
        if enabled not in ("t", "true", "1") or sched != "*/2 * * * *":
            return False, "字典 enabled=t 且 schedule=*/2 * * * *", f"enabled={enabled} schedule={sched}", \
                "核对 ops.scheduled_task 与宿主 crontab 是否同为 */2 * * * *"
        n_ok = c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE task_id='cron_mkt_temp_signal' AND status='success' AND exit_code=0
              AND payload->>'host_cron' = :sched
              AND started_at >= now() - interval '7 days'
        """, sched=sched)
        # 观察期是否已经开始（行情表里出现 >= START 的桶）
        wl = sorted({f"{v}888" for v in c.whitelist}) or ["__none__"]
        n_new = c.scalar("""
            SELECT count(DISTINCT bucket) FROM l1_mkt.bar_60m
            WHERE bucket >= CAST(:st AS timestamptz) AND symbol = ANY(:s)
        """, st=_OBS_START, s=wl)
        n_rows = c.scalar("SELECT count(*) FROM ops.mkt_temp_signal")
        if not n_new:
            ok = n_ok >= 1
            return ok, "观察期未到/尚无新桶：只要求 cron 在跑且字典一致", \
                f"n_new={n_new} rows={n_rows} ok_runs_7d={n_ok} schedule={sched}", \
                "" if ok else "cron 未在跑（近7日无 success 且 host_cron 一致流水）；检查宿主 crontab"
        # 台账落后行情表多少个桶（正常 ≤2：桶收盘 60s 后处理 + 稀薄桶最晚等 25min）
        lag = c.scalar("""
            WITH lb AS (SELECT max(bucket) AS b FROM l1_mkt.bar_60m WHERE symbol = ANY(:s)),
                 lg AS (SELECT max(bucket) AS b FROM ops.mkt_temp_signal)
            SELECT count(DISTINCT x.bucket)
            FROM l1_mkt.bar_60m x, lb, lg
            WHERE x.symbol = ANY(:s) AND lg.b IS NOT NULL
              AND x.bucket > lg.b AND x.bucket <= lb.b
        """, s=wl)
        ok = (n_rows >= 1) and (lag <= 2) and (n_ok >= 1)
        return ok, "观察期内台账非空、落后行情 ≤2 个桶、cron 近 7 日有成功流水", \
            f"rows={n_rows} new_buckets={n_new} lag_buckets={lag} ok_runs_7d={n_ok}", \
            "" if ok else "温度计台账停更或 cron 未跑；查 /home/ubuntu/qhyc_work/logs/qhyc_mkt_temp_signal.log"
    except Exception as exc:  # noqa: BLE001
        return False, "市场温度计开火信号", "查询失败", f"{type(exc).__name__}: {str(exc)[:120]}"

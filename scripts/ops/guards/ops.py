# -*- coding: utf-8 -*-
"""ops 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _c_push_delivery_healthy(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-04：推送**当前投递健康**独立断言（失败率 / 2h内失败 / 丢失）。

    背景：2026-12-15 19:49-22:26 pushplus 返回 code=999 服务端验证错误，6 条告警
    推送失败后落 spool 并补发成功；但缺独立断言把这些进日报（只有 spool 重放
    健康检查，不覆盖投递本身）。判据：
      1) 最近 3 条非 suppressed 投递连续失败 → FAIL（通道当前不通）；
      2) 近 2h 有失败且 channel='none'（未落 spool = 真丢失风险）→ FAIL；
      3) 近 2h 推送失败 > 5 条 → FAIL（失败风暴）；
      4) spool 积压超上限或最旧超 SPOOL_MAX_AGE_HOURS → FAIL（降级也失效）。
    24h 失败率只入 observed 供日报观察，不做永久红：历史波动不该天天报警。
    """
    label = "推送投递健康（无连续失败/2h无丢失/spool不超限）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        row = c.rows("""
            SELECT count(*) FILTER (WHERE sent_at > now() - interval '2 hours' AND NOT ok),
                   count(*) FILTER (WHERE sent_at > now() - interval '24 hours' AND NOT ok),
                   count(*) FILTER (WHERE sent_at > now() - interval '24 hours'),
                   count(*) FILTER (WHERE sent_at > now() - interval '2 hours'
                                      AND NOT ok AND channel = 'none')
            FROM ops.push_send_ledger
        """)
        f2, f24, t24, lost2 = (tuple(row[0]) if row else (0, 0, 0, 0))
        last = c.rows("""
            SELECT ok FROM ops.push_send_ledger
            WHERE channel <> 'suppressed'
            ORDER BY id DESC LIMIT 3
        """)
        streak = 0
        for (ok,) in last:
            if ok:
                break
            streak += 1
        rate = (int(f24) / int(t24) * 100.0) if int(t24 or 0) else 0.0
        obs.append(f"24h失败={int(f24)}/{int(t24)}({rate:.1f}%) 2h失败={int(f2)} 连败={streak}")
        if streak >= 3:
            bad.append(f"最近连续 {streak} 条推送未送达")
        if int(lost2 or 0) > 0:
            bad.append(f"近2h 有 {int(lost2)} 条投递未落 spool（channel=none，消息丢失风险）")
        if int(f2 or 0) > 5:
            bad.append(f"近2h 推送失败 {int(f2)} 条")
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    try:
        from app.notify.pushplus import (
            SPOOL_MAX_AGE_HOURS,
            SPOOL_MAX_PENDING,
            spool_stats,
        )

        st = spool_stats()
        p = int(st.get("pending", 0))
        oldest = float(st.get("oldest_hours", 0) or 0)
        dead = int(st.get("dead", 0))
        obs.append(f"spool积压={p} 最旧={oldest:.1f}h dead={dead}")
        if p < 0:
            bad.append(f"spool 目录不可读: {st.get('error')}")
        elif p > SPOOL_MAX_PENDING:
            bad.append(f"spool 积压 {p} 超上限 {SPOOL_MAX_PENDING}")
        elif p and oldest > SPOOL_MAX_AGE_HOURS:
            bad.append(f"spool 最旧消息 {oldest:.1f}h > {SPOOL_MAX_AGE_HOURS:.0f}h")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"spool 状态读取失败 {type(exc).__name__}: {str(exc)[:100]}")
    return (not bad), label, " ".join(obs), "；".join(bad)


def _c_ops_schedule_source_aligned(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-15：DB 字典 schedule 必须与宿主 crontab 实际触发行一致。

    ops.scheduled_task.schedule 只是元数据；cron_* 任务的真实触发在宿主 crontab，
    由 task_runner.py 包装执行。过去改 09:10→09:20 时只改 DB 会误判已修复。
    task_runner.py 现在把宿主行镜像到流水的 payload.host_cron，守卫直接在容器内
    比对两处真相；无镜像流水的任务跳过（不误伤从未触发过的低频任务）。
    """
    runner = _5m_src("scripts", "ops", "task_runner.py")
    static_ok = (
        "def _host_cron_spec(" in runner
        and 'payload["host_cron"]' in runner
        and "CAST(:'payload' AS jsonb)" in runner
    )
    try:
        rows = c.rows("""
            WITH latest AS (
                SELECT DISTINCT ON (task_id) task_id,
                       payload->>'host_cron' AS host_cron, started_at
                FROM ops.scheduled_task_run
                WHERE payload ? 'host_cron'
                ORDER BY task_id, started_at DESC
            )
            SELECT d.task_id, d.schedule, l.host_cron, l.started_at
            FROM ops.scheduled_task d JOIN latest l USING (task_id)
            WHERE d.enabled AND l.host_cron IS NOT NULL
              AND regexp_replace(btrim(d.schedule), '\\s+', ' ', 'g')
                  <> regexp_replace(btrim(l.host_cron), '\\s+', ' ', 'g')
            ORDER BY d.task_id
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "DB调度与宿主crontab一致", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:180]}"
    bad = [f"{r[0]}(DB={r[1]!r}, 宿主={r[2]!r})" for r in rows]
    if not static_ok:
        bad.append("task_runner.py 未镜像 host_cron（守卫静态断言失败）")
    if bad:
        return False, "DB调度与宿主crontab一致", f"不一致 {len(rows)} 项", \
            "；".join(bad[:8])
    try:
        mirrored = int(c.scalar(
            "SELECT count(DISTINCT task_id) FROM ops.scheduled_task_run "
            "WHERE payload ? 'host_cron'") or 0)
    except Exception:  # noqa: BLE001
        mirrored = -1
    return True, "DB调度与宿主crontab一致", f"镜像任务={mirrored}, 不一致=0", ""


def _c_ops_oom_kill_watch(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-07：作业被 OOM kill（exit_code=137）必须可见，不许当排除项忽略。

    四轮盲区扫描 P1：cron_fetch_1min 等作业 exit_code=137（内核 OOM 杀进程）
    长期被当"排除项"忽略，无独立告警。实测近 30 天 1 次（12-12）、
    全历史 3 次。本守卫在 7 天窗口内发现任一 137 即告警（warn 级，不 block），
    使偶发 OOM 进入日报；根治（work_mem/cgroup）仍由 CL-20261208-03 挂账。
    窗口化查询，避免全表扫 scheduled_task_run。
    """
    label = "近7天无作业被OOM kill（exit_code=137）"
    try:
        rows = c.rows("""
            SELECT task_id, count(*) AS n, max(started_at) AS last_at
            FROM ops.scheduled_task_run
            WHERE exit_code = 137 AND started_at > now() - interval '7 days'
            GROUP BY task_id ORDER BY n DESC
        """)
        if not rows:
            return True, label, "oom_kills_0", "近7天无137"
        detail = "; ".join(f"{r[0]}×{int(r[1])}@{r[2]}" for r in rows[:5])
        total = sum(int(r[1]) for r in rows)
        return False, label, f"oom_kills_{total}", f"近7天OOM kill: {detail}"
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"


def _c_db_oom_kill_watch(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-01：DB（postgres）被内核 cgroup OOM kill 必须独立可见。

    实证 2026-12-16：2026-12-07~14 内核 OOM killer 在 qhyc-timescaledb 的 4GiB
    cgroup 内杀 postgres 后端 13 次（PG 日志 signal 9；cgroup memory.events
    oom=110 / oom_kill=16，peak≈4GiB 上限；容器 RestartCount=0 → postmaster
    存活、无重启痕迹）。旧 OPS-OOM-KILL-WATCH 只看 scheduled_task_run.exit_code=137，
    对 DB 后端被杀完全失明。

    数据源：宿主 cron host_oom_collect 解析 journalctl -k 写 ops.host_oom_event /
    ops.host_oom_collect_state。判据（此刻判定，24h 窗口自动收敛）：
      1) 采集器心跳 > 120 分钟 → FAIL（采集器死了不能假绿）；
      2) 近 24h 有 process='postgres' 的 cgroup OOM kill → FAIL（block）。
    非 postgres 的宿主 cgroup OOM kill 只进 observed/detail 不直接 FAIL
    （作业进程 OOM 由 OPS-OOM-KILL-WATCH 负责）。
    """
    label = "近24h 无 postgres 被内核 cgroup OOM kill 且采集器心跳新鲜"
    try:
        hb = c.rows(
            "SELECT last_run_at, EXTRACT(EPOCH FROM now() - last_run_at) / 60.0 "
            "FROM ops.host_oom_collect_state WHERE id = 1"
        )
        if not hb:
            return False, label, "心跳缺失", "ops.host_oom_collect_state 无 id=1 行"
        age_min = float(hb[0][1] or 0)
        if age_min > 120:
            return False, label, f"心跳过期{age_min:.0f}min", \
                f"host_oom_collect 已 {age_min:.0f} 分钟未运行（上次 {hb[0][0]}）"
        rows = c.rows("""
            SELECT process, count(*) AS n, max(killed_at) AS last_at
            FROM ops.host_oom_event
            WHERE killed_at > now() - interval '24 hours'
            GROUP BY process ORDER BY n DESC
        """)
        pg_n = sum(int(r[1]) for r in rows if r[0] == "postgres")
        all_n = sum(int(r[1]) for r in rows)
        if pg_n > 0:
            last_pg = max(r[2] for r in rows if r[0] == "postgres")
            return False, label, f"postgres_oom_24h={pg_n}", \
                f"近24h postgres 被 cgroup OOM kill {pg_n} 次，最近 {last_pg}"
        return True, label, f"postgres_oom_24h=0, other_24h={all_n}, hb={age_min:.0f}min", \
            "近24h 无 postgres 被 OOM kill"
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"


def _c_tsdb_compression_healthy(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-07：TimescaleDB 压缩策略健康（作业启动失败可见 + 压缩真推进）。

    实证 2026-12-16：job 1009（bar_30m Compression Policy）在 2026-11-12
    19:38:24–34 连续 13 次 ``failed to start job``（10 秒内 worker 启动失败，
    当时 max_worker_processes=8 低于 timescaledb.max_background_workers=16），
    之后 67 次成功、最近 12-15 19:39 Success；bar_30m 91 chunk 已压 89
    （剩 2 个为 30 天内新块）；14 个作业当前全部 Success。旧守卫对
    timescaledb_information.job_errors 零监控、也不校验逾期未压块。
    判据（此刻判定）：
      1) 近 7 天 job_errors = 0（历史错误只进观测不阻断）；
      2) 全部 policy_compression 作业 last_run_status='Success' 且 36h 内成功；
      3) 超过 compress_after+1 天仍未压缩的 chunk = 0。
    """
    label = "TimescaleDB 压缩策略健康（近7天无作业错误/压缩作业成功/无逾期未压块）"
    try:
        err_rows = c.rows("""
            SELECT count(*) FILTER (WHERE finish_time > now() - interval '7 days'),
                   count(*) AS hist_total,
                   max(finish_time) AS last_fail
            FROM timescaledb_information.job_errors
        """)
        err7 = int(err_rows[0][0] or 0) if err_rows else 0
        hist = int(err_rows[0][1] or 0) if err_rows else 0
        jobs = c.rows("""
            SELECT j.job_id, j.hypertable_name, s.last_run_status,
                   s.last_successful_finish,
                   EXTRACT(EPOCH FROM now() - s.last_successful_finish) / 3600.0
            FROM timescaledb_information.jobs j
            LEFT JOIN timescaledb_information.job_stats s ON s.job_id = j.job_id
            WHERE j.proc_schema = '_timescaledb_functions'
              AND j.proc_name = 'policy_compression'
            ORDER BY j.job_id
        """)
        stale = c.rows("""
            SELECT j.job_id, j.hypertable_name, count(*) AS n
            FROM timescaledb_information.jobs j
            JOIN timescaledb_information.chunks c
              ON c.hypertable_schema = j.hypertable_schema
             AND c.hypertable_name = j.hypertable_name
            WHERE j.proc_schema = '_timescaledb_functions'
              AND j.proc_name = 'policy_compression'
              AND NOT c.is_compressed
              AND c.range_end < now()
                    - (j.config->>'compress_after')::interval
                    - interval '1 day'
            GROUP BY 1, 2 ORDER BY 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"

    bad: list[str] = []
    if err7 > 0:
        bad.append(f"近7天 TimescaleDB 作业错误 {err7} 次")
    if not jobs:
        bad.append("未找到 policy_compression 作业（压缩策略缺失）")
    bad_jobs = []
    for row in jobs:
        jid = row[0]
        status = str(row[2] or "")
        age_h = row[4]
        if status != "Success":
            bad_jobs.append(f"job {jid} status={status or 'null'}")
        elif age_h is None or float(age_h) > 36.0:
            bad_jobs.append(f"job {jid} 上次成功超36h")
    if bad_jobs:
        bad.append("压缩作业异常: " + "; ".join(bad_jobs[:5]))
    stale_n = sum(int(r[2]) for r in stale)
    if stale_n > 0:
        bad.append("逾期未压缩 chunk: " + ", ".join(
            f"job {r[0]}/{r[1]}×{int(r[2])}" for r in stale[:5]))
    obs = (f"errors_7d={err7} (hist={hist}), compression_jobs={len(jobs)}, "
           f"stale_uncompressed={stale_n}")
    return (not bad), label, obs, "；".join(bad)


def _c_task_dict_aligned(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-13：任务字典必须如实描述真实运行态。

    2026-11-29 实测（用户问"字典还能不能信"）：字典对 **46 个 apscheduler 行、
    13 个 crontab 行**里至少 8 条说谎——
      · 12 条 TimescaleDB 压缩策略（job 1000-1013，每 12h 真在跑）**一条都没登记**，
        字典里只有一条笼统的 ``cron_compress_chunks``，看起来像"压缩只有一件事"；
      · 5 条 crontab 任务标成 ``executor='manual'``（cron_git_sync_check /
        cron_invariant_guard / infer_main_contract_daily / daily_derived_reconcile /
        cron_bar_consistency_check），从字典根本看不出它们每天在跑；
      · ``push_spool_replay`` 的 target 写成 ``runtime/push_spool``（既非脚本也非
        函数），``v5x_hourly_brief`` / ``cron_sync_account_equity`` target 为空；
      · ``cloud_local_sync`` 标成 apscheduler/``15 3 * * *``，但代码里它**只在
        CLOUD_SYNC_ENABLED=1 的同步专用实例注册**，云端永不启用。

    断言三面：
      A. TSDB 作业覆盖：每个 scheduled 的 TimescaleDB 作业必须有 ``meta.tsdb_job_id``
         对应的字典行（策略能跑但台账看不见 = 下次"这是谁在跑"又查不出来）；
         反向：字典里登记了但作业已不存在 → 陈旧行同样报出。
      B. target 可解析：apscheduler/crontab 行的 target 至少要能定位到一个真实存在的
         脚本；``file.py::func`` 形式还要能查到该函数（AST 静态查，不执行）。
         仓外路径（/opt/qhyc-ops/*、/home/ubuntu/*）属宿主运维资产，跳过不判。
      C. crontab 行必须带 5 段 cron：``'unknown'`` 等于"不知道什么时候跑"，
         正是当年 v5x_scan 被误判的直接原因（CL-20261109-07）。

    定 warn 而非 block：字典是描述层，错描述不会直接让链路停摆；但它必须每轮
    出现在报告里，否则"台账不可信"就永远修不掉。
    """
    import ast  # noqa: PLC0415

    label = "任务字典如实描述运行态（TSDB 覆盖 / target 可解析 / crontab 有真节奏）"
    bad: list[str] = []
    obs: list[str] = []
    root = _REPO_ROOT

    # ---- A. TimescaleDB 作业覆盖（命名约定 tsdb_job_<job_id>，与 073 一致）
    try:
        jobs = c.rows("SELECT job_id, scheduled FROM timescaledb_information.jobs")
        live = {int(r[0]) for r in jobs}
        active = {int(r[0]) for r in jobs if r[1]}
        reg: set[int] = set()
        enabled_reg: set[int] = set()
        for tid, en in c.rows(
                "SELECT task_id, enabled FROM ops.scheduled_task "
                "WHERE executor = 'timescaledb_job'"):
            m = re.match(r"^tsdb_job_(\d+)$", (tid or "").strip())
            if not m:
                bad.append(f"TSDB 行命名不合约定（应为 tsdb_job_<job_id>）: {tid}")
                continue
            jid = int(m.group(1))
            reg.add(jid)
            if en:
                enabled_reg.add(jid)
        obs.append(f"tsdb={len(active)}跑/{len(active & reg)}登记")
        miss = sorted(active - reg)
        stale = sorted(enabled_reg - live)
        if miss:
            bad.append(f"未登记的 TSDB 作业 job_id={miss}（策略在跑但台账看不见）")
        if stale:
            bad.append(f"字典 enabled 但作业已不存在 job_id={stale}（策略被删/重建后未同步）")
    except Exception as exc:                                     # noqa: BLE001
        bad.append(f"TSDB 作业核对失败 {type(exc).__name__}: {str(exc)[:100]}")

    # ---- B/C. target 可解析 + crontab 节奏
    try:
        rows = c.rows(
            "SELECT task_id, executor, coalesce(target, ''), coalesce(schedule, '') "
            "FROM ops.scheduled_task "
            "WHERE executor IN ('apscheduler', 'crontab') ORDER BY task_id")
    except Exception as exc:                                     # noqa: BLE001
        return (not bad, label, " ".join(obs),
                "；".join(bad + [f"字典读取失败 {type(exc).__name__}: {str(exc)[:100]}"]))

    checked = skipped = 0
    for tid, ex, target, sched in rows:
        if ex == "crontab" and len((sched or "").split()) != 5:
            bad.append(f"{tid} executor=crontab 但 schedule={sched!r}（拿不到真实节奏）")
        tgt = (target or "").strip()
        if not tgt:
            bad.append(f"{tid} target 为空（查不到真实入口）")
            continue
        # 三套历史写法都要认：`path.py::func`、`a.b.module:func`（点号模块 +
        # 单冒号，five_min_* 三条就是这么写的）、命令串里的 `scripts/xx.py`。
        frag, fn = "", ""
        if "::" in tgt:
            frag, fn = tgt.split("::", 1)
            fn = fn.split("(")[0].strip()
            frag = frag.strip()
        elif re.match(r"^[\w.]+\.py:[A-Za-z_]\w*", tgt):
            mod, fn = tgt.split(":", 1)
            fn = fn.split("(")[0].strip()
            frag = mod
        elif re.match(r"^[\w.]+:[A-Za-z_]\w*$", tgt):
            mod, fn = tgt.split(":", 1)
            frag = mod.replace(".", "/") + ".py"
        else:
            hits = re.findall(r"[\w./\\-]+\.(?:py|sh)", tgt)
            if hits:
                frag = hits[0]
            else:
                # 形如 /Docker/qhyc_archive/nontradable 的**输出目录**不是脚本，
                # 不能当失真报（真实入口在 meta/nearby 字段里另行固定）。
                if tgt.startswith("/") or "/" in tgt:
                    skipped += 1
                else:
                    bad.append(f"{tid} target 无法定位脚本：{tgt}")
                continue

        p = _resolve_repo_path(root, frag.strip())
        if p.is_absolute() and root not in p.parents:
            skipped += 1              # 宿主运维资产（/opt/qhyc-ops、/home/ubuntu）
            continue
        if not p.is_file():
            bad.append(f"{tid} target 指向不存在的文件 {frag}")
            continue
        checked += 1
        # 静态确认函数/常量存在（不执行、不 import）
        if fn and fn.isidentifier() and p.suffix == ".py":
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
                names = {n.name for n in ast.walk(tree)
                         if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                names |= {t.id for n in ast.walk(tree)
                          if isinstance(n, ast.Assign)
                          for t in n.targets if isinstance(t, ast.Name)}
                if fn not in names:
                    bad.append(f"{tid} target 符号 {fn} 在 {frag} 中不存在")
            except SyntaxError:
                bad.append(f"{tid} target 文件语法错误 {frag}")
    obs.append(f"target 校验 {checked} 条/跳过 {skipped}（仓外资产或输出目录）")

    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。字典说谎 = 下次故障时查不到'谁在跑'（CL-20261129-13）")


def _c_switch_job_consistency(c: Ctx) -> tuple[bool, str, str, str]:
    """代码开关（cfg_feature_switch）与字典开关（ops.scheduled_task）必须同向。

    实测事故：data_selfcheck_enabled=t 但 data_selfcheck_daily.enabled=f，
    后者把作业从调度器移除，日检从未执行。
    """
    rows = c.rows("""
        SELECT s.switch_key, s.enabled AS sw, t.task_id, t.enabled AS tk
        FROM cfg_feature_switch s
        JOIN ops.scheduled_task t
          ON t.task_id = replace(replace(s.switch_key, '_enabled', ''), 'data_selfcheck', 'data_selfcheck_daily')
        WHERE s.switch_key LIKE '%\\_enabled'
    """)
    bad = [f"{r[0]}={r[1]} vs {r[2]}={r[3]}" for r in rows if bool(r[1]) != bool(r[3])]
    return not bad, "开关表与任务字典同向", f"比对 {len(rows)} 对，冲突 {len(bad)}", (
        "双开关打架：" + "; ".join(bad) if bad else "")


def _c_signal_writer_unique(c: Ctx) -> tuple[bool, str, str, str]:
    rows = c.rows("SELECT source, count(*) FROM fusion_signal_log GROUP BY 1")
    got = {r[0]: r[1] for r in rows}
    return len(got) <= 1, "融合信号单一写入方", (
        f"{len(got)} 个 source：{got}"), (
        "出现多个写入方 → 无法证明信号纯由策略产生" if len(got) > 1 else "")


def _c_weekly_dow(c: Ctx) -> tuple[bool, str, str, str]:
    """DB cron 的真实触发星期必须与代码声明的意图一致（CL-20261109-21 扩展）。

    旧实现只查「三个周度作业星期位 != 6」，挡不住 `1-5` 这种范围错位：
    `0 17 * * 1-5` 本意工作日，在 CronTrigger.from_crontab 里是周二~周六，
    于是每个周一 inventory 都不跑（11-02、11-09 无流水），数据静默断供。
    现在对**全部**带星期位的 apscheduler 作业，直接算真实触发星期集合比对。
    """
    from apscheduler.triggers.cron import CronTrigger  # noqa: PLC0415
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    tz = ZoneInfo("Asia/Shanghai")
    rows = c.rows("""
        SELECT task_id, schedule FROM ops.scheduled_task
        WHERE enabled AND executor = 'apscheduler'
          AND split_part(schedule, ' ', 5) <> '*'
    """)
    bad: list[str] = []
    checked = 0
    for tid, sch in rows:
        want_name = EXPECTED_CRON_DOW.get(tid)
        if want_name is None:
            bad.append(f"{tid}={sch} 未登记意图（新增作业须补 EXPECTED_CRON_DOW）")
            continue
        try:
            got = _fire_weekdays(CronTrigger.from_crontab(sch, timezone=tz))
            want = _fire_weekdays(CronTrigger(
                day_of_week=want_name, hour=0, minute=0, timezone=tz))
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{tid}={sch} 解析失败 {type(exc).__name__}: {exc}")
            continue
        checked += 1
        if got != want:
            bad.append(f"{tid}={sch} 实得星期{sorted(got)} 期望{sorted(want)}({want_name})")
    return not bad, "DB cron 真实触发星期 == 代码意图（0=周一…6=周日）", (
        f"检查 {len(rows)} 个 / 有效比对 {checked} 个 / 违规 {len(bad)}"), (
        "星期语义错位：" + "; ".join(bad) if bad else "")


def _c_jobhb_cron_aware(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-10 A：周/月频心跳判据必须真的按现行 cron 判定，且被接线。

    只查源码字符串会重演「定义了没人用」（skill 坑 #7），所以这里做行为级对拍：
    让生产真实判据跑改期过渡空档 / 连续漏跑 / 无字典回退 / 硬上限 / 日频固定阈值
    六个场景，再叠加一次源码接线检查与字典 cron 可解析性检查。
    """
    label = "周/月频作业心跳按现行 cron 推算应触发，且判据被真实接线"
    try:
        import inspect  # noqa: PLC0415
        from datetime import timezone  # noqa: PLC0415
        from app.ops import alerting  # noqa: PLC0415
        fn = alerting.job_heartbeat_verdict
        src = inspect.getsource(alerting._check_job_heartbeat)
        wired = "job_heartbeat_verdict" in src and "ops.scheduled_task" in src
    except Exception as exc:  # noqa: BLE001
        return False, label, f"判据导入失败 {type(exc).__name__}", str(exc)[:200]

    tz = timezone(timedelta(hours=8))

    def d(s: str) -> datetime:
        return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=tz)

    cases = [
        ("改期过渡空档不误报", "2026-11-01 06:06", "2026-11-10 18:00", "0 6 * * 5", 9, False),
        ("连续错过两次应触发告警", "2026-11-01 06:06", "2026-11-15 12:00", "0 6 * * 5", 9, True),
        ("字典无 cron 回退固定阈值", "2026-11-01 06:06", "2026-11-11 12:00", None, 9, True),
        ("硬上限防长期静默", "2026-11-01 06:06", "2026-11-25 12:00", "0 6 * * 5", 9, True),
        ("日频沿用固定阈值", "2026-11-08 16:20", "2026-11-12 16:20", "0 16 * * *", 3, True),
        ("月频正常周期内不误报", "2026-11-01 06:30", "2026-11-10 18:00", "30 6 1 * *", 40, False),
    ]
    bad: list[str] = []
    for name, last_s, now_s, sch, gap, want in cases:
        try:
            got, detail = fn(d(last_s), d(now_s), schedule=sch, expected_gap_days=gap)
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{name}: 抛异常 {type(exc).__name__}: {exc}")
            continue
        if got != want:
            bad.append(f"{name}: got={got} want={want} ({detail})")
    if not wired:
        bad.append("_check_job_heartbeat 未引用新判据或调度字典（定义了没人用）")

    # ★ CL-20261112-12：纯函数对拍只能证明判据本身没退化，挡不住「巡检读字典
    #   时静默退化成固定阈值」。补两组端到端行为对拍：现行 5 列字典行与旧版
    #   2 列精简行，在 11-10 合法改期空档下都必须零告警。
    try:
        from datetime import datetime as _DateTime  # noqa: PLC0415
        import app.scheduler_jobs as _sj  # noqa: PLC0415
        from app.ops.alerting import AlertConfig  # noqa: PLC0415
        from app.scheduler_jobs import JobSpec  # noqa: PLC0415

        class _R:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class _S:
            def __init__(self, dict_rows):
                self._dict_rows = dict_rows

            def execute(self, query, params=None):
                if "ops.scheduled_task" in str(query):
                    return _R(self._dict_rows)
                return _R([("lstm_train", "weekly", d("2026-11-01 06:06"))])

        def _run(shape, dict_rows, now_s, want_alarm):
            class _Frozen(_DateTime):
                @classmethod
                def now(cls, tz=None):
                    n = d(now_s)
                    return n if tz is None else n.astimezone(tz)

            alerting.datetime = _Frozen
            got = alerting._check_job_heartbeat(_S(dict_rows), AlertConfig())
            if bool(got) != want_alarm:
                bad.append(f"{shape}字典行 now={now_s} 告警={bool(got)} "
                           f"期望={want_alarm}（{got}）")

        _orig_jobs, _orig_dt = _sj.monitored_jobs, alerting.datetime
        try:
            _sj.monitored_jobs = lambda: [JobSpec(
                "lstm_weekly_retrain", "lstm_train", "weekly", 9, True, True)]
            for shape, dict_rows in (
                ("5列现行", [("lstm_weekly_retrain", "0 6 * * 5", 9, "", "apscheduler")]),
                ("2列精简", [("lstm_weekly_retrain", "0 6 * * 5")]),
            ):
                # ① 改期空档零告警 ② 连续漏跑仍须报——只测①会让「整段跳过」
                #    造成的假通过蒙混过关（CL-20261112-12 实测踩到）。
                _run(shape, dict_rows, "2026-11-10 18:00", False)
                _run(shape, dict_rows, "2026-11-15 12:00", True)
        finally:
            _sj.monitored_jobs, alerting.datetime = _orig_jobs, _orig_dt
    except Exception as exc:  # noqa: BLE001
        bad.append(f"端到端对拍失败 {type(exc).__name__}: {exc}")

    # 字典侧：周/月频作业的 cron 必须能解析，否则判据会全量回退成旧行为。
    try:
        from apscheduler.triggers.cron import CronTrigger  # noqa: PLC0415
        rows = c.rows(
            "SELECT task_id, schedule FROM ops.scheduled_task "
            "WHERE enabled AND executor='apscheduler' AND expected_gap_days >= 7")
        for tid, sch in rows:
            if not sch or CronTrigger.from_crontab(sch, timezone=tz) is None:
                bad.append(f"{tid} cron 不可解析: {sch}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"字典 cron 校验失败 {type(exc).__name__}: {exc}")

    return not bad, label, (
        f"行为对拍 {len(cases)} 例 / 违规 {len(bad)} / wired={wired}"), (
        "；".join(bad) if bad else "")


def _c_compress_log_path(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-14：压缩脚本日志不得依赖 /var/log，且失败不得假绿。

    /var/log 默认仅 root 可写，旧版靠 sudo 预创建 + chown 才能跑，主机重装即复发；
    而 psql -f 不带 ON_ERROR_STOP 时报错仍退 0，task_runner 按 returncode 记 success。
    这里不只查字符串：默认日志目录交给 sh 真实展开、整份脚本跑 sh -n，
    再查作业字典仍启用（防「脚本改了但没人调用」）。
    """
    import os  # noqa: PLC0415
    import re  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    label = "压缩脚本日志落在项目可写目录且失败可冒泡"
    candidates = [
        "/app/scripts/db/run_compress.sh",  # 生产容器：/Docker/qhyc ro bind 到 /app
        str(Path(__file__).resolve().parents[2] / "scripts/db/run_compress.sh"),
    ]
    path = next((p for p in candidates if os.path.isfile(p)), None)
    if not path:
        return False, label, "run_compress.sh 可读", "两处候选路径均不存在"

    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    # 注释里会提到 /var/log 作为历史说明，只检查有效代码行。
    code = "\n".join(ln for ln in src.splitlines()
                      if ln.strip() and not ln.lstrip().startswith("#"))
    bad: list[str] = []
    if "/var/log" in code:
        bad.append("有效代码仍引用 /var/log（root-only，ubuntu 不可写）")

    m = re.search(r'LOG_DIR="\$\{QHYC_LOG_DIR:-([^}]+)\}"', code)
    if not m:
        bad.append("未找到 QHYC_LOG_DIR 带默认值的定义")
    else:
        default = m.group(1)
        if default != "/home/ubuntu/qhyc_work/logs":
            bad.append(f"默认日志目录漂移: {default}")
        try:
            got = subprocess.run(
                ["sh", "-c",
                 f'LOG_DIR="${{QHYC_LOG_DIR:-{default}}}"; printf "%s" "$LOG_DIR"'],
                capture_output=True, text=True, timeout=5).stdout.strip()
            if got != default:
                bad.append(f"shell 实际展开 {got} != {default}")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"shell 展开失败 {type(exc).__name__}: {exc}")

    if "ON_ERROR_STOP=1" not in code:
        bad.append("psql 未启用 ON_ERROR_STOP，SQL 报错仍退 0 假绿")
    if 'exit "$rc"' not in code and "exit $rc" not in code:
        bad.append("失败分支未把非 0 退出码冒泡给 task_runner")
    try:
        syn = subprocess.run(["sh", "-n", path], capture_output=True, text=True, timeout=5)
        if syn.returncode != 0:
            bad.append(f"sh -n 失败: {syn.stderr.strip()[:120]}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"sh -n 异常 {type(exc).__name__}: {exc}")
    try:
        row = c.rows(
            "SELECT enabled::text FROM ops.scheduled_task "
            "WHERE task_id='cron_compress_chunks'")
        if not row or str(row[0][0]).lower() not in ("true", "t"):
            bad.append("cron_compress_chunks 字典未登记或已禁用（定义了没人用）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"字典接线检查失败 {type(exc).__name__}: {exc}")

    return not bad, label, f"6 项检查 / 违规 {len(bad)} / path={path}", "；".join(bad)


def _c_roll_yield_zero_loud(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-15 E1：roll_yield 整日 0 行不得再记 success。

    11-09 上游 contract_daily 晚到，``save_rows([]) -> 0``，旧脚本只认
    字符串「失败」→ fails=0 → 退出码 0 → ``_require_subprocess_success`` 放行
    → ``scheduled_task_run`` 假绿。数据次日才靠续跑补回。这里做行为对拍
    （真实 ``day_written_rows``）+ 判据接线 + 调度传参三查。
    """
    label = "roll_yield 整交易日零写入必须非零退出且调度已接线"
    bad: list[str] = []
    try:
        import inspect  # noqa: PLC0415

        m = _load_script_module("_g_roll_yield_check", "scripts/collect_roll_yield.py")
        fn = m.day_written_rows
        cases = [
            ("全零", {"RB": 0, "CU": 0}, 0),
            ("正常", {"RB": 47, "CU": 0}, 47),
            ("db_fallback 字符串", {"RB": "47(db_fallback)"}, 47),
            ("双失败字符串", {"RB": "失败: Timeout"}, 0),
            ("空字典", {}, 0),
        ]
        for name, res, want in cases:
            got = fn(res)
            if got != want:
                bad.append(f"{name}: got={got} want={want}")
        src = inspect.getsource(m.main)
        if not all(k in src for k in ("--require-rows", "written == 0", "fails += 1")):
            bad.append("main() 未把 0 行接入失败计数")
        from app import scheduler  # noqa: PLC0415

        if "--require-rows" not in inspect.getsource(scheduler._collect_roll_yield_job):
            bad.append("_collect_roll_yield_job 未传 --require-rows（定义了没人用）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"导入/对拍失败 {type(exc).__name__}: {str(exc)[:150]}")
    return not bad, label, f"5 例对拍 / 违规 {len(bad)}", "；".join(bad)


def _c_factor_freshness_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-15 E2/E3：因子巡检必须看逐交易日覆盖，且断供能触发长窗口补算。

    只看 ``max(trade_date)`` 时，``f_atr_pctile`` 11-07 残留 11 行把 max 顶住，
    lag=3 不满足 ``lag > 3``，420 天补算永不触发，11-09/10 逐日 0 行无人发现。
    """
    label = "因子新鲜度巡检按交易日出覆盖判据且补算链路真实接线"
    bad: list[str] = []
    try:
        import inspect  # noqa: PLC0415
        from datetime import date, timedelta  # noqa: PLC0415

        m = _load_script_module("_g_factor_fresh_check", "scripts/factor_freshness_check.py")
        d0 = date(2026, 11, 3)
        days = [d0 + timedelta(days=i) for i in range(5)]

        def cov(vals):
            return [("f_atr_pctile", d, n) for d, n in zip(days, vals)]

        cases = [
            ("正常逐日完整", cov([80, 81, 80, 80, 79]), 1, 0),
            ("某日 0 行必报", cov([80, 81, 80, 80, 0]), 1, 1),
            ("多日 0 行必报", cov([80, 0, 80, 0, 0]), 1, 1),
            ("全窗口 0 行交表级判据", cov([0, 0, 0, 0, 0]), 1, 0),
            ("部分行可按阈值报", cov([80, 11, 80, 80, 80]), 20, 1),
            ("部分行不低于阈值不报", cov([80, 11, 80, 80, 80]), 1, 0),
        ]
        for name, rows, mn, want in cases:
            got = len(m.coverage_gaps(rows, mn))
            if got != want:
                bad.append(f"{name}: got={got} want={want}")
        if m._group_of("f_atr_pctile") != "v1v6" or "f_atr_pctile" not in m.LONG_HISTORY_FACTORS:
            bad.append("f_atr_pctile 未归入 v1v6 长窗口组，补算窗口不会放宽")

        # 集成对拍：lag=3 恰好不报，但逐日 0 行必须把它送进需补算列表。
        class _Cur:
            def __init__(self): self.sql = ""
            def execute(self, sql, params=None): self.sql = sql
            def fetchall(self):
                if "CROSS JOIN td" in self.sql:
                    return cov([80, 81, 80, 80, 0])
                return [("f_atr_pctile", date(2026, 11, 7), 137647)]
        need = m.needs_attention(_Cur(), 3, date(2026, 11, 10))
        if "f_atr_pctile" not in [x["factor_id"] for x in need]:
            bad.append("needs_attention 漏掉逐日 0 行因子（巡检盲区未修）")
        src = inspect.getsource(m.main)
        if "needs_attention" not in src or "backfill(stale" not in src:
            bad.append("main() 未接入逐日覆盖判据或补算（定义了没人用）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"导入/对拍失败 {type(exc).__name__}: {str(exc)[:150]}")
    return not bad, label, f"6 例对拍 + 集成对拍 / 违规 {len(bad)}", "；".join(bad)


def _c_mpr_exit_exemption_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261122-04：退场豁免必须真接线，且只能放过退场、不能放过坏值。

    直接 import 主守卫调用的 `_is_mpr_delivery_exit` 做六例对拍——这是对
    「豁免逻辑真实生效、且没被改宽」的真实引用断言，而非只检查源码里有
    这个函数名（防止「定义了没人用」或「条件被悄悄放宽」两类静默失效）。
    """
    label = "DCE 腰斩守卫的退场豁免真接线且坏值不放行"
    bad: list[str] = []
    try:
        from scripts.ops.guard_invariants import (  # noqa: PLC0415
            _is_mpr_delivery_exit as pred,
            _c_mpr_dce_contract_continuity as main_guard,
        )
        src = inspect.getsource(main_guard)
        if "_is_mpr_delivery_exit" not in src:
            bad.append("主守卫未调用豁免判据（定义了没人用）")
        if "future_max" not in src:
            bad.append("主守卫未把后续持仓传给豁免判据")
        cases = [
            ("L2612 退场后消失", "L2612", date(2026, 11, 17), 19321, 73257, None, True),
            ("M2612 退场后递减", "M2612", date(2026, 11, 17), 55647, 197063, 33388, True),
            ("P2705 坏值会反弹", "P2705", date(2026, 11, 6), 11955, 220849, 200792, False),
            ("PP2701 坏值会反弹", "PP2701", date(2026, 11, 6), 26249, 447868, 413880, False),
            ("临近交割但反弹", "L2612", date(2026, 11, 17), 19321, 73257, 100000, False),
            ("暴涨方向不豁免", "L2701", date(2026, 11, 17), 300000, 100000, None, False),
        ]
        for name, sym, d, sl, prev, fut, want in cases:
            got = pred(sym, d, sl, prev, fut)
            if got != want:
                bad.append(f"{name}: 期望豁免={want} 实际={got}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"导入/对拍失败 {type(exc).__name__}: {str(exc)[:150]}")
    return not bad, label, f"6 例对拍 + 真实引用 / 违规 {len(bad)}", "；".join(bad)


def _c_mpr_dce_contract_continuity(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-12：DCE 会员持仓必须**逐合约**检查规模连续性。

    ``OPS-MPR-EXCHANGE-COVERAGE`` / ``OPS-MPR-DCE-COVERAGE`` 只数品种数，
    2026-11-06 官网 87 个 DCE 合约里 11 个数值腰斩/行数不足（P2705
    long 220849→11955、PP2701 447868→26249），品种覆盖照样 16/16 PASS。
    判据：每个合约逐日 ``sum(long_pos)`` 相对**上一个有数据交易日**，
    腰斩 <0.3× 或暴涨 >3× 即违规；11-06 的坏值还会在 11-09 制造
    「暴涨 17×」的二次假象，修复后两者一并消失。

    窗口 = 近 10 天 + 事故区间 11-05~11-09（永久锚点，防靠时间衰减转 PASS）。
    只查小表 member_position_rank，不做 minute_bar 全表聚合。
    """
    label = "DCE 会员持仓逐合约规模连续（无腰斩/暴涨）"
    try:
        rows = c.rows("""
            WITH daily AS (
              SELECT trade_date, symbol, sum(long_pos) sl
              FROM l0_raw.member_position_rank
              WHERE exchange='DCE'
                AND (trade_date >= CURRENT_DATE - INTERVAL '10 days'
                     OR trade_date BETWEEN DATE '2026-11-05' AND DATE '2026-11-09')
              GROUP BY 1,2
            ),         lagd AS (
              SELECT trade_date, symbol, sl,
                     lag(sl) OVER (PARTITION BY symbol ORDER BY trade_date) prev_sl,
                     lag(trade_date) OVER (PARTITION BY symbol ORDER BY trade_date) prev_dt,
                     max(sl) OVER (
                       PARTITION BY symbol ORDER BY trade_date
                       ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING
                     ) AS future_max
              FROM daily
            )
            SELECT trade_date, symbol, sl, prev_sl, prev_dt, future_max,
                   round(sl::numeric / nullif(prev_sl, 0), 3) ratio
            FROM lagd
            -- CL-20261215-03：lag 前后两行必须时间上真正接近。窗口由
            -- 「近10天」与「11-05~11-09 锚点」拼接而成，两段之间有 28 天
            -- 缝隙：2026-12-15 起窗口滑过 12-04 后，锚点末日 11-09（EG2702
            -- sum=78749）被当成 12-07（243672）的"上一交易日" → ratio=3.09
            -- 假阳性（EG 持仓一个月涨 3 倍是真实行情）。允许 ≤12 天断档
            -- （覆盖春节 9 天休市），28 天缝隙不再参与对比。
            WHERE prev_sl > 10000
              AND (trade_date - prev_dt) <= 12
              AND (sl < prev_sl * 0.3 OR sl > prev_sl * 3.0)
            ORDER BY 1,2 LIMIT 40
        """)
    except Exception as exc:  # noqa: BLE001
        return False, label, f"查询失败 {type(exc).__name__}", str(exc)[:200]
    bad: list[str] = []
    exempt: list[str] = []
    for r in rows:
        d, sym, sl, prev, prev_dt, future, ratio = (
            r[0], r[1], r[2], r[3], r[4], r[5], r[6])
        if _is_mpr_delivery_exit(sym, d, sl, prev, future):
            exempt.append(f"{d} {sym} long={sl} prev={prev} ratio={ratio}(交割退场豁免)")
        else:
            bad.append(f"{d} {sym} long={sl} prev={prev} ratio={ratio}")
    detail = "；".join(bad[:10]) or "无"
    if exempt:
        detail += "｜豁免：" + "；".join(exempt[:5])
    return not bad, label, f"逐合约腰斩/暴涨 {len(bad)} 处（退场豁免 {len(exempt)}）", detail


def _c_daily_refresh_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """日频刷新链必须真的接通，且失败必须冒泡（CL-20261109-21）。

    `235711a` 按文件名清理「未使用脚本」时删掉了仍被
    `scripts/daily_futures_refresh.py` import 的 `refresh_main_contract_map.py`，
    而编排脚本的 main() 只 logger.error 后 return 0 → 调度器按「作业函数有没有
    抛异常」记 success，流水全绿、main_contract_map 从 11-06 静默停更。
    三项都衡量「此刻」：模块在不在、代码会不会吞异常、两表最新交易日对不对。
    """
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    mcm = root / "scripts" / "refresh_main_contract_map.py"
    if not mcm.is_file():
        bad.append("scripts/refresh_main_contract_map.py 不存在（再次被清理？）")
    refresh_src = (root / "scripts" / "daily_futures_refresh.py").read_text(
        encoding="utf-8", errors="ignore")
    if "import refresh_main_contract_map" not in refresh_src:
        bad.append("daily_futures_refresh.py 未引用 main_contract_map 步骤")
    if "raise RuntimeError" not in refresh_src:
        bad.append("daily_futures_refresh.main() 失败不抛异常 → 流水会假绿")

    exp = c.scalar("""
        SELECT max(trade_date) FROM futures_rule WHERE trade_date <= CURRENT_DATE
    """)
    # 日频刷新作业在 17:00（inventory）/ 18:10（daily_futures_refresh）跑。
    # 白天把「今天」当期望日会每天上午误报：两表本来就该等收盘后才有数。
    # 19:00 之前期望前一交易日；19:00 之后作业该跑完，仍缺就是真断更。
    # （CL-20261110-01 验收时实测 09:54 全天守卫被这条判据误判为 FAIL。）
    now_sh = c.scalar("SELECT now() AT TIME ZONE 'Asia/Shanghai'")
    if exp is not None and now_sh.hour < 19:
        prev = c.scalar(
            "SELECT max(trade_date) FROM futures_rule WHERE trade_date < :d", d=exp)
        if prev is not None:
            exp = prev
    for tbl, col in (("main_contract_map", "trade_date"), ("inventory", "report_date")):
        got = c.scalar(f"SELECT max({col}) FROM {tbl}")
        if exp is None or got is None or got < exp:
            bad.append(f"{tbl} 最新 {got} < 期望交易日 {exp}")

    # CL-20261215-12：AO/AP/PK/CJ/LU/SC 不在 spot_basis（akshare 基差只有 50 品种），
    # 必须由 contract_universe 兜底保持 contract_daily 日更；且 main_contract_map 不能
    # 再用「历史出现过」永久豁免 OI 推断。并做逐品种新鲜度断言：凡 contract_daily
    # 近 7 天仍有更新的品种，main_contract_map 最新日不得落后全局最新日 7 天以上。
    mcm_src = mcm.read_text(encoding="utf-8", errors="ignore") if mcm.is_file() else ""
    if ("fresh_existing" in mcm_src or "| existing" in mcm_src
            or "spot_covered" not in mcm_src or "covered = spot_covered" not in mcm_src):
        bad.append("refresh_main_contract_map 的 covered 不是仅按近期 spot_basis 覆盖判定")
    cb_path = root / "app" / "ingest" / "contract_bars.py"
    cb_src = cb_path.read_text(encoding="utf-8", errors="ignore") if cb_path.is_file() else ""
    if "l3_ref.contract_universe" not in cb_src:
        bad.append("contract_bars 缺 spot_basis 未覆盖品种的 universe 合约兜底")
    try:
        stale = c.rows("""
            WITH cd AS (
              SELECT upper(product) AS product, max(trade_date) AS d
              FROM contract_daily WHERE product IS NOT NULL GROUP BY 1),
            mm AS (
              SELECT upper(product) AS product, max(trade_date) AS d
              FROM main_contract_map GROUP BY 1),
            g AS (SELECT max(trade_date) AS d FROM main_contract_map)
            SELECT cd.product, mm.d, cd.d
            FROM cd LEFT JOIN mm USING (product) CROSS JOIN g
            WHERE cd.d >= g.d - 7 AND (mm.d IS NULL OR mm.d < g.d - 7)
            ORDER BY 1
        """)
        if stale:
            bad.append("contract_daily 在更而 main_contract_map 停更: "
                       + ",".join(f"{r[0]}={r[1]}/{r[2]}" for r in stale[:8]))
    except Exception as exc:  # noqa: BLE001
        bad.append(f"逐品种新鲜度查询失败 {type(exc).__name__}: {str(exc)[:120]}")
    return not bad, "日频刷新链接通 / 失败冒泡 / 两表当日有数 / 缺基差品种不断更", (
        f"期望交易日 {exp}，模块存在={mcm.is_file()}，失败冒泡="
        f"{'raise RuntimeError' in refresh_src}，universe兜底={'l3_ref.contract_universe' in cb_src}，"
        f"违规 {len(bad)} 项"), (
        "; ".join(bad) if bad else "")


def _c_mem_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-01：内存告警必须读 cgroup，禁止回退宿主全局 /proc/meminfo。

    旧实现的三条候选路径全都读不到——scheduler 是 systemd 服务，cgroup v2 文件
    在 ``/sys/fs/cgroup/system.slice/qhyc-scheduler.service/`` 下，而不是根目录；
    于是回退 /proc/meminfo，把服务级 2.5G 限额错量成宿主机总内存，
    「接近 OOM」告警永远不可能触发。断言只看此刻调用的返回值，不看历史流水。
    """
    try:
        from app.ops.alerting import _cgroup_mem_source  # noqa: PLC0415
        used, lim, src = _cgroup_mem_source()
    except Exception as exc:                              # noqa: BLE001
        return False, "内存告警从 cgroup 读取（非宿主全局口径）", (
            f"调用失败：{type(exc).__name__}: {exc}"), (
            "app.ops.alerting._cgroup_mem_source 不可用，检查 CL-20261108-01")
    ok = used > 0 and src.startswith("/sys/fs/cgroup/")
    return ok, "内存告警从 cgroup 读取（非宿主全局口径）", (
        f"used={used} lim={lim} src={src}"), (
        "" if ok else
        "回退到 /proc/meminfo → 分母变成宿主机总内存，服务/容器级内存上限永远告警不到")


def _c_bt_run_complete(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-02：最新回测 run 必须是完整整批，或仍处于活跃写入中。

    2026-11-08 事故：B0 全量回测跑在 qhyc-api 容器内，被一次「消除 C4 漂移」
    的容器重启误杀，停在 16/50 品种。系统里没有任何断言或告警能发现，
    全靠人工挂的只读轮询 65 分钟才定位。更关键的是
    ``app/backtest/weights.py::update_model_weights`` 默认取
    「n_sym >= min_symbols_in_run(=10) 且 created_at 最新」的 run ——
    16 个品种的半成品足以冒充整批，直接污染模型权重月更。

    判据只衡量此刻，不看历史流水：
      · 参考规模 = **当前有效白名单品种数**（口径真源，ctx.whitelist）；
      · 最新 run 的 n_sym >= 0.8 × 参考规模 → 完整，PASS；
      · 否则若最后一笔写入距今 < 2 小时 → 仍在跑，PASS（不打扰进行中的回测）；
      · 否则 → 停滞的半成品，FAIL。
    代价：手工单品种验证 run 若成为最新 run 且超过 2 小时，会报 warn。
    这是刻意保留的——它同样会让权重月更取错 run，属于真实风险。
    只查 backtest_result（小表），不触碰 l0_raw 全表。

    ★ 2026-11-15（CL-20261115-01）：原参考规模取「近 90 天所有 run 的最大
    n_sym」，该窗口跨了 11-07 的品种口径收窄（53 → 38）。于是口径收窄后
    **唯一正确**的 38 品种整批被判成 71.7% 半成品，告警还建议「清理半成品
    批次」—— 照做会删掉唯一正确的回测结果。改以 ctx.whitelist（带
    effective_from/to 过滤）为真源；白名单不可用时退回旧判据，且由
    VAR-WHITELIST-NONEMPTY 单独报红，绝不静默放行。
    """
    rows = c.rows("""
        WITH runs AS (
            SELECT run_id, count(DISTINCT symbol) AS n_sym,
                   max(created_at) AS last_at
            FROM public.backtest_result
            WHERE created_at >= now() - interval '90 days'
            GROUP BY run_id
        ), ref AS (SELECT max(n_sym) AS n_max FROM runs)
        SELECT r.run_id, r.n_sym, r.last_at, f.n_max,
               extract(epoch FROM now() - r.last_at) / 3600.0 AS idle_h
        FROM runs r CROSS JOIN ref f
        ORDER BY r.last_at DESC LIMIT 1
    """)
    expected = "最新回测 run 为完整整批，或仍在活跃写入（<2h）"
    if not rows:
        return False, expected, "近 90 天无任何回测 run", (
            "周度回测链路从未产出结果，检查 _backtest_weekly_job")
    run_id, n_sym, last_at, n_max, idle_h = rows[0]
    n_sym = int(n_sym or 0)
    n_ref = len(c.whitelist)
    if n_ref > 0:
        threshold = int(n_ref * 0.8)
        ref_desc = f"当前白名单 {n_ref}"
    else:
        threshold = int((n_max or 0) * 0.8)
        ref_desc = f"历史最大 {n_max}（白名单不可用，退回旧判据）"
    idle_h = float(idle_h or 0)
    complete = threshold > 0 and n_sym >= threshold
    active = idle_h < 2.0
    ok = complete or active
    state = "完整整批" if complete else ("写入中" if active else "停滞半成品")
    return ok, expected, (
        f"run={run_id} n_sym={n_sym} 参考={ref_desc} 历史最大={n_max} "
        f"(门槛{threshold}) last={last_at} idle={idle_h:.2f}h state={state}"), (
        "" if ok else
        "最新 run 是停滞的半成品 → update_model_weights 会把它当整批用于权重月更；"
        "确认回测进程是否被中断，必要时整批重跑并清理半成品批次")


def _c_lstm_snapshot_write(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-03：LSTM 快照写入必须能覆盖跨 UID 的只读目标文件。

    09:07 容器内 B0(appuser uid=10001) 留下 85 个 644 快照，宿主
    ubuntu(uid=1000) 重跑时 torch.save 覆盖报 Permission denied，
    被 engine.py 的 warning 吞掉，17/53 品种快照悄悄不生成。
    共享卷天然混合 UID，所以判据不是「文件当前可写」（从容器视角看
    uid=1000/644 的历史快照也不可写，会误报），而是**实测原子写能力**：
    让目标文件 mode=0444，仍须能被替换。同时静态检查 train_symbol
    未回退到直接 torch.save。
    """
    import glob                                           # noqa: PLC0415
    import os                                             # noqa: PLC0415
    import shutil                                         # noqa: PLC0415
    import tempfile                                       # noqa: PLC0415

    label = "LSTM 快照写入可跨 UID 覆盖只读目标"
    d = os.getenv("LSTM_WEIGHT_DIR", "/app/runtime/lstm")
    if not os.path.isdir(d):
        return True, label, f"{d} 不存在（非生产环境）", ""
    files = glob.glob(os.path.join(d, "*.pt"))
    uid_set = sorted({os.stat(f).st_uid for f in files})
    try:
        import ast                                        # noqa: PLC0415
        from app.predictors import lstm_train as m        # noqa: PLC0415
        with open(m.__file__, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

        def _calls_torch_save(node):
            # 用 AST 而非字符串：docstring 里出现 torch.save(...) 不应误判。
            return any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "save" and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "torch"
                for n in ast.walk(node))

        atomic = ("train_symbol" in defs and "_atomic_torch_save" in defs
                  and hasattr(m, "_atomic_torch_save")
                  and not _calls_torch_save(defs["train_symbol"])
                  and _calls_torch_save(defs["_atomic_torch_save"]))

        class _FakeTorch:
            @staticmethod
            def save(state, path):
                with open(path, "wb") as fh:
                    fh.write(b"guard-probe")

        probe_dir = tempfile.mkdtemp(prefix="lstm_guard_")
        try:
            target = os.path.join(probe_dir, "probe.pt")
            with open(target, "wb") as fh:
                fh.write(b"old")
            os.chmod(target, 0o444)
            m._atomic_torch_save(_FakeTorch(), {"k": 1}, target)
            with open(target, "rb") as fh:
                cap_ok = fh.read() == b"guard-probe"
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "检查 CL-20261108-03：app.predictors.lstm_train 不可用")
    ok = atomic and cap_ok
    return ok, label, (
        f"files={len(files)} uids={uid_set} atomic={atomic} "
        f"overwrite_0444={cap_ok} dir={d}"), (
        "" if ok else
        "train_symbol 未走原子写，或原子写无法覆盖 0444 目标 → "
        "跨 UID 共享卷会让回测快照静默失败（CL-20261108-03）")


def _c_fusion_profile_pinned(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-1：生产实跑的 fusion 参数必须与已登记 V3.4 基线逐位一致。

    审计报告 §4④ 的隐患是「回测报告的参数」与「生产在跑的参数」可能不是同一套，
    而此前没有任何机器断言在盯这件事。本断言直接解析**当前磁盘 + 当前进程 env**
    的完整覆盖链（复用 scripts/ops/dump_fusion_profile.py，避免两处实现分叉），
    衡量的是「此刻的行为」而非历史流水。

    注：常驻服务的配置缓存由 P0-1 的 C4 运行态断言负责，两者互补。
    """
    label = "实际生效 fusion 参数 = 已登记 V3.4 基线"
    try:
        import contextlib
        import importlib.util
        import io

        path = Path(__file__).with_name("dump_fusion_profile.py")
        spec = importlib.util.spec_from_file_location("_qhyc_fusion_profile", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载 {path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # app 首次 import 会打一行 INFO 到 stdout，别污染守卫的人读表格
        with contextlib.redirect_stdout(io.StringIO()):
            prof = mod.build_profile()
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "生效参数 profile 无法解析 → 参数口径处于不可验证状态（CL-20261108-07）")

    h = prof["hashes"]["signal_params_hash"]
    env = prof["layers"]["L3_env"]
    reg = prof["layers"]["L4_registry"]
    bad: list[str] = []
    if h != PINNED_FUSION_SIGNAL_HASH:
        bad.append(f"signal_params_hash={h[:12]}… != 基线 {PINNED_FUSION_SIGNAL_HASH[:12]}…")
    if not prof["equals_code_default"]:
        bad.append("生效值不等于代码默认（L2/L3/L4 有覆盖）")
    if env.get("profile_candidate_active") or env.get("granular"):
        bad.append(f"env 覆盖未登记：profile={env.get('QH_FUSION_PROFILE')} "
                   f"granular={env.get('granular')}")
    if reg.get("overrides"):
        bad.append(f"注册表覆盖非空：{reg['overrides']} → 两个消费者可能分叉")
    if not prof["profile_label"].startswith("V3.4"):
        bad.append(f"profile_label={prof['profile_label']}")

    observed = (
        f"hash={h[:12]}… label={prof['profile_label']} "
        f"equals_default={prof['equals_code_default']} "
        f"env={env.get('QH_FUSION_PROFILE') or 'none'} "
        f"registry_overrides={len(reg.get('overrides') or {})}"
    )
    return not bad, label, observed, (
        "" if not bad else
        "；".join(bad) + "。参数口径发生漂移：须在 ops.change_log 登记、重新过回测闸门，"
        "并由人显式更新 PINNED_FUSION_SIGNAL_HASH 后才允许放行（CL-20261108-07 / M4）"
    )


def _c_config_snapshot_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-2：启动快照 / 信号流水必须绑定**当前生效**的 params_hash。

    与 OPS-FUSION-PROFILE-PINNED 的分工：那条钉住「参数不许漂移」，
    这条钉住「每次运行、每条信号都能追溯到参数」。衡量的都是此刻可判的状态：
      · 每个 role 的**最新**快照 hash == 当前生效 hash（不查时间新鲜度，
        避免「靠历史衰减才能转 PASS」——进程没重启时旧快照依然有效）；
      · 信号表列存在、写入方源码确实在写（防「加了列没人填」）；
      · 近 30 天所有非 NULL 的 signal params_hash 都属于当前 hash。
    """
    label = "启动快照与信号流水绑定当前生效 params_hash"
    try:
        from app.core.config_snapshot import current_params_hash
        cur = current_params_hash()
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "无法解析当前生效 params_hash → 参数追溯链不可用（CL-20261108-10）")
    if not cur:
        return False, label, "current_params_hash=None", (
            "当前生效参数 hash 为空，快照/信号无法绑定（CL-20261108-10）")

    try:
        snaps = c.rows("""
            SELECT DISTINCT ON (role) role, signal_params_hash::text, captured_at::text
            FROM ops.config_snapshot ORDER BY role, captured_at DESC
        """)
        col = c.scalar("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'fusion_signal_log'
              AND column_name = 'params_hash'
        """) or 0
        signal_hashes = c.rows("""
            SELECT DISTINCT params_hash FROM fusion_signal_log
            WHERE params_hash IS NOT NULL
              AND signal_at > now() - interval '30 days'
        """)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "ops.config_snapshot / fusion_signal_log 查询失败 → 057 可能未应用"
            "（CL-20261108-10）")

    try:
        src = (Path(__file__).resolve().parents[2]
               / "app" / "strategies" / "fusion_signal.py").read_text(encoding="utf-8")
        writer_wired = "params_hash=_params_hash" in src
    except OSError:
        writer_wired = False

    by_role = {r[0]: str(r[1]) for r in snaps}
    bad: list[str] = []
    for role in ("api", "scheduler"):
        if role not in by_role:
            bad.append(f"缺 {role} 启动快照")
        elif by_role[role] != cur:
            bad.append(f"{role} 最新快照 hash={by_role[role][:12]}… != 当前 {cur[:12]}…")
    if col == 0:
        bad.append("fusion_signal_log 缺 params_hash 列（057 未应用）")
    if not writer_wired:
        bad.append("persist_signals 未写 params_hash（写入方被回退）")
    foreign = sorted({str(r[0]) for r in signal_hashes if str(r[0]) != cur})
    if foreign:
        bad.append(f"近 30 天信号含 {len(foreign)} 个异参数 hash："
                   + ", ".join(x[:12] + "…" for x in foreign[:3]))

    observed = (
        f"cur={cur[:12]}… roles={{{','.join(sorted(by_role))}}} "
        f"col={col} writer_wired={writer_wired} "
        f"signal_hash_kinds={len(signal_hashes)}"
    )
    return not bad, label, observed, (
        "" if not bad else
        "；".join(bad) + "。参数追溯链断裂：确认 057 已应用、api/scheduler 已重启，"
        "并检查 ops.config_snapshot 最新行（CL-20261108-10）"
    )


def _c_schedule_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """调度频率只有一个真相：字典 schedule 必须等于代码节奏（CL-20261109-07）。

    `_reregister_schedules_from_db()` 在启动时用 `ops.scheduled_task.schedule`
    （**executor='apscheduler' 的行**）覆盖代码里的 `CronTrigger`，字典赢。实测：

      · `fusion_scan` 字典 `1,31 * * * *` vs 代码 `5,35` → 回切 V3.4 会在 :01
        触发，早于 :00 的 hourly_collect 落盘（读到的是上一根）；
      · `v5x_scan` 字典 `unknown` → **靠两条巧合幸存**：executor='manual' 不被
        读取，且 'unknown' 不是 5 段 cron。谁"顺手补一条合法 cron"，双跑就静默
        变单跑，11:15 / 14:15 两根非整点 bar 永远不被评估（CL-20261108-28 栽过）。

    断言三面（都是「此刻可判」）：
      1. 两个扫描作业的字典值 == 由 `SCAN_MINUTES` 推出的 crontab（同源，不另抄）；
      2. `scheduler.py` 里 fusion 的 `minute="5,35"` 字面量必须与 `SCAN_MINUTES`
         一致 —— 否则有人改了常量却没改代码，两边会再次分叉；
      3. `v5x_snapshot` 必须登记、executor 非 apscheduler、schedule 保持惰性
         （非 5 段 cron）、且 `meta.code_cron` 非空 —— 意图不能丢。
         刻意不写 `5 15 * * 1-5`：`from_crontab` 的星期位 0=周一，`1-5` 会被
         解析成周二~周六。
    """
    label = "调度频率单一真相（字典 == 代码）"
    try:
        import ast

        from app.strategies.v5x.live import SCAN_MINUTES
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "SCAN_MINUTES 不可导入（CL-20261109-07）")

    bad: list[str] = []
    observed: list[str] = []
    scan_cron = ",".join(str(m) for m in SCAN_MINUTES) + " * * * *"
    expected = {"fusion_scan": scan_cron, "v5x_scan": scan_cron}

    rows = c.rows(
        "SELECT task_id, coalesce(schedule,''), executor, coalesce(meta->>'code_cron','') "
        "FROM ops.scheduled_task WHERE task_id = ANY(:ids)",
        ids=list(expected) + ["v5x_snapshot"])
    got = {r[0]: (r[1], r[2], r[3]) for r in rows}

    for tid, want in expected.items():
        if tid not in got:
            bad.append(f"{tid} 未登记到 ops.scheduled_task")
            continue
        have, executor, _ = got[tid]
        observed.append(f"{tid}={have!r}/{executor}")
        if have.strip() != want:
            bad.append(f"{tid} 字典 schedule={have!r} != 代码期望 {want!r}")

    # 代码侧：fusion_scan 那个 add_job 的 minute 字面量必须与 SCAN_MINUTES 同源
    # （按 id 精确定位，不能扫全文件 —— 文件里有几十个 CronTrigger，取到别的作业
    #   的 minute='35' 会得到假 FAIL）
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "scheduler.py").read_text(
            encoding="utf-8")
        tree = ast.parse(src)
        fusion_minutes = None
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            fn = n.func
            name = getattr(fn, "attr", None) or getattr(fn, "id", None)
            if name != "add_job":
                continue
            kws = {kw.arg: kw.value for kw in n.keywords if kw.arg}
            idv = kws.get("id")
            if not (isinstance(idv, ast.Constant) and idv.value == "fusion_scan"):
                continue
            trig = kws.get("trigger")
            if isinstance(trig, ast.Call):
                for kw in trig.keywords:
                    if kw.arg == "minute":
                        fusion_minutes = (kw.value.value
                                          if isinstance(kw.value, ast.Constant) else "<expr>")
        want_minutes = ",".join(str(m) for m in SCAN_MINUTES)
        observed.append(f"code_minute={fusion_minutes!r}")
        if fusion_minutes is None:
            bad.append("scheduler.py 未找到 id='fusion_scan' 的 add_job(minute=...)")
        elif fusion_minutes != want_minutes:
            bad.append(f"scheduler.py 里 fusion_scan 的 CronTrigger(minute={fusion_minutes!r}) "
                       f"与 SCAN_MINUTES={want_minutes!r} 不一致")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"scheduler.py AST 检查失败：{type(exc).__name__}: {exc}")

    # 新作业：必须登记，但 schedule 保持惰性（不给 from_crontab 误读的机会）
    if "v5x_snapshot" not in got:
        bad.append("v5x_snapshot 未登记到 ops.scheduled_task")
    else:
        have, executor, code_cron = got["v5x_snapshot"]
        parsed = len(have.split()) == 5
        observed.append(f"v5x_snapshot={have!r}/{executor} code_cron={bool(code_cron)}")
        if parsed:
            bad.append(f"v5x_snapshot.schedule={have!r} 是合法 5 段 cron —— "
                       "from_crontab 的星期位 0=周一，极易跑错一天；应保持惰性")
        if not code_cron:
            bad.append("v5x_snapshot 缺少 meta.code_cron（真实节奏的意图丢了）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。字典与代码分叉 = 作业在没人预期的时间跑（CL-20261109-07）")


def _c_ops_data_lag_trade_day(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-01：日线滞后必须按**交易日**计，不得回退到自然日差。

    历史误报（2026-11-09 00:00）：「日线数据滞后 3 天（最新 2026-11-06）」，
    而 daily_bar 与交易日真源 futures_rule 的 max(trade_date) 同为 2026-11-06，
    数据零滞后 —— 纯粹是 (today - db_max).days 在周末被顶到 3。

    衡量此刻的行为（不查历史流水）：
      · ops_monitor.collect 的 AST 中存在以 ``DATA_LAG_TRADE_WARN`` 为比较对象的
        If 判据（证明交易日阈值真的接进了判定，而不只是定义了常量）；
      · 期望值来源为 ``futures_rule`` + ``expected_trade_date``（不用已死的
        ``l3_ref.trade_calendar``，见 CL-20261107-18）。
    """
    import ast

    label = "日线滞后按交易日计（CL-20261109-01）"
    root = Path(__file__).resolve().parents[2]
    mon = root / "scripts" / "ops" / "ops_monitor.py"
    bad: list[str] = []
    observed: list[str] = []
    if not mon.is_file():
        return False, label, "ops_monitor.py 缺失", "文件不存在"
    src = mon.read_text(encoding="utf-8")
    observed.append("futures_rule={0}".format("futures_rule" in src))
    if "futures_rule" not in src:
        bad.append("真源未使用 futures_rule（可能回退到已死的 l3_ref.trade_calendar）")
    if "expected_trade_date" not in src:
        bad.append("缺 expected_trade_date（未输出期望交易日，无法解释滞后口径）")
    try:
        tree = ast.parse(src)
        used = False
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                names = {x.id for x in ast.walk(node.test) if isinstance(x, ast.Name)}
                if "DATA_LAG_TRADE_WARN" in names:
                    used = True
                    break
        observed.append("判据引用 DATA_LAG_TRADE_WARN={0}".format(used))
        if not used:
            bad.append("交易日阈值未接进判定（仅定义常量不算生效）")
    except SyntaxError as e:
        bad.append("ops_monitor 语法错误: {0}".format(str(e)[:60]))
    return (not bad), label, " · ".join(observed), "；".join(bad)


def _c_ops_fresh_ready_hour(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-10：session 类新鲜度的「按表就绪时刻」必须真接线且真生效。

    这条断言针对 qhyc 两类最隐蔽的失效：

    * **配置写了没人读**：只加 ``session_ready_hour`` 字典、``_check_freshness``
      却仍用统一的 ``session_open_hour`` ⇒ 假告警照旧；
    * **消除假告警时把真告警一起消掉**：把 BA 三表直接移出巡检，
      或把全局 ``session_open_hour`` 一并推迟 ⇒ 11:55 重建作业真失败时无人知。

    三面同时验（**全部衡量此刻的行为**，不查历史流水）：

    1. 配置层：恰好覆盖三张 BA、值 12、均为 session 且在巡检表内；
       ``session_open_hour`` 仍为 10（其余 7 张表的盘中灵敏度不变）。
    2. AST 真实引用：``_check_freshness`` 函数体读 ``session_ready_hour``，
       且把它传给 ``_expected_trade_day``（不是签名里挂个参数）。
    3. 行为级对拍：用**生产日历真源** ``futures_rule``，构造「三张 BA 停在
       夜盘 01:00」的假 session，真跑两遍 ``_check_freshness``：
       10:05 不许报（假告警已消除）、12:05 必须报 3 条（真断更仍抓得到），
       并把一张未覆盖的 session 表也设为陈旧，确认 10:05 照样报。
    """
    import ast

    label = "新鲜度按表就绪时刻真接线且真生效"
    bad: list[str] = []
    observed: list[str] = []
    late = {"l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba", "l2_adj.bar_30m_ba"}

    try:
        from app.ops import alerting
        cfg = alerting.AlertConfig()
    except Exception as exc:                                  # noqa: BLE001
        return False, label, f"AlertConfig 不可导入 {type(exc).__name__}: {exc}", (
            "新鲜度配置不可读 → 断言不可用（不要当成通过）")

    # ---- 1) 配置层 ----
    ready = getattr(cfg, "session_ready_hour", None)
    if not isinstance(ready, dict) or not ready:
        bad.append("AlertConfig 缺 session_ready_hour（按表就绪时刻未配置）")
    else:
        observed.append("ready={0}".format(
            ",".join("{0}:{1}".format(k.split(".")[-1], v)
                     for k, v in sorted(ready.items()))))
        if set(ready) != late:
            bad.append("session_ready_hour 覆盖集合不是三张 BA 表：{0}".format(
                sorted(ready)))
        if any(int(v) != 12 for v in ready.values()):
            bad.append("就绪时刻不是 12（11:55 作业 + 5 分钟余量）")
        for t in ready:
            if t not in cfg.freshness_tables:
                bad.append("{0} 不在 freshness_tables（覆盖了无效表）".format(t))
            if cfg.freshness_cadence.get(t) != "session":
                bad.append("{0} 不是 session 节奏".format(t))
    if cfg.session_open_hour != 10:
        bad.append("session_open_hour 被改动（其余 session 表 10 点灵敏度下降）")

    # ---- 2) AST 真实引用 ----
    try:
        root = Path(__file__).resolve().parents[2]
        src = (root / "app" / "ops" / "alerting.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(nd for nd in ast.walk(tree)
                  if isinstance(nd, ast.FunctionDef) and nd.name == "_check_freshness")
        body = ast.dump(fn)
        if "session_ready_hour" not in body:
            bad.append("_check_freshness 函数体未读 session_ready_hour（配置没人用）")
        calls = [nd for nd in ast.walk(fn)
                 if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
                 and nd.func.id == "_expected_trade_day"]
        wired = any(
            any(isinstance(a, ast.Name) and a.id == "ready_hour" for a in call.args)
            for call in calls
        )
        observed.append("ast_wired={0}".format(wired))
        if not wired:
            bad.append("ready_hour 未传给 _expected_trade_day（判据仍走统一时刻）")
    except Exception as exc:                                  # noqa: BLE001
        return False, label, f"AST 检查失败 {type(exc).__name__}: {exc}", (
            "源码解析失败 → 无法判定")

    # ---- 3) 行为级对拍（生产日历真源 + 真跑 _check_freshness）----
    try:
        from datetime import datetime as _dt, time as _time, timedelta as _td

        days = alerting._trading_days(c.session)
        if not days:
            return False, label, "futures_rule 无交易日，无法做行为级对拍", (
                "交易日真源不可用")
        d = days[-1]
        cst = alerting.CST
        night = _dt.combine(d, _time(1, 0), tzinfo=cst)     # 01:00 桶属前一交易日
        at10 = _dt.combine(d, _time(10, 5), tzinfo=cst)
        at12 = _dt.combine(d, _time(12, 5), tzinfo=cst)

        class _R:
            def __init__(self, v):
                self.v = v

            def scalar(self):
                return self.v

            def scalars(self):
                return self

            def all(self):
                return self.v

        class _S:
            def __init__(self, maxima):
                self.maxima = maxima

            def execute(self, stmt, params=None):
                sql = str(stmt)
                if "futures_rule" in sql:
                    return _R(sorted(days))
                for tbl, val in self.maxima.items():
                    if " FROM " + tbl in sql:
                        return _R(val)
                return _R(None)

        base = {t: d for t in cfg.freshness_tables}
        for t in late:
            base[t] = night
        early = {x["key"] for x in alerting._check_freshness(_S(base), cfg, now=at10)}
        noon = {x["key"] for x in alerting._check_freshness(_S(base), cfg, now=at12)}
        want = {"fresh_" + t for t in late}
        observed.append("at10_ba={0}/at12_ba={1}".format(
            len(early & want), len(noon & want)))
        if early & want:
            bad.append("10:05 仍报三张 BA（周期性假告警未消除）")
        if not want <= noon:
            bad.append("12:05 未报三张 BA（11:55 作业真失败时会静默）")

        # 未覆盖的 session 表：10 点仍必须抓得住盘中停采
        stale = dict(base)
        stale["minute_bar"] = _dt.combine(d - _td(days=1), _time(23, 0), tzinfo=cst)
        e2 = {x["key"] for x in alerting._check_freshness(_S(stale), cfg, now=at10)}
        observed.append("at10_minute_bar={0}".format("fresh_minute_bar" in e2))
        if "fresh_minute_bar" not in e2:
            bad.append("未覆盖的 session 表在 10:05 不再报（盘中灵敏度被削弱）")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"行为级对拍失败 {type(exc).__name__}: {exc}")

    if bad:
        return False, label, "；".join(bad[:4]), "；".join(observed[:6])
    return True, label, "；".join(observed[:6]), (
        "按表就绪时刻已接线：10:05 免除、12:05 仍抓、其余表 10 点不变")


def _c_ops_fresh_trade_day(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-02：新鲜度巡检必须按表节奏分类，不得回退「一律自然日」。

    历史误报：15 张表共用 ``(today - max).days > 3`` 的自然日判据，国庆/春节
    长假必然让全部表同时越线（2026-11-09 00:00 那条「日线滞后 3 天」是周末两天
    顶出来的，同源缺陷）。

    衡量此刻的行为（不查历史流水）：
      · ``freshness_tables`` 每张表都在 ``freshness_cadence`` 里有分类
        （漏分类会静默落到 natural → 长假立刻误报，必须显式）；
      · 分类取值 ⊆ {trade_day, session, natural}，且 trade_day 与 session 都有成员；
      · AST 中存在以 ``data_lag_trade_days`` 为比较对象的判定（阈值真接进判定）；
      · 交易日真源为 ``futures_rule``（不用已死的 l3_ref.trade_calendar，
        CL-20261107-18），且存在夜盘映射 ``_session_trade_day``。
    """
    import ast

    label = "新鲜度按交易日/时间戳分类（CL-20261109-02）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []

    try:
        from app.ops.alerting import AlertConfig
        cfg = AlertConfig()
        tables = set(cfg.freshness_tables)
        cad = dict(cfg.freshness_cadence)
    except Exception as e:
        return False, label, "AlertConfig 不可导入", str(e)[:120]

    missing = sorted(tables - set(cad))
    extra = sorted(set(cad) - tables)
    kinds = sorted(set(cad.values()))
    observed.append("表={0} 已分类={1}".format(len(tables), len(tables) - len(missing)))
    observed.append("kinds={0}".format(",".join(kinds)))
    if missing:
        bad.append("未分类表（会静默落 natural，长假必误报）: {0}".format(",".join(missing)))
    if extra:
        bad.append("分类里有不存在的表: {0}".format(",".join(extra)))
    if not set(kinds) <= {"trade_day", "session", "natural"}:
        bad.append("非法节奏取值: {0}".format(",".join(kinds)))
    if "trade_day" not in kinds or "session" not in kinds:
        bad.append("trade_day/session 两类必须都有成员（否则退化为单一口径）")

    src_path = root / "app" / "ops" / "alerting.py"
    if not src_path.is_file():
        return False, label, " · ".join(observed), "alerting.py 缺失"
    src = src_path.read_text(encoding="utf-8")
    if "futures_rule" not in src:
        bad.append("交易日真源未使用 futures_rule（可能回退到已死的 l3_ref.trade_calendar）")
    if "_session_trade_day" not in src:
        bad.append("缺 _session_trade_day（夜盘 02:30 的桶会被算成新交易日）")
    try:
        tree = ast.parse(src)
        wired = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                # 可能是 data_lag_trade_days（Name）或 cfg.data_lag_trade_days（Attribute）
                names = {x.id for x in ast.walk(node) if isinstance(x, ast.Name)}
                attrs = {x.attr for x in ast.walk(node) if isinstance(x, ast.Attribute)}
                if "data_lag_trade_days" in names | attrs:
                    wired = True
                    break
        observed.append("判据引用 data_lag_trade_days={0}".format(wired))
        if not wired:
            bad.append("交易日阈值未接进判定（仅定义字段不算生效）")
    except SyntaxError as e:
        bad.append("alerting.py 语法错误: {0}".format(str(e)[:60]))
    return (not bad), label, " · ".join(observed), "；".join(bad)


def _c_ops_push_quota(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-23：运维告警不得挤爆与交易信号共用的推送通道。

    历史事故（2026-11-06）：6 个数据源同时滞后，``check_all`` 逐条发送 →
    单日 206 条 ``[alert]``，击穿 pushplus 免费额度（约 200 条/日），10:50 起
    返回 ``code=900 用户账号使用受限``；共用同一 token 的融合信号自 11:01 起
    7 条全部未送达，直到 11-08 19:30 才恢复。**通道被自家告警打死**。

    衡量此刻的行为（不查历史流水）：
      · ``AlertConfig.max_per_day`` 存在且 ∈ (0,150]（200 条的 75%，余量留给信号）；
      · ``check_all`` 内 ``send_alert`` 调用**恰好 1 处**（单轮 digest；
        恢复成逐条发送会立刻回到 288 条/日）；
      · ``ops_monitor`` 的静默判据引用了 ``market_live``（休市代理），
        否则每逢周末必报「无成功推送」——2026-11-08 那条 60 小时告警即此类误报。
    """
    import ast

    label = "告警日配额与单轮 digest 生效（CL-20261108-23）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []

    # 1) 日配额存在且合理
    try:
        from app.ops.alerting import AlertConfig
        limit = int(getattr(AlertConfig(), "max_per_day", 0) or 0)
    except Exception as e:  # noqa: BLE001
        limit = -1
        bad.append("AlertConfig 导入失败: {0}".format(str(e)[:60]))
    observed.append("max_per_day={0}".format(limit))
    if not (0 < limit <= 150):
        bad.append("max_per_day 须 ∈ (0,150]，实测 {0}".format(limit))

    # 2) check_all 单轮只调一次 send_alert（digest）
    alerts_py = root / "app" / "ops" / "alerting.py"
    if not alerts_py.is_file():
        bad.append("app/ops/alerting.py 缺失")
    else:
        try:
            tree = ast.parse(alerts_py.read_text(encoding="utf-8"))
            n_send = 0
            found_fn = False
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "check_all":
                    found_fn = True
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call):
                            fn = sub.func
                            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                            if name == "send_alert":
                                n_send += 1
                    break
            observed.append("check_all.send_alert={0}".format(n_send))
            if not found_fn:
                bad.append("alerting.check_all 未找到")
            elif n_send != 1:
                bad.append("check_all 内 send_alert 应恰好 1 处（digest），实测 {0}".format(n_send))
        except SyntaxError as e:
            bad.append("alerting.py 语法错误: {0}".format(str(e)[:60]))

    # 3) ops_monitor 静默判据引用市场活跃代理
    mon = root / "scripts" / "ops" / "ops_monitor.py"
    if not mon.is_file():
        bad.append("scripts/ops/ops_monitor.py 缺失")
    else:
        try:
            mt = ast.parse(mon.read_text(encoding="utf-8"))
            has_proxy = any(
                isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
                and any(getattr(t, "id", "") == "MARKET_LIVE_H" for t in n.targets)
                for n in ast.walk(mt)
            )
            wired = any(
                isinstance(n, ast.If)
                and any(isinstance(x, ast.Name) and x.id == "market_live"
                        for x in ast.walk(n.test))
                for n in ast.walk(mt)
            )
            observed.append("MARKET_LIVE_H={0} 判据引用={1}".format(has_proxy, wired))
            if not has_proxy:
                bad.append("ops_monitor 缺 MARKET_LIVE_H 常量")
            if not wired:
                bad.append("ops_monitor 静默判据未引用 market_live（休市会误报）")
        except SyntaxError as e:
            bad.append("ops_monitor.py 语法错误: {0}".format(str(e)[:60]))

    return (not bad), label, " · ".join(observed), "；".join(bad)


def _c_ops_push_pnl_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-18：推送盈亏金额必须真实接线，且契约测试不得再被 skip。

    历史事故：``68bfe82`` 把功能整体下线却留下契约测试，CI 常年 3 errors；
    P2-4 曾只能整组 ``pytest.mark.skip``。2026-11-08 用户拍板恢复后，
    用「AST 真实引用 + 直接执行 pytest」钉住，防止再次静默退化。

    衡量此刻的行为，不查历史流水：
      · scheduler 定义了 _multiplier / _pnl_yuan / _fmt_money 三个符号；
      · _pnl_yuan 在源码中被**真实调用** ≥2 处（防「定义了没人用」）；
      · 契约测试文件不含 pytest.mark.skip（防僵尸化）；
      · 直接执行该测试文件：rc=0、3 passed、零 skipped。
    """
    import ast
    import subprocess

    label = "推送盈亏金额已接线且契约测试真实通过（CL-20261108-18）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []

    sched = root / "app" / "scheduler.py"
    if not sched.is_file():
        bad.append("app/scheduler.py 缺失")
    else:
        try:
            src = sched.read_text(encoding="utf-8")
            tree = ast.parse(src)
            defined = {n.name for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef)}
            need = ("_multiplier", "_pnl_yuan", "_fmt_money")
            miss = [n for n in need if n not in defined]
            observed.append("symbols=" + ("ok" if not miss else f"missing{miss}"))
            if miss:
                bad.append(f"推送盈亏符号缺失 {miss}")
            calls = sum(1 for n in ast.walk(tree)
                        if isinstance(n, ast.Call)
                        and isinstance(n.func, ast.Name)
                        and n.func.id == "_pnl_yuan")
            observed.append(f"_pnl_yuan_calls={calls}")
            if calls < 2:
                bad.append(f"_pnl_yuan 真实调用仅 {calls} 处（应覆盖持仓行与信号两处）")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"scheduler.py 解析失败：{type(exc).__name__}: {exc}")

    t = root / "tests" / "test_fusion_push_pnl.py"
    if not t.is_file():
        bad.append("tests/test_fusion_push_pnl.py 缺失")
    else:
        tsrc = t.read_text(encoding="utf-8")
        if "pytest.mark.skip" in tsrc or "pytestmark" in tsrc:
            bad.append("契约测试又被整组 skip（僵尸测试复发）")
        else:
            observed.append("test_skip=none")

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", str(t), "-q", "-rs",
             "-p", "no:cacheprovider"],
            cwd=str(root), capture_output=True, text=True, timeout=120)
        lines = [x for x in proc.stdout.strip().splitlines() if x.strip()]
        tail = lines[-1] if lines else "(no stdout)"
        observed.append(f"pytest_rc={proc.returncode} {tail[:90]}")
        if proc.returncode != 0:
            bad.append(f"契约测试 rc={proc.returncode}：{tail[:160]}")
        m = re.search(r"(\d+) passed", proc.stdout)
        if not m or int(m.group(1)) < 3:
            bad.append("契约测试 passed <3（疑似被掏空或 0 用例假绿）")
        if re.search(r"\d+ skipped", proc.stdout):
            bad.append("契约测试出现 skipped")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"契约测试执行失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。推送盈亏金额接线不完整或契约被跳过（CL-20261108-18）")


def _c_v5x_two_batch(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261111-10：V5X 收盘链的两批次推送必须真接线，且安全阀真生效。

    这条断言防的是 qhyc 最隐蔽的失效模式：**机制写好了但没接线**，
    或者接线了但被别的参数悄悄绕过。三面同时验：

    1. **AST 真实引用**（防「表建了没人读」）：
       ``run_close_chain`` 必须真的调用 ``split_ready`` 与
       ``expected_minute_counts``，并把 ``emit_symbols`` 传给 ``run_v5x_scan``；
       ``scan_once`` 必须真的有 ``finalized`` 参数并在判定里用它。
    2. **行为级对拍**（防「接了线但过滤不生效」）：
       拿真实生产数据构造一个「已定稿集合」，
       验证 ``scan_once(finalized=...)`` **确实**把集合外的品种信号压住，
       而集合内的品种不受影响。
    3. **就绪判据与合成器同源**（防口径漂移）：
       ``bucket_window`` 的窗口起点必须与合成器的
       ``_SESSION_DAY_BOUNDS[60]`` 逐位一致 —— 否则「就绪」判的是另一个窗口，
       判据会与实际落库的桶对不上号（比不设判据更危险）。
    """
    label = "V5X 两批次推送真接线且安全阀真生效"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import ast
        from pathlib import Path
        from app.ingest import close_pipeline as cp
        from app.strategies.v5x import live as lv
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "两批次模块不可导入 → 断言不可用（CL-20261111-10）")

    # ---- 1) AST 真实引用 ----
    try:
        root = Path(__file__).resolve().parents[2]
        cp_src = (root / "app" / "ingest" / "close_pipeline.py").read_text(
            encoding="utf-8")
        lv_src = (root / "app" / "strategies" / "v5x" / "live.py").read_text(
            encoding="utf-8")
        tree = ast.parse(cp_src)
        fn = next(nd for nd in ast.walk(tree)
                  if isinstance(nd, ast.FunctionDef) and nd.name == "run_close_chain")
        called = {nd.func.id for nd in ast.walk(fn)
                  if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)}
        kws = {kw.arg for nd in ast.walk(fn) if isinstance(nd, ast.Call)
               for kw in nd.keywords if kw.arg}
        observed.append(f"wired={sorted(called & {'split_ready', 'expected_minute_counts'})}"
                        f"/emit={'emit_symbols' in kws}")
        for need in ("split_ready", "expected_minute_counts"):
            if need not in called:
                bad.append(f"run_close_chain 未真实调用 {need}（机制写了没人用）")
        if "emit_symbols" not in kws:
            bad.append("run_close_chain 未把 emit_symbols 传给扫描（分批没接线）")

        ltree = ast.parse(lv_src)
        sfn = next(nd for nd in ast.walk(ltree)
                   if isinstance(nd, ast.FunctionDef) and nd.name == "scan_once")
        argnames = {a.arg for a in sfn.args.args + sfn.args.kwonlyargs}
        if "finalized" not in argnames:
            bad.append("scan_once 没有 finalized 参数（安全阀不存在）")
        else:
            # finalized 必须真的参与判定，而不只是签名里挂着
            body = ast.dump(sfn)
            observed.append(f"valve={'finalized' in body}")
            if "finalized" not in body:
                bad.append("finalized 只在签名里，函数体没用到（安全阀是摆设）")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"AST 检查失败 {type(exc).__name__}: {exc}", (
            "源码解析失败 → 无法判定（不要当成通过）")

    # ---- 2) 行为级对拍：安全阀真的压得住 ----
    #
    # 手法：拿**真实生产数据**跑两遍 scan_once（同一 now、同一个品种池）：
    #   · A 组 finalized=None（不限）        → 记下出了信号的品种集合 S_all
    #   · B 组 finalized = 全池 − {X}       → 记下出了信号的品种集合 S_valve
    # 若 X 确实出了信号（A 组有、B 组无），且其余品种不受影响
    # （S_valve == S_all − {X}），则安全阀**行为级生效**。
    #
    # 为什么必须真跑一遍：只看签名/源码，只能证明「参数存在」，
    # 证不了「过滤真的生效」—— 而后者正是这类安全阀最常见的假绿。
    try:
        import inspect
        sig = inspect.signature(lv.scan_once)
        if "finalized" not in sig.parameters:
            bad.append("scan_once 实际签名里没有 finalized（安全阀不存在）")
        else:
            observed.append("valve_sig=ok")
            from datetime import datetime, timedelta, timezone
            from app.core.db import session_scope
            from app.data.tradable_scope import load_tradable_pool

            sh = timezone(timedelta(hours=8))
            with session_scope() as s:
                pool = [f"{v}888" for v in sorted(load_tradable_pool(s))]
                if not pool:
                    return False, label, "品种池为空，无法做行为级对拍", (
                        "l3_ref.tradable_variety 无有效品种")
                # 取官方日历覆盖内最后一根 bar。未来日历尚未播种时，最新周五夜盘
                # 的下一交易日本来就必须 fail-closed；不能拿这个真实边界当守卫故障。
                seeded = s.execute(text(
                    "SELECT value FROM cfg_calendar_seed_meta WHERE key='seeded_through'"
                )).scalar()
                row = s.execute(text(
                    "SELECT max(bucket) FROM l2_adj.bar_60m_ba "
                    " WHERE symbol = ANY(:syms) AND bucket < CAST(:cutoff AS timestamp)"
                ), {"syms": pool, "cutoff": str(seeded)[:10] if seeded else "9999-12-31"}).first()
                if not row or row[0] is None:
                    return False, label, "BA 无任何桶，无法做行为级对拍", (
                        "l2_adj.bar_60m_ba 为空")
                bucket = row[0]
                now = bucket + timedelta(seconds=30)

            with session_scope() as s:
                s_all = lv.scan_once(s, now=now)
            syms_all = {x.symbol for x in s_all}
            if not syms_all:
                observed.append("valve_behavior=skip(该时点无信号)")
            else:
                probe = sorted(syms_all)[0]
                with session_scope() as s:
                    s_valve = lv.scan_once(s, now=now,
                                           finalized=set(pool) - {probe})
                syms_valve = {x.symbol for x in s_valve}
                observed.append(
                    f"valve_behavior=all={len(syms_all)}/valve={len(syms_valve)}")
                if probe in syms_valve:
                    bad.append(
                        f"安全阀无效：{probe} 在 finalized 集合外仍出了信号"
                        f"（残缺 bar 的错信号会被 dedupe_key 永久固化）")
                if syms_valve != syms_all - {probe}:
                    bad.append(
                        f"安全阀误伤：集合外的 {probe} 被压住是对的，"
                        f"但集合内品种也变了（{sorted(syms_all)} → {sorted(syms_valve)}）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"行为级对拍失败 {type(exc).__name__}: {exc}")

    # ---- 3) 就绪判据与合成器同源 ----
    try:
        from app.ingest.synthesizer import _SESSION_DAY_BOUNDS
        bounds = _SESSION_DAY_BOUNDS[60]
        # 合成器：日盘从 09:00 起，桶标签 = 09:00 + bounds 的分钟偏移
        exp_labels = {(9 + b // 60, b % 60) for b in bounds}
        got_labels = set(cp._DAY_BUCKET_STARTS)
        observed.append(f"grid={sorted(exp_labels)}")
        if got_labels != exp_labels:
            bad.append(
                f"就绪窗口的日盘桶标签 {sorted(got_labels)} 与合成器 "
                f"{sorted(exp_labels)} 不一致（口径漂移）")
        # 窗口起点也必须一致：桶标签 L 的窗口起点 = 前一根桶的标签
        ordered = sorted(exp_labels)
        for i, hm in enumerate(ordered):
            prev = ordered[i - 1] if i else (9, 0)
            got = cp._DAY_BUCKET_STARTS.get(hm)
            if got != prev:
                bad.append(f"桶 {hm} 的窗口起点 {got} 应为 {prev}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"同源性检查失败 {type(exc).__name__}: {exc}")

    # ---- 4) 批次标签与稳定期常量存在 ----
    for name in ("BATCH_FIRST", "BATCH_LATE", "BATCH_FALLBACK"):
        if not getattr(cp, name, ""):
            bad.append(f"批次标签 {name} 未定义")
    if not getattr(cp, "STABLE_ROUNDS_TO_RELEASE", 0):
        bad.append("稳定期放行常量缺失（永久缺根的品种会丢信号）")

    if bad:
        return False, label, "；".join(bad[:4]), "；".join(observed[:6])
    return True, label, "；".join(observed[:6]), (
        "两批次接线 + 安全阀 + 同源窗口口径均在位")


def _c_mpr_exchange_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """会员持仓排名：每所品种覆盖不得相对**自身**近期中位数腰斩（CL-20261110-05）。

    2026-11-10 体检发现 11-09 总行数 -26%，逐所拆开才看清：CZCE/SHFE/GFEX
    全部正常，只有 DCE 从 11-06 的 1710 行/87 品种塌到 240 行/12 品种
    （只剩 V/Y）。``OPS-FRESH-TRADE-DAY`` 只看「最新交易日有没有数」，
    四个所里只要有一个写进了行整条就 PASS —— 典型的分母掩盖。

    按交易所各与自身近 30 天品种数中位数比（不能用全局中位数：GFEX 天生
    只有 9 个品种，拿全局比会永远报它）。定 warn 而非 block：DCE 官网受
    瑞数防护、只能经 Scrapling 真浏览器采集，是**已知可能失败的外部依赖**，
    不该阻断发布，但必须每轮可见。
    """
    label = "各交易所会员持仓排名覆盖未塌陷（≥ 自身中位数 60%）"
    try:
        latest = c.scalar(
            "SELECT max(trade_date) FROM public.member_position_rank "
            "WHERE trade_date >= now() - interval '30 days'")
        rows = c.rows("""
            WITH d AS (
              SELECT trade_date, exchange, count(DISTINCT symbol) AS syms
              FROM public.member_position_rank
              WHERE trade_date >= now() - interval '30 days'
              GROUP BY 1, 2
            ), base AS (
              SELECT exchange,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY syms) AS med
              FROM d WHERE trade_date < CAST(:latest AS date)
              GROUP BY 1
            )
            SELECT b.exchange, coalesce(x.syms, 0), b.med
            FROM base b
            LEFT JOIN (SELECT exchange, syms FROM d
                       WHERE trade_date = CAST(:latest AS date)) x USING (exchange)
            ORDER BY 1
        """, latest=latest)
    except Exception as e:  # noqa: BLE001
        return False, label, f"查询失败 {type(e).__name__}", str(e)[:200]
    bad, obs = [], []
    for exch, syms, med in rows:
        med = float(med or 0)
        ratio = (syms / med) if med else 0
        obs.append(f"{exch}={syms}/{med:.0f}({ratio:.0%})")
        if med and ratio < 0.60:
            bad.append(f"{exch} {syms} 品种仅为中位数 {med:.0f} 的 {ratio:.0%}")
    return (not bad), label, f"基准日 {latest}: " + " ".join(obs), (
        "" if not bad else "；".join(bad)
        + " → 见 CL-20261110-05/11：17:30 rank_position 已自动用新浪单合约补齐；"
          "若仍缺可跑 scripts/ops/backfill_dce_rank_sina.py --start ... --apply")


def _c_dce_sina_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-11：DCE 新浪单合约通道必须**真实接线**且保持正确对齐口径。

    防四种复发（都是本项目踩过的坑）：
      1) 改回「按会员名合并三表」→ 31 行/合约，member 与 short_pos 错配；
      2) 改回 ``match_main_contract('dce')`` 批量清单 → 返回非 DCE 品种，
         历史 393 行 ``src='sina_cot'`` 污染即此因；
      3) 只把模块放进仓库、``rank_position`` 没人调用 → 「表建了没人读」；
      4) 新浪接口改为忽略 ``date`` 恒返回最新一天 → 把未来数据写进历史。
    为此额外锁住门 0（date 敏感性）与门 2（跨日增减自洽）在补数主流程里
    被真实调用，而不只是「函数定义存在」。
    """
    label = "DCE 新浪单合约通道真实接线（按名次对齐 + 三道质量门）"
    bad, obs = [], []
    root = Path(__file__).resolve().parents[2]
    try:
        mod = (root / "app/ingest/dce_sina.py").read_text(
            encoding="utf-8", errors="ignore")
        rp = (root / "app/ingest/rank_position.py").read_text(
            encoding="utf-8", errors="ignore")
        cli = (root / "scripts/ops/backfill_dce_rank_sina.py").read_text(
            encoding="utf-8", errors="ignore")
    except OSError as e:
        return False, label, "读源码失败", str(e)[:200]

    body = mod.split("def backfill_missing", 1)[-1]

    # 用 AST 判「有没有真的调用」而不是字符串匹配：docstring 里必须能写明
    # 「禁止使用 match_main_contract」而不被误判成违规。
    import ast

    def has_call(src: str, name: str) -> bool:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return True  # 解析不了就按违规处理，保守
        return any(
            isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Attribute) and n.func.attr == name)
                or (isinstance(n.func, ast.Name) and n.func.id == name))
            for n in ast.walk(tree))

    def has_sina_cot_src(src: str) -> bool:
        """只看真实的 ``SRC = "sina_cot"`` 赋值；注释里说明旧标记不算违规。"""
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return True
        return any(
            isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "SRC" for t in n.targets)
            and isinstance(n.value, ast.Constant)
            and n.value.value == "sina_cot"
            for n in ast.walk(tree))

    checks = [
        ("futures_hold_pos_sina" in mod, "调用 futures_hold_pos_sina"),
        ('SRC_TAG = "sina:futures_hold_pos_sina"' in mod, "src 为新标记（非 sina_cot）"),
        ("range(1, 21)" in mod and "for i in range(20)" in mod, "按名次 1..20 横向拼三表"),
        (not has_call(mod, "match_main_contract"), "模块无批量合约清单调用"),
        ("verify_date_sensitive(" in body, "门0 date 敏感性在主流程被调用"),
        ("cross_day_selfcheck(" in body, "门2 跨日增减自洽在主流程被调用"),
        ("l0_raw.member_position_rank" in mod, "候选合约来自库内 DCE 真实合约"),
        ("ON CONFLICT" in mod, "幂等写入（不覆盖官网行）"),
    ]
    for ok, tag in checks:
        obs.append(f"{tag}={'yes' if ok else 'NO'}")
        if not ok:
            bad.append(tag)
    rp_checks = [
        ("from app.ingest import dce_sina" in rp, "rank_position 真实 import dce_sina"),
        ("_run_dce(date)" in rp, "DCE 分支调用 _run_dce"),
        ("merged[member]" not in rp, "已删除按会员合并逻辑"),
        (not has_call(rp, "match_main_contract"), "已删除批量合约清单调用"),
        (not has_sina_cot_src(rp), "不再写旧污染 src"),
    ]
    for ok, tag in rp_checks:
        obs.append(f"{tag}={'yes' if ok else 'NO'}")
        if not ok:
            bad.append(tag)
    obs.append(f"cli_backfill={'yes' if 'backfill_missing' in cli else 'NO'}")
    if "backfill_missing" not in cli:
        bad.append("补数 CLI 未引用 backfill_missing")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-11")


def _c_mpr_dce_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-11：近 30 天**每个** DCE 交易日的品种覆盖都不得塌陷。

    旧的 ``OPS-MPR-EXCHANGE-COVERAGE`` 只比「最新交易日 vs 自身中位数」，
    一旦断档日被后续正常日盖过就永远看不见（11-09 正是这样只靠人工体检发现）。
    这条逐日比对，把「补完即通过」变成可判定的当前状态，不依赖时间衰减。
    排除 ``CURRENT_DATE``：当日 17:30 采集尚未执行时不该算违约。
    """
    label = "DCE 会员持仓排名逐日品种覆盖完整（≥ 中位数 90%）"
    try:
        rows = c.rows("""
            WITH d AS (
              SELECT trade_date,
                     count(DISTINCT upper(regexp_replace(symbol,'[0-9]+$',''))) v
              FROM public.member_position_rank
              WHERE exchange = 'DCE'
                AND trade_date >= now() - interval '30 days'
                AND trade_date < CURRENT_DATE
              GROUP BY 1
            ), m AS (
              SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY v) med FROM d
            )
            SELECT d.trade_date, d.v, m.med FROM d CROSS JOIN m ORDER BY 1
        """)
    except Exception as e:  # noqa: BLE001
        return False, label, f"查询失败 {type(e).__name__}", str(e)[:200]
    bad, obs = [], []
    for d, v, med in rows:
        med = float(med or 0)
        if med and v < med * 0.9:
            bad.append(f"{d} 仅 {v} 品种（中位数 {med:.0f} 的 {v / med:.0%}）")
    mins = min((int(v) for _, v, _ in rows), default=0)
    obs.append(f"近30天 {len(rows)} 个交易日，最低 {mins} 品种")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad[:6]) + " → 见 CL-20261110-05/11")


def _c_factor_mpr_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-08：上游补数后，会员类因子必须按 trade_date 同步重算。

    事故形状：DCE 补数把 ``member_position_rank_summary`` 11-09 从 41 → 55 品种，
    但当日 18:00 的 B 组作业已经跑完；因子层停在 41 品种，而因子巡检只看
    整表 ``max(trade_date)``（=11-10，判为新鲜）→ 永远不会自动重算。
    判据衡量「此刻」而非历史流水：近 7 个已完成交易日里，5 个会员类因子
    当日 distinct symbol 数均须 ≥ 该日 summary 品种数的 90%，且 5 个因子
    不得整体缺席。排除 ``CURRENT_DATE``（当日 18:00 作业尚未执行）。
    只检查 summary 有数据的交易日，避免把休市日误判成违约。
    """
    label = "会员类因子逐日品种覆盖与 summary 一致（补数后须重算）"
    try:
        rows = c.rows("""
            WITH d AS (
              SELECT DISTINCT trade_date FROM public.futures_rule
              WHERE trade_date < CURRENT_DATE
                AND trade_date >= CURRENT_DATE - interval '14 days'
              ORDER BY trade_date DESC LIMIT 7
            ), s AS (
              SELECT report_date AS trade_date, count(DISTINCT symbol) AS n
              FROM l1_mkt.member_position_rank_summary
              WHERE report_date >= CURRENT_DATE - interval '14 days'
              GROUP BY 1
            ), f AS (
              SELECT trade_date, count(DISTINCT factor_id) AS fac_n, min(n) AS min_n
              FROM (
                SELECT trade_date, factor_id, count(DISTINCT symbol) AS n
                FROM l2_adj.factor_value
                WHERE factor_id IN ('member_net_z','member_net_ts_z','member_ls_z',
                                    'member_trend_z','vol_concentration_z')
                  AND trade_date >= CURRENT_DATE - interval '14 days'
                GROUP BY 1,2
              ) x GROUP BY 1
            )
            SELECT d.trade_date, s.n, coalesce(f.fac_n, 0), coalesce(f.min_n, 0)
            FROM d JOIN s ON s.trade_date = d.trade_date
            LEFT JOIN f ON f.trade_date = d.trade_date
            ORDER BY 1 DESC
        """)
    except Exception as e:  # noqa: BLE001
        return False, label, f"查询失败 {type(e).__name__}", str(e)[:200]
    bad, obs = [], []
    for d, n_summary, fac_n, min_n in rows:
        n_summary, fac_n, min_n = int(n_summary), int(fac_n), int(min_n)
        obs.append(f"{d}:{min_n}/{n_summary}({fac_n}因子)")
        if fac_n < 5 or min_n < n_summary * 0.9:
            bad.append(f"{d} summary {n_summary} 品种 / 因子仅 {fac_n} 个、最少 {min_n} 品种")
    return (not bad), label, f"近 {len(rows)} 个交易日 " + " ".join(obs[:4]), (
        "" if not bad else "；".join(bad[:5]) + " → 见 CL-20261110-08，按 trade_date 重算 B 组")


def _c_factor_retired_consist(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-16：因子退役必须「代码真接线 + 库里有标记 + 历史不删」。

    防的是反复出现的「改一半」：退役只写进注释/台账，巡检照样每天告警、
    补算照样每天白跑；或者干脆删掉历史行，让断供看起来消失。
    用 AST 判真实赋值与真实引用（字符串 count 会被注释骗过，见 OPS-DCE-SINA-WIRED）。
    """
    import ast  # noqa: PLC0415

    label = "退役因子 f_amt_conc 在巡检中真接线且历史数据保留"
    p = Path(__file__).resolve().parents[2] / "scripts" / "factor_freshness_check.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]

    # 1) RETIRED_FACTORS 必须是真实赋值（不是注释），且真包含 f_amt_conc
    retired_vals: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(isinstance(t, ast.Name) and t.id == "RETIRED_FACTORS" for t in targets):
            continue
        val = node.value
        if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) \
                and val.func.id in ("frozenset", "set", "tuple", "list"):
            containers = [a for a in val.args if isinstance(a, (ast.Set, ast.List, ast.Tuple))]
        else:
            containers = [val] if isinstance(val, (ast.Set, ast.List, ast.Tuple)) else []
        for cont in containers:
            for el in cont.elts:
                if isinstance(el, ast.Constant) and isinstance(el.value, str):
                    retired_vals.add(el.value)
    if "f_amt_conc" not in retired_vals:
        bad.append("RETIRED_FACTORS 未真实包含 f_amt_conc")
    else:
        obs.append("常量含 f_amt_conc")

    # 2) needs_attention 两个判据入口必须各有一次真实过滤
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "needs_attention"), None)
    n_ref = 0
    if fn is not None:
        for n in ast.walk(fn):
            if isinstance(n, ast.Compare) and any(
                    isinstance(x, ast.Name) and x.id == "RETIRED_FACTORS"
                    for x in [n.left] + list(n.comparators)):
                n_ref += 1
    if n_ref < 2:
        bad.append(f"needs_attention 的 RETIRED_FACTORS 过滤仅 {n_ref} 处（应 2 处）")
    else:
        obs.append(f"过滤 {n_ref} 处")

    # 3) registry 有退役标记；4) 历史行不得被删
    try:
        rows = c.rows("""
            SELECT (SELECT count(*) FROM factor_registry
                     WHERE factor_id='f_amt_conc' AND description LIKE '%CL-20261110-16%'),
                   (SELECT count(*) FROM l2_adj.factor_value WHERE factor_id='f_amt_conc')
        """)
        n_mark, n_hist = int(rows[0][0]), int(rows[0][1])
        if n_mark < 1:
            bad.append("factor_registry 缺退役标记")
        else:
            obs.append("registry 已标记")
        if n_hist < 120000:
            bad.append(f"历史行仅 {n_hist}（疑似误删）")
        else:
            obs.append(f"历史 {n_hist:,} 行保留")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]

    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-16")


def _c_vwap_caliber_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-17：f_vwap_dev 必须真用成交量加权典型价，且数值不再退化。

    旧式 ``(cl - amt/vol)/atr*100`` 在 X888 的 amount 全 NULL 时静默变成
    ``cl/atr*100``：有值、有逐日覆盖，所有新鲜度巡检都看不出语义失真。
    所以这里同时锁「源码真实接线（AST，防注释蒙混）」和「库内数值量级」，
    并要求历史行仍在（防删数据让断言转绿）。
    """
    import ast  # noqa: PLC0415

    label = "f_vwap_dev 采用成交量加权典型价口径且数值未退化"
    p = Path(__file__).resolve().parents[2] / "scripts" / "factor_ic_scan.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]

    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "build_factors"), None)
    if fn is None:
        return False, label, "build_factors 不存在", "factor_ic_scan.py 结构已变"
    expr = None
    has_tpv = False
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) \
                        and t.value.id == "out" and isinstance(t.slice, ast.Constant) \
                        and t.slice.value == "f_vwap_dev":
                    expr = ast.unparse(n.value)
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) \
                        and t.value.id == "ds" and isinstance(t.slice, ast.Constant) \
                        and t.slice.value == "tpv":
                    has_tpv = True
    if expr is None or "vwap_vol" not in expr:
        bad.append("f_vwap_dev 未真实引用 vwap_vol（旧 amt/vol 口径可能回来了）")
    elif "amt" in expr:
        bad.append("f_vwap_dev 仍引用 amt")
    else:
        obs.append("AST: 赋值仅用 vwap_vol")
    if not has_tpv:
        bad.append("build_factors 未构造逐根 tpv（典型价×成交量）")
    else:
        obs.append("tpv 已构造")

    try:
        rows = c.rows("""
            SELECT count(*) AS n,
                   coalesce(max(abs(raw_value)), 0) AS mx,
                   coalesce(percentile_cont(0.99) WITHIN GROUP
                            (ORDER BY abs(raw_value)), 0) AS p99
            FROM l2_adj.factor_value
            WHERE factor_id = 'f_vwap_dev'
              AND trade_date >= current_date - interval '30 days'
              AND symbol IN (SELECT symbol FROM l3_ref.v_tradable_scope)
        """)
        n, mx, p99 = int(rows[0][0]), float(rows[0][1]), float(rows[0][2])
        # 旧口径近 30 天均值 >5,000、最大 >30,000；新口径是「收盘价偏离 VWAP
        # 几个 ATR」，p99 应远小于 1,000。阈值留了一个数量级余量。
        if n < 100:
            bad.append(f"近 30 天仅 {n} 行（疑似删数据或因子断供）")
        elif p99 >= 1000 or mx >= 5000:
            bad.append(f"数值量级异常 p99={p99:.1f} max={mx:.1f}（疑似退化成 cl/atr*100）")
        else:
            obs.append(f"近30天 {n:,} 行 p99={p99:.1f} max={mx:.1f}")
        mark = c.rows("""SELECT count(*) FROM factor_registry
                         WHERE factor_id='f_vwap_dev'
                           AND description LIKE '%CL-20261110-17%'""")
        if int(mark[0][0]) < 1:
            bad.append("factor_registry 缺口径变更标记")
        else:
            obs.append("registry 已声明口径")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]

    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-17")


def _c_task_status_source(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-13：不写宿主流水的作业必须声明真实状态源，且该来源当前健康。

    防两种复发：① 把「作业在跑但流水没写」误判成停摆，或反过来靠置 NULL
    掩盖真停摆；② 只改字典不改断言，下次漂移又只能靠人发现。
    状态结论一律取自主表/系统视图聚合，不取事件表推断（skill 铁律 #4）。
    """
    label = "非流水监控作业声明真实状态源且来源健康"
    bad, obs = [], []
    # 本轮（migration 073）显式声明状态来源的作业。锁死这个集合，防有人
    # 随便给别的作业贴个 status_source 就把心跳关掉。
    declared = {
        "cloud_local_sync", "sp_build_l1_from_minute", "backtest_weekly",
        "tsdb_job_1003", "tsdb_job_1", "tsdb_job_3", "tsdb_job_1000",
        "tsdb_job_1001", "tsdb_job_1002", "tsdb_job_1004",
        "tsdb_job_1005", "tsdb_job_1007",
        # CL-20261129-13：补齐 1008-1013 六条压缩策略——它们与 1000-1007 完全同类
        # （TSDB 后台 worker，从不写 ops.scheduled_task_run，状态只能取自
        # job_stats）。此前漏登记连 status_source 都没有，等于"跑着但看不见"。
        "tsdb_job_1008", "tsdb_job_1009", "tsdb_job_1010",
        "tsdb_job_1011", "tsdb_job_1012", "tsdb_job_1013",
    }
    try:
        rows = c.rows("""
            SELECT task_id, coalesce(meta->>'status_source', '')
            FROM ops.scheduled_task WHERE meta->>'status_source' IS NOT NULL
        """)
        unknown = sorted(t for t, _ in rows if t not in declared)
        empty = sorted(t for t, s in rows if not s.strip())
        if unknown:
            bad.append("未授权的 status_source: " + ",".join(unknown[:6]))
        if empty:
            bad.append("status_source 为空: " + ",".join(empty[:6]))
        if not unknown and not empty:
            obs.append(f"声明来源 {len(rows)} 个全部合规")

        # 真正防「置 NULL 掩盖停摆」：apscheduler/crontab 里近 24h 有 >=20 次
        # success 流水、又没声明状态源的作业，绝不能 expected_gap_days=NULL。
        # manual / stored_proc / systemd / timescaledb_job 既有 no_heartbeat 共 19 个
        # （含高频 v5x_scan，其存活由 V5X-LIVE-WIRED 等断言覆盖）不受影响，
        # 避免本轮改造误伤历史设计。
        masked = c.rows("""
            SELECT t.task_id FROM ops.scheduled_task t
            WHERE t.enabled AND t.expected_gap_days IS NULL
              AND t.executor IN ('apscheduler', 'crontab')
              AND coalesce(t.meta->>'status_source', '') = ''
              AND (SELECT count(*) FROM ops.scheduled_task_run r
                    WHERE r.task_id = t.task_id AND r.status = 'success'
                      AND r.started_at >= now() - interval '24 hours') >= 20
        """)
        if masked:
            bad.append("高频流水作业被置 NULL: " + ",".join(r[0] for r in masked[:6]))
        else:
            obs.append("高频流水作业均保留心跳")

        # TSDB 后台作业：字典 enabled 项必须在 jobs 表存在且 scheduled，
        # 且 job_stats 最近一次运行成功、下次触发在未来。
        orphan = c.rows("""
            SELECT t.task_id FROM ops.scheduled_task t
            WHERE t.enabled AND t.executor = 'timescaledb_job'
              AND regexp_replace(t.task_id, '^tsdb_job_', '')::int
                  NOT IN (SELECT job_id FROM timescaledb_information.jobs)
        """)
        if orphan:
            bad.append("字典有陈旧 tsdb_job: " + ",".join(r[0] for r in orphan[:6]))
        js = c.rows("""
            SELECT count(*) FILTER (WHERE s.last_run_status <> 'Success') AS n_fail,
                   count(*) FILTER (WHERE s.next_start <= now()) AS n_overdue,
                   count(*) AS n_total
            FROM timescaledb_information.jobs j
            JOIN timescaledb_information.job_stats s USING (job_id)
            WHERE j.scheduled
        """)
        n_fail, n_overdue, n_total = (int(x) for x in js[0])
        if n_fail or n_overdue:
            bad.append(f"TSDB job_stats 失败 {n_fail} / 逾期 {n_overdue}（共 {n_total}）")
        else:
            obs.append(f"TSDB {n_total} job 全 Success")

        bt = c.rows("""SELECT count(*) FROM public.backtest_result
                       WHERE created_at >= now() - interval '14 days'""")
        if int(bt[0][0]) < 1:
            bad.append("backtest_result 近 14 天无产出（周度回测状态源断供）")
        else:
            obs.append(f"backtest_result 近14天 {int(bt[0][0]):,} 行")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-13")


def _c_reaped_abort_only(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-13 F：aborted 只能是进程重启自愈遗留，不能成为真故障的垃圾桶。

    ``_reap_stale_running`` 每次启动把上一进程遗留的 running 置 aborted 并写明原因；
    11-09/10 因密集发布重启产生 127 条，全部带 reaped 标记，journal 明确写
    「非任务故障」。若哪天真挂死被塞进这个状态、或自愈失效留下僵尸 running，
    这条断言立刻 FAIL。
    """
    label = "近 24h aborted 全为重启自愈遗留且无僵尸 running"
    try:
        rows = c.rows("""
            SELECT count(*) FILTER (WHERE status='aborted') AS n_ab,
                   count(*) FILTER (WHERE status='aborted'
                     AND (message IS NULL OR message NOT LIKE '%reaped%')) AS n_bad,
                   (SELECT count(*) FROM ops.scheduled_task_run
                     WHERE status='running'
                       AND started_at < now() - interval '2 hours') AS n_zombie
            FROM ops.scheduled_task_run
            WHERE started_at >= now() - interval '24 hours'
        """)
        n_ab, n_bad, n_zombie = (int(x) for x in rows[0])
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    bad = []
    if n_bad:
        bad.append(f"{n_bad} 条 aborted 非 reaped（真故障被误归类）")
    if n_zombie:
        bad.append(f"{n_zombie} 条 running 超 2 小时（自愈未生效）")
    if n_ab > 80:
        bad.append(f"近 24h aborted {n_ab} 条（重启过于频繁，查部署动作）")
    return (not bad), label, (
        f"近24h aborted={n_ab} / 非reaped={n_bad} / 僵尸running={n_zombie}"), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-13")


def _c_reaper_periodic_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261111-02 / CL-20261115-03：周期 reaper 真接线且双层兜底齐全。

    防「_reap_stale_running 仅启动跑一次」复发：必须同时具备
    ① 函数定义 + sched.add_job 注册；② 启动前遗留判定；③ 超时兜底判定。

    ★ 2026-11-15 修正：原断言在**全文** src 里搜 ``"started_at <"``，
    既会被别处同名字符串命中（假绿），其 docstring 又声称「不许无差别收尾」
    与新增的超时兜底自相矛盾。改为在**函数体切片**内锁三个具体标记。
    """
    label = "周期 reaper 真接线（函数 + 注册 + 启动前判定 + 超时兜底）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        src = (root / "app" / "scheduler.py").read_text(
            encoding="utf-8", errors="ignore")
        start = src.find("def _reap_stale_running_periodic")
        if start < 0:
            bad.append("scheduler.py 未定义 _reap_stale_running_periodic")
            body = ""
        else:
            obs.append("函数已定义")
            nxt = src.find("\ndef ", start + 10)
            body = src[start:(nxt if nxt > 0 else len(src))]
        if 'id="reap_stale_running_periodic"' not in src \
                and "id='reap_stale_running_periodic'" not in src:
            bad.append("sched.add_job 未注册 id=reap_stale_running_periodic")
        else:
            obs.append("作业已注册")
        markers = {
            "启动前遗留判定": "started_at < :boot",
            "超 2h 兜底阈值": "interval '2 hours'",
            "兜底 reaped 标记": "reaped: 周期自愈-超时未收尾",
        }
        for desc, token in markers.items():
            if token not in body:
                bad.append(f"周期 reaper 函数体缺{desc}（{token}）")
            else:
                obs.append(desc)
    except Exception as e:  # noqa: BLE001 —— 读源码失败必须显式报红
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, "；".join(obs) or "—", (
        "" if not bad else "；".join(bad) + " → 见 CL-20261111-02 / CL-20261115-03")


def _c_alert_digest_dedup(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-20：告警汇总必须「状态变化才推」，且持久化去重真接线。

    旧版 ``send_alert(key="digest")`` 冷却 1800s == ALERT_INTERVAL_MIN=30，
    状态没变化也每 30 分钟重推一条（11-10 实测 20 条），曾刷爆 pushplus
    额度让交易信号静默 2.5 天。只改注释/只加冷却都挡不住，必须 AST 判真实门控。
    """
    import ast  # noqa: PLC0415

    label = "告警汇总按状态指纹去重（不是每 30 分钟重推）"
    p = Path(__file__).resolve().parents[2] / "app" / "ops" / "alerting.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    if not any(isinstance(n, ast.FunctionDef) and n.name == "_digest_fingerprint"
               for n in tree.body):
        bad.append("缺 _digest_fingerprint 状态指纹")
    else:
        obs.append("状态指纹存在")

    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "check_all"), None)
    if fn is None:
        bad.append("check_all 不存在")
    else:
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name)]
        if not any(n.func.id == "_should_send_digest" for n in calls):
            bad.append("check_all 未真实调用 _should_send_digest")
        else:
            obs.append("状态门真接线")
        legacy = [n for n in calls if n.func.id == "send_alert" and any(
            kw.arg == "key" and isinstance(kw.value, ast.Constant)
            and kw.value.value == "digest" for kw in n.keywords)]
        if legacy:
            bad.append("仍使用 send_alert(key='digest') 旧 1800s 冷却")
        else:
            obs.append("旧冷却已摘除")
        guarded = any(
            isinstance(x, ast.If) and any(
                isinstance(y, ast.Call) and isinstance(y.func, ast.Name)
                and y.func.id == "send_alert" for z in x.body for y in ast.walk(z))
            for x in ast.walk(fn))
        if not guarded:
            bad.append("send_alert 未受条件门控制")
        else:
            obs.append("推送受条件门控制")

    # 持久化去重：表存在 + 近 24h 实际推送留痕 ≤ 8（旧行为约 48 条/日）
    try:
        tbl = c.rows("SELECT to_regclass('ops.notify_dedup')")[0][0]
        if not tbl:
            bad.append("ops.notify_dedup 未建")
        else:
            n = int(c.rows("""
                SELECT count(*) FROM ops.notify_dedup
                WHERE kind='alert_digest' AND sent_at >= now() - interval '24 hours'
            """)[0][0])
            if n > 8:
                bad.append(f"近 24h digest 推送 {n} 条（去重失效/刷屏复发）")
            else:
                obs.append(f"近24h digest 留痕 {n} 行")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-20")


def _c_alert_jobfail_window(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261218-01：作业失败汇总的滚动窗口必须短（≤4h），否则刷屏。

    2026-12-18 实证：continuous_gap_backfill 已于 12-17 12:53 修复并连续成功
    19h，但 alerting.py 默认 job_failure_window_hours=24，陈旧失败仍在滚动
    窗口内持续触发 jobfail CRIT，digest 每 6h 重推一次（00:10/06:20…）→
    用户看到的"大量告警失败推送"。违反纪律「断言须衡量现在的行为，不能
    拿历史流水凑数」。改为 4h：真持续失败 4h 内可达 48 次 ≫ crit_count=5，
    灵敏度不变；失败停止后最多 4h 滑出，陈旧告警自行消失。

    AST 判 alerting.py 两处默认值（dataclass 字段 + env fallback）均 ≤4，
    防止改回 24h 后刷屏复发；同时 env 显式覆盖也不得 >4（读进程实际配置）。
    """
    import ast  # noqa: PLC0415

    label = "作业失败告警窗口 ≤4h（已恢复的失败不刷屏）"
    p = Path(__file__).resolve().parents[2] / "app" / "ops" / "alerting.py"
    bad, obs = [], []
    MAX_W = 4
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]

    # 1) dataclass 字段默认值：AlertConfig.job_failure_window_hours = N
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef)
                and n.name == "AlertConfig"), None)
    field_val = None
    if cls is None:
        bad.append("缺 AlertConfig 类")
    else:
        for n in cls.body:
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) \
                    and n.target.id == "job_failure_window_hours":
                if isinstance(n.value, ast.Constant) and isinstance(n.value.value, int):
                    field_val = n.value.value
        if field_val is None:
            bad.append("AlertConfig.job_failure_window_hours 无整数字面默认值")
        elif field_val > MAX_W:
            bad.append(f"字段默认 {field_val}h > {MAX_W}h（陈旧失败将刷屏）")
        else:
            obs.append(f"字段默认 {field_val}h")

    # 2) env fallback：_i("ALERT_JOB_FAILURE_WINDOW_HOURS", N)
    env_val = None
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_i" \
                and len(n.args) >= 2 and isinstance(n.args[0], ast.Constant) \
                and n.args[0].value == "ALERT_JOB_FAILURE_WINDOW_HOURS" \
                and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, int):
            env_val = n.args[1].value
    if env_val is None:
        bad.append("缺 _i(...ALERT_JOB_FAILURE_WINDOW_HOURS, N) 的 env fallback")
    elif env_val > MAX_W:
        bad.append(f"env fallback {env_val}h > {MAX_W}h")
    else:
        obs.append(f"env fallback {env_val}h")

    # 3) 进程实际生效值（若 env 显式覆盖，也不得 > MAX_W）
    try:
        from app.ops.alerting import alert_config_from_env  # noqa: PLC0415
        live = alert_config_from_env().job_failure_window_hours
        if int(live) > MAX_W:
            bad.append(f"运行态生效 {live}h > {MAX_W}h（env 覆盖了默认值）")
        else:
            obs.append(f"运行态 {live}h")
    except Exception as e:  # noqa: BLE001
        obs.append(f"运行态读取跳过 {type(e).__name__}")

    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261218-01")


def _c_alert_deploy_window(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261221-01：部署窗口降级的 deploy_caused 必须套 4h 窗口且按条去重。

    2026-12-21 实证：告警称「近 4h 有 42 条 cron 失败落在部署窗口」，但
    近 4h 真实失败=0。根因两处：(1) deploy_caused 的 count SQL 没套 win 窗口，
    却与套了 win 的主查询共用「近 {win}h」文案；(2) 对 41 个历史部署宽窗
    [ts-10min,ts+45min] 各自 count 再相加，窗口重叠把同一条失败重复计入
    （实测报 42、去重仅 18，且全在 12-15~12-17）。修法必须同时满足：近 4h
    窗口谓词 + count(DISTINCT ctid) 去重。AST 判 _check_job_failures 源码，
    防改回旧口径后「近 4h N 条」再次误导（口径造假比漏报更危险）。
    """
    import ast  # noqa: PLC0415

    label = "部署窗口失败计数套 win 窗口且按条去重（不虚报近4h）"
    p = Path(__file__).resolve().parents[2] / "app" / "ops" / "alerting.py"
    bad, obs = [], []
    try:
        src = p.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "_check_job_failures"), None)
    if fn is None:
        return False, label, "缺 _check_job_failures", "无法判定"
    seg = ast.get_source_segment(src, fn) or ""
    # SQL 里必须出现 4h 窗口谓词与 DISTINCT 去重
    if "make_interval(hours => :win)" not in seg:
        bad.append("deploy_caused 未套 win 窗口（历史失败会被说成近 4h）")
    else:
        obs.append("win 窗口已套")
    if "count(DISTINCT ctid)" not in seg:
        bad.append("未用 count(DISTINCT ctid) 去重（重叠部署窗口重复计数）")
    else:
        obs.append("DISTINCT ctid 去重")
    # 旧的反模式：for 循环里对单个 dlo/dhi 做 count 相加
    if "deploy_caused +=" in seg:
        bad.append("仍有 deploy_caused += 逐窗口累加（旧重复计数口径）")
    else:
        obs.append("无逐窗口累加")

    # 实证：近 4h 部署窗口内失败计数应等于去重值（<=4h 总失败），不虚报
    try:
        n_recent = int(c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE started_at >= now() - interval '4 hours'
              AND status IN ('failed','aborted')
              AND coalesce(message,'') NOT LIKE '%[reaped:%'
              AND task_id <> 'cron_invariant_guard'
        """) or 0)
        obs.append(f"近4h真实失败 {n_recent}")
    except Exception as e:  # noqa: BLE001
        obs.append(f"库内核查跳过 {type(e).__name__}")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261221-01")


def _c_jobhb_status_source(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-20：心跳频率/阈值以 ops.scheduled_task 为单一真相。

    迁移 073 把 backtest_weekly 的 expected_gap_days 改成 14，代码
    scheduler_jobs._GAP_WEEKLY 仍是 9；若巡检继续用代码值，合法周频空档
    会被固定 9 天阈值误判成停摆（11-10 15:00 两条 jobhb 误报）。
    """
    import ast  # noqa: PLC0415

    label = "作业心跳以 DB 字典 cron/阈值为准且尊重 status_source"
    p = Path(__file__).resolve().parents[2] / "app" / "ops" / "alerting.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "_check_job_heartbeat"), None)
    if fn is None:
        bad.append("_check_job_heartbeat 不存在")
    else:
        consts = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant)
                  and isinstance(n.value, str)]
        if not any("expected_gap_days" in s and "scheduled_task" in s for s in consts):
            bad.append("SQL 未从 ops.scheduled_task 读取 expected_gap_days")
        else:
            obs.append("阈值取自 DB 字典")
        vc = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Name)
              and n.func.id == "job_heartbeat_verdict"]
        if not vc or not any(any(
                kw.arg == "expected_gap_days" and isinstance(kw.value, ast.Name)
                and kw.value.id == "gap" for kw in n.keywords) for n in vc):
            bad.append("verdict 仍用代码硬编码阈值")
        else:
            obs.append("verdict 用 DB gap")
        if not any(isinstance(n, ast.Continue) for n in ast.walk(fn)):
            bad.append("缺 no_heartbeat（gap IS NULL）跳过分支")
        else:
            obs.append("非流水作业跳过心跳")
    try:
        rows = c.rows("""
            SELECT (SELECT expected_gap_days FROM ops.scheduled_task
                     WHERE task_id='backtest_weekly'),
                   (SELECT count(*) FROM ops.scheduled_task
                     WHERE task_id IN ('lstm_weekly_retrain',
                                       'transmission_weekly_recalc','backtest_weekly')
                       AND schedule IS NOT NULL),
                   (SELECT count(*) FROM ops.scheduled_task
                     WHERE meta->>'status_source' IS NOT NULL
                       AND expected_gap_days IS NULL)
        """)
        gap, n_cron, n_no_hb = (int(x or 0) for x in rows[0])
        if gap != 14:
            bad.append(f"backtest_weekly 字典阈值 {gap} ≠ 14（DB 非单一真相）")
        else:
            obs.append("DB 阈值=14")
        if n_cron < 3:
            bad.append(f"仅 {n_cron}/3 条周频作业有 cron")
        # backtest_weekly 按迁移 073 设计「保留心跳」，不能要求 status_source 与
        # gap 互斥；这里只确认 -13 的 no_heartbeat 声明作业仍然存在。
        if n_no_hb < 1:
            bad.append("CL-20261110-13 的 no_heartbeat 声明作业已消失")
        else:
            obs.append(f"no_heartbeat 声明 {n_no_hb} 条")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-20")


def _c_git_sync_env_guard(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-20：一致性检查必须先判宿主环境。

    qhyc-api 容器内无 git/docker，误跑会抛 Errno 2 并推「一致性检查失败」
    假告警；宿主 09:00 crontab 本身 success。环境不适用 ≠ 仓库漂移。
    """
    import ast  # noqa: PLC0415

    label = "一致性检查有宿主环境自检，容器内误跑不推假告警"
    p = Path(__file__).resolve().parents[2] / "scripts" / "check_git_prod_sync.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    main = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                 and n.name == "main"), None)
    envfn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_host_env_precheck"), None)
    if envfn is None or not any(
            isinstance(n, ast.Constant) and isinstance(n.value, str)
            and "/.dockerenv" in n.value for n in ast.walk(envfn)):
        bad.append("环境自检未判断 /.dockerenv")
    else:
        obs.append("容器判据存在")
    if main is None:
        bad.append("main 不存在")
    else:
        if not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == "_host_env_precheck" for n in ast.walk(main)):
            bad.append("main 未调用环境自检")
        else:
            obs.append("main 真接线")
        skip_ok = False
        for n in ast.walk(main):
            if not isinstance(n, ast.If):
                continue
            body_calls = [y.func.id for x in n.body for y in ast.walk(x)
                          if isinstance(y, ast.Call) and isinstance(y.func, ast.Name)]
            has_ret0 = any(isinstance(y, ast.Return)
                           and isinstance(y.value, ast.Constant)
                           and y.value.value == 0
                           for x in n.body for y in ast.walk(x))
            if has_ret0 and "_alert" not in body_calls:
                skip_ok = True
                break
        if not skip_ok:
            bad.append("容器 SKIP 分支仍会推告警或不存在")
        else:
            obs.append("SKIP 分支不推告警")
    try:
        n = int(c.rows("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE task_id='cron_git_sync_check'
              AND started_at >= now() - interval '24 hours'
              AND status <> 'success'
              AND (message ILIKE '%无法 fetch%' OR message ILIKE '%Errno 2%')
        """)[0][0])
        if n:
            bad.append(f"近 24h 仍有 {n} 条 Errno 2 假告警流水")
        else:
            obs.append("近24h 无 Errno2 失败")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-20/22")


def _c_deploy_mark_head(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-11：部署标记写入逻辑必须在满额时仍保留新首行。

    2026-12-09 实证：`.deployed_sha` 满 41 行时，旧版
    `{ printf 新首行; cat 全部旧行 } | tail -n 41` 会丢掉新首行（新1+旧41=42，
    tail-41 取后 41 行恰好留下旧首行），C5 永远漂移。修复=先把旧内容裁到 40 行
    再 prepend 新首行。本守卫静态钉死正确写法，行为层由 check_git_prod_sync C5 覆盖。
    """
    label = "部署标记满额时仍写新首行（head -n 40 prepend，非 tail-41）"
    p = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "publish.py"
    src = p.read_text(encoding="utf-8", errors="ignore") if p.is_file() else ""
    bad: list[str] = []
    if "head -n 40 {DEPLOY_MARK}" not in src:
        bad.append("publish.py 未用 head -n 40 裁剪旧标记（满额时会丢新首行）")
    if "| tail -n 41 > {DEPLOY_MARK}.tmp" in src:
        bad.append("publish.py 仍用旧的 tail-41 写法（CL-20261209-11 已证伪）")
    # 用不含转义的锚点：写入命令必须同时含 {head}（新首行）与 printf，
    # 避免 f-string 里 \\n 的反斜杠层级在守卫/源码两处写法不一致造成假 FAIL。
    write_line = next((ln for ln in src.splitlines() if "{head}" in ln and "printf" in ln), "")
    if not write_line:
        bad.append("publish.py 未把 {head} 用 printf 写在新首行")
    obs = (f"head40={'head -n 40 {DEPLOY_MARK}' in src} "
           f"old_tail41={'| tail -n 41 > {DEPLOY_MARK}.tmp' in src} "
           f"write_line={bool(write_line)}")
    return not bad, label, obs, "" if not bad else "；".join(bad)


def _c_v5x_brief_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-21：收盘链必须真接线状态简报，且去重/静默/持仓复用都真实。

    防「简报写了但从没被调用」与「去重失效每根 K 线刷屏」两种复发形态。
    """
    import ast  # noqa: PLC0415

    label = "收盘链后真接线 V5X 状态简报（去重/静默/持仓复用）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        sch = ast.parse((root / "app" / "scheduler.py").read_text(
            encoding="utf-8", errors="ignore"))
        job = next((n for n in ast.walk(sch) if isinstance(n, ast.FunctionDef)
                    and n.name == "_v5x_close_scan_job"), None)
        if job is None or not any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "push_close_brief" for n in ast.walk(job)):
            bad.append("_v5x_close_scan_job 未真实调用 push_close_brief")
        else:
            obs.append("收盘链真接线")
        bp = root / "app" / "strategies" / "v5x" / "brief.py"
        br = ast.parse(bp.read_text(encoding="utf-8", errors="ignore"))
        br_calls = {n.func.id for n in ast.walk(br)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        for need in ("send_notify", "theoretical_positions",
                     "is_hourly_collection_allowed"):
            if need not in br_calls:
                bad.append(f"brief.py 缺真实调用 {need}")
        if all(x in br_calls for x in ("send_notify", "theoretical_positions",
                                       "is_hourly_collection_allowed")):
            obs.append("推送/重放/时段门齐全")
        consts = [n.value for n in ast.walk(br) if isinstance(n, ast.Constant)
                  and isinstance(n.value, str)]
        if not any("ops.notify_dedup" in s for s in consts) or not any(
                "ON CONFLICT" in s for s in consts):
            bad.append("brief.py 缺持久化去重 SQL")
        else:
            obs.append("去重 SQL 存在")
        if not any(isinstance(n, ast.Raise) for n in ast.walk(br)):
            bad.append("推送失败未外抛（会被记成 success）")
        else:
            obs.append("失败外抛")
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    try:
        tbl = c.rows("SELECT to_regclass('ops.notify_dedup')")[0][0]
        if not tbl:
            bad.append("ops.notify_dedup 未建")
        else:
            n = int(c.rows("""
                SELECT count(*) FROM ops.notify_dedup
                WHERE kind='v5x_brief' AND sent_at >= now() - interval '24 hours'
            """)[0][0])
            if n > 12:
                bad.append(f"近 24h 简报 {n} 条 > 收盘标签上限（去重失效）")
            else:
                obs.append(f"近24h 简报 {n} 条")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-21")


def _c_v5x_hourlybrief_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261111-01 / CL-20261212-07：每小时状态简报必须真接线（函数 + scheduler + DB 行）。

    防「函数写了但从没被调度」「scheduler 没注册作业」「DB 字典缺行导致 resync 不认」三类复发。
    CL-20261212-07 起 V5X 下线：DB 行必须仍存在（保可恢复性），但 enabled=f
    为合法的物理下线态，不判失败；「S2主/V5X停」由 STRATEGY-PRIMARY-PUSH-S2 独立钉死。
    """
    import ast  # noqa: PLC0415

    label = "每小时状态简报真接线（函数/scheduler/DB 行齐全）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        sch = ast.parse((root / "app" / "scheduler.py").read_text(
            encoding="utf-8", errors="ignore"))
        job = next((n for n in ast.walk(sch) if isinstance(n, ast.FunctionDef)
                    and n.name == "_v5x_hourly_brief_job"), None)
        if job is None or not any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "push_periodic_brief" for n in ast.walk(job)):
            bad.append("_v5x_hourly_brief_job 未真实调用 push_periodic_brief")
        else:
            obs.append("scheduler 真接线")
        def _addjob_has_id(node):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add_job"):
                return False
            for a in node.args:
                if isinstance(a, ast.Constant) and a.value == "v5x_hourly_brief":
                    return True
            for kw in node.keywords:
                if kw.arg == "id" and isinstance(kw.value, ast.Constant) \
                        and kw.value.value == "v5x_hourly_brief":
                    return True
            return False
        if not any(_addjob_has_id(n) for n in ast.walk(sch)):
            bad.append("sched.add_job 未注册 id=v5x_hourly_brief")
        else:
            obs.append("作业已注册")
        bp = root / "app" / "strategies" / "v5x" / "brief.py"
        br = ast.parse(bp.read_text(encoding="utf-8", errors="ignore"))
        br_defs = {n.name for n in ast.walk(br) if isinstance(n, ast.FunctionDef)}
        if "push_periodic_brief" not in br_defs:
            bad.append("brief.py 未定义 push_periodic_brief")
        else:
            obs.append("brief.py 已定义")
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    try:
        row = c.rows("SELECT enabled FROM ops.scheduled_task "
                     "WHERE task_id='v5x_hourly_brief'")
        if not row:
            bad.append("ops.scheduled_task 无 v5x_hourly_brief 行")
        elif not row[0][0]:
            # CL-20261212-07：用户授权 V5X 下线、S2 接管唯一推送源后，
            # 字典行 enabled=f 是**正确的物理下线状态**（scheduler_resync
            # 据此移除作业），不再判失败。原始守卫意图「DB 行必须存在」
            # 仍保留（缺行 = 破坏 V5X 可恢复性，仍 FAIL）。S2主/V5X停的
            # 完整状态由 STRATEGY-PRIMARY-PUSH-S2 独立钉死，二者组合闭环。
            obs.append("DB 行存在 disabled(V5X已下线)")
        else:
            obs.append("DB 行存在且 enabled")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261111-01")


def _c_compress_effective(c: Ctx) -> tuple[bool, str, str, str]:
    """压缩必须「真发生」，而不是「脚本接线」（CL-20261111-14）。

    原 ``OPS-COMPRESS-LOG-PATH`` 只验日志路径 / ON_ERROR_STOP / 失败冒泡 /
    cron 字典，作业每天记 success 却可能一个 chunk 都没压：2026-11-12 审计
    实测这 6 张 bar hypertable 合计 5.4 GB 长期裸奔，而压缩作业其实天天在跑
    （它只压 minute_bar + bar_5m）。「接线齐全」与「效果发生」是两件事。

    判据锁四层「现在的行为」，任何一层退化都 FAIL：
      ① 6 表 ``compression_enabled=t``（结构）
      ② 6 表都有 ``policy_compression``（策略）
      ③ ``compress_existing_chunks.sql`` 覆盖 6 表（存量通道）
      ④ 各表确实存在 ``is_compressed`` 的 chunk（**效果，而非意图**）
    第 ④ 条专治「表建了没人压」；存量分批压缩由 03:30 cron 承担，故只要求
    「已压过」，不要求「全部压完」，避免开 CL 后长期假红。
    """
    label = "6 张 bar hypertable 压缩真生效（配置/策略/存量通道/已压 chunk）"
    bad, obs = [], []
    try:
        rows = c.rows("""
            SELECT hypertable_schema, hypertable_name, compression_enabled::text
            FROM timescaledb_information.hypertables
        """)
        enabled = {(r[0], r[1]): str(r[2]).lower() in ("true", "t") for r in rows}
        miss_cfg = [f"{s}.{t}" for s, t in _COMPRESS_TARGETS
                    if not enabled.get((s, t))]
        if miss_cfg:
            bad.append("未开启压缩: " + ",".join(miss_cfg))
        else:
            obs.append("6 表 compression_enabled=t")

        jobs = c.rows("""
            SELECT hypertable_name FROM timescaledb_information.jobs
            WHERE proc_name='policy_compression'
        """)
        jobnames = {r[0] for r in jobs}
        miss_pol = [f"{s}.{t}" for s, t in _COMPRESS_TARGETS if t not in jobnames]
        if miss_pol:
            bad.append("缺压缩策略: " + ",".join(miss_pol))
        else:
            obs.append("6 表均有压缩策略")

        sql_path = (Path(__file__).resolve().parents[2] / "scripts" / "db"
                    / "compress_existing_chunks.sql")
        sql_text = sql_path.read_text(encoding="utf-8", errors="ignore")
        miss_sql = [f"{s}.{t}" for s, t in _COMPRESS_TARGETS
                    if f"'{s}.{t}'" not in sql_text]
        if miss_sql:
            bad.append("存量压缩 SQL 漏目标: " + ",".join(miss_sql))
        else:
            obs.append("存量 SQL 覆盖 6 表")

        csv = ",".join(t for _, t in _COMPRESS_TARGETS)
        eff = c.rows("""
            SELECT hypertable_schema, hypertable_name,
                   count(*) FILTER (WHERE is_compressed) AS n_comp
            FROM timescaledb_information.chunks
            WHERE hypertable_name = ANY(string_to_array(:csv, ','))
            GROUP BY 1,2
        """, csv=csv)
        comp_map = {(r[0], r[1]): int(r[2]) for r in eff}
        no_eff = [f"{s}.{t}" for s, t in _COMPRESS_TARGETS
                  if comp_map.get((s, t), 0) == 0]
        if no_eff:
            bad.append("尚无已压缩 chunk: " + ",".join(no_eff))
        else:
            obs.append("6 表均已有压缩 chunk")
    except Exception as exc:  # noqa: BLE001
        return False, label, f"检查失败 {type(exc).__name__}", str(exc)[:200]
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_v5x_brake_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """V5X 必须**真消费**组合级回撤熔断（CL-20261111-13 / A 接线）。

    背景：熔断模块 ``app/risk/portfolio_brake.py`` 早已齐备、开关
    ``portfolio_brake_enabled=t``、代码审查也过关，但唯一生产消费点
    ``scheduler._apply_portfolio_brake`` 位于 ``_fusion_scan_job`` 里
    ``fusion_v34`` 关闭时的 early return 之后 —— 推送源唯一化为 V5X 后
    **永不可达**，投产链路从未被保护。典型「什么都写了，就是没人读」。

    本断言用 AST 锁四层「现在的行为」，防止再次退化成死代码：
      ① risk 层有 ``brake_state_for_session`` 入口
      ② live.py 有独立消费点且真调用该入口
      ③ 消费点在 ``run_v5x_scan`` 里 ``_persist`` **之前**被调用（落库后再缩放无效）
      ④ 消费点有 fail-open 异常兜底，且 ``format_message`` 收到 ``brake_note``
    """
    import ast  # noqa: PLC0415

    label = "V5X 组合熔断真接线（独立消费点 + 落库前 + fail-open + 文案可见）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        risk = ast.parse((root / "app" / "risk" / "portfolio_brake.py").read_text(
            encoding="utf-8", errors="ignore"))
        if not any(isinstance(n, ast.FunctionDef)
                   and n.name == "brake_state_for_session" for n in ast.walk(risk)):
            bad.append("risk 层缺 brake_state_for_session 入口")
        else:
            obs.append("risk 层入口存在")

        tree = ast.parse((root / "app" / "strategies" / "v5x" / "live.py").read_text(
            encoding="utf-8", errors="ignore"))
        fn = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                   and n.name == "_apply_v5x_portfolio_brake"), None)
        if fn is None:
            bad.append("live.py 缺 _apply_v5x_portfolio_brake 消费点")
        else:
            calls = {x.func.id for x in ast.walk(fn)
                     if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
            if "brake_state_for_session" not in calls:
                bad.append("消费点未真调用 brake_state_for_session")
            else:
                obs.append("消费点真调用 risk 层")
            if not any(isinstance(x, ast.ExceptHandler) for x in ast.walk(fn)):
                bad.append("消费点缺 fail-open 异常兜底（可能误杀信号链）")
            else:
                obs.append("fail-open 兜底")

        run = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                    and n.name == "run_v5x_scan"), None)
        if run is None:
            bad.append("run_v5x_scan 不存在")
        else:
            brake_ln = [x.lineno for x in ast.walk(run)
                        if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                        and x.func.id == "_apply_v5x_portfolio_brake"]
            persist_ln = [x.lineno for x in ast.walk(run)
                          if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                          and x.func.id == "_persist"]
            if not brake_ln:
                bad.append("run_v5x_scan 未调用熔断消费点")
            elif persist_ln and brake_ln[0] > min(persist_ln):
                bad.append("熔断在 _persist 之后（落库后再缩放无效）")
            else:
                obs.append("熔断在落库前生效")
            fm = [x for x in ast.walk(run)
                  if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                  and x.func.id == "format_message"]
            if not fm or not any(k.arg == "brake_note" for k in fm[0].keywords):
                bad.append("format_message 未传 brake_note（用户看不到熔断）")
            else:
                obs.append("文案带熔断警示")

        row = c.rows("""
            SELECT (SELECT enabled::text FROM cfg_feature_switch
                    WHERE switch_key='portfolio_brake_enabled'),
                   (SELECT count(*) FROM portfolio_equity)
        """)
        if row:
            obs.append(f"开关={row[0][0]} 权益样本={int(row[0][1])} 行"
                       "（门槛 20 交易日）")
    except Exception as exc:  # noqa: BLE001
        return False, label, f"检查失败 {type(exc).__name__}", str(exc)[:200]
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_job_failure_loud(c: Ctx) -> tuple[bool, str, str, str]:
    """cron 作业真实失败必须被**集中**汇总进告警 digest（B-1）。

    用 AST 锁「现在的行为」而不是查历史流水：``check_all`` 必须真的调用
    ``_check_job_failures``，且该函数的 SQL 必须同时覆盖 failed/aborted、
    排除 reaped 自愈与守卫自身。防止重演「表建好了没人读」——
    2026-11-12 实测近 3 天 19 条 failed 全静默，正是因为没有任何调用点。
    """
    import ast  # noqa: PLC0415

    label = "cron 作业失败集中汇总进告警 digest（真接线 + 噪声排除）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        code = (root / "app" / "ops" / "alerting.py").read_text(
            encoding="utf-8", errors="ignore")
        tree = ast.parse(code)
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef)
                   and n.name == "_check_job_failures"), None)
        if fn is None:
            bad.append("alerting.py 缺 _check_job_failures")
        else:
            seg = ast.get_source_segment(code, fn) or ""
            for token in ("ops.scheduled_task_run", "'failed'", "'aborted'",
                          "[reaped:", "cron_invariant_guard",
                          "ops.invariant_run"):
                if token not in seg:
                    bad.append(f"失败汇总缺关键判据 {token}")
            if not any(isinstance(x, ast.ExceptHandler) for x in ast.walk(fn)):
                bad.append("失败汇总查询异常时不告警（会静默）")
            else:
                obs.append("查询失败不静默")
        ca = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "check_all"), None)
        if ca is None:
            bad.append("check_all 不存在")
        else:
            calls = {x.func.id for x in ast.walk(ca)
                     if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
            if "_check_job_failures" not in calls:
                bad.append("check_all 未调用失败汇总（等于没接线）")
            else:
                obs.append("check_all 真调用")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"AST 检查失败 {type(exc).__name__}: {str(exc)[:100]}")
    try:
        n = c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE started_at >= now() - interval '24 hours'
              AND status IN ('failed','aborted')
              AND coalesce(message,'') NOT LIKE '%[reaped:%'
              AND task_id <> 'cron_invariant_guard'
        """)
        obs.append(f"近24h真实失败 {int(n or 0)} 条")
    except Exception as exc:  # noqa: BLE001
        obs.append(f"流水统计不可用({type(exc).__name__})")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_guard_self_liveness(c: Ctx) -> tuple[bool, str, str, str]:
    """「监控的监控」：守卫自身存活性必须有独立检查者（B-2）。

    ``cron_invariant_guard`` 每日 09:10 跑，但过去没有任何东西检查它是否真的
    跑了。它一停，95+ 条断言集体静默而下游仍全绿。这里锁两层：
      ① 静态真接线：``alerting.check_all`` 调用 ``_check_guard_liveness``，
         且该函数查的是 ``ops.invariant_check``（不是拿别的表凑数）；
      ② 当前状态：DB 字典 enabled、最近一轮记录 <30h、覆盖 >=50 条断言。
    注意检查者必须位于**不同的触发链**（ops_alert_check 每 10/30 分钟由
    APScheduler 跑，与 09:10 crontab 守卫解耦），否则守卫停了检查者也停。
    """
    import ast  # noqa: PLC0415

    label = "守卫自身存活性被独立检查（字典/记录新鲜度/覆盖条数）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        code = (root / "app" / "ops" / "alerting.py").read_text(
            encoding="utf-8", errors="ignore")
        tree = ast.parse(code)
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef)
                   and n.name == "_check_guard_liveness"), None)
        if fn is None:
            bad.append("alerting.py 缺 _check_guard_liveness")
        else:
            seg = ast.get_source_segment(code, fn) or ""
            if "ops.invariant_check" not in seg:
                bad.append("存活性检查未读 ops.invariant_check")
            if "cron_invariant_guard" not in seg:
                bad.append("存活性检查未校验字典开关")
            obs.append("存活性函数真读记录表")
        ca = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "check_all"), None)
        if ca is not None:
            calls = {x.func.id for x in ast.walk(ca)
                     if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
            if "_check_guard_liveness" not in calls:
                bad.append("check_all 未调用存活性检查（等于没接线）")
            else:
                obs.append("独立触发链真调用")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"AST 检查失败 {type(exc).__name__}: {str(exc)[:100]}")
    try:
        enabled = c.scalar("SELECT enabled::text FROM ops.scheduled_task "
                           "WHERE task_id='cron_invariant_guard'")
        row = c.rows("""
            SELECT r.run_id, r.finished_at, r.n_total,
                   (SELECT count(*) FROM ops.invariant_check i
                    WHERE i.run_id = r.run_id) AS n_rows
            FROM ops.invariant_run r
            ORDER BY r.finished_at DESC LIMIT 1
        """)
        expected = c.scalar("""
            SELECT CASE
              WHEN (now() AT TIME ZONE 'Asia/Shanghai')::time >= time '11:10'
              THEN ((now() AT TIME ZONE 'Asia/Shanghai')::date + time '09:10')
                   AT TIME ZONE 'Asia/Shanghai'
              ELSE ((now() AT TIME ZONE 'Asia/Shanghai')::date - 1 + time '09:10')
                   AT TIME ZONE 'Asia/Shanghai'
            END
        """)
        obs.append(f"字典enabled={enabled} 完成轮={row[0][0] if row else 'none'}")
        if enabled != "true":
            bad.append("cron_invariant_guard 字典未启用")
        if not row:
            bad.append("ops.invariant_run 无完成标记（守卫未跑完）")
        else:
            _rid, finished, n_total, n_rows = row[0]
            if int(n_total or 0) != int(n_rows or 0):
                bad.append(f"最近轮标记 {n_total} 条/流水 {n_rows} 条（半途崩溃）")
            if finished is None or (expected is not None and finished < expected):
                bad.append("最近完成轮早于期望 09:10 轮次")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"存活性状态查询失败 {type(exc).__name__}: {str(exc)[:100]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_v5x_brake_close_safe(c: Ctx) -> tuple[bool, str, str, str]:
    """组合熔断不得误伤 CLOSE 平仓手数（CL-20261112-06 P0-2，行为级）。

    直接 import 纯函数跑一次 scalar=0，比「源码里有没有 if」更可信；
    同时锁消费点真调用、CLOSE 文案真展示手数（否则用户看不出被清零）。
    """
    from types import SimpleNamespace  # noqa: PLC0415

    label = "组合熔断 scalar=0 时平仓手数保持不变（行为探针 + 真接线）"
    bad, obs = [], []
    try:
        from app.strategies.v5x.live import scale_signal_lots

        sigs = [SimpleNamespace(action="OPEN", lots=2.0),
                SimpleNamespace(action="ADD", lots=2.0),
                SimpleNamespace(action="CLOSE", lots=2.0)]
        n_scaled, n_exempt = scale_signal_lots(sigs, 0.0)
        if (n_scaled, n_exempt) != (2, 1):
            bad.append(f"缩放计数异常 scaled={n_scaled} exempt={n_exempt}")
        if sigs[2].lots != 2.0:
            bad.append("scalar=0 把 CLOSE 平仓手数清零（清仓观望时禁止离场）")
        else:
            obs.append("scalar=0 CLOSE lots 2.0 保持")
        if sigs[0].lots != 0.0 or sigs[1].lots != 0.0:
            bad.append("scalar=0 未把开仓/加仓手数清零")
        else:
            obs.append("OPEN/ADD lots 归零")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"熔断行为探针失败 {type(exc).__name__}: {str(exc)[:140]}")
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "strategies"
               / "v5x" / "live.py").read_text(encoding="utf-8", errors="ignore")
        if "scale_signal_lots(sigs" not in src:
            bad.append("消费点未调用纯函数（函数写好了没人用）")
        else:
            obs.append("消费点真调用")
        if "平仓手数" not in src:
            bad.append("CLOSE 文案不展示手数，用户看不出异常")
        else:
            obs.append("CLOSE 文案展示手数")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"静态接线检查失败 {type(exc).__name__}: {str(exc)[:100]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_guard_run_complete(c: Ctx) -> tuple[bool, str, str, str]:
    """守卫轮次必须「跑完」而不只是「写过几条」（CL-20261112-06 P1）。

    ops.invariant_check 是逐条流水；写入 60 条后崩溃看起来也像跑过。
    ops.invariant_run 的完整标记 + n_total 与流水条数一致，才是完成判据。
    再叠加「最近一个应完成的 09:10 轮次」闸门，堵住「今天根本没跑但昨天
    记录在 30h 窗口内」的旧漏洞。
    """
    label = "守卫最近一轮完整且有完成标记（轮次/条数/期望 09:10）"
    bad, obs = [], []
    try:
        code = guard_source()
        if "INSERT INTO ops.invariant_run" not in code:
            bad.append("守卫 --record 未写完成标记（等于没接线）")
        else:
            obs.append("--record 真写完成标记")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"源码检查失败 {type(exc).__name__}: {str(exc)[:100]}")
    try:
        rows = c.rows("""
            SELECT r.run_id, r.finished_at, r.n_total,
                   (SELECT count(*) FROM ops.invariant_check i
                    WHERE i.run_id = r.run_id) AS n_rows
            FROM ops.invariant_run r
            ORDER BY r.finished_at DESC LIMIT 1
        """)
        if not rows:
            bad.append("ops.invariant_run 无任何完成标记")
        else:
            rid, finished, n_total, n_rows = rows[0]
            obs.append(f"最近完成轮 {rid} n_total={n_total} 流水={n_rows}")
            if int(n_total or 0) != int(n_rows or 0):
                bad.append(f"完成轮 {rid} 标记 {n_total} 条但流水仅 {n_rows} 条（半途崩溃）")
            expected = c.scalar("""
                SELECT CASE
                  WHEN (now() AT TIME ZONE 'Asia/Shanghai')::time >= time '11:10'
                  THEN ((now() AT TIME ZONE 'Asia/Shanghai')::date + time '09:10')
                       AT TIME ZONE 'Asia/Shanghai'
                  ELSE ((now() AT TIME ZONE 'Asia/Shanghai')::date - 1 + time '09:10')
                       AT TIME ZONE 'Asia/Shanghai'
                END
            """)
            if finished is None or (expected is not None and finished < expected):
                bad.append(f"最近完成轮 {finished} 早于期望 09:10 轮次 {expected}")
            else:
                obs.append("已完成最近一个 09:10 轮次")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"完成标记查询失败 {type(exc).__name__}: {str(exc)[:140]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_pgdata_bind_mount(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-09：PGDATA bind mount 必须真实生效且 fstab 持久化。

    宿主 ops_monitor.py 每 10 分钟探测 findmnt/fstab 并写 /app/runtime/
    pgdata_mount_health.json（容器无法直接 findmnt 宿主挂载命名空间）。
    若 bind 失效，88G 数据库会静默回落根盘并数小时内再次写满系统盘。
    """
    label = "PGDATA 宿主 bind mount 生效且已 fstab 持久化"
    p = Path("/app/runtime/pgdata_mount_health.json")
    if not p.exists():
        return False, label, "无健康快照", "缺 /app/runtime/pgdata_mount_health.json（ops_monitor 未接线）"
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, label, "快照不可解析", f"健康快照解析失败 {type(exc).__name__}"
    bad, obs = [], []
    obs.append(f"source={st.get('pgdata_source') or '未知'} fstab={st.get('fstab_bind_ok')}")
    if st.get("pgdata_source") != "/dev/vdb[/qhyc_pgdata]":
        bad.append(f"pgdata 挂载源 {st.get('pgdata_source')!r} ≠ /dev/vdb[/qhyc_pgdata]")
    if not st.get("pgdata_mount_ok"):
        bad.append("ops_monitor 判定 pgdata bind mount 异常")
    if not st.get("fstab_bind_ok"):
        bad.append("fstab 缺 bind 持久化行（重启即回落根盘）")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_data_disk_safe(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-09：数据库所在 /data 卷水位受控且宿主监控新鲜。"""
    label = "/data 卷水位受控且宿主监控新鲜"
    p = Path("/app/runtime/pgdata_mount_health.json")
    if not p.exists():
        return False, label, "无健康快照", "缺 /app/runtime/pgdata_mount_health.json"
    try:
        import datetime as dt  # noqa: PLC0415
        st = json.loads(p.read_text(encoding="utf-8"))
        at = dt.datetime.fromisoformat(str(st.get("updated_at") or ""))
        age_h = (dt.datetime.now(dt.timezone.utc) - at).total_seconds() / 3600
    except Exception as exc:  # noqa: BLE001
        return False, label, "快照不可解析", f"健康快照解析失败 {type(exc).__name__}"
    bad, obs = [], []
    d_pct = st.get("data_disk_pct")
    d_free = st.get("data_disk_free_gb")
    obs.append(f"/data={d_pct}% free={d_free}G age={age_h:.1f}h")
    if age_h > 2:
        bad.append(f"宿主监控快照已 {age_h:.1f}h 未刷新（>2h，监控可能停摆）")
    if d_pct is None or d_free is None:
        bad.append("缺 /data 水位指标")
    else:
        if float(d_pct) >= 93.0:
            bad.append(f"/data 已用 {d_pct}% 达严重线 93%")
        if float(d_free) < 20.0:
            bad.append(f"/data 可用 {d_free}G 低于安全线 20G")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_backup_capacity_safe(c: Ctx) -> tuple[bool, str, str, str]:
    """备份不得把系统盘撑爆，且状态必须可见（CL-20261112-06 P1）。

    宿主 weekly_pgdump.sh 写 /app/runtime/backup_health.json（容器内可见的
    bind mount）；守卫读它判定「此刻」的总量/可用空间/异地状态。

    CL-20261112-08：云端改为中转站（历史副本下沉到本机 Windows），云端 0 份
    是常态。因此「0 份」不再自动 FAIL，但必须以**异地副本有效**为条件——
    即 backup_health.json 里 remote_configured=true（= 本机回写的
    backup_offsite.json 新鲜、份数≥1、已 sha256 校验）。异地超期/缺失/未校验
    时 remote_configured=false，本断言立即 FAIL，杜绝「两边都没有备份」的静默。
    """
    import json  # noqa: PLC0415

    label = "周全量备份容量受控、可校验、状态可见（云端中转 + 异地副本对账）"
    bad, obs = [], []
    try:
        src = (Path(__file__).resolve().parents[2] / "scripts" / "ops"
               / "weekly_pgdump.sh").read_text(encoding="utf-8", errors="ignore")
        for token in ("BACKUP_MAX_TOTAL_GB", "pg_restore --list",
                      "backup_health.json", "BACKUP_MIN_FREE_GB",
                      "backup_offsite.json", "OFFSITE_MAX_AGE_DAYS"):
            if token not in src:
                bad.append(f"备份脚本缺关键判据 {token}")
        if "tail -n +8" in src:
            bad.append("仍是固定 retain-7（容量炸弹未拆）")
        else:
            obs.append("动态保留已接线")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"备份脚本检查失败 {type(exc).__name__}: {str(exc)[:120]}")
    p = Path("/app/runtime/backup_health.json")
    if not p.exists():
        bad.append("无备份健康状态文件（脚本未运行或未接线）")
    else:
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
            total = float(st.get("total_gb") or 0)
            free = float(st.get("free_gb") or 0)
            max_total = float(st.get("max_total_gb") or 25)
            min_free = float(st.get("min_free_gb") or 20)
            copies = int(st.get("copies") or 0)
            remote = bool(st.get("remote_configured"))
            relay = bool(st.get("relay_mode"))
            off_cp = int(st.get("offsite_copies") or 0)
            off_age = int(st.get("offsite_age_days") or 999)
            obs.append(f"dump总量={total:.1f}G/{max_total:.0f}G 可用={free:.1f}G"
                       f" 云端={copies}份 异地={off_cp}份/{off_age}天前"
                       f"{'（中转模式）' if relay else ''}")
            if total > max_total:
                bad.append(f"周全量 dump 总量 {total:.1f}G 超上限 {max_total:.0f}G")
            if free < min_free:
                bad.append(f"磁盘可用 {free:.1f}G 低于安全线 {min_free:.0f}G")
            if not st.get("last_restore_list_ok"):
                bad.append("dump 目录未通过 pg_restore --list 校验")
            if copies == 0 and not remote:
                bad.append("云端 0 份且无有效异地副本（本机链路超期/未校验/未回写）→ 备份链断裂")
            elif not remote:
                bad.append("无有效异地副本（backup_offsite.json 缺失/超期/未校验）")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"备份状态不可解析 {type(exc).__name__}: {str(exc)[:120]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_push_guard_r3(c: Ctx) -> tuple[bool, str, str, str]:
    """推送额度必须跨进程/重启，备用通道必须真接线（CL-20261112-06 P1）。

    旧 _DAILY_BUDGET 是进程内 dict：重启归零、只统计 alerting.send_alert，
    而 11-06 事故是多来源共用 pushplus 服务端额度。修法 = DB 原子计数 +
    全来源 send_notify 留痕 + 告警侧读取 fusion.fallback_webhook。
    """
    label = "推送额度 DB 持久化 + 全来源留痕 + 备用通道真接线"
    bad, obs = [], []
    root = Path(__file__).resolve().parents[2]
    try:
        al = (root / "app" / "ops" / "alerting.py").read_text(
            encoding="utf-8", errors="ignore")
        if "ops.alert_push_quota" not in al:
            bad.append("告警配额仍是进程内 dict（重启归零）")
        else:
            obs.append("配额走 DB 原子计数")
        if "fallback_webhook" not in al:
            bad.append("告警未读取备用 webhook（配置也永远不生效）")
        else:
            obs.append("告警备用通道真接线")
        pp = (root / "app" / "notify" / "pushplus.py").read_text(
            encoding="utf-8", errors="ignore")
        if "ops.push_send_ledger" not in pp:
            bad.append("send_notify 未做全来源发送留痕")
        else:
            obs.append("全来源留痕真接线")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"静态接线检查失败 {type(exc).__name__}: {str(exc)[:120]}")
    try:
        for tbl in ("ops.alert_push_quota", "ops.push_send_ledger"):
            if not c.scalar(f"SELECT to_regclass('{tbl}')::text"):
                bad.append(f"缺 {tbl}（migration 078 未执行）")
        n = c.scalar("SELECT count(*) FROM ops.push_send_ledger "
                     "WHERE sent_at > now() - interval '24 hours'")
        obs.append(f"近24h发送留痕 {int(n or 0)} 条")
        cur = c.scalar("SELECT status FROM ops.v_invariant_current "
                       "WHERE check_key='V5X-PUSH-SINGLE-CHANNEL'")
        obs.append(f"备用通道当前状态={cur}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"推送状态查询失败 {type(exc).__name__}: {str(exc)[:120]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_infer_after_map_refresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261113-03：反推推断作业必须排在 main_contract_map 上游刷新**之后**。

    11-13 实证：``daily_futures_refresh``(18:10) 才把当日 50 行写进
    ``main_contract_map``（created_at 18:10:19），而 ``infer_main_contract_daily``
    (17:25) 早 45 分钟跑——脚本取「最近 5 个交易日」时当日行还不存在，日志只会
    处理 11-06/09/10/11/12，于是字典永远停在 T-1，INFER-FRESH / FOLLOW 每交易日
    18:10 后必 FAIL。旧 CL-20261112-11 收口时靠 22:23 手动补跑掩盖，**没有锁住
    这条依赖**，一天之后就回归。

    三段衡量的都是「此刻」，不靠历史窗口衰减：
      1. DB 字典两作业均 enabled，且 infer 的 cron 时刻严格晚于 refresh；
      2. 最近一次 infer **实际运行**的上海本地时刻也晚于 refresh —— 这条专抓
         「字典改了、宿主 crontab 没改」：真正执行推断的是宿主 task_runner，
         只改字典会照样假绿（skill 坑 #2/#9 的同款陷阱）；
      3. 推断脚本仍在，防写入方再次被清理。
    """
    label = "主连反推推断排在上游 main_contract_map 刷新之后"
    bad: list[str] = []
    obs: list[str] = []

    def _hhmm(sched: str) -> "int | None":
        """5 段 cron 的前两段（分 时）→ 当日绝对分钟数。"""
        p = (sched or "").split()
        if len(p) < 2:
            return None
        try:
            return int(p[1]) * 60 + int(p[0])
        except ValueError:
            return None

    mr: "int | None" = None
    try:
        cfg = {r[0]: (r[1], r[2]) for r in c.rows(
            "SELECT task_id, enabled, schedule FROM ops.scheduled_task "
            "WHERE task_id IN ('infer_main_contract_daily','daily_futures_refresh')")}
        inf, ref = cfg.get("infer_main_contract_daily"), cfg.get("daily_futures_refresh")
        if not inf or not ref:
            bad.append("ops.scheduled_task 缺 infer/daily_futures_refresh 字典行")
        else:
            if inf[0] is not True or ref[0] is not True:
                bad.append("推断或上游刷新作业未 enabled")
            mi, mr = _hhmm(inf[1]), _hhmm(ref[1])
            obs.append(f"cron infer={inf[1]} refresh={ref[1]}")
            if mi is None or mr is None:
                bad.append("两作业 schedule 不是 5 段 cron，无法判时序")
            elif mi <= mr:
                bad.append(f"推断 cron 时刻不晚于上游刷新"
                           f"（infer={mi}min / refresh={mr}min）")
            else:
                obs.append(f"字典时序 OK（+{mi - mr}min）")

        # 2) 实际运行时刻（宿主 crontab 才是真执行者）
        last = c.scalar(
            "SELECT (max(started_at) AT TIME ZONE 'Asia/Shanghai') "
            "FROM ops.scheduled_task_run "
            "WHERE task_id='infer_main_contract_daily' AND status='success'")
        if last is None:
            bad.append("流水无 infer_main_contract_daily 成功记录")
        else:
            obs.append(f"最近实跑 {last:%m-%d %H:%M} CST")
            if mr is not None and (last.hour * 60 + last.minute) <= mr:
                bad.append(f"最近一次推断实跑 {last:%H:%M} 仍早于上游刷新 "
                           "→ 宿主 crontab 漏改（只改字典不生效）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询失败 {type(exc).__name__}: {str(exc)[:160]}")

    # 3) 写入方仍在
    root = Path(__file__).resolve().parents[2]
    if not (root / "scripts" / "ops" / "infer_main_contract.py").exists():
        bad.append("scripts/ops/infer_main_contract.py 消失（写入方再次被清理）")
    else:
        obs.append("写入脚本在库")

    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_l0_cross_src_quiet(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-09：改造后不得再新增跨源冲突留痕。

    078 触发器 22:00 上线后捕获 337 行历史留痕，migration 079 把当时的
    ``max(last_seen)`` / ``sum(n_attempts)`` 钉成基线。本断言衡量「此刻」：
    只要冲突表比基线更新/累加，就说明实时链路又去重写了已被其它 src 占据的键。

    同时要求**目标交易日内**有 continuous 采集审计且 guard_failed=false ——
    否则「采集停了」也会让冲突表安静，那是最典型的假绿。

    ★ 2026-11-15（CL-20261115-01）：原用「近 24h」硬窗，周末/长假必然零轮次
    而误报。改按 futures_rule 交易日归属，并保留日历新鲜度硬判据。
    """
    label = "实时采集不再反复重写跨源占位键（CL-20261112-09）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        b = c.rows(
            "SELECT value_ts, value_num FROM ops.l0_guard_baseline "
            "WHERE key='conflict_last_seen'"
        )
        if not b:
            bad.append("缺 ops.l0_guard_baseline 基线（migration 079 未执行）")
            base_ts, base_num = None, None
        else:
            base_ts, base_num = b[0][0], b[0][1]
        cur_ts = c.scalar("SELECT max(last_seen) FROM ops.l0_src_conflict")
        cur_num = c.scalar(
            "SELECT coalesce(sum(n_attempts), 0) FROM ops.l0_src_conflict"
        )
        obs.append(f"基线 last_seen={base_ts} attempts={base_num}")
        obs.append(f"当前 last_seen={cur_ts} attempts={cur_num}")
        if base_ts is not None:
            if cur_ts is not None and cur_ts > base_ts + timedelta(minutes=5):
                bad.append(
                    f"改造后新增跨源冲突留痕（{cur_ts} 晚于基线 {base_ts}）"
                )
            if base_num is not None and int(cur_num or 0) > int(base_num) + 2:
                bad.append(f"n_attempts 仍在累加：{cur_num} > 基线 {base_num}")
        d, cal_note = _l0_session_day(c)
        if cal_note:
            bad.append(cal_note)
        if d is None:
            obs.append("交易日窗口=不可用")
        else:
            win = f"({_L0_SESSION_DAY_SQL}) = :d"
            n_audit = c.scalar(
                "SELECT count(*) FROM ops.l0_ingest_audit "
                f"WHERE chain='continuous' AND {win}", d=d)
            n_failed = c.scalar(
                "SELECT count(*) FROM ops.l0_ingest_audit "
                f"WHERE chain='continuous' AND {win} "
                "  AND extra->>'guard_failed' = 'true'", d=d)
            obs.append(
                f"目标交易日={d} continuous 审计={n_audit} guard_failed={n_failed}")
            if int(n_audit or 0) == 0:
                bad.append(
                    f"交易日 {d} 无 continuous 采集审计：无法排除「采集停了所以没冲突」")
            if int(n_failed or 0) > 0:
                bad.append(f"交易日 {d} 有 {n_failed} 轮跨源占位查询降级（guard_failed=true）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_l0_replay_bounded(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-09：实时窗口必须真的被裁切，且两条采集链都真接了护栏。

    不只看配置里有没有参数 —— 查 ``ops.l0_ingest_audit`` 的实测
    ``max_lookback_bars``，并核对源码里 ``tail_bars`` /
    ``filter_cross_src_occupied`` 是否仍被真实调用（防「表建了没人读」）。
    """
    import os

    label = "实时重放窗口受控且两条采集链真接护栏（CL-20261112-09）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        try:
            limit = int(os.getenv("QHYC_L0_REALTIME_BARS", "120") or 120)
        except ValueError:
            limit = 120
        # 2026-11-15（CL-20261115-01）：周末/长假「近 24h 零轮次」是休市而非
        # 护栏停摆，按交易日归属取窗口；日历未播种超过 10 天则显式报出。
        d, cal_note = _l0_session_day(c)
        if cal_note:
            bad.append(cal_note)
        if d is None:
            mx = n_cand = n_runs = 0
            obs.append("交易日窗口=不可用")
        else:
            r = c.rows(
                "SELECT coalesce(max(max_lookback_bars), 0), "
                "       coalesce(sum(n_candidates), 0), count(*) "
                "FROM ops.l0_ingest_audit "
                f"WHERE chain='continuous' AND ({_L0_SESSION_DAY_SQL}) = :d",
                d=d,
            )
            mx, n_cand, n_runs = (tuple(r[0]) if r else (0, 0, 0))
            obs.append(
                f"目标交易日={d} 最大单品种候选={mx} 候选总数={n_cand} 轮次={n_runs}")
        obs.append(f"配置上限={limit}")
        if int(n_runs or 0) == 0:
            bad.append("目标交易日无 continuous 采集审计（护栏可能从未运行）")
        if int(n_cand or 0) == 0:
            bad.append("目标交易日候选行数恒为 0（采集空转）")
        if int(mx or 0) > limit + 5:
            bad.append(f"实时窗口未被裁切：实测 {mx} 根 > 上限 {limit}+5")

        root = Path(__file__).resolve().parents[2]
        mc = (root / "app" / "ingest" / "minute_collector.py").read_text(
            encoding="utf-8", errors="ignore"
        )
        cc = (root / "app" / "ingest" / "contract_minute_collector.py").read_text(
            encoding="utf-8", errors="ignore"
        )
        if "tail_bars(" not in mc or "filter_cross_src_occupied(" not in mc:
            bad.append("continuous 链路不再真实调用裁切/跨源跳过")
        if "filter_cross_src_occupied(" not in cc:
            bad.append("contract 链路不再真实调用跨源跳过")
        obs.append("两条链路源码真实引用护栏")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/读源码失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_dr_restore_drill(c: Ctx) -> tuple[bool, str, str, str]:
    """灾备可恢复性：备份「成功」不等于「可恢复」，必须有可验证的演练记录。

    ★ 2026-12-15（CL-20261215-08）
    周备份 weekly_pgdump.sh 的校验只有 `pg_restore --list`（TOC 可解析），
    **从未真正恢复过**；pg_dump 连续 4 个周日输出"circular foreign-key
    constraints … may not be able to restore"警告（hypertable/chunk/continuous_agg），
    从未被处理。实测：schema 恢复到空库后 hypertable 数=0、通过父表查不到任何
    K 线；族级恢复 923 万行 → 18.9 万行。
    本守卫消费 scripts/ops/dr_restore_drill.sh 的演练记录：
      * status=ok 且覆盖率 ≥ 99% 且 hypertable 数 > 0 且在 35 天内 → PASS；
      * 有记录但失败 / 覆盖率不足 / 超期 → FAIL（block）；
      * 完全没有记录 → PASS（缺席由 OPS-DR-RESTORE-DRILL-PRESENT 以 warn 提示）。
    """
    try:
        rows = c.rows("""
            SELECT drilled_at, src_rows, restored_rows, coalesce(coverage, 0),
                   hypertables_src, hypertables_dst, status, coalesce(detail, '')
            FROM ops.dr_restore_drill
            ORDER BY drilled_at DESC LIMIT 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "灾备恢复演练通过（可恢复性可验证）", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:150]}"
    if not rows:
        return True, "灾备恢复演练通过（可恢复性可验证）", "尚无演练记录", \
            "由 OPS-DR-RESTORE-DRILL-PRESENT 提示缺席"
    r = rows[0]
    drilled_at, src, dst, cov, ht_src, ht_dst, status, detail = r
    from datetime import datetime as _dtm, timezone as _tz

    now = _dtm.now(_tz.utc)
    at = drilled_at if getattr(drilled_at, "tzinfo", None) else drilled_at.replace(tzinfo=_tz.utc)
    age_d = (now - at).total_seconds() / 86400.0
    cov_f = float(cov or 0)
    ok = (str(status) == "ok" and cov_f >= 0.99 and int(ht_dst or 0) > 0 and age_d <= 35)
    observed = (f"status={status} 覆盖率={cov_f:.4f} 行 {int(src or 0)}→{int(dst or 0)} "
                f"hypertable {int(ht_src or 0)}→{int(ht_dst or 0)}")
    if ok:
        return True, "灾备恢复演练通过（可恢复性可验证）", observed, \
            f"演练于 {at:%Y-%m-%d %H:%M}（{age_d:.1f} 天前）"
    return False, "灾备恢复演练通过（可恢复性可验证）", observed, \
        f"演练于 {at:%Y-%m-%d %H:%M}（{age_d:.1f} 天前）；{str(detail)[:200]}"


def _c_dr_restore_drill_present(c: Ctx) -> tuple[bool, str, str, str]:
    """灾备演练记录必须在 35 天内出现一次（缺席 = warn，不 block）。

    没有演练记录意味着"灾备可恢复性至今未被验证"——这正是本轮发现的状态，
    必须在台账上显性存在，而不是靠"备份每周成功"来自我安慰。
    """
    try:
        last = c.scalar("SELECT max(drilled_at) FROM ops.dr_restore_drill")
    except Exception as exc:  # noqa: BLE001
        return False, "灾备演练记录存在且不过期", "查询失败", f"{type(exc).__name__}"
    if last is None:
        return False, "灾备演练记录存在且不过期", "无演练记录", \
            "scripts/ops/dr_restore_drill.sh 从未成功执行 → 灾备可恢复性至今未验证"
    from datetime import datetime as _dtm, timezone as _tz

    now = _dtm.now(_tz.utc)
    at = last if getattr(last, "tzinfo", None) else last.replace(tzinfo=_tz.utc)
    age_d = (now - at).total_seconds() / 86400.0
    return age_d <= 35, "灾备演练记录存在且不过期", \
        f"最近演练 {at:%Y-%m-%d %H:%M}（{age_d:.1f} 天前）", ""


def _c_exit_scan_fail(c: Ctx) -> tuple[bool, str, str, str]:
    """离场扫描失败必须被看见：近 24h 内 five_min_exit_scan 报告过失败即 FAIL。

    ★ 2026-12-15（CL-20261215-09）
    2026-12-14 夜盘 five_min_exit_scan 连续 4 次失败（SH888 计划，5m 桶不完整），
    原实现只留 ERROR 日志后「跳过并继续下一计划」，而 ops_monitor 与守卫都没有
    这一项 → 持仓离场保护可静默缺失，无人知晓。fail-loud 只写日志不算防护。
    作业现在把失败计数随返回值写入运行流水 message，本守卫据此判定。
    """
    import re as _re

    try:
        rows = c.rows("""
            SELECT started_at, coalesce(message, '')
            FROM ops.scheduled_task_run
            WHERE task_id = 'five_min_exit_scan'
              AND started_at > now() - interval '24 hours'
            ORDER BY started_at DESC
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "离场扫描失败可被守卫看见", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:150]}"
    bad = []
    pat = _re.compile(r"['\"]?exit_plan_failed['\"]?\s*[:=]\s*(\d+)")
    for r in rows:
        m = pat.search(str(r[1] or ""))
        if m and int(m.group(1)) > 0:
            bad.append((r[0], int(m.group(1)), str(r[1])[:120]))
    if not bad:
        return True, "离场扫描失败可被守卫看见", f"近 24h {len(rows)} 次运行无失败", ""
    worst = max(bad, key=lambda x: x[1])
    return False, "离场扫描失败可被守卫看见", \
        f"近 24h {len(bad)} 次运行有离场计划失败（最多 {worst[1]} 个/次，最近 {worst[0]}）", \
        f"{worst[2]}"


def _c_ops_qhyc_pipeline_off(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-02：已下线的简报管线任务字典保持 disabled（防监控假绿）。

    qhyc-pipeline.service 12-03 stop+disable（CL-20261215-04 多空策略简报下线），
    但 11 个 pipeline_* 作业字典曾仍 enabled=t，v_scheduled_task_status 不标 stale
    → 13:30/14:00 等未触发也看不出。字典与服务状态必须同向。
    """
    label = "已下线简报管线(pipeline_* ×11 + 服务行)字典保持 disabled"
    try:
        rows = c.rows("""
            SELECT task_id, enabled FROM ops.scheduled_task
            WHERE task_id = 'qhyc-pipeline.service'
               OR task_id ~ '^pipeline_signal_'
               OR task_id IN ('pipeline_daily', 'pipeline_check')
            ORDER BY task_id
        """)
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    on = [str(r[0]) for r in rows if r[1]]
    if not rows:
        return False, label, "字典缺失", "未找到 pipeline_* 字典行（不可判定，fail-closed）"
    if on:
        return False, label, f"仍启用 {len(on)} 项", "已下线服务对应任务仍 enabled=true: " + ",".join(on[:8])
    return True, label, f"全部 disabled({len(rows)}行)", "与 qhyc-pipeline.service disabled 对齐"


def _c_logger_bound(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261125-01：凡真实调用 logger.xxx(...) 的模块必须绑定 logger。

    生产实证：runner.py:103 的 logger.warning 从未导入 logger，no-fresh 分支
    每次触发 NameError，five_min_scan 近 24h failed=4。同类问题已在
    guard_invariants.py(CL-20261124-04) 与此处各出现一次——用 AST 全项目
    扫描一次性锁死「调用了却没绑定」，且只认真实 Call 节点，不把注释/
    docstring 里的 `logger.warning` 字样算进来（避免自判 FAIL）。
    """
    import ast as _ast

    root = _REPO_ROOT
    missed: list[str] = []
    n_calls = 0
    n_files = 0
    for sub in ("app", "scripts"):
        base = root / sub
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            try:
                tree = _ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
            except Exception:  # noqa: BLE001
                continue
            calls = [
                n for n in _ast.walk(tree)
                if isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                and isinstance(n.func.value, _ast.Name) and n.func.value.id == "logger"
            ]
            if not calls:
                continue
            n_files += 1
            n_calls += len(calls)
            bound = False
            for n in _ast.walk(tree):
                if isinstance(n, _ast.ImportFrom) and any(a.name == "logger" for a in n.names):
                    bound = True
                if isinstance(n, _ast.Import) and any(a.asname == "logger" for a in n.names):
                    bound = True
                if isinstance(n, _ast.Assign) and any(
                    isinstance(t, _ast.Name) and t.id == "logger" for t in n.targets
                ):
                    bound = True
                if isinstance(n, _ast.AnnAssign) and isinstance(n.target, _ast.Name) \
                        and n.target.id == "logger":
                    bound = True
            if not bound:
                missed.append(str(path.relative_to(root)))
    # runner.py 是本次故障点，额外做精确回归：必须存在绑定且其 no-fresh 分支保留 logger 调用。
    runner_path = root / "app" / "strategies" / "five_min" / "runner.py"
    runner_ok = False
    if runner_path.is_file():
        src = runner_path.read_text(encoding="utf-8", errors="ignore")
        runner_ok = ("from app.core.logging import logger" in src
                     and "logger.warning(" in src
                     and "%s" not in src)  # loguru 只认 {}，%s 会丢参数（CL-20261125-01）
    ok = not missed and runner_ok
    obs = f"logger_calls={n_calls}/files={n_files}/unbound={len(missed)}/runner_ok={runner_ok}"
    return ok, "所有 logger.xxx 调用模块均绑定 logger", obs, \
        ("" if ok else "未绑定模块：" + ",".join(missed)
         + ("；runner.py 导入/调用缺失" if not runner_ok else ""))


def _c_auth_fail_closed(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261201-01：鉴权必须 fail-closed（未配 key 拒绝，而非放行）。

    历史漏洞（安全审查 H1+H2）：security.verify_api_key 在未配置真实 key 时
    ``return None`` 放行全部路由；且前端把共享 key 打进浏览器 bundle。这里用
    源码级断言锁死「未启用即拒绝」语义，防将来被改回放行。
    """
    root = Path(__file__).resolve().parents[2]
    sec = root / "app" / "core" / "security.py"
    label = "鉴权 fail-closed（未配 key 拒绝）+ 会话 Cookie 双通道"
    if not sec.exists():
        return False, label, "缺 security.py", "文件缺失"
    src = sec.read_text(encoding="utf-8", errors="ignore")
    bad: list[str] = []
    # 1) 未启用分支必须抛 503（不是 return None / pass）
    if "status_code=503" not in src:
        bad.append("未配 key 未返回 503（可能 fail-open）")
    if "return None  # 鉴权未启用" in src or "return None  # 放行" in src:
        bad.append("残留旧 fail-open 注释/返回")
    # 2) 会话 Cookie 通道存在
    if "SESSION_COOKIE" not in src or "qhyc_session" not in src:
        bad.append("会话 Cookie 通道缺失")
    if "verify_session_token" not in src:
        bad.append("会话校验函数缺失")
    # 3) 前端不再打包 VITE_API_KEY（杜绝密钥进 bundle）。
    #    CL-20261216-18：只认非注释代码里的真实构建期读取，避免整改说明注释
    #    触发误报。web/ 只在镜像构建阶段存在，容器内是 ro bind mount；
    #    文件不存在时跳过，正确性由 Dockerfile 断言兜底。
    web_api = root / "web" / "src" / "api.jsx"
    if web_api.exists():
        wajs = web_api.read_text(encoding="utf-8", errors="ignore")
        if _frontend_bundles_api_key(wajs):
            bad.append("前端 api.jsx 仍打包 VITE_API_KEY（密钥会泄露进 bundle）")
    dockerfile = root / "Dockerfile"
    if dockerfile.exists():
        dk = dockerfile.read_text(encoding="utf-8", errors="ignore")
        if "ARG VITE_API_KEY" in dk or "ENV VITE_API_KEY" in dk:
            bad.append("Dockerfile 仍注入 VITE_API_KEY")
    obs = "fail-closed=503/会话Cookie/前端不打包key"
    return (not bad), label, obs, ("" if not bad else "；".join(bad))


def _c_gap_backfill_lock_guard(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-21：补数作业不得把无界 CTE 长时间关在分钟管线锁里。

    2026-12-16 21:53 实证：预检/写入合并在锁内执行，持锁 214.8s 并堵住
    ``minute_and_bars``。这里用源码断言锁死：锁外同口径预检、锁内
    statement_timeout 硬超时、持锁超阈值告警、流水留痕持锁时长。
    CL-20261217-02 补：ranked 的 c 侧时间窗 + g.ts=c.ts 直接等值（否则
    contract 全历史 JOIN 慢查询 120s 超时，每 5 分钟一轮全 failed）。
    """
    root = Path(__file__).resolve().parents[2]
    p = root / "app" / "scheduler.py"
    label = "补数作业锁外预检 + 语句超时 + 持锁时长告警"
    if not p.exists():
        return False, label, "缺 scheduler.py", "文件缺失"
    src = p.read_text(encoding="utf-8", errors="ignore")
    job = src.split("def _continuous_gap_backfill_job", 1)[-1].split("\ndef ", 1)[0]
    # CL-20261221-03：两处 SQL 改为 text(f"""...) 以插入 _GAP_TS_WINDOW_CLAUSE，
    # 这里同时兼容 text(""" 与 text(f""" 两种前缀，否则切割失败会让 detect/main
    # 变空串 → 全部子检查假 FAIL（断言本身坏，不是口径坏）。
    def _sql_body(marker: str) -> str:
        i = src.find(marker)
        if i < 0:
            return ""
        tail = src[i + len(marker):]
        j = tail.find('""")')
        return tail[:j] if j >= 0 else tail

    detect = _sql_body("_CONTINUOUS_GAP_DETECT_SQL = text(")
    main = _sql_body("_CONTINUOUS_GAP_SQL = text(")
    bad: list[str] = []
    if "_CONTINUOUS_GAP_DETECT_SQL).first()" not in job:
        bad.append("作业无锁外预检")
    if "with minute_pipeline_lock()" not in job:
        bad.append("作业不再持有分钟管线锁（口径变更须复核）")
    elif (job.find("_CONTINUOUS_GAP_DETECT_SQL")
          > job.find("with minute_pipeline_lock()")):
        bad.append("预检发生在加锁之后（慢查询仍被关进锁里）")
    if not all(k in detect for k in (
            "bool_or(layer = 'contract') AS hc",
            "bool_or(layer = 'continuous') AS h888",
            "WHERE hc AND NOT h888")):
        bad.append("预检与写入缺口口径不一致")
    if "SELECT v, ts FROM m WHERE hc AND NOT h888" not in main:
        bad.append("主 SQL gaps 口径变更，预检可能漏判")
    # CL-20261217-02：ranked 的 c 侧必须有与 m 相同的时间窗、JOIN 用直接等值，
    # 否则 contract 全历史参与 JOIN+row_number，实测 120s 超时、每轮 failed 并堵管线。
    if "c.ts >= now() - interval '1 day'" not in main:
        bad.append("主 SQL ranked 的 c 侧无时间窗（会全历史 JOIN 慢查询超时）")
    if "g.ts = c.ts" not in main:
        bad.append("主 SQL JOIN 未用 g.ts=c.ts 直接等值（date_trunc 阻止索引下推）")
    if "SET LOCAL statement_timeout" not in job:
        bad.append("锁内语句无 statement_timeout 硬超时")
    if "_GAP_LOCK_WARN_SEC" not in job or "logger.warning" not in job:
        bad.append("持锁超阈值无告警")
    if "lock_held_sec" not in job:
        bad.append("流水未留痕 lock_held_sec")
    obs = "锁外预检/锁内超时/持锁告警/流水留痕"
    return (not bad), label, obs, ("" if not bad else "；".join(bad))


def _c_health_ready_ratio(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-10：/health ready_ratio 分子分母必须同为配置目标品种集。

    历史缺陷：分子取全库 `symbol LIKE '%888'`（171），分母取配置目标（53），
    比率 3.2264 且目标断更时门控失效。这里锁死「按 main_contracts 过滤」
    的源码语义，防回退。
    """
    root = Path(__file__).resolve().parents[2]
    p = root / "app" / "api" / "routers" / "health.py"
    label = "/health ready_ratio 分子分母同集（[0,1] 语义）"
    if not p.exists():
        return False, label, "缺 health.py", "文件缺失"
    src = p.read_text(encoding="utf-8", errors="ignore")
    bad: list[str] = []
    if "settings.main_contracts" not in src:
        bad.append("未从配置目标品种构造分子（仍可能取全库）")
    if "WHERE symbol IN :targets" not in src or 'bindparam("targets", expanding=True)' not in src:
        bad.append("未用目标品种集过滤 daily_bar")
    if "WHERE symbol LIKE '%888'" in src:
        bad.append("残留全库 888 口径（分子会被历史符号抬高）")
    # 运行时核对：比率必须在 [0,1]，且目标全量覆盖时等于 1.0。
    try:
        from app.api.routers.health import _readiness
        rd = _readiness()
        ratio = rd.get("ready_ratio")
        if not isinstance(ratio, (int, float)) or not (0 <= ratio <= 1):
            bad.append(f"运行态 ready_ratio={ratio!r} 不在 [0,1]")
        # 只校验口径语义，不钉配置目标数：单测/临时环境可能没有生产 cloud.yaml，
        # target=0 是合法降级（fail-closed ratio=0），不是口径回退。
        tgt = rd.get("target_symbols", 0)
        if isinstance(tgt, int) and tgt > 0 and rd.get("ready_symbols", -1) > tgt:
            bad.append("运行态 ready_symbols 超过 target_symbols（口径仍不一致）")
        obs = (f"源码按目标集过滤；运行态 ratio={ratio} "
               f"({rd.get('ready_symbols')}/{rd.get('target_symbols')})")
    except Exception as e:  # noqa: BLE001
        bad.append(f"运行态校验失败 {type(e).__name__}: {e}")
        obs = "源码断言已查；运行态校验异常"
    return (not bad), label, obs, ("" if not bad else "；".join(bad))


def _c_kpi_snapshot_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-06：每日快照必须真的在产出，且六层齐全。

    这是「现在的行为」断言而非历史凑数：只看最新快照日的层数与行数，
    并限制写入时间不超过 26 小时（跨时区/调度延迟的容差）。
    六层缺一层即视为失效 —— 否则某层被悄悄删掉也不会有人发现。
    """
    label = "六维 KPI 每日快照新鲜且六层齐全"
    day = c.scalar("SELECT max(snapshot_date) FROM ops.optimization_kpi_snapshot")
    if not day:
        return False, label, "no_snapshot", "快照表存在但无任何行（调度未生效或脚本从未成功）"
    n_layer = c.scalar(
        "SELECT count(DISTINCT layer) FROM ops.optimization_kpi_snapshot "
        "WHERE snapshot_date = :d", d=day)
    n_rows = c.scalar(
        "SELECT count(*) FROM ops.optimization_kpi_snapshot "
        "WHERE snapshot_date = :d", d=day)
    age_h = c.scalar(
        "SELECT extract(epoch FROM (now() - max(captured_at)))/3600.0 "
        "FROM ops.optimization_kpi_snapshot WHERE snapshot_date = :d", d=day)
    stale = c.scalar(
        "SELECT current_date - max(snapshot_date) FROM ops.optimization_kpi_snapshot")
    obs = f"day={day} layers={n_layer} rows={n_rows} age_h={float(age_h or 0):.1f}"
    bad = []
    # ⚠ 不能用 `stale or 99`：0 是 falsy，「落后 0 天（今天）」会被替换成 99
    # 而误报失败（2026-12-09 本断言首次运行真实踩中）。同理 age_h=0.0 也必须保留。
    if stale is not None and int(stale) > 1:
        bad.append(f"快照落后 {stale} 天")
    if int(n_layer or 0) != 6:
        bad.append(f"六层只到 {n_layer} 层")
    if int(n_rows or 0) < 20:
        bad.append(f"KPI 仅 {n_rows} 行（预期至少 20）")
    age = float(age_h) if age_h is not None else 999.0
    if age > 26:
        bad.append(f"写入距今 {age:.1f}h")
    return not bad, label, obs, "" if not bad else "；".join(bad)


def _c_kpi_snapshot_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-06：防「表建了没人读」——脚本/调度/字典/表四处必须真接线。"""
    label = "六维 KPI 快照真接线（脚本/调度/字典/表）"
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts" / "ops" / "kpi_daily_snapshot.py"
    src = script.read_text(encoding="utf-8") if script.is_file() else ""
    try:
        sched = (root / "app" / "scheduler.py").read_text(encoding="utf-8")
    except OSError:
        sched = ""
    job_id = ('id="kpi_daily_snapshot"' in sched
              and "_kpi_daily_snapshot_job" in sched)
    writes = "INSERT INTO ops.optimization_kpi_snapshot" in src
    table_ok = c.scalar(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema='ops' AND table_name='optimization_kpi_snapshot'")
    dict_ok = c.scalar(
        "SELECT count(*) FROM ops.scheduled_task "
        "WHERE task_id='kpi_daily_snapshot' AND enabled")
    obs = (f"script={bool(src)} writes={writes} job={job_id} "
           f"table={int(table_ok or 0)} dict={int(dict_ok or 0)}")
    bad = []
    if not src:
        bad.append("scripts/ops/kpi_daily_snapshot.py 缺失")
    # CL-20261215-03：作业内脚本路径必须含 ops/ 子目录。曾因写成
    # `_scripts_dir() / "kpi_daily_snapshot.py"`（实际在 scripts/ops/ 下）
    # 导致作业每天 is_file()=False → 静默 return → 流水假绿 success，
    # 快照自上线起从未自动成功。这里钉住正确写法并禁止旧写法回归。
    if '"ops" / "kpi_daily_snapshot.py"' not in sched:
        bad.append("作业内脚本路径未含 ops/ 子目录（CL-20261215-03 回归）")
    if '_scripts_dir() / "kpi_daily_snapshot.py"' in sched:
        bad.append("作业内仍存在漏 ops/ 的旧路径写法")
    if not writes:
        bad.append("脚本里没有对快照表的 INSERT（写了但没入库）")
    if not job_id:
        bad.append("scheduler.py 未注册 kpi_daily_snapshot 作业")
    if not table_ok:
        bad.append("ops.optimization_kpi_snapshot 表不存在（迁移 107 未应用）")
    if not dict_ok:
        bad.append("ops.scheduled_task 无 kpi_daily_snapshot 或已禁用（双开关打架）")
    return not bad, label, obs, "" if not bad else "；".join(bad)


def _c_kpi_guardrail_pinned(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-06：用户 18:45 确认的 MDD<=20% / TOP5<=50% 不得被悄悄改掉。"""
    label = "MDD<=20% / TOP5<=50% 护栏已钉死并写入快照"
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts" / "ops" / "kpi_daily_snapshot.py"
    src = script.read_text(encoding="utf-8") if script.is_file() else ""
    mdd_ok = "MDD_LIMIT_PCT = 20.0" in src
    top5_ok = "TOP5_LIMIT_PCT = 50.0" in src
    day = c.scalar("SELECT max(snapshot_date) FROM ops.optimization_kpi_snapshot")
    vals: dict[str, float] = {}
    if day:
        for k, v in c.rows(
            "SELECT kpi_key, kpi_value FROM ops.optimization_kpi_snapshot "
            "WHERE snapshot_date = :d "
            "AND kpi_key IN ('mdd_limit_pct', 'top5_limit_pct')", d=day
        ):
            if v is not None:
                vals[k] = float(v)
    obs = (f"src_mdd={mdd_ok} src_top5={top5_ok} "
           f"snap_mdd={vals.get('mdd_limit_pct')} snap_top5={vals.get('top5_limit_pct')}")
    bad = []
    if not mdd_ok:
        bad.append("脚本缺 MDD_LIMIT_PCT = 20.0（用户 2026-12-09 确认）")
    if not top5_ok:
        bad.append("脚本缺 TOP5_LIMIT_PCT = 50.0（用户 2026-12-09 确认）")
    if vals.get("mdd_limit_pct") != 20.0:
        bad.append("最新快照未写入 mdd_limit_pct=20")
    if vals.get("top5_limit_pct") != 50.0:
        bad.append("最新快照未写入 top5_limit_pct=50")
    return not bad, label, obs, "" if not bad else "；".join(bad)


def _c_kpi_archive_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-07 第1件：归档基线入快照后，三件事必须同时成立。

    A 归档真值入快照（有出处的 S2 数字不再是 unavailable，护栏有裁判对象）；
    B 归档绝不冒充实盘（caliber 含「归档」「非实盘」，实盘 breach key 仍 unavailable）；
    C 归档数值精确（防止改一个数就悄悄美化历史，破坏 A/B 对照基线）。
    """
    label = "归档基线入快照且未冒充实盘（caliber 钉死+实盘仍缺）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "scripts" / "ops" / "kpi_daily_snapshot.py").read_text(
        encoding="utf-8") if (root / "scripts" / "ops" / "kpi_daily_snapshot.py").is_file() else ""
    day = c.scalar("SELECT max(snapshot_date) FROM ops.optimization_kpi_snapshot")
    rows: dict[str, tuple[object, str, str]] = {}
    if day:
        for k, v, cal, st in c.rows(
            "SELECT kpi_key, kpi_value, caliber, state "
            "FROM ops.optimization_kpi_snapshot WHERE snapshot_date = :d", d=day
        ):
            rows[k] = (v, cal or "", st or "")

    # A：归档真值必须入快照（关键 5 条不再 unavailable）
    need_archive = ("s2_oos_net", "s2_pf", "s2_winrate_pct",
                    "s2_mdd_pct", "top5_concentration_pct")
    # C：精确值（归档 12/06 s2_manual_full-diag.json）
    expect = {
        "s2_oos_net": 128962.29, "s2_pf": 1.41, "s2_winrate_pct": 33.09,
        "s2_mdd_pct": 26.91, "top5_concentration_pct": 61.99,
        "slippage_3jump_net": -40387.0,
    }
    bad: list[str] = []
    for k in need_archive:
        if k not in rows:
            bad.append(f"归档 KPI {k} 缺行（第1件未生效）")
            continue
        v, cal, _st = rows[k]
        if v is None:
            bad.append(f"归档 KPI {k} 仍是 unavailable（护栏无裁判对象）")
        if "归档" not in cal or "非实盘" not in cal:
            bad.append(f"归档 KPI {k} caliber 未标注「归档/非实盘」：{cal[:40]}")
    for k, ev in expect.items():
        if k in rows and rows[k][0] is not None:
            if abs(float(rows[k][0]) - ev) > 0.02:
                bad.append(f"归档 KPI {k}={rows[k][0]} 偏离精确值 {ev}")

    # B：归档 breach 必须转真但标归档；实盘 breach 必须仍 unavailable
    for k in ("mdd_breach_archive", "top5_breach_archive"):
        if k not in rows or rows[k][0] is None:
            bad.append(f"{k} 未按归档口径判定（护栏仍无对象）")
        elif "非实盘" not in rows[k][1]:
            bad.append(f"{k} caliber 未标「非实盘」，会被误读为实盘达标")
    for k in ("mdd_breach_live", "top5_breach_live"):
        if k in rows and rows[k][0] is not None:
            bad.append(f"{k} 有值但 P1 未到位——实盘字段不得推算填充")
        if k in rows and "unavailable" not in rows[k][2]:
            bad.append(f"{k} state 非 unavailable，实盘缺数被伪装成有真源")

    # 源码钉死：归档常量存在，且与实盘 key 分离
    for token in ("S_ARCHIVE_CALIBER", "mdd_breach_archive", "mdd_breach_live",
                  "S2_MDD_PCT = 26.91", "S2_TOP5_PCT = 61.99"):
        if token not in src:
            bad.append(f"脚本缺 {token}（归档/实盘分离被破坏）")

    obs = (f"day={day} archive_keys={sum(1 for k in need_archive if k in rows and rows[k][0] is not None)}"
           f"/{len(need_archive)} archive_breach="
           f"{sum(1 for k in ('mdd_breach_archive','top5_breach_archive') if k in rows and rows[k][0] is not None)}"
           f"/2 live_still_na="
           f"{sum(1 for k in ('mdd_breach_live','top5_breach_live') if k in rows and rows[k][2]=='unavailable')}"
           f"/2")
    return not bad, label, obs, "" if not bad else "；".join(bad)


def _c_ops_kpi_snapshot_timeout(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-01：KPI 快照脚本必须在 DB 会话内设置语句超时。

    事故（2026-12-13 状态自检实证）：三次快照的 captured_at 全是人工补写时刻
    （12-09 19:28 / 12-10 12:04 / 12-11 12:43），调度器 08:55 从未真正写入；
    12-12 那条 success 的 finished_at=次日 08:55（卡死 24h 后误记），
    12-11/13 被 reaper 2h 收尾。根因是 PG 重启/恢复窗口 psycopg 连接挂起
    且无语句超时。手动跑仅 1.54s，排除脚本本身慢。

    断言（读源码，此刻可判定）：脚本必须在 session_scope 内、collect 之前
    执行 SET LOCAL statement_timeout，且调度器 subprocess 仍保留 timeout。
    """
    label = "KPI快照脚本带DB语句超时（防恢复窗口挂起误记success）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    script = root / "scripts" / "ops" / "kpi_daily_snapshot.py"
    sched = root / "app" / "scheduler.py"
    if not script.is_file():
        return False, label, "脚本缺失", "kpi_daily_snapshot.py 不存在"
    src = script.read_text(encoding="utf-8", errors="ignore")
    if "SET LOCAL statement_timeout" not in src:
        bad.append("快照脚本缺 SET LOCAL statement_timeout（恢复窗口会无限挂起）")
    # 顺序断言：超时设置必须出现在 collect 调用之前，否则无意义
    p_to = src.find("SET LOCAL statement_timeout")
    p_collect = src.find("collect(s, day)")
    if p_to >= 0 and p_collect >= 0 and p_to > p_collect:
        bad.append("statement_timeout 设在 collect 之后（防挂起无效）")
    if sched.is_file():
        ssrc = sched.read_text(encoding="utf-8", errors="ignore")
        # 只检查 _kpi_daily_snapshot_job 函数体内有 timeout=
        fn = ssrc.split("def _kpi_daily_snapshot_job", 1)[-1].split("\ndef ", 1)[0]
        if "timeout=600" not in fn:
            bad.append("调度器快照作业缺 subprocess timeout=600（双重保险丢失）")
    observed = (f"statement_timeout={'有' if p_to >= 0 else '无'} "
                f"before_collect={'是' if 0 <= p_to < p_collect else '否'} "
                f"subprocess_timeout={'有' if sched.is_file() and 'timeout=600' in sched.read_text(encoding='utf-8', errors='ignore').split('def _kpi_daily_snapshot_job',1)[-1].split(chr(10)+'def ',1)[0] else '无'}")
    return not bad, label, observed, "" if not bad else "；".join(bad)


def _c_kpi_breach_action(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-09 第3件：护栏超限时必须有显式处置动作，且不得静默/自动交易。

    三件事：A 最新快照有 breach_action；B 归档确已超限时动作必须是 warn
    且写明需人确认（不是自动改实盘）；C 三套 breach 口径不混淆——
    旧 mdd_breach/top5_breach 无口径后缀的 key 不应再出现在最新快照。
    """
    label = "护栏超限有显式处置动作（非静默/非自动交易/口径不混）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "scripts" / "ops" / "kpi_daily_snapshot.py").read_text(
        encoding="utf-8") if (root / "scripts" / "ops" / "kpi_daily_snapshot.py").is_file() else ""
    day = c.scalar("SELECT max(snapshot_date) FROM ops.optimization_kpi_snapshot")
    rows: dict[str, tuple[object, str, str]] = {}
    if day:
        for k, v, txt, st in c.rows(
            "SELECT kpi_key, kpi_value, kpi_text, state "
            "FROM ops.optimization_kpi_snapshot WHERE snapshot_date = :d", d=day
        ):
            rows[k] = (v, txt or "", st or "")

    bad: list[str] = []
    # A：处置动作行存在
    if "breach_action" not in rows:
        bad.append("快照缺 breach_action（护栏超限无处置动作）")
        return False, label, f"day={day} no_breach_action", "；".join(bad)
    v, txt, st = rows["breach_action"]
    # B：当前归档确超限（26.91>20 或 61.99>50），动作必须 warn 且写明非自动交易
    archived_breach = (
        ("mdd_breach_archive" in rows and rows["mdd_breach_archive"][0] == 1)
        or ("top5_breach_archive" in rows and rows["top5_breach_archive"][0] == 1)
    )
    if archived_breach:
        if st != "warn":
            bad.append(f"归档已超限但 breach_action state={st}（应为 warn，不得静默）")
        if "非自动交易" not in txt or "人确认" not in txt:
            bad.append(f"处置动作未声明「非自动交易/需人确认」：{txt[:60]}")
        # CL-20261211-01：旧 token「分散化A/B」已被证伪（CL-20261210-01），
        # 快照文案改为「分散化A/B已证伪...不采纳」。守卫必须钉死新口径，
        # 否则未来有人把文案退回「做分散化A/B后再定」会重复无意义实验。
        for token in ("冻结加仓", "分散化A/B已证伪", "不采纳", "P1"):
            if token not in txt:
                bad.append(f"处置动作缺「{token}」具体建议")
    # C：旧无后缀 breach key 不得再写（三套口径混淆）
    for k in ("mdd_breach", "top5_breach"):
        if k in rows:
            bad.append(f"最新快照仍有旧 key {k}（应与 _archive/_live 合并清理）")
    # 源码钉死：处置规则存在且标注非自动交易
    for token in ("breach_action", "非自动交易", "冻结加仓"):
        if token not in src:
            bad.append(f"脚本缺 {token}（处置规则被删）")

    # CL-20261209-10 第4件：TOP5 分散化证伪结论固化，防止未来重复无意义实验
    if "top5_diversify_verdict" not in rows:
        bad.append("快照缺 top5_diversify_verdict（分散化结论未固化）")
    elif "证伪" not in rows["top5_diversify_verdict"][1] or "不采纳" not in rows["top5_diversify_verdict"][1]:
        bad.append("分散化结论被改成非证伪（须保留实测：拒绝0笔/净利不变）")
    # CL-20261210-01 第2件：R500 风险预算对照结论固化（不采纳降R，维持R1000）
    if "risk_budget_r500_verdict" not in rows:
        bad.append("快照缺 risk_budget_r500_verdict（R500 A/B 结论未固化）")
    else:
        rv = rows["risk_budget_r500_verdict"][1]
        if "不采纳" not in rv or "R1000" not in rv:
            bad.append("R500 A/B 结论被改成采纳（须保留实测：net_per_risk-13.9%/R900回撤率反升）")
    # CL-20261210-02 第3件：数据扩展门槛决策规则 + 执行层真 OOS 守卫仍在线
    if "data_expansion_gate" not in rows:
        bad.append("快照缺 data_expansion_gate（数据扩展门槛未固化）")
    else:
        gv = rows["data_expansion_gate"][1]
        for token in ("边际增益", "OOS", "BT-WALKFORWARD-SAME-SOURCE", "ML-XGB-SHADOW-LOGGED"):
            if token not in gv:
                bad.append(f"数据扩展门槛缺「{token}」（规则被删或执行层真源丢失）")
    # 执行层守卫必须仍在注册表里（读本文件源码，防真 OOS 源被悄悄删掉）
    guard_src = guard_source()
    for oos_key in ("BT-WALKFORWARD-SAME-SOURCE", "ML-XGB-SHADOW-LOGGED"):
        if f'("{oos_key}"' not in guard_src:
            bad.append(f"真 OOS 守卫 {oos_key} 被移除（门槛失去执行层）")
    # CL-20261211-01 C2：滑点敏感决策规则固化 + 真源不可推算纪律。
    if "slippage_decision_gate" not in rows:
        bad.append("快照缺 slippage_decision_gate（滑点决策规则未固化）")
    else:
        sv = rows["slippage_decision_gate"][1]
        for token in ("滑点是S2命门", "3跳转负", "真实水单", "unavailable", "R1000"):
            if token not in sv:
                bad.append(f"滑点决策规则缺「{token}」（规则被删或口径漂移）")
        # 真实滑点 p90 在无 C1 水单时必须保持 unavailable（禁止假数值）。
        real_p90 = rows.get("slippage_bp_p90", (None, "", "unavailable"))[2]
        if real_p90 != "unavailable":
            bad.append(f"slippage_bp_p90 state={real_p90}（无水单时应为 unavailable）")

    obs = (f"day={day} state={st} archived_breach={archived_breach} "
           f"old_keys={[k for k in ('mdd_breach','top5_breach') if k in rows]} "
           f"action={txt[:50]} "
           f"diversify={'证伪' if '证伪' in rows.get('top5_diversify_verdict', ('','',''))[1] else 'MISSING'} "
           f"r500={'不采纳' if '不采纳' in rows.get('risk_budget_r500_verdict', ('','',''))[1] else 'MISSING'} "
           f"slip_gate={'ok' if 'slippage_decision_gate' in rows else 'MISSING'}")
    return not bad, label, obs, "" if not bad else "；".join(bad)


def _c_task_run_duration_sanity(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-12：运行流水不得「时长恒等于调度间隔」，且不得长期挂着 running。

    实测错位形态（2026-12-14 22:2x）：five_min_exit_scan 单轮实耗 0.9s，但 22:10 起
    每轮 duration_s=300.0、finished_at(N)=started_at(N+1)+30ms；s2_manual_tick /
    five_min_s2_scan / minute_and_bars 的 p50 全是 300s，fusion_scan /
    scheduler_resync / v5x_scan 全是 1800s。根因是 APScheduler 线程池「先 submit
    后派发 SUBMITTED」+ 旧 FIFO 配对错位一轮。

    判据（看「此刻的行为」，不靠历史凑数）：每个作业**最近一条已收尾流水**若
    ``duration_s ≥ 60`` 且 ``finished_at`` 落在**下一轮** ``started_at`` 的 ±2s 内
    （即 duration 恰好等于相邻开始间隔）→ 判定配对错位。真实执行不会「刚好在下一轮
    开跑的那一刻结束」。另：running 超 45 分钟即视为收尾丢失（早于 2h reaper 暴露）。
    """
    bad: list[str] = []
    try:
        rows = c.rows("""
            WITH r AS (
                SELECT task_id, started_at, finished_at, duration_s,
                       lead(started_at) OVER (
                           PARTITION BY task_id ORDER BY started_at) AS next_start,
                       row_number() OVER (
                           PARTITION BY task_id ORDER BY started_at DESC) AS rn
                FROM ops.scheduled_task_run
                WHERE started_at > now() - interval '90 minutes'
                  AND status = 'success' AND duration_s IS NOT NULL
                  AND finished_at IS NOT NULL
            )
            SELECT task_id, round(duration_s::numeric, 1),
                   round(extract(epoch from (finished_at - next_start))::numeric, 2)
            FROM r
            WHERE rn = 1 AND next_start IS NOT NULL AND duration_s >= 60
              AND abs(extract(epoch from (finished_at - next_start))) <= 2
            ORDER BY task_id
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "运行流水时长与调度间隔不混淆", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"
    shifted = [f"{t}(dur={d}s, finished≈next_start {gap:+.2f}s)" for t, d, gap in rows]
    if shifted:
        bad.append("时长恰好等于相邻开始间隔（SUBMITTED/EXECUTED 配对错位）："
                   + ", ".join(shifted[:6]))
    stale: list = []
    try:
        stale = c.rows("""
            SELECT task_id, round(extract(epoch from now() - started_at) / 60)::int
            FROM ops.scheduled_task_run
            WHERE status = 'running' AND started_at < now() - interval '45 minutes'
            ORDER BY started_at LIMIT 6
        """)
    except Exception as exc:  # noqa: BLE001
        bad.append(f"running 超时核查失败 {type(exc).__name__}")
    if stale:
        bad.append("running 超 45 分钟未收尾："
                   + ", ".join(f"{t}({m}min)" for t, m in stale))
    return (not bad), "运行流水时长不混淆且无超45分钟running", (
        f"错位task={len(shifted)} 超时running={len(stale)}"), (
        "" if not bad else "；".join(bad))


def _c_ops_plf_mi_auto_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-03：盘立方影子层自动刷新已挂 crontab 且异常不吞 returncode。

    1. 字典 cron_plf_mi_map_daily enabled=true、executor=crontab、schedule 钉死；
    2. 近 7 日有 success 流水且 task_runner 回填的 host_cron 与字典 schedule 一致；
    3. 近 7 日不存在 status=success 但 exit_code<>0 的吞码假绿流水。
    """
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        d = c.rows("""
            SELECT enabled::text, executor, schedule
            FROM ops.scheduled_task WHERE task_id='cron_plf_mi_map_daily'
        """)
        if not d:
            return False, "自动刷新任务已登记", "缺字典行", "补 ops.scheduled_task 行"
        enabled, executor, schedule = d[0]
        r = c.rows("""
            SELECT count(*) FILTER (WHERE status='success' AND exit_code=0
                                     AND payload->>'host_cron' = :sched) AS n_ok,
                   count(*) FILTER (WHERE status='success'
                                     AND (exit_code IS NULL OR exit_code <> 0)) AS n_swallow
            FROM ops.scheduled_task_run
            WHERE task_id='cron_plf_mi_map_daily'
              AND started_at >= now() - interval '7 days'
        """, sched=schedule)
        n_ok, n_swallow = r[0]
        ok = (enabled in ("t", "true", "1") and executor == "crontab"
              and schedule == "45 18 * * 1-5" and n_ok >= 1 and n_swallow == 0)
        return (ok, "影子层自动刷新已挂 crontab 且异常不吞 returncode",
                f"enabled={enabled} executor={executor} schedule={schedule} "
                f"ok_runs_7d={n_ok} swallowed_rc={n_swallow}",
                "" if ok else "检查 crontab / ops.scheduled_task 与 task_runner 退出码传播")
    except Exception as exc:  # noqa: BLE001
        return False, "影子层自动刷新已挂 crontab 且异常不吞 returncode", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_guard_utc_semi_open(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-14：守卫按日过滤 l0_raw.minute_bar 必须走 UTC 半开区间。

    静态钉死写法 + 数据侧边界语义验证（防回退到 112 s/次的全表扫）。
    """
    label = "守卫分钟表按日过滤走 UTC 半开区间（CL-20261225-14）"
    src = guard_source()
    bad: list[str] = []
    if "_sh_day_utc_bounds" not in src:
        bad.append("缺少 _sh_day_utc_bounds helper")
    n_bad = src.count("(b.ts AT TIME ZONE 'Asia/Shanghai')::date = CAST(:target AS date)")
    if n_bad > 1:  # 1 次为本守卫自身的静态检查字面量
        bad.append("仍有时区函数包裹列的按日谓词")
    n_semi = src.count("b.ts >= :lo AND b.ts < :hi")
    if n_semi < 2:
        bad.append(f"UTC 半开区间调用仅 {n_semi} 处（应 >= 2）")
    days = [r[0] for r in c.rows(
        "SELECT DISTINCT trade_date FROM futures_rule "
        "WHERE trade_date < CURRENT_DATE ORDER BY trade_date DESC LIMIT 1")]
    drift = 0
    if days:
        lo, hi = _sh_day_utc_bounds(days[0])
        drift = int(c.scalar(
            "SELECT count(*) FROM l0_raw.minute_bar "
            "WHERE ts >= :lo AND ts < :hi "
            "AND (ts AT TIME ZONE 'Asia/Shanghai')::date <> CAST(:d AS date)",
            lo=lo, hi=hi, d=days[0]) or 0)
        if drift:
            bad.append(f"{days[0]} 半开区间与上海自然日边界漂移 {drift} 行")
    return (not bad), label, f"semi_open_calls={n_semi} boundary_drift={drift}", (
        "" if not bad else "；".join(bad))


def _c_s2_session_boundary_skip(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-15：会话收盘边界快退已接线，非边界 fail-loud 保留。

    13 次/7日失败回放：11 次集中在 11:30 上午收盘桶（covered 停在 11:25/11:22）；
    另 2 次为 12-23 09:25 与 12-24 23:10 的非边界真实源缺口——必须继续 fail-loud。
    """
    label = "S2 收盘边界快退与非边界 fail-loud 保留（CL-20261225-15）"
    root = Path(__file__).resolve().parents[2]
    tw = (root / "app/ingest/trading_window.py").read_text(encoding="utf-8")
    bg = (root / "app/data/bar5m_gate.py").read_text(encoding="utf-8")
    sch = (root / "app/scheduler.py").read_text(encoding="utf-8")
    bad: list[str] = []
    if "SESSION_CLOSE_BOUNDARIES" not in tw or "11 * 60 + 30" not in tw:
        bad.append("trading_window 缺少会话收盘边界表")
    if "session_close_skip" not in bg or '"session_close_boundary"' not in bg:
        bad.append("bar5m_gate 缺少收盘边界快退")
    n_skip = sch.count("session_close_skip=True")
    n_branch = sch.count('wait_state == "session_close_boundary"')
    n_loud = len(re.findall(r'raise RuntimeError\(\s*f"\[fail-loud\] 5m ', sch))
    if n_skip < 3 or n_branch < 3:
        bad.append(f"调度接线不全：skip={n_skip}/3 branch={n_branch}/3")
    if n_loud < 3:
        bad.append(f"非边界 fail-loud 被削弱：{n_loud}/3")
    from app.ingest.trading_window import is_session_close_boundary
    from zoneinfo import ZoneInfo
    sh = ZoneInfo("Asia/Shanghai")
    for hm, exp in (("11:30", True), ("15:00", True), ("11:25", False),
                    ("09:25", False), ("23:10", False)):
        got = is_session_close_boundary(
            datetime.strptime("2026-12-25 " + hm, "%Y-%m-%d %H:%M").replace(tzinfo=sh))
        if got != exp:
            bad.append(f"边界语义错判 {hm}: got={got} exp={exp}")
    vat = c.scalar("SELECT verified_at FROM ops.change_log WHERE change_id='CL-20261225-15'")
    n_lunch = 0
    if vat:
        n_lunch = int(c.scalar(
            "SELECT count(*) FROM ops.scheduled_task_run "
            "WHERE status='failed' AND started_at >= :vat "
            "AND task_id IN ('five_min_s2_scan','five_min_exit_scan') "
            "AND message LIKE '%水位就绪超时%' "
            "AND to_char(started_at AT TIME ZONE 'Asia/Shanghai','HH24:MI') "
            "    IN ('11:30','15:00','10:15','02:30')", vat=vat) or 0)
        if n_lunch:
            bad.append(f"CL 收口后收盘边界仍 fail-loud {n_lunch} 次")
    return (not bad), label, (
        f"skip={n_skip}/3 branch={n_branch}/3 fail_loud={n_loud}/3 post_close={n_lunch}"), (
        "" if not bad else "；".join(bad))


def _c_ops_overlay_cold_reclaim(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-04：冷 chunk overlay 单块串行回收机制与零行数失配。"""
    src = (Path(__file__).resolve().parents[2]
           / "scripts/ops/reclaim_cold_overlay_chunks.py").read_text(encoding="utf-8")
    bad: list[str] = []
    for token in ("c.status = 9", "creation_time < now() - make_interval",
                  "compress_chunk(CAST(:chunk AS regclass), true, true)",
                  "idle in transaction", "rows_after != rows_before",
                  "ops.overlay_reclaim_audit"):
        if token not in src:
            bad.append(f"回收脚本缺少 {token}")
    if "recompress_chunk" in src:
        bad.append("仍使用已弃用 recompress_chunk")
    if not c.scalar("SELECT to_regclass('ops.overlay_reclaim_audit')"):
        bad.append("ops.overlay_reclaim_audit 未落库")
    row = c.rows("""
        SELECT count(*) FILTER (WHERE outcome = 'RECLAIMED'),
               count(*) FILTER (WHERE rows_before <> rows_after OR outcome = 'FAILED'),
               coalesce(sum(bytes_before - bytes_after) FILTER (WHERE outcome='RECLAIMED'), 0)
        FROM ops.overlay_reclaim_audit
    """)
    n_ok, n_bad, freed = (row[0] if row else (0, 0, 0))
    if n_bad:
        bad.append(f"回收审计存在 {n_bad} 条行数失配/失败")
    n_left = int(c.scalar("SELECT count(*) FROM _timescaledb_catalog.chunk WHERE status=9") or 0)
    return (not bad), "冷 overlay 单块串行回收机制（CL-20261226-04）", (
        f"reclaimed={n_ok} freed={round(freed/1048576)}MB left={n_left} mismatch={n_bad}"), (
        "; ".join(bad))


def _c_ops_repo_hygiene_audit(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-05：宿主一致性守卫 C6 钉死仓库根卫生，历史产物已归档。"""
    sync = (Path(__file__).resolve().parents[2]
            / "scripts/check_git_prod_sync.py").read_text(encoding="utf-8", errors="ignore")
    bad: list[str] = []
    for token in ("C6 仓库根卫生", "dce_member_position_rank.csv",
                  ".bak_ba_proc_202612082032.sql"):
        if token not in sync:
            bad.append(f"check_git_prod_sync.py 缺少 C6 卫生项 {token}")
    cl5 = c.rows("SELECT status FROM ops.change_log WHERE change_id='CL-20261226-05'")
    if not cl5:
        bad.append("CL-20261226-05 缺失")
    return (not bad), "代码库卫生 C6 接线与台账（CL-20261226-05）", (
        f"c6_wired={'C6 仓库根卫生' in sync} cl05={cl5[0][0] if cl5 else 'MISSING'}"), (
        "; ".join(bad))


def _c_ops_synth_l1_stale_window(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-10：指数层 stale 检查 l1 分支必须带时间窗下界。

    只读对拍（4 表）证明新旧 SQL 的 stale 集合逐位一致，耗时 8556.6ms → 347.9ms；
    此处仅做静态钉死，不约束运行时查询结果，避免非交易日误报。
    """
    label = "指数层 stale 检查 l1 时间窗下界（CL-20261226-10）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "app/ingest/synthesizer.py").read_text(encoding="utf-8")
    start = src.find("def _index_layer_stale(")
    end = src.find("\ndef _synth_one(", start)
    blk = src[start:end] if start >= 0 and end > start else ""
    bad: list[str] = []
    if not blk:
        bad.append("找不到 _index_layer_stale 函数体")
    else:
        if "bucket >= :since_lo" not in blk:
            bad.append("l1 分支缺 bucket >= :since_lo 下界")
        if '"since_lo"' not in blk and "'since_lo'" not in blk:
            bad.append("params 缺 since_lo 绑定")
        if "timedelta(days=2)" not in blk:
            bad.append("since_lo 未覆盖 1 天容忍窗口")
    return (not bad), label, "l1_window_bounded=" + str(not bad), "; ".join(bad)


def _c_ops_guard_modular_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-11：守卫按域拆模块接线与 3 个零引用研究脚本归档完整性。

    宽松判据：只钉域模块包存在、273 项注册与函数总量对齐、归档脚本不回流；
    不约束域划分与函数文本，避免误伤后续合法重构。
    """
    label = "守卫按域拆模块接线与死脚本归档（CL-20261226-11）"
    root = Path(__file__).resolve().parents[2]
    gdir = root / "scripts/ops/guards"
    need = ("__init__.py", "common.py", "aggregate.py", "scope.py", "data.py",
            "ops.py", "research.py", "plf.py", "evidence.py", "misc.py")
    bad = [f"缺域模块 {n}" for n in need if not (gdir / n).is_file()]
    archived = ("ab_s2_sl_atr.py", "analyze_top5_diversify.py")
    back = [n for n in archived if (root / "scripts/ops" / n).exists()]
    if back:
        bad.append("已归档零引用脚本回流：" + ", ".join(back))
    from scripts.ops import guard_invariants as gi
    n_reg = len(gi.INVARIANTS)
    n_fn = sum(1 for n in need if n.endswith(".py") and n not in ("__init__.py", "common.py", "aggregate.py")
               for line in (gdir / n).read_text(encoding="utf-8").splitlines()
               if line.startswith("def _c_"))
    if n_reg < 273 or n_reg != n_fn:
        bad.append(f"INVARIANTS 注册数 {n_reg} 与域模块函数数 {n_fn} 不对齐（基线 >=273）")
    obs = f"registered={n_reg} domain_funcs={n_fn} modules={len(need)} archived_out={not back}"
    return (not bad), label, obs, "; ".join(bad)


def _c_ops_collect_concurrency_bounded(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-12：采集并发抓取/串行落库结构与并发度上界。

    并发化原落地于 CL-20261109-17（生产热路径 workers=6，影子对拍 8 品种
    串行 3.13s vs 并发 6 路 1.42s、逐行哈希 8/8 一致、0 写库）。此处仅钉
    结构与上界 [2,12]，允许合法调整并发度，不过严约束实现细节。
    """
    label = "采集并发度上界与并发抓取/串行落库结构（CL-20261226-12）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    sched = (root / "app/scheduler.py").read_text(encoding="utf-8")
    bad: list[str] = []
    if "def _collect_parallel" not in src or "ThreadPoolExecutor" not in src:
        bad.append("并发抓取入口缺失")
    if "record_range_meta(" not in src:
        bad.append("采集取数元数据埋点缺失")
    import re as _re
    m = _re.search(r"mc\.collect_all\(workers=(\d+)", sched)
    w = int(m.group(1)) if m else None
    if w is None or not (2 <= w <= 12):
        bad.append(f"生产热路径 workers={w} 不在 [2,12]")
    obs = f"workers={w} parallel_fetch_serial_upsert=Y metadata_wired=Y"
    return (not bad), label, obs, "; ".join(bad)

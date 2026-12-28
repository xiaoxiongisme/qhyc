# -*- coding: utf-8 -*-
"""ops 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _c_ops_oom_kill_watch(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-07：作业被 OOM kill（exit_code=137）必须可见，不许当排除项忽略。

    四轮盲区扫描 P1：cron_fetch_1min 等作业 exit_code=137（内核 OOM 杀进程）
    长期被当"排除项"忽略，无独立告警。实测近 30 天 1 次（12-12）、
    全历史 3 次。本守卫在 7 天窗口内发现任一 137 即告警（warn 级，不 block），
    使偶发 OOM 进入日报；根治（work_mem/cgroup）仍由 CL-20261208-03 挂账。
    窗口化查询，避免全表扫 scheduled_task_run。
    """
    label = "作业无未恢复或反复发生的 OOM kill（exit_code=137）"
    try:
        rows = c.rows("""
            WITH oom AS (
              SELECT task_id, count(*) AS n7,
                     count(*) FILTER (WHERE started_at > now() - interval '24 hours') AS n24,
                     max(started_at) AS last_at
              FROM ops.scheduled_task_run
              WHERE exit_code = 137 AND started_at > now() - interval '7 days'
              GROUP BY task_id
            )
            SELECT o.task_id, o.n7, o.n24, o.last_at,
                   (SELECT count(*) FROM ops.scheduled_task_run r
                     WHERE r.task_id = o.task_id AND r.status = 'success'
                       AND r.started_at > o.last_at) AS ok_since
            FROM oom o ORDER BY o.n7 DESC
        """)
        if not rows:
            return True, label, "oom_kills_0", "近7天无137"
        total = sum(int(r[1]) for r in rows)
        # CL-20261226-20（铁律#6）：孤立且已恢复的单次 137 只进观测不常驻判 FAIL；
        # 此刻判 FAIL 的两类真故障：① 近 24h 同任务反复 OOM >= 3 次；② 最后 OOM 后至今零成功运行。
        bad_rows = [r for r in rows if int(r[2]) >= 3 or int(r[4]) == 0]
        detail = "; ".join(
            f"{r[0]} 7d={int(r[1])} 24h={int(r[2])} last={r[3]} 后成功={int(r[4])}" for r in rows[:5])
        obs = f"oom_kills_7d={total} bad_now={len(bad_rows)}"
        return (not bad_rows), label, obs, (
            "" if not bad_rows else f"未恢复或反复 OOM: {detail}（全部7d观测: {detail}）")
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"


#: CL-20261228-10：最近一次 postgres OOM 后需连续无 OOM 的分钟数。
OOM_QUIET_REQUIRED_MIN = 60


def _c_db_oom_kill_watch(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-01：DB（postgres）被内核 cgroup OOM kill 必须独立可见。

    实证 2026-12-16：2026-12-07~14 内核 OOM killer 在 qhyc-timescaledb 的 4GiB
    cgroup 内杀 postgres 后端 13 次（PG 日志 signal 9；cgroup memory.events
    oom=110 / oom_kill=16，peak≈4GiB 上限；容器 RestartCount=0 → postmaster
    存活、无重启痕迹）。旧 OPS-OOM-KILL-WATCH 只看 scheduled_task_run.exit_code=137，
    对 DB 后端被杀完全失明。

    数据源：宿主 cron host_oom_collect 解析 journalctl -k 写 ops.host_oom_event /
    ops.host_oom_collect_state。CL-20261228-10 判据（「最近失败后连续无 OOM 时长」）：
      1) 采集器心跳 > 120 分钟 → FAIL（采集器死了不能假绿）；
      2) 全历史最近一次 process='postgres' 的 OOM 时间 last_pg，
         now()-last_pg < OOM_QUIET_REQUIRED_MIN(60min) → FAIL（发生即告警），
         >= 60min 或无历史记录 → PASS（此刻已稳定，消除 24h 滚动计数告警疲劳）。
    ⚠ 反假绿：查询不可加 24h 过滤，否则找不到 last_pg 会误判「从未 OOM」。
    非 postgres 的宿主 cgroup OOM kill 只进 observed/detail 不直接 FAIL。
    """
    label = "postgres 最近一次 cgroup OOM 后连续无 OOM ≥60min 且采集心跳新鲜（CL-20261228-10）"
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
            SELECT max(killed_at) AS last_pg,
                   EXTRACT(EPOCH FROM (now() - max(killed_at))) / 60.0 AS quiet_min
            FROM ops.host_oom_event
            WHERE process = 'postgres'
        """)
        last_pg = rows[0][0] if rows else None
        if last_pg is None:
            other = c.rows("SELECT count(*) FROM ops.host_oom_event")
            return True, label, \
                f"postgres_oom_all=0, other_all={other[0][0] if other else 0}, hb={age_min:.0f}min", \
                "全历史无 postgres 被 OOM kill"
        quiet_min = float(rows[0][1] or 0)
        if quiet_min < OOM_QUIET_REQUIRED_MIN:
            return False, label, \
                f"postgres_oom_last={last_pg}, quiet={quiet_min:.0f}min < {OOM_QUIET_REQUIRED_MIN}min", \
                f"最近一次 postgres OOM 发生于 {last_pg}，仅连续 {quiet_min:.0f} 分钟无 OOM" \
                f"（需 ≥{OOM_QUIET_REQUIRED_MIN} 分钟）"
        other = c.rows("SELECT count(*) FROM ops.host_oom_event")
        return True, label, \
            f"postgres_oom_last={last_pg}, quiet={quiet_min:.0f}min >= {OOM_QUIET_REQUIRED_MIN}min, " \
            f"other_all={other[0][0] if other else 0}, hb={age_min:.0f}min", \
            f"最近一次 OOM 后已连续 {quiet_min:.0f} 分钟无 OOM"
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"


def _c_pg_mem_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261228-01：DB 会话级内存放大参数钉住（防 5GiB cgroup 再次 OOM）。

    实证 2026-12-28 09:11:01 / 09:21:11：postgres 两次被 CONSTRAINT_MEMCG 杀掉
    （单后端 anon-rss≈2.4G、并行 worker 各≈600MB），容器上限 5GiB、宿主仅 7.5GiB，
    CL-20261208-03 把上限 4g→5g 仍复发。故在库级关闭并行查询 worker 放大
    （``max_parallel_workers_per_gather=0``），并钉住 ``work_mem<=16MB`` /
    ``shared_buffers<=1GB``，禁止以放宽内存参数掩盖重 SQL 问题。
    判据衡量此刻生效的数据库级参数（非历史流水），防止参数漂移后 OOM 重演。
    """
    label = "PG会话级内存放大参数受控(并行=0/work_mem<=16MB/shared_buffers<=1GB/通用计划缓存)"
    try:
        rows = c.rows("SELECT name, setting, unit FROM pg_settings "
                      "WHERE name IN ('max_parallel_workers_per_gather',"
                      "'work_mem','shared_buffers','plan_cache_mode') ORDER BY name")
        vals = {str(r[0]): (str(r[1]), str(r[2] or "")) for r in rows}
        par = vals.get("max_parallel_workers_per_gather", ("?", ""))[0]
        wm_s, wm_u = vals.get("work_mem", ("?", ""))
        sb_s, sb_u = vals.get("shared_buffers", ("?", ""))
        pcm = vals.get("plan_cache_mode", ("?", ""))[0]
        wm_kb = int(wm_s) * (1024 if wm_u.lower() == "mb" else 1) if wm_s.isdigit() else -1
        sb_kb = int(sb_s) * (1024 if sb_u.lower() == "gb" else 1) if sb_s.isdigit() else -1
        obs = "parallel={0},work_mem={1}{2},shared_buffers={3}{4},plan_cache_mode={5}".format(
            par, wm_s, wm_u, sb_s, sb_u, pcm)
        bad = []
        if par != "0":
            bad.append(f"并行查询未关闭({par})")
        if wm_kb < 0 or wm_kb > 16 * 1024:
            bad.append("work_mem 超过 16MB")
        if sb_kb < 0 or sb_kb > 1024 * 1024:
            bad.append("shared_buffers 超过 1GB")
        # CL-20261228-09：bar_5m 高频取数在 auto 下每次重规划 2s/762MB buffer，
        # 池连接必须固定 force_generic_plan（实测 84x 提速且 chunk 排除等价）。
        if pcm != "force_generic_plan":
            bad.append(f"连接池未启用通用计划缓存(plan_cache_mode={pcm})")
        # 容器 cgroup 上限默认 6g（CL-20261228-01）由 staging 门禁单测
        # tests/test_cl20261216_07_tsdb_compression.py 钉住 compose，
        # 运行态由 docker update 在线生效；容器内不挂载 compose，故这里只查库级参数。
        return (not bad), label, obs, ("；".join(bad) if bad else "")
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
        # CL-20261226-20（铁律#6）：只把「晚于最后一次成功完成时间」的错误判为当前未恢复故障；
        # 事故期已恢复的历史错误保留在 errors_7d 观测（恢复判据比等 7 天滚出灵敏且无时间衰减等待）。
        unrec_rows = c.rows("""
            SELECT count(*) FROM (
                SELECT s.job_id,
                       (SELECT max(e.finish_time) FROM timescaledb_information.job_errors e
                         WHERE e.job_id = s.job_id) AS last_err,
                       s.last_successful_finish AS last_ok
                FROM timescaledb_information.job_stats s
                WHERE s.job_id IN (
                    SELECT j.job_id FROM timescaledb_information.jobs j
                    WHERE j.proc_schema = '_timescaledb_functions'
                      AND j.proc_name = 'policy_compression')
            ) x WHERE last_err IS NOT NULL AND (last_ok IS NULL OR last_err > last_ok)
        """)
        unrecovered_err = int(unrec_rows[0][0] or 0) if unrec_rows else 0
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
    if unrecovered_err > 0:
        bad.append(f"压缩作业未恢复错误 {unrecovered_err} 个（错误晚于最后成功运行）")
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
    obs = (f"errors_7d={err7} (hist={hist}) unrecovered={unrecovered_err}, "
           f"compression_jobs={len(jobs)}, stale_uncompressed={stale_n}")
    return (not bad), label, obs, "；".join(bad)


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


def _offsite_age_days(st: dict) -> int:
    """异地备份年龄（天）：0 是真实值必须保留，仅缺失/None/非法值回落 999。"""
    v = st.get("offsite_age_days")
    if v is None:
        return 999
    try:
        return int(v)
    except (TypeError, ValueError):
        return 999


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
    import os  # noqa: PLC0415
    from datetime import datetime as _dt, timezone as _tz  # noqa: PLC0415

    label = "周全量备份容量受控、可校验、状态可见（云端中转 + 异地副本对账 + 新鲜度）"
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
            # CL-20261226-26：0 是合法天数，不能用 or 999（0 or 999 = 999 假超期显示）
            off_age = _offsite_age_days(st)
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
            # CL-20261227-02：静态 JSON 数值达标但状态陈旧时仍须判 FAIL。
            # 08:15 日报本应刷新，给 26h 缓冲（日频 + 2h 调度余量）。
            upd_raw = st.get("updated_at")
            age_h = 999.0
            if not upd_raw:
                bad.append("备份健康状态缺 updated_at（新鲜度不可验证）")
            else:
                try:
                    upd_dt = _dt.fromisoformat(str(upd_raw))
                    if upd_dt.tzinfo is None:
                        upd_dt = upd_dt.replace(tzinfo=_tz.utc)
                    age_h = (_dt.now(_tz.utc) - upd_dt).total_seconds() / 3600.0
                    if age_h > 26:
                        bad.append(f"备份健康状态已陈旧 {age_h:.1f}h > 26h（周备/日报未按时刷新）")
                except Exception:  # noqa: BLE001
                    bad.append("备份健康状态 updated_at 不可解析")
            obs.append(f"状态龄={age_h:.1f}h")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"备份状态不可解析 {type(exc).__name__}: {str(exc)[:120]}")

    # CL-20261227-02：状态源与入口可执行性——此刻可判定，不靠历史窗口凑数。
    # c=None 仅出现在纯内存单测；生产 Ctx 下查询失败一律 FAIL（不静默降级）。
    if c is not None:
        interp = ("/bin/bash", "bash", "sh")
        try:
            tg = {str(r[0]): str(r[1] or "") for r in c.rows(
                "SELECT task_id, target FROM ops.scheduled_task "
                "WHERE task_id IN ('cron_weekly_pgdump','cron_backup_health_daily')")}
            for tid in ("cron_weekly_pgdump", "cron_backup_health_daily"):
                tgt = tg.get(tid, "").strip()
                head = tgt.split()[0] if tgt else ""
                if not tgt:
                    bad.append(f"{tid} 字典 target 缺失")
                elif head not in interp:
                    # 无解释器前缀时，必须脚本自身具备 +x（否则 crontab 直调必 exit 126）
                    script = (Path(__file__).resolve().parents[2] / "scripts" / "ops"
                              / "weekly_pgdump.sh")
                    if not os.access(script, os.X_OK):
                        bad.append(f"{tid} 入口无解释器前缀且脚本无 +x（G-4 回归风险）")
            obs.append("入口=解释器前缀" if all(
                tg.get(t, "").strip().split()[:1] and
                tg.get(t, "").strip().split()[0] in interp
                for t in ("cron_weekly_pgdump", "cron_backup_health_daily")) else "入口=裸路径")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"备份入口字典查询失败 {type(exc).__name__}: {str(exc)[:100]}")
        try:
            last = c.rows(
                "SELECT status FROM ops.scheduled_task_run "
                "WHERE task_id='cron_weekly_pgdump' ORDER BY started_at DESC LIMIT 1")
            last_status = str(last[0][0]) if last else "MISSING"
            if last_status != "success":
                bad.append(f"最近周备实例 status={last_status}（非 success）")
            obs.append(f"最近周备={last_status}")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"最近周备实例查询失败 {type(exc).__name__}: {str(exc)[:100]}")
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
      * status=ok 且覆盖率 ≥ 99% 且 hypertables_dst == hypertables_src > 0 且在 35 天内 → PASS；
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
    ok = (str(status) == "ok" and cov_f >= 0.99 and int(ht_src or 0) > 0
          and int(ht_dst or 0) == int(ht_src or 0) and age_d <= 35)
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


def _c_ops_tsdb_agg_bound(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261228-06：app 内 hypertable 最新值 max(时间列) 必须带时间下界。

    第 8/9 次 PG cgroup OOM 实证：620/282 chunks 的无下界 max() 单次 1.0-7.9s，
    放大后端 anon-rss；带 7 天下界后 8.7-216ms 且结果逐位一致。
    用 AST 提取全部字符串字面量（不做脆弱文本切割），逐条检查下界条件；
    并钉住 helper 被热路径真实 import（防"建了没人读"）。
    """
    import ast
    import re

    root = Path(__file__).resolve().parents[2]
    app_dir = root / "app"
    pat = re.compile(
        r"max\(\s*[a-z_]+\s*\)\s+from\s+[a-z0-9_.]*"
        r"(hourly_bar|minute_bar|bar_5m|bar_15m|bar_30m|bar_60m|bar_5m_ba|bar_60m_ba)\b",
        re.I)
    bound = re.compile(r"(>=|>)\s*(now\(\)\s*-|:[a-z_]+|make_interval)", re.I)
    bad: list[str] = []
    n_sql = 0
    for py in sorted(app_dir.rglob("*.py")):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8-sig", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            sql = node.value
            if not pat.search(sql):
                continue
            n_sql += 1
            if not bound.search(sql):
                bad.append(f"{py.relative_to(root)}:{node.lineno} 无下界 max 聚合")
    helper = app_dir / "data" / "tsdb_window.py"
    if not helper.exists():
        bad.append("app/data/tsdb_window.py 缺失")
    else:
        hsrc = helper.read_text(encoding="utf-8", errors="ignore")
        if "now() - interval" not in hsrc:
            bad.append("tsdb_window.recent_max_sql 未带时间下界")
    for target in ("jobs/notify_push.py", "ingest/synthesizer.py",
                   "api/routers/backtest.py", "ingest/data_selfcheck.py"):
        try:
            if "tsdb_window" not in (app_dir / target).read_text(encoding="utf-8", errors="ignore"):
                bad.append(f"{target} 未引用 tsdb_window")
        except OSError:
            bad.append(f"{target} 缺失")
    # CL-20261228-08：堵住动态拼接 max() 绕过字面量扫描的假绿。
    dyn_pat = re.compile(
        r"max\(\s*\{[^}]+\}\s*\)\s+from\s+\{[^}]+\}", re.I)
    dyn_tpl = 0
    for py in sorted(app_dir.rglob("*.py")):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8-sig", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if dyn_pat.search(node.value) and not bound.search(node.value):
                    dyn_tpl += 1
                    bad.append(f"{py.relative_to(root)}:{node.lineno} 动态 max 模板无下界")

    def _dict_keys(path: Path, attr: str) -> set[str]:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="ignore"))
        except (OSError, SyntaxError):
            return set()
        for node in ast.walk(tree):
            tgt = node.target if isinstance(node, ast.AnnAssign) else (
                node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None)
            if (isinstance(tgt, ast.Attribute) and tgt.attr == attr) or (
                    isinstance(tgt, ast.Name) and tgt.id == attr):
                val = node.value
                # dataclass field(default_factory=lambda: {...}) 形态（关键字参数）
                if isinstance(val, ast.Call):
                    lams = [a for a in val.args if isinstance(a, ast.Lambda)]
                    lams += [kw.value for kw in val.keywords
                             if kw.arg == "default_factory" and isinstance(kw.value, ast.Lambda)]
                    val = lams[0].body if lams else None
                if isinstance(val, ast.Dict):
                    return {k.value for k in val.keys
                            if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        return set()

    freshness_keys = _dict_keys(app_dir / "ops" / "alerting.py", "freshness_tables")
    whitelist_keys = _dict_keys(helper, "MAX_AGG_TABLES")
    # 反空集假等价：两表键集合必须非空，否则差值恒为空导致假绿。
    if not freshness_keys or not whitelist_keys:
        bad.append(f"白名单提取为空 freshness={len(freshness_keys)} whitelist={len(whitelist_keys)}")
    missing_wl = sorted(freshness_keys - whitelist_keys)
    if missing_wl:
        bad.append(f"tsdb_window.MAX_AGG_TABLES 未覆盖 freshness_tables: {missing_wl[:5]}")
    alert_src = (app_dir / "ops" / "alerting.py").read_text(encoding="utf-8", errors="ignore")
    if "recent_max_sql" not in alert_src:
        bad.append("alerting.py 未接入 recent_max_sql")
    # CL-20261228-09：钉住只读热路径引擎的预编译缓存契约（防退回 unnamed 重规划）。
    db_src = (app_dir / "core" / "db.py").read_text(encoding="utf-8", errors="ignore")
    bs_src = (app_dir / "data" / "barstore.py").read_text(encoding="utf-8", errors="ignore")
    for needle in ("pool_reset_on_return=None", "prepare_threshold\": 1",
                   "autocommit\": True", "SET plan_cache_mode = force_generic_plan"):
        if needle not in db_src:
            bad.append(f"app/core/db.py 缺少热路径契约 {needle}")
    if "get_hot_read_engine" not in bs_src:
        bad.append("barstore.py 未接入 get_hot_read_engine")

    label = "Hypertable 最新值聚合均带时间下界（CL-20261228-06/08/09）"
    return (not bad), label, (
        f"sql_checked={n_sql} dyn_tpl={dyn_tpl} freshness={len(freshness_keys)} "
        f"unbounded={len(bad)}"), ("; ".join(bad[:5]) if bad else "")


def _c_mkt_temp_3section(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261228-07：市场温度单桶推送固定三段式（状态 / 建议做 / 不建议做）。"""
    import ast

    src_path = Path(__file__).resolve().parents[2] / "scripts/ops/mkt_temp_signal.py"
    try:
        src = src_path.read_text(encoding="utf-8")
        tree = ast.parse(src)
    except (OSError, SyntaxError) as exc:  # noqa: BLE001
        return False, "市场温度推送固定三段式（CL-20261228-07）", "读取失败", str(exc)[:150]
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "fmt_bucket_content"), None)
    if fn is None:
        return False, "市场温度推送固定三段式（CL-20261228-07）", "函数缺失", "fmt_bucket_content 不存在"
    body = ast.get_source_segment(src, fn) or ""
    required = ("【现在是什么状态】", "【建议做什么】", "【不建议做什么】",
                "参数备查", "只推信号、不接交易", "不据此开仓")
    bad = [t for t in required if t not in body]
    # 阈值与状态机不动（防借渲染改造偷改判据）
    assigns = {t.id: ast.unparse(n.value) for n in ast.walk(tree)
               if isinstance(n, ast.Assign) and len(n.targets) == 1
               and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Constant)
               and isinstance(n.value.value, float)
               for t in [n.targets[0]]}
    if abs(float(assigns.get("TH_FIRE", 0)) - 0.014028) > 1e-9:
        bad.append("TH_FIRE 被改动")
    if abs(float(assigns.get("TH_HOT", 0)) - 0.017104) > 1e-9:
        bad.append("TH_HOT 被改动")
    label = "市场温度推送固定三段式（CL-20261228-07）"
    return (not bad), label, f"required={len(required) - len(bad)}/{len(required)}", (
        "; ".join(bad))

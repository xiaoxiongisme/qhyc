# -*- coding: utf-8 -*-
"""ops 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _c_ops_schedule_source_aligned(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-15：DB 字典 schedule 必须与宿主 crontab 实际触发行一致。

    ops.scheduled_task.schedule 只是元数据；cron_* 任务的真实触发在宿主 crontab，
    由 task_runner.py 包装执行。过去改 09:10→09:20 时只改 DB 会误判已修复。
    task_runner.py 现在把宿主行镜像到流水的 payload.host_cron，守卫直接在容器内
    比对两处真相；无镜像流水的任务跳过（不误伤从未触发过的低频任务）。
    """
    runner = _5m_src("scripts", "ops", "task_runner.py")
    pub_src = _5m_src("scripts", "ops", "publish.py")
    static_ok = (
        "def _host_cron_spec(" in runner
        and 'payload["host_cron"]' in runner
        and "CAST(:'payload' AS jsonb)" in runner
        # S4：task_runner PG advisory lock 互斥 + skipped 状态 + flock 降级 +
        # 自动补登记如实标 crontab；publish 持同命名空间 PG 锁重启且排空超时可阻断。
        and "pg_try_advisory_lock(hashtextextended(" in runner
        and "pg_advisory_unlock(hashtextextended(" in runner
        and "APP_NAME = \"qhyc_task_runner\"" in runner
        and "_record_run(task_id, \"skipped\"" in runner
        and "flock_fallback" in runner
        and "'crontab', 'unknown'" in runner
        and "FETCH_MUTEX_KEY = \"qhyc_tr:cron_fetch_1min\"" in pub_src
        and "FETCH_HOT_MUTEX_KEY = \"qhyc_tr:cron_fetch_contract_hot\"" in pub_src
        and "application_name='qhyc_task_runner'" in pub_src
        and "--skip-drain" in pub_src
        and "pg_advisory_lock(hashtextextended(" in pub_src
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
        bad.append("task_runner/publish 未满足 host_cron 镜像或 S4 互斥锁静态断言")
    try:
        cdef = str(c.scalar(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid='ops.scheduled_task_run'::regclass "
            "AND conname='scheduled_task_run_status_check'") or "")
        cval = c.scalar(
            "SELECT convalidated::text FROM pg_constraint "
            "WHERE conrelid='ops.scheduled_task_run'::regclass "
            "AND conname='scheduled_task_run_status_check'")
        if "'skipped'" not in cdef or str(cval) not in ("t", "true", "True"):
            bad.append(f"scheduled_task_run_status_check 未含 skipped 或未 VALIDATE: {cdef[:120]}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"CHECK 约束查询失败 {type(exc).__name__}")
    # G-4（CL-20261226-42）非 DR 脚本收编 + CL-20261226-204 DR 演练脚本收编完成：
    # 全部 7 个 crontab 运维任务 target 均须为仓内路径，DR 另钉死精确 target 与节奏防回退。
    try:
        g4_rows = {r[0]: (r[1], r[2], r[3]) for r in c.rows(
            "SELECT task_id, executor, coalesce(target, ''), coalesce(schedule, '') "
            "FROM ops.scheduled_task WHERE task_id IN ("
            "'cron_ops_monitor', 'cron_ops_monitor_daily', 'cron_ops_cleanup', "
            "'cron_weekly_pgdump', 'cron_backup_health_daily', 'cron_manual_tunnel_url_sync', "
            "'cron_dr_restore_drill')"
        )}
        need_g4 = (
            "cron_ops_monitor", "cron_ops_monitor_daily", "cron_ops_cleanup",
            "cron_weekly_pgdump", "cron_backup_health_daily", "cron_manual_tunnel_url_sync",
            "cron_dr_restore_drill",
        )
        for tid in need_g4:
            rec = g4_rows.get(tid)
            if rec is None:
                bad.append(f"G-4 字典缺行 {tid}")
                continue
            ex, tgt, sched = rec
            if ex != "crontab" or len(sched.split()) != 5:
                bad.append(f"{tid} executor/schedule 异常: {ex}/{sched!r}")
            if ("/opt/" in tgt) or ("/home/ubuntu/" in tgt) or ("/Docker/qhyc/" not in tgt and not tgt.startswith("scripts/ops/")):
                bad.append(f"{tid} target 未收编仓内: {tgt!r}")
        if g4_rows.get("cron_manual_tunnel_url_sync", ("", "", ""))[2] != "* * * * *":
            bad.append("cron_manual_tunnel_url_sync schedule 非 * * * * *")
        dr_rec = g4_rows.get("cron_dr_restore_drill")
        if (dr_rec is None or dr_rec[0] != "crontab"
                or dr_rec[1] != "scripts/ops/dr_restore_drill.sh" or dr_rec[2] != "10 5 * * 0"):
            bad.append(f"DR 字典未按仓内收编口径对齐（须 crontab + target='scripts/ops/dr_restore_drill.sh' "
                       f"+ schedule='10 5 * * 0'）: {dr_rec!r}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"G-4 收编核对失败 {type(exc).__name__}: {str(exc)[:100]}")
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
        if ex == "apscheduler" and (sched or "").strip().lower() == "manual":
            bad.append(f"{tid} executor=apscheduler 但 schedule='manual' 假标签（S3 要求真实节奏或显式 non-cron:/interval: 规格）")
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
    """代码开关（cfg_feature_switch）与字典开关（ops.scheduled_task）按 JobDef.switch_key 精确同向。

    CL-20261226-36（S3）重做：弃用 ``replace(switch_key, '_enabled', '')`` 名字拼接，
    改由 ``JobCatalog`` 显式导出 ``(job_id, switch_key, switch_mode)`` VALUES 表精确连接：
      · ``switch_mode='registration'``：开关控制是否注册进目录，要求 ``bool(sw) == bool(tk)``
        （字典行缺失 tk=NULL 也记冲突，防「开关开、目录/字典却摘掉」）；
      · ``switch_mode='internal'``：作业常驻注册、函数内部自检开关，只禁止 ``sw=True AND tk=False``
        的「假开」（允许 ``sw=False, tk=True`` 常驻空转与 ``sw=False, tk=False`` 双关）；
      · ``cfg_feature_switch`` 表中不存在的开关键（走 env/默认回退，如 ``factor_value_enabled``）
        由 ``JOIN cfg_feature_switch`` 自然跳过，不误判 FAIL；要求分母 ``len(rows) > 0`` 防空集假绿。
    """
    import re as _re  # noqa: PLC0415

    from app.jobs.catalog import build_job_catalog  # noqa: PLC0415

    pairs = sorted({(jd.job_id, jd.switch_key, jd.switch_mode) for jd in build_job_catalog()
                    if jd.switch_key})
    for tid, skey, mode in pairs:
        if not (_re.fullmatch(r"[A-Za-z0-9_]+", tid) and _re.fullmatch(r"[A-Za-z0-9_]+", skey)
                and mode in ("registration", "internal")):
            return False, "开关表与任务字典同向", "非法 switch 绑定", f"{tid}/{skey}/{mode}"
    if not pairs:
        return False, "开关表与任务字典同向", "JobCatalog switch_key 绑定为空", "分母为空拒绝真空 PASS"

    values_sql = ", ".join(f"('{t}', '{k}', '{m}')" for t, k, m in pairs)
    rows = c.rows(f"""
        SELECT p.task_id, p.switch_key, p.switch_mode, s.enabled AS sw, t.enabled AS tk
        FROM (VALUES {values_sql}) AS p(task_id, switch_key, switch_mode)
        JOIN cfg_feature_switch s ON s.switch_key = p.switch_key
        LEFT JOIN ops.scheduled_task t ON t.task_id = p.task_id
        ORDER BY p.task_id
    """)
    bad: list[str] = []
    for tid, skey, mode, sw, tk in rows:
        sw_b = bool(sw)
        tk_b = None if tk is None else bool(tk)
        if mode == "registration":
            if tk_b is None or sw_b != tk_b:
                bad.append(f"{skey}={sw_b} vs {tid}={tk_b}(registration)")
        elif mode == "internal":
            if sw_b and tk_b is not True:
                bad.append(f"{skey}={sw_b} vs {tid}={tk_b}(internal假开)")
    ok = (not bad) and len(rows) > 0
    return ok, "开关表与任务字典按显式 switch_key 同向", (
        f"显式VALUES绑定 {len(pairs)} 项，表内比对 {len(rows)} 对（非空分母），冲突 {len(bad)}"
    ), ("双开关打架：" + "; ".join(bad) if bad else ("比对为空" if not rows else ""))


def _c_weekly_dow(c: Ctx) -> tuple[bool, str, str, str]:
    """DB cron 的真实触发星期必须与代码声明的意图一致（CL-20261109-21 扩展）。

    旧实现只查「三个周度作业星期位 != 6」，挡不住 `1-5` 这种范围错位：
    `0 17 * * 1-5` 本意工作日，在 CronTrigger.from_crontab 里是周二~周六，
    于是每个周一 inventory 都不跑（11-02、11-09 无流水），数据静默断供。
    现在对**全部带星期位的合法 5 段** apscheduler 作业（排除 interval:/non-cron: 非 cron 规格），直接算真实触发星期集合比对。
    """
    from apscheduler.triggers.cron import CronTrigger  # noqa: PLC0415
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    tz = ZoneInfo("Asia/Shanghai")
    rows = c.rows("""
        SELECT task_id, schedule FROM ops.scheduled_task
        WHERE enabled AND executor = 'apscheduler'
          AND cardinality(regexp_split_to_array(btrim(schedule), '\\s+')) = 5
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


def _c_schedule_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """调度频率只有一个真相：字典 schedule 必须等于代码节奏（CL-20261109-07）。

    `_reregister_schedules_from_db()` 在启动时用 `ops.scheduled_task.schedule`
    （**executor='apscheduler' 的行**）覆盖代码里的 `CronTrigger`，字典赢。实测：

      · `fusion_scan` 字典 `1,31 * * * *` vs 代码 `5,35` → 回切 V3.4 会在 :01
        触发，早于 :00 的 hourly_collect 落盘（读到的是上一根）；
      · `v5x_scan` 字典 `unknown` → **靠两条巧合幸存**：executor='manual' 不被
        读取，且 'unknown' 不是 5 段 cron。谁"顺手补一条合法 cron"，双跑就静默
        变单跑，11:15 / 14:15 两根非整点 bar 永远不被评估（CL-20261108-28 栽过）。

    断言四面（都是「此刻可判」；CL-20261226-28 起 V3.4 fusion_scan 正式退役）：
      1. `v5x_scan` 的字典值 == 由 `SCAN_MINUTES` 推出的 crontab（同源，不另抄）；
      2. 退役的 `fusion_scan` 在 `ops.scheduled_task.enabled=false` 且 `scheduler.py`
         无 `add_job(id='fusion_scan')`（反向钉死退役，防回流双跑）；
      3. `v5x_snapshot`（S3 起如实登记为 apscheduler）必须：字典 schedule 非空、
         且经 APScheduler `CronTrigger.from_crontab` 解析后的未来 6 次触发时刻
         与 `JobCatalog` 中代码 `JobDef` 触发器**逐秒相等**（星期/时分真对拍，
         不再靠 `executor` 或字符串形态猜测星期位语义），且 `meta.code_cron` 非空。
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
    # CL-20261226-28：V3.4 fusion_scan 正式退役，只保留 v5x_scan 的节奏对齐要求；
    # fusion_scan 改为反向断言「字典停用 + 代码无注册」，防止退役后回流双跑。
    expected = {"v5x_scan": scan_cron}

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

    fusion_row = c.rows(
        "SELECT enabled FROM ops.scheduled_task WHERE task_id = 'fusion_scan'")
    fusion_enabled = bool(fusion_row[0][0]) if fusion_row else None
    observed.append(f"fusion_scan.enabled={fusion_enabled!r}")
    if fusion_enabled is not False:
        bad.append("退役作业 fusion_scan 在 ops.scheduled_task 未停用(enabled!=false)")

    try:
        from app.jobs.source_tree import count_job_declarations
        fusion_add_jobs = count_job_declarations(Path(__file__).resolve().parents[2], "fusion_scan")
        observed.append(f"fusion_add_job={fusion_add_jobs}")
        if fusion_add_jobs != 0:
            bad.append(f"scheduler.py 仍注册 {fusion_add_jobs} 个 id='fusion_scan' 的 add_job（退役回流）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"scheduler.py AST 检查失败：{type(exc).__name__}: {exc}")

    # v5x_snapshot：S3 起由 apscheduler 直接承载，按真实触发时刻序列与代码对拍
    if "v5x_snapshot" not in got:
        bad.append("v5x_snapshot 未登记到 ops.scheduled_task")
    else:
        have, executor, code_cron = got["v5x_snapshot"]
        observed.append(f"v5x_snapshot={have!r}/{executor} code_cron={bool(code_cron)}")
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            from apscheduler.triggers.cron import CronTrigger
            from app.jobs.catalog import build_job_catalog

            code_trig = next(jd.trigger for jd in build_job_catalog()
                             if jd.job_id == "v5x_snapshot")
            db_trig = CronTrigger.from_crontab(have, timezone=ZoneInfo("Asia/Shanghai"))
            now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))

            def _seq(tr):
                out, prev, cur = [], None, now_sh
                for _ in range(6):
                    nxt = tr.get_next_fire_time(prev, cur)
                    out.append(nxt)
                    prev = cur = nxt
                return out

            seq_code, seq_db = _seq(code_trig), _seq(db_trig)
            same = seq_code == seq_db and seq_db[0] is not None
            observed.append(f"v5x_snapshot_fire_seq_equal={same}")
            if not same:
                bad.append(f"v5x_snapshot 字典触发序列与代码不一致: DB={seq_db[:2]} vs code={seq_code[:2]}")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"v5x_snapshot 触发序列对拍失败: {type(exc).__name__}: {exc}")
        if not code_cron:
            bad.append("v5x_snapshot 缺少 meta.code_cron（真实节奏的意图丢了）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。字典与代码分叉 = 作业在没人预期的时间跑（CL-20261109-07）")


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
        from app.jobs.source_tree import get_function_source, has_registered_job
        body = get_function_source(root, "_reap_stale_running_periodic")
        if not body:
            bad.append("scheduler.py 未定义 _reap_stale_running_periodic")
        else:
            obs.append("函数已定义")
        if not has_registered_job(root, "reap_stale_running_periodic"):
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
        row = c.rows(SQL_COMMON['K01'])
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
        rows = c.rows(SQL_COMMON['K01'])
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
    # CL-20261228-13：从 AST 字符串常量提取 daily_bar SQL，避免脆弱的逐行字符串
    # 匹配；同时钉住时间剪枝，防 /health 8~9s 超时（S2 回执探针）回归。
    import ast as _ast
    sql_literals = [
        n.value for n in _ast.walk(_ast.parse(src))
        if isinstance(n, _ast.Constant) and isinstance(n.value, str)
        and "daily_bar" in n.value
    ]
    if not any(("symbol IN :targets" in s or "symbol = ANY(:targets)" in s)
               for s in sql_literals):
        bad.append("未用目标品种集过滤 daily_bar")
    if not any("trade_date >= :cutoff" in s for s in sql_literals):
        bad.append("缺 trade_date >= :cutoff 时间剪枝（CL-20261228-13）")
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


def _c_guard_utc_semi_open(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-14：守卫按日过滤 l0_raw.minute_bar 必须走 UTC 半开区间。

    静态钉死写法 + 数据侧边界语义验证（防回退到 112 s/次的全表扫）。
    """
    label = "守卫分钟表按日过滤走 UTC 半开区间（CL-20261225-14）"
    src = guard_source()
    bad: list[str] = []
    if "_sh_day_utc_bounds" not in src:
        bad.append("缺少 _sh_day_utc_bounds helper")
    _bad_needle = "(b.ts AT TIME ZONE 'Asia/Shanghai')::date = CAST(:target AS date)"
    n_bad_text = src.count(_bad_needle)
    n_bad = ast_str_count(src, _bad_needle)
    if n_bad > 1:  # 1 次为本守卫自身的静态检查字面量
        bad.append("仍有时区函数包裹列的按日谓词")
    n_semi_text = src.count("b.ts >= :lo AND b.ts < :hi")
    n_semi = ast_str_count(src, "b.ts >= :lo AND b.ts < :hi")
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
    return (not bad), label, (
        f"semi_open_calls={n_semi}(文本{n_semi_text}) bad={n_bad}(文本{n_bad_text}) boundary_drift={drift}"
    ), (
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
    from app.jobs.source_tree import read_scheduler_sources
    sch = read_scheduler_sources(root)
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

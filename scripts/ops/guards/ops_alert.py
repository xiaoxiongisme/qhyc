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
      1) 最近 3 条真实投递连续失败 → FAIL（通道当前不通）；
      2) 近 2h 有失败且 channel='none'（未落 spool = 真丢失风险）→ FAIL；
      3) 近 2h 真实投递失败 > 5 条 → FAIL（失败风暴）；
      4) spool 积压超上限或最旧超 SPOOL_MAX_AGE_HOURS → FAIL（降级也失效）。
    24h 失败率只入 observed 供日报观察，不做永久红：历史波动不该天天报警。
    CL-20261229-06：channel='client_blocked'（客户端预算/门控拦截，0 次 HTTP 请求）
    属主动限流而非投递失败，分子分母与连败序列一并剔除，仅以 client_blocked_2h 观测展示。
    """
    label = "推送投递健康（无连续失败/2h无丢失/spool不超限）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        row = c.rows("""
            SELECT count(*) FILTER (WHERE sent_at > now() - interval '2 hours'
                                      AND NOT ok AND channel <> 'client_blocked'),
                   count(*) FILTER (WHERE sent_at > now() - interval '24 hours'
                                      AND NOT ok AND channel <> 'client_blocked'),
                   count(*) FILTER (WHERE sent_at > now() - interval '24 hours'
                                      AND channel <> 'client_blocked'),
                   count(*) FILTER (WHERE sent_at > now() - interval '2 hours'
                                      AND NOT ok AND channel = 'none'),
                   count(*) FILTER (WHERE sent_at > now() - interval '2 hours'
                                      AND channel = 'client_blocked')
            FROM ops.push_send_ledger
        """)
        f2, f24, t24, lost2, cb2 = (tuple(row[0]) if row else (0, 0, 0, 0, 0))
        last = c.rows("""
            SELECT ok FROM ops.push_send_ledger
            WHERE channel NOT IN ('suppressed', 'client_blocked')
            ORDER BY id DESC LIMIT 3
        """)
        streak = 0
        for (ok,) in last:
            if ok:
                break
            streak += 1
        rate = (int(f24) / int(t24) * 100.0) if int(t24 or 0) else 0.0
        obs.append(f"24h失败={int(f24)}/{int(t24)}({rate:.1f}%) 2h失败={int(f2)} 连败={streak}"
                   f" 2h客户端拦截={int(cb2 or 0)}")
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
    # CL-20261229-02：通道状态机（paused_until 期间 0 请求）——暂停中即 FAIL，
    # 需要人工关注（900 会按日自动解除，持续到次日仍暂停说明账号受限未恢复）。
    try:
        ch = c.rows(
            "SELECT (paused_until IS NOT NULL AND paused_until > now()), "
            "coalesce(pause_reason, '') FROM ops.push_channel_state "
            "WHERE channel = 'pushplus'")
        if ch and ch[0][0]:
            obs.append(f"channel=paused:{ch[0][1]}")
            bad.append(f"推送通道暂停中（{ch[0][1]}）——平台受限，暂停期 0 请求待恢复")
        else:
            obs.append("channel=active")
    except Exception:  # noqa: BLE001 —— 迁移 149 未执行时降级为不可观察，不误红
        obs.append("channel_state=na")
    return (not bad), label, " ".join(obs), "；".join(bad)


def _c_signal_writer_unique(c: Ctx) -> tuple[bool, str, str, str]:
    rows = c.rows("SELECT source, count(*) FROM fusion_signal_log GROUP BY 1")
    got = {r[0]: r[1] for r in rows}
    return len(got) <= 1, "融合信号单一写入方", (
        f"{len(got)} 个 source：{got}"), (
        "出现多个写入方 → 无法证明信号纯由策略产生" if len(got) > 1 else "")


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
      · 调度源树定义了 _multiplier / _pnl_yuan / _fmt_money 三个符号；
      · _heartbeat_rows 真实产出 pnl_yuan，_row_line 与 _format_push 真实消费渲染；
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
            from app.jobs.source_tree import (
                find_function_file, get_function_source, iter_scheduler_trees,
            )
            defined = {n.name for t in iter_scheduler_trees(root)
                       for n in t.body if isinstance(n, ast.FunctionDef)}
            need = ("_multiplier", "_pnl_yuan", "_fmt_money")
            miss = [n for n in need if n not in defined]
            observed.append("symbols=" + ("ok" if not miss else f"missing{miss}"))
            if miss:
                bad.append(f"推送盈亏符号缺失 {miss}")

            def _calls_name(fn_src: str, name: str) -> bool:
                if not fn_src:
                    return False
                t = ast.parse(fn_src)
                return any(
                    isinstance(n, ast.Call) and (
                        (isinstance(n.func, ast.Name) and n.func.id == name)
                        or (isinstance(n.func, ast.Attribute) and n.func.attr == name))
                    for n in ast.walk(t)
                )

            def _dict_key_from_call(fn_src: str, key: str, call_name: str) -> bool:
                if not fn_src:
                    return False
                t = ast.parse(fn_src)
                return any(
                    isinstance(k, ast.Constant) and k.value == key
                    and isinstance(v, ast.Call) and isinstance(v.func, ast.Name)
                    and v.func.id == call_name
                    for d in ast.walk(t) if isinstance(d, ast.Dict)
                    for k, v in zip(d.keys, d.values)
                )

            # CL-20261226-34（S2）：退役死代码 _fusion_scan_job 已删；不再靠「调用≥2次」
            # 凑数，改为精确断言活链路的生产端与消费端：
            #   ① 生产：_heartbeat_rows 将 _pnl_yuan(...) 真实写入字典 "pnl_yuan" 键；
            #   ② 持仓行消费：_row_line 以 _fmt_money 渲染 pnl_yuan；
            #   ③ 汇总与信号消费：_format_push 汇总持仓 pnl_yuan 且渲染信号 pnl_yuan。
            prod_ok = _dict_key_from_call(
                get_function_source(root, "_heartbeat_rows"), "pnl_yuan", "_pnl_yuan")
            row_src = get_function_source(root, "_row_line")
            row_ok = _calls_name(row_src, "_fmt_money") and "pnl_yuan" in row_src
            fmt_src = get_function_source(root, "_format_push")
            fmt_ok = _calls_name(fmt_src, "_fmt_money") and fmt_src.count("pnl_yuan") >= 2
            f_p = find_function_file(root, "_pnl_yuan")
            observed.append(
                f"producer={prod_ok},row={row_ok},summary_signal={fmt_ok},"
                f"defined_in={f_p.relative_to(root).as_posix() if f_p else None}"
            )
            if not (prod_ok and row_ok and fmt_ok):
                bad.append(
                    f"pnl_yuan 活链路生产/消费未接线（producer={prod_ok}, row={row_ok}, "
                    f"summary_signal={fmt_ok}）")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"推送盈亏 AST 解析失败：{type(exc).__name__}: {exc}")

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

    # CL-20261226-20：AST 钉住反乒乓两轮确认函数真实接线（防表建了没人调）
    fn_sd = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_should_send_digest"), None)
    if fn_sd is None or not any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "_digest_pending_confirm" for n in ast.walk(fn_sd)
    ):
        bad.append("_should_send_digest 未调用 _digest_pending_confirm 消抖")
    else:
        obs.append("两轮确认消抖真接线")

    # 库内核查（铁律#6：衡量此刻窗口内是否有重复乒乓，不拿 24h 历史流水凑数）：
    # 近 6h 推送 ≤3 且同 fingerprint 重复数 = 0；近 24h 总数仅作观测展示。
    try:
        tbl = c.rows(SQL_COMMON['K16'])[0][0]
        ptbl = c.scalar("SELECT to_regclass('ops.alert_digest_pending') IS NOT NULL")
        if not tbl:
            bad.append("ops.notify_dedup 未建")
        if not ptbl:
            bad.append("ops.alert_digest_pending 消抖表未建")
        else:
            r6 = c.rows("""
                SELECT count(*), count(*) - count(DISTINCT fingerprint)
                FROM ops.notify_dedup
                WHERE kind='alert_digest' AND sent_at >= now() - interval '6 hours'
            """)[0]
            n6, dup6 = int(r6[0] or 0), int(r6[1] or 0)
            n24 = int(c.scalar("""
                SELECT count(*) FROM ops.notify_dedup
                WHERE kind='alert_digest' AND sent_at >= now() - interval '24 hours'
            """) or 0)
            if n6 > 3 or dup6 > 0:
                bad.append(f"近 6h digest 推送 {n6} 条/重复指纹 {dup6} 次（乒乓刷屏复发）")
            obs.append(f"近6h留痕={n6} dup_fp={dup6} 近24h={n24}(观测)")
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


def _c_deploy_mark_head(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-11：部署标记写入逻辑必须在满额时仍保留新首行。

    2026-12-09 实证：`.deployed_sha` 满 41 行时，旧版
    `{ printf 新首行; cat 全部旧行 } | tail -n 41` 会丢掉新首行（新1+旧41=42，
    tail-41 取后 41 行恰好留下旧首行），C5 永远漂移。修复=先把旧内容裁到 40 行
    再 prepend 新首行。本守卫静态钉死正确写法，行为层由 check_git_prod_sync C5 覆盖。
    """
    import ast  # noqa: PLC0415

    label = "部署标记满额时仍写新首行（head -n 40 prepend，非 tail-41）"
    p = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "publish.py"
    src = p.read_text(encoding="utf-8", errors="ignore") if p.is_file() else ""
    bad: list[str] = []
    if "head -n 40 {DEPLOY_MARK}" not in src:
        bad.append("publish.py 未用 head -n 40 裁剪旧标记（满额时会丢新首行）")
    if "| tail -n 41 > {DEPLOY_MARK}.tmp" in src:
        bad.append("publish.py 仍用旧的 tail-41 写法（CL-20261209-11 已证伪）")
    # CL-20261226-203：升级为 AST + 真实函数行为断言（不再用脆弱 "{head}" 子串匹配）。
    # 1) AST 断言 .deployed_sha 首行 printf 写入的是 40 位完整变量 head_full（非 7 位 head）
    printf_names: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.JoinedStr):
            consts = "".join(v.value for v in node.values
                             if isinstance(v, ast.Constant) and isinstance(v.value, str))
            if "printf" in consts:
                printf_names |= {v.value.id for v in node.values
                                 if isinstance(v, ast.FormattedValue)
                                 and isinstance(v.value, ast.Name)}
    if "head_full" not in printf_names:
        bad.append(f"publish.py printf 写入未用完整 head_full（AST 见变量={sorted(printf_names)}）")
    # 2) 行为断言：真实加载 publish.py 纯函数，直接验证「SHA+时间戳整行」不会误判未收口
    behav_ok = False
    try:
        pub = _load_script_module("qhyc_publish_mark_guard", "scripts/ops/publish.py")
        h1 = "cb526f2a067ed71ebd9856bf14c5f04be63f03a7"
        h2 = "ad494065844353ec4246f0539cbb04756485621b"
        checks = [
            pub._is_deploy_mark_pending(f"{h1} 2026-12-26T15:06:43Z\n", h1) is False,
            pub._is_deploy_mark_pending(f"{h1[:7]} 2026-12-26T15:06:43Z\n", h1) is False,
            pub._is_deploy_mark_pending(f"{h1} 2026-12-26T15:06:43Z\n", h2) is True,
            pub._is_deploy_mark_pending("", h1) is True,
        ]
        behav_ok = all(checks)
        if not behav_ok:
            bad.append(f"_is_deploy_mark_pending 行为断言失败: {checks}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"加载 publish.py 行为断言异常: {type(exc).__name__}: {exc}")
    obs = (f"head40={'head -n 40 {DEPLOY_MARK}' in src} "
           f"old_tail41={'| tail -n 41 > {DEPLOY_MARK}.tmp' in src} "
           f"ast_head_full={'head_full' in printf_names} behav_ok={behav_ok}")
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
        from app.jobs.source_tree import read_scheduler_sources
        sch = ast.parse(read_scheduler_sources(root))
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
        tbl = c.rows(SQL_COMMON['K16'])[0][0]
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
        from app.jobs.source_tree import has_registered_job, read_scheduler_sources
        sch = ast.parse(read_scheduler_sources(root))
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
        if not has_registered_job(root, "v5x_hourly_brief"):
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
        # CL-20261229-02：通道状态机接线（暂停/滑窗门控/返回码分类）
        missing = [n for n in ("ops.push_channel_state", "_channel_try_reserve",
                               "minute_request_limit", "code=900",
                               "_channel_record_result",
                               # CL-20261229-04：重放保留交易信号优先级 + 收盘汇总去重
                               "_base_source", "_SNAPSHOT_SOURCES",
                               # CL-20261229-06：客户端拦截与真实投递失败分账
                               "CHANNEL_CLIENT_BLOCKED", "_CLIENT_BLOCK_OUTCOMES") if n not in pp]
        if missing:
            bad.append(f"pushplus.py 缺通道治理接线 {','.join(missing)}")
        else:
            obs.append("通道状态机真接线")
        # CL-20261229-04：告警紧急级分层（仅交易链路作业失败即时 CRIT）
        if "URGENT_JOB_IDS" not in al or "is_urgent_job" not in al:
            bad.append("alerting.py 缺交易链路作业紧急级分层（URGENT_JOB_IDS/is_urgent_job）")
        else:
            obs.append("告警紧急级分层真接线")
        rp = (root / "scripts" / "ops" / "push_spool_replay.py").read_text(
            encoding="utf-8", errors="ignore")
        rp_missing = [n for n in ("SPOOL_ALERT_STALE_MINUTES",
                                  "_fold_stale_alert_messages", '"folded"')
                      if n not in rp]
        if rp_missing:
            bad.append(f"spool 重放缺过期告警折叠接线 {','.join(rp_missing)}")
        else:
            obs.append("过期告警折叠真接线")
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


def _c_kpi_snapshot_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261209-06：每日快照必须真的在产出，且六层齐全。

    这是「现在的行为」断言而非历史凑数：只看最新快照日的层数与行数，
    并限制写入时间不超过 26 小时（跨时区/调度延迟的容差）。
    六层缺一层即视为失效 —— 否则某层被悄悄删掉也不会有人发现。
    """
    label = "六维 KPI 每日快照新鲜且六层齐全"
    day = c.scalar(SQL_COMMON['K03'])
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
    from app.jobs.source_tree import find_function_def, has_registered_job
    job_id = has_registered_job(root, "kpi_daily_snapshot") and find_function_def(root, "_kpi_daily_snapshot_job") is not None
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
    from app.jobs.source_tree import get_function_source
    _kpi_job_src = get_function_source(root, "_kpi_daily_snapshot_job")
    if '"ops" / "kpi_daily_snapshot.py"' not in _kpi_job_src:
        bad.append("作业内脚本路径未含 ops/ 子目录（CL-20261215-03 回归）")
    if '_scripts_dir() / "kpi_daily_snapshot.py"' in _kpi_job_src:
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
    day = c.scalar(SQL_COMMON['K03'])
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
    day = c.scalar(SQL_COMMON['K03'])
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
    if True:
        from app.jobs.source_tree import get_function_source
        # 只检查 _kpi_daily_snapshot_job 函数体内有 timeout=
        fn = get_function_source(root, "_kpi_daily_snapshot_job")
        if "timeout=600" not in fn:
            bad.append("调度器快照作业缺 subprocess timeout=600（双重保险丢失）")
    observed = (f"statement_timeout={'有' if p_to >= 0 else '无'} "
                f"before_collect={'是' if 0 <= p_to < p_collect else '否'} "
                f"subprocess_timeout={'有' if 'timeout=600' in fn else '无'}")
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
    day = c.scalar(SQL_COMMON['K03'])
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

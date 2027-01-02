# -*- coding: utf-8 -*-
"""misc 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _has_add_job_id(source: str, job_id: str) -> bool:
    """AST 判断源码里是否有 ``add_job(..., id=<job_id>)`` 调用（忽略注释/字符串字面量）。"""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        fname = fn.attr if isinstance(fn, ast.Attribute) else (
            fn.id if isinstance(fn, ast.Name) else "")
        if fname != "add_job":
            continue
        for kw in node.keywords:
            if kw.arg == "id" and isinstance(kw.value, ast.Constant) and kw.value.value == job_id:
                return True
    return False


def _c_v5x_push_channel(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-06：V5X 推送必须①带备用通道 ②保留补发队列 ③返回 n_unsent。

    V5X 已是**唯一**推送源，推送可靠性等价于策略可用性。三处退化全部发生在
    「从 V3.4 移植时漏抄」，而不是设计取舍：

      · **备用通道**：`scheduler.py:771` 的 V3.4 推送传了
        `settings.fusion.fallback_webhook`，V5X 只传了 (title, content)
        → pushplus 限流/故障时没有降级路径。
      · **补发队列**：`_persist` 用 `ON CONFLICT (dedupe_key) DO NOTHING`，
        推送失败时那一行**已经落库**，下一轮 `_persist` 返回空。若只推「本轮新增」，
        这条信号**永远不会再发** —— pushplus 抖一下 = 信号永久丢失，而用户侧
        看到的是「这个小时没信号」。
      · **失败可观测**：见 `_c_v5x_push_failure_loud`。

    为什么断言源码而不是查数据：数据侧只有在真出故障后才有 `notify_ok=false`
    的痕迹，而那时候信号已经丢了。改坏当场红才有意义。
    """
    label = "V5X 推送带备用通道 + 失败可补发（CL-20261109-06）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        p = root / "app" / "strategies" / "v5x" / "live.py"
        src = p.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)

        n_call = n_ok = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if name != "send_notify":
                continue
            n_call += 1
            has_pos = len(node.args) >= 3
            has_kw = any(k.arg == "fallback_webhook" for k in node.keywords)
            if has_pos or has_kw:
                n_ok += 1
            else:
                bad.append(
                    f"live.py:{node.lineno} send_notify 未传 fallback_webhook → "
                    f"pushplus 故障时无降级通道")
        observed.append(f"send_notify_calls={n_call} with_fallback={n_ok}")
        if n_call == 0:
            bad.append("live.py 找不到 send_notify 调用（推送被删掉了？）")

        has_requeue = ("notify_ok IS NOT TRUE" in src) and ("source = 'live'" in src)
        observed.append(f"requeue={'yes' if has_requeue else 'no'}")
        if not has_requeue:
            bad.append(
                "live.py 缺少未送达补发查询（notify_ok IS NOT TRUE 且 source='live'）"
                " → 推送失败的信号永远不会再发")

        if '"n_unsent"' not in src and "'n_unsent'" not in src:
            bad.append("run_v5x_scan 未返回 n_unsent → 调度层无法区分"
                       "「有信号但没送达」与「本轮没信号」")

        # 回写标记必须用库里的 key：dedupe_key 里嵌着 bar_ts，落库时是 pandas
        # Timestamp、读回来是 datetime，重算不保证一致 → UPDATE 匹配 0 行 →
        # 信号永远标不成「已送达」，窗口内每轮重推（2026-11-09 实测抓到的 bug）。
        if "stored_key" not in src:
            bad.append("live.py 缺少 stored_key → 从库读回的信号会重算 dedupe_key，"
                       "标记匹配 0 行导致无限重推")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(observed), ("" if not bad else "；".join(bad))


def _c_v5x_push_failure_loud(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-06：V5X 作业失败必须外抛，不能 `logger.exception` 后吞掉。

    `ops.scheduled_task_run` 的 success 判据是 apscheduler 的
    `EVENT_JOB_EXECUTED` —— **只要作业函数没抛异常就记 success**。
    2026-11-07 的 pgconn.py 误删事故里，9 个脚本连续 ImportError、流水仍
    11 次全绿，就是这么来的（代码里 9 处 `logger.warning` 写得明明白白，
    监控一条都没报）。2026-11-08 的 V5X 作业又写了一模一样的结尾：
    `except Exception: logger.exception(...)`。

    断言两件事：
      · 至少有 2 处 raise —— 扫描异常外抛 + 推送失败升级；
      · 函数体里出现 `pushed` —— 否则推送失败会被记成 success。
    """
    label = "V5X 扫描作业失败必须外抛（否则流水全绿而信号全丢）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        from app.jobs.source_tree import read_scheduler_sources
        src = read_scheduler_sources(root)
        tree = ast.parse(src)

        seg = ""
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == "_v5x_scan_job":
                seg = ast.get_source_segment(src, node) or ""
                break

        n_raise = 0
        if seg:
            try:
                # 用 AST 数 ast.Raise 节点，不能用字符串 count：
                # 裸 `raise`（重新抛出）后面紧跟换行，count("raise ") 会漏掉它。
                n_raise = sum(1 for x in ast.walk(ast.parse(seg))
                              if isinstance(x, ast.Raise))
            except SyntaxError:
                n_raise = seg.count("raise ")
        observed.append(f"found={'yes' if seg else 'no'} raise={n_raise}")
        if not seg:
            bad.append("scheduler.py 找不到 _v5x_scan_job（改名了？断言需同步）")
        else:
            if n_raise < 2:
                bad.append(
                    f"_v5x_scan_job 里 raise 只有 {n_raise} 处，应 ≥2："
                    f"扫描异常外抛 + 推送失败升级为任务失败")
            if "pushed" not in seg:
                bad.append("_v5x_scan_job 未判断 pushed → 推送失败会被 "
                           "EVENT_JOB_EXECUTED 记成 success")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(observed), ("" if not bad else "；".join(bad))


def _c_v5x_push_single_channel(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-06 / CL-20261129-11：推送必须有**有效降级路径**。

    不是假想风险，2026-11-06 真实发生过：当天 `[alert]` 逐条推送 206 条，
    击穿 pushplus 账号额度后返回 `code=900 用户账号使用受限`，把**共用同一
    token 的交易信号**一起打成静默 —— `fusion_push_log` 从 11-06 11:01 起
    连续 7 条 `delivered=f via=none`，直到 11-08 才恢复。用户侧看到的是
    「这两天没信号」，实际是「信号发不出去」。

    判据演进（CL-20261129-11，用户 2026-11-29 拍板）：
      旧判据 = `fusion.fallback_webhook` 非空。生产实测为空且用户决定不引入
      外部 webhook，若继续按旧判据则永远 FAIL，等于把"已知缺陷"变成"永久噪声"。
      新判据 = **存在任一有效的非 pushplus 送达路径**，满足其一即 PASS：
        ① `fallback_webhook` 已配置（真·双通道，最优）；
        ② spool 信箱降级已**真接线**：`send_notify` 失败落盘 + 重放脚本存在
           + 调度器注册了 `push_spool_replay` 作业 + 积压未超期。

    ⚠️ 必须说清的边界：②只把「静默丢失」降级为「延迟送达」，**防不了账号级
    封禁期间的持续失败**（封禁期重放同样失败，消息积压到恢复后一起补发）。
    真消除单点只有 ①。因此 observed 里始终标注 `webhook=empty`，不掩饰。

    定 warn 而非 block：这是配置/降级能力选择，不是代码缺陷。
    """
    label = "推送存在有效降级路径（webhook 双通道 或 spool 信箱）"
    bad: list[str] = []
    observed: list[str] = []
    root = Path(__file__).resolve().parents[2]

    fb = ""
    try:
        from app.core.config import get_settings

        fb = getattr(get_settings().fusion, "fallback_webhook", "") or ""
        observed.append(f"webhook={'set' if fb else 'empty'}")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"读取配置失败 {type(exc).__name__}: {exc}")

    # ---- ① 最优解：真·双通道
    if fb:
        observed.append("降级路径=webhook（独立于 pushplus 额度）")
        return True, label, " ".join(observed), ""

    # ★ 报告列宽 26 字符，积压数必须紧跟 webhook 出现，否则会被切掉——
    #   而"积压多少、最旧多久"正是判断降级是否真的在工作的第一眼信息。
    try:
        from app.notify.pushplus import (
            SPOOL_MAX_AGE_HOURS,
            SPOOL_MAX_PENDING,
            spool_stats,
        )

        st = spool_stats()
        pending = int(st.get("pending", 0))
        oldest = float(st.get("oldest_hours", 0) or 0)
        observed.append(f"积压={pending} 最旧={oldest:.1f}h")
        if pending < 0:
            bad.append(f"spool 目录不可读: {st.get('error')}")
        elif pending > SPOOL_MAX_PENDING:
            bad.append(f"spool 积压 {pending} 超上限 {SPOOL_MAX_PENDING}"
                       f"（推送持续不通或重放未跑）")
        elif pending and oldest > SPOOL_MAX_AGE_HOURS:
            bad.append(f"spool 最旧消息已积压 {oldest:.1f}h > {SPOOL_MAX_AGE_HOURS:.0f}h"
                       f"（重放未生效 = 降级路径实际失效）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"spool 状态读取失败 {type(exc).__name__}: {str(exc)[:100]}")

    # ---- ② 退一步：spool 信箱。必须三处都真接线，只改注释不算
    try:
        nt = (root / "app" / "notify" / "pushplus.py").read_text(
            encoding="utf-8", errors="ignore")
        if "spool_write(" not in nt or "SPOOL_DIR" not in nt:
            bad.append("send_notify 未接线 spool 落盘（失败消息仍直接丢弃）")
        else:
            observed.append("落盘✓")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"pushplus.py 检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    try:
        rp = root / "scripts" / "ops" / "push_spool_replay.py"
        if not rp.exists():
            bad.append("缺 scripts/ops/push_spool_replay.py（落盘了没人重放 = 变相丢弃）")
        else:
            src = rp.read_text(encoding="utf-8", errors="ignore")
            if "send_notify(" not in src:
                bad.append("重放脚本未调用 send_notify（不会真的发出去）")
            else:
                observed.append("重放✓")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"重放脚本检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    try:
        from app.jobs.source_tree import has_registered_job
        if not has_registered_job(root, "push_spool_replay"):
            bad.append("调度器未注册 push_spool_replay 作业（脚本永不被调用）")
        else:
            observed.append("调度✓")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"scheduler.py 检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    observed.append("注意：spool 只防丢失不防账号封禁，配 webhook 才消除单点")
    return (not bad), label, " ".join(observed), ("" if not bad else "；".join(bad))


def _c_push_spool_replay_healthy(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-12：spool 重放作业本身必须**真的能跑起来**。

    2026-11-29 实况：作业注册后每 10 分钟失败一次（`ModuleNotFoundError: No
    module named 'app'`）——脚本 ROOT 硬编码容器路径 `/app`，而调度器是**宿主
    systemd**（cwd=/Docker/qhyc，宿主 venv）。作业从 18:xx 起连续失败，
    每次失败又触发一条 CRIT 推送，10 分钟一轮刷 pushplus 额度——**降级通道
    自身的故障，反而成了新的额度杀手**，正是它本该防的那类事故。

    判据分两类，不能混为一谈：
      * 脚本级崩溃（traceback / ModuleNotFoundError / ImportError …）→ **必 FAIL**，
        这是代码-环境不匹配，不是「通道不通」；
      * 通道不通（rc=1「积压全部重放失败」）→ 不算本断言失败，
        由 V5X-PUSH-SINGLE-CHANNEL 的积压/超期判据负责，避免重复报同一件事。

    另设「近 24h 至少一次 success」：作业被静默停摆（misfire、异常移除）时，
    没有失败流水反而看不出问题，只能靠「最近一次成功有多久」来兜。
    """
    label = "spool 重放作业可正常执行（无脚本级崩溃、近 24h 有成功）"
    bad: list[str] = []
    obs: list[str] = []

    # 关键：只数**最近一次成功之后**的崩溃。否则修好之后的 24 小时里，
    # 历史崩溃仍会把这条断言压成 FAIL——那是"还没过期"而不是"还没修好"，
    # 会让人误以为修复无效（本次实操就撞了这个坑）。
    sql = """
        SELECT count(*) FROM ops.scheduled_task_run r
        WHERE r.task_id = 'push_spool_replay'
          AND r.status <> 'success'
          AND r.message ~* '(Traceback|ModuleNotFound|ImportError|No module named|SyntaxError|FileNotFound)'
          AND r.started_at > coalesce((
                SELECT max(started_at) FROM ops.scheduled_task_run
                WHERE task_id = 'push_spool_replay' AND status = 'success'
              ), '-infinity'::timestamptz)
    """
    try:
        crash = int(c.scalar(sql) or 0)
        ok = int(c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE task_id = 'push_spool_replay'
              AND started_at >= now() - interval '24 hours'
              AND status = 'success'
        """) or 0)
        fail = int(c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE task_id = 'push_spool_replay'
              AND started_at >= now() - interval '24 hours'
              AND status <> 'success'
        """) or 0)
        last = c.scalar("""
            SELECT to_char(max(started_at), 'MM-DD HH24:MI')
            FROM ops.scheduled_task_run
            WHERE task_id = 'push_spool_replay' AND status = 'success'
        """)
    except Exception as exc:                                     # noqa: BLE001
        return (False, label, f"库内核查失败 {type(exc).__name__}", str(exc)[:200])

    obs.append(f"24h崩0/失败{fail}/成功{ok} 最近成功={last or '无'}")
    if crash:
        bad.append(f"最近一次成功之后仍有 {crash} 次**脚本级崩溃**"
                   f"（代码/环境不匹配，非通道问题）")
    if ok == 0:
        bad.append("近 24h 无一次成功（作业停摆或持续失败）")
    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_v5x_scan_off(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-09：v5x_scan 作业必须停用（用户拍板"不跑了"）。

    实证 2026-12-13：v5x_live_enabled=f 已让它不推送，v5x_signal_log 停在 12-11，
    但字典 ops.scheduled_task.v5x_scan.enabled 仍=t 且每 5,35 分记空转 success。
    双重条件：字典 disabled（block 级）——防止代码里无条件 add_job 复活后空转。
    """
    label = "v5x_scan 作业字典已禁用"
    try:
        rows = c.rows("SELECT enabled FROM ops.scheduled_task WHERE task_id='v5x_scan'")
        if not rows:
            return False, label, "missing", "字典缺 v5x_scan 行（不可判定，fail-closed）"
        enabled = bool(rows[0][0])
        if enabled:
            return False, label, "enabled=t", "v5x_scan 字典仍启用，会每5,35分空转"
        return True, label, "enabled=f", "v5x_scan 已停用"
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"


def _c_v5x_p6_sessions(c: Ctx) -> tuple[bool, str, str, str]:
    """P6 会话末根集合必须是「常态末根」，不能被残缺历史污染（CL-20261109-10）。

    为什么这条值得 block

    旧实现取「每个交易日最后一根 bar 的小时」再跨日**取并集**，于是历史上任何
    一天出现过的末根小时都被永久视为会话末根。实测 38 池里有 30+ 品种的并集
    混进了 ``9/10/11/13/14`` —— **9:00 与 13:00 是日盘开盘第一根**。后果：

      · ``SF888 / SM888`` 十年**一笔未成交**（并集覆盖整个日盘）；
      · 全池 net +259,729 → 修正后 +342,152（+32%）；
      · 更阴的是**窗口依赖**：同一品种，实盘只载近几个月历史（并集干净）、
        回测载 12 年（并集脏），两边跑出的信号天然不一致，而代码看起来一模一样。

    断言用合成 K 直接量行为（零 DB、零时间衰减）：
      1. 某日缺日盘/夜盘末根 → 结果仍是常态 ``{15, 23}``（众数而非并集）；
      2. 会话**开始**小时（9/13/21）绝不出现在集合里；
      3. 集合大小 ≤ 2（一个交易日最多两个会话段）。
    """
    label = "P6 会话末根集合取常态末根（众数，非历史并集）"
    try:
        import numpy as np
        import pandas as pd

        from app.strategies.v5x.context import _sess_last_hours
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "V5X 上下文模块不可导入（CL-20261109-10）")

    bad: list[str] = []
    observed: list[str] = []

    def _f(spec: dict) -> pd.DataFrame:
        rows = [{"symbol": "RB888", "bucket": pd.Timestamp(f"{d} {h:02d}:00")}
                for d, hours in spec.items() for h in hours]
        return pd.DataFrame(rows)

    def _days(spec: dict):
        ks = list(spec)
        return np.array([np.datetime64(d, "D") for d in ks]
                        + [np.datetime64(pd.Timestamp(ks[-1]) + pd.Timedelta(days=3), "D")])

    full = [9, 10, 11, 13, 14, 15, 22, 23]
    spec = {
        "2026-01-05": full,
        "2026-01-06": [9, 10, 11, 22, 23],            # 缺日盘末根
        "2026-01-07": [9, 10, 11, 13, 14, 15, 22],    # 缺夜盘末根
        "2026-01-08": [9, 10],                        # 早年残缺：只有开盘两根
        "2026-01-09": full,
    }
    try:
        got = _sess_last_hours(_f(spec), _days(spec))["RB888"]
        observed.append(f"hours={sorted(got)}")
        if got != frozenset({15, 23}):
            bad.append(f"末根集合={sorted(got)}，应为 [15, 23]（被残缺日污染）")
        if got & {9, 13, 21}:
            bad.append(f"会话开始小时出现在禁开仓集合：{sorted(got & {9, 13, 21})}")
        if len(got) > 2:
            bad.append(f"末根集合大小 {len(got)} > 2（一个交易日最多两段）")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"行为级对拍异常 {type(exc).__name__}: {exc}", (
            "_sess_last_hours 未按预期工作（CL-20261109-10）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。P6 会把整个日盘禁开仓，且实盘/回测随窗口长度不同而分叉（CL-20261109-10）")


def _c_v5x_snapshot_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """理论持仓快照必须「真的读引擎状态」且方向标签不反（CL-20261109-08）。

    为什么这条值得 block

    2026-11-09 首次实盘前的清单是**人工从重放里抄的**，结果 5 个仓里 4 个方向抄反
    （实际 1 多 4 空，被写成 5 个多头）。用户若照那份清单核对，会以为手上该有
    5 个多单，然后对每一条 ``CLOSE`` 都无仓可平 —— 而这正是「只推事件不推持仓」
    这个设计缺口的全部危害。

    所以断言量三件事（零 DB、零时间衰减）：
      1. **同一条重放路径**：snapshot 模块必须调用 ``live._replay_orders``，
         不允许自己再写一套循环（两套重放必然分叉）；
      2. **真的注册了**：``scheduler.py`` 里有 ``id="v5x_snapshot"`` 且调用
         ``push_snapshot``（防「模块写好了没人调」）；
      3. **方向标签**：合成一条多头 + 一条空头，渲染结果里多/空字面量必须与
         ``dir`` 一致（防 ``state`` 与 ``LONG/SHORT`` 的映射被写反）。
    """
    label = "V5X 理论持仓快照真实接线且方向标签正确"
    try:
        import ast

        from app.strategies.v5x import snapshot as snap
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "持仓快照模块不可导入（CL-20261109-08）")

    bad: list[str] = []
    observed: list[str] = []
    root = Path(__file__).resolve().parents[2]

    for rel, need in (("app/strategies/v5x/snapshot.py", "_replay_orders"),):
        try:
            tree = ast.parse((root / rel).read_text(encoding="utf-8"))
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            found = need in names or need in attrs
            observed.append(f"{Path(rel).name}:{need}={found}")
            if not found:
                bad.append(f"{rel} 未引用 {need}")
        except Exception as exc:                          # noqa: BLE001
            bad.append(f"{rel} AST 检查失败：{type(exc).__name__}: {exc}")

    # CL-20261226-34（S2）：_v5x_snapshot_job 已迁入 app/jobs/v5x.py；按 JobCatalog
    # handler 定位真实定义函数，并用 AST 断言函数体内存在 push_snapshot() 真实调用
    # （比跨文件搜名字更严：注释或字符串里写 push_snapshot 不算）。
    try:
        from app.jobs.catalog import build_job_catalog, resolve_handler
        from app.jobs.source_tree import find_function_file, get_function_source
        jd_snap = next((jd for jd in build_job_catalog()
                        if jd.job_id == "v5x_snapshot"), None)
        if jd_snap is None:
            bad.append("JobCatalog 缺 v5x_snapshot 声明")
        else:
            fn_obj = resolve_handler(jd_snap.handler)
            fn_name = getattr(fn_obj, "__name__", "")
            fn_file = find_function_file(root, fn_name)
            fn_src = get_function_source(root, fn_name)
            fn_tree = ast.parse(fn_src) if fn_src else None
            calls_snap = bool(fn_tree) and any(
                isinstance(n, ast.Call) and (
                    (isinstance(n.func, ast.Name) and n.func.id == "push_snapshot")
                    or (isinstance(n.func, ast.Attribute) and n.func.attr == "push_snapshot"))
                for n in ast.walk(fn_tree)
            )
            observed.append(
                f"{fn_file.relative_to(root).as_posix() if fn_file else '?'}:"
                f"{fn_name}:push_snapshot_call={calls_snap}")
            if not (calls_snap and fn_name == "_v5x_snapshot_job"):
                bad.append(f"v5x_snapshot handler {jd_snap.handler} 未真实调用 push_snapshot()")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"v5x_snapshot handler AST 检查失败：{type(exc).__name__}: {exc}")

    # 调度注册：id="v5x_snapshot" 必须作为 add_job 的关键字实参出现（否则快照不会被定时调用）。
    # CL-20261226-23：由纯字符串匹配升级为 AST 实参检查，避免换行/单双引号格式漂移误伤，
    # 也防止注释或字符串字面量里写了 id="v5x_snapshot" 就假绿。
    try:
        from app.jobs.source_tree import has_registered_job
        registered = has_registered_job(root, "v5x_snapshot")
        observed.append(f"registered={registered}")
        if not registered:
            bad.append("scheduler.py 未注册 v5x_snapshot 作业")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"scheduler 源码读取失败：{type(exc).__name__}: {exc}")

    # 方向标签：合成 1 多 1 空，渲染后逐条核对
    fake = {
        "last_bar": "2026-11-07 15:00", "stale_days": 0,
        "n_long": 1, "n_short": 1,
        "rows": [
            {"symbol": "AA888", "dir": "LONG", "lots": 1, "avg_px_real": 100.0,
             "last_price": 110.0, "stop_real": 95.0, "unrealized_yuan": 100.0,
             "be_done": False},
            {"symbol": "BB888", "dir": "SHORT", "lots": 2, "avg_px_real": 200.0,
             "last_price": 190.0, "stop_real": 210.0, "unrealized_yuan": 200.0,
             "be_done": True},
        ],
    }
    try:
        text = snap.format_snapshot(fake)
        ok_long = "AA888 多 1手" in text
        ok_short = "BB888 空 2手" in text
        observed.append(f"long_label={ok_long} short_label={ok_short}")
        if not (ok_long and ok_short):
            bad.append("方向标签渲染错误（LONG/SHORT 映射反了）")
        if "存量不追" not in text:
            bad.append("缺少「存量不追，只跟新开仓」纪律提示")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"format_snapshot 渲染异常：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。持仓快照失效 = 用户无法核对理论持仓，统计与实盘永久错位（CL-20261109-08）")


def _c_v5x_snapshot_live_price(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261124-01：快照现价改取分钟真实价的**展示层隔离**断言。

    为什么值得 block

    BR888 实测：22:00:33 简报推「现 14845」，而 22:00 夜盘桶已到 14805 ——
    回放末根在采集/聚合完成前退到上一根 60m 桶。改分钟后最危险的静默失效是
    「展示价换了，但止损/回放口径也被顺手改了」，那会把信号链拖下水。所以断言：

      1. **真实引用**：snapshot.py 引用 ``latest_real_prices`` 且查 ``l0_raw.minute_bar``
         continuous 层、带时间窗（防「函数写了没人调」/ 全表扫）；
      2. **口径隔离**：``stop_real = _cur_stop(eng) - off`` 原样、``bar_last_price``
         对账字段在、展示价字段来自 ``show_price``（真实引用，非字符串碰运气）；
      3. **行为级**：format_snapshot 对 minute 行标注取价来源、对 bar 行不标；
      4. **文案同源**：CL-20261128-03 起第二条文案路径是 snapshot.format_positions，
         直接消费 theoretical_positions 的 rows（含展示价/浮亏），不另算现价。
    """
    label = "V5X 快照现价分钟真实价接线且止损/回放口径隔离"
    try:
        import ast

        from app.strategies.v5x import snapshot as snap
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "快照模块不可导入（CL-20261124-01）")

    bad: list[str] = []
    observed: list[str] = []
    root = Path(__file__).resolve().parents[2]

    try:
        snap_src = (root / "app/strategies/v5x/snapshot.py").read_text(encoding="utf-8")
        brief_src = (root / "app/strategies/v5x/brief.py").read_text(encoding="utf-8")
        tree = ast.parse(snap_src)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"源码读取失败 {type(exc).__name__}: {exc}", (
            "snapshot/brief 源码不可读（CL-20261124-01）")

    # 1) 真实引用：函数被 theoretical_positions 调用 + 查分钟表 + 窗口化
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "theoretical_positions"), None)
    tp_src = ast.get_source_segment(snap_src, fn) or "" if fn else ""
    called_latest = "latest_real_prices" in names and "live = latest_real_prices(" in tp_src
    observes = {
        "called_latest": called_latest,
        "queries_minute": "l0_raw.minute_bar" in snap_src,
        "continuous": "layer = 'continuous'" in snap_src or "layer='continuous'" in snap_src,
        "windowed": "interval '5 days'" in snap_src,
    }
    observed.append(" ".join(f"{k}={v}" for k, v in observes.items()))
    for k, v in observes.items():
        if not v:
            bad.append(f"分钟价引用缺失：{k}")

    # 2) 口径隔离（真实 AST 片段，不用字符串碰运气）
    isolates = {
        "stop_from_engine": "stop_real = _cur_stop(eng) - off" in tp_src,
        "bar_price_kept": "bar_last_price" in tp_src,
        "show_price_used": '"last_price": round(show_price' in tp_src,
        "flag_exists": "use_live_price" in tp_src,
    }
    observed.append(" ".join(f"{k}={v}" for k, v in isolates.items()))
    for k, v in isolates.items():
        if not v:
            bad.append(f"止损/回放口径隔离缺失：{k}")

    # 3) 行为级：文案标注
    try:
        fake_min = {
            "last_bar": "2026-11-24 15:00:00+08:00", "stale_days": 0,
            "n_long": 0, "n_short": 1,
            "rows": [{"symbol": "BR888", "dir": "SHORT", "lots": 1,
                      "avg_px_real": 147.4, "last_price": 148.05, "stop_real": 151.9,
                      "unrealized_yuan": -325.0, "be_done": False,
                      "price_source": "minute", "price_ts": "2026-11-24T22:08:00+08:00"}],
        }
        fake_bar = {**fake_min, "rows": [{**fake_min["rows"][0],
                                          "price_source": "bar_60m", "price_ts": None}]}
        t_min = snap.format_snapshot(fake_min)
        t_bar = snap.format_snapshot(fake_bar)
        behavior = {
            "minute_noted": "现价取分钟实时价" in t_min,
            "bar_not_noted": "现价取分钟实时价" not in t_bar,
            "stop_intact": "止损151.9" in t_min,
        }
        observed.append(" ".join(f"{k}={v}" for k, v in behavior.items()))
        for k, v in behavior.items():
            if not v:
                bad.append(f"文案行为不符：{k}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"format_snapshot 行为检查异常：{type(exc).__name__}: {exc}")

    # 4) CL-20261128-03：第二条文案路径改为 snapshot.format_positions，
    #    直接消费 theoretical_positions 的 rows（show_price 已按分钟价刷新）；
    #    brief.py 只负责把 rows 传进来，不得自己重算现价。
    same_source = (
        "def format_positions(" in snap_src
        and '"last_price"' not in brief_src
        and "theoretical_positions" in brief_src
    )
    observed.append(f"same_source={same_source}")
    if not same_source:
        bad.append("第二条文案路径未复用 theoretical_positions 的展示价（brief.py 可能自行算价）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。快照换价若污染止损/回放口径 = 信号链被拖下水（CL-20261124-01）")


def _c_v5x_push_trade_only(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261128-03：交易消息只含交易信息，系统状态必须另发一条。

    挡三种复发：① 有人把扫描/覆盖/分批等状态词塞回交易消息；② 交易消息不再带
    持仓或累计盈亏；③ 累计口径与 2026-11-02 起点漂移（包含 net_yuan 之外字段）。
    """
    import ast  # noqa: PLC0415
    from datetime import date, datetime  # noqa: PLC0415

    label = "V5X 推送分流（交易信息单一消息 / 系统状态独立）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    live_src = (root / "app" / "strategies" / "v5x" / "live.py").read_text(
        encoding="utf-8", errors="ignore")
    brief_src = (root / "app" / "strategies" / "v5x" / "brief.py").read_text(
        encoding="utf-8", errors="ignore")

    for needle in ("positions: list[dict] | None = None",
                   "cumulative: float | None = None",
                   "交易计划：", "自2026年11月2日以来，累计交易信号盈亏"):
        if needle not in live_src:
            bad.append(f"live.py 交易消息缺 {needle}")
    if '_KIND_TRADE = "v5x_trade"' not in brief_src:
        bad.append("brief.py 缺独立交易消息去重键")
    n_notify_text = brief_src.count("send_notify(")
    n_notify_ast = ast_call_count(brief_src, "send_notify")
    if n_notify_ast < 2:
        bad.append("brief.py 未分别推送交易/状态两条消息")
    obs.append(f"send_notify_ast={n_notify_ast}/text={n_notify_text}")

    try:
        tree = ast.parse(brief_src)
        fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        for fn_name, want in (("build_brief", False), ("build_trade_brief", True)):
            fn = fns.get(fn_name)
            calls = ({n.func.id for n in ast.walk(fn)
                      if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
                     if fn else set())
            if ("theoretical_positions" in calls) != want:
                bad.append(f"{fn_name} 的持仓调用接线错误（应为 {want}）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"brief AST 检查异常：{type(exc).__name__}: {exc}")

    try:
        from app.strategies.v5x import brief as B
        from app.strategies.v5x import snapshot as S
        from app.strategies.v5x.live import V5XSignal, format_message

        sig = V5XSignal(symbol="SC2701", action="OPEN", side="LONG",
                        bar_ts=datetime(2026, 11, 28, 22, 0),
                        adj_offset=0.0, price_ba=520.0, price_real=520.0,
                        stop_real=500.0, lots=1.0, etype="bk")
        pos = [{"symbol": "MA2701", "dir": "LONG", "lots": 1,
                "stop_real": 2500.0, "unrealized_yuan": 110.0}]
        _, body = format_message([sig], positions=pos, cumulative=-777.21)
        for needle in ("当前持仓：", "交易计划：", "MA2701", "SC2701",
                       "自2026年11月2日以来，累计交易信号盈亏：-777元"):
            if needle not in body:
                bad.append(f"交易消息缺 {needle}")
        banned = ("分钟覆盖", "采集 ", "分批：", "待补发", "下一根收盘", "口径：")
        for word in banned:
            if word in body:
                bad.append(f"交易消息混入系统状态词「{word}」")
        obs.append("信号消息=交易字段")

        label_dt = datetime(2026, 11, 28, 22, 0)
        _, sys_body = B.build_brief(None, label_dt, {
            "scan": {}, "coverage": (0, 0), "symbols": 38})
        for word in ("当前持仓：", "累计交易信号盈亏"):
            if word in sys_body:
                bad.append(f"系统状态消息混入交易字段「{word}」")

        orig_tp, orig_pnl = S.theoretical_positions, S.cumulative_signal_pnl
        S.theoretical_positions = lambda _s: {"rows": pos}
        S.cumulative_signal_pnl = lambda _s: -777.21
        try:
            _, trade_body = B.build_trade_brief(None, label_dt)
        finally:
            S.theoretical_positions, S.cumulative_signal_pnl = orig_tp, orig_pnl
        for word in ("当前持仓：", "MA2701", "累计交易信号盈亏：-777元"):
            if word not in trade_body:
                bad.append(f"交易简报缺 {word}")
        for word in banned:
            if word in trade_body:
                bad.append(f"交易简报混入系统状态词「{word}」")
        obs.append("简报双消息=分离")

        if S.PNL_SINCE != date(2026, 11, 2):
            bad.append(f"累计盈亏起点漂移：{S.PNL_SINCE}")
        sql = S.pnl_since_sql()
        if "sum(net_yuan)" not in sql or "bar_ts >= :since" not in sql:
            bad.append("累计盈亏 SQL 口径漂移")
        class _R:
            def scalar(self):
                return 123.45
        class _FakeSession:
            def execute(self, _q, p):
                if p.get("since") != date(2026, 11, 2):
                    raise AssertionError("起点参数漂移")
                return _R()
        if S.cumulative_signal_pnl(_FakeSession()) != 123.45:
            bad.append("累计盈亏函数未按起点取数")
        obs.append("累计口径=11-02/net_yuan")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"行为对拍异常：{type(exc).__name__}: {exc}")

    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。交易消息混入状态词会让用户再次忽略关键交易信息（CL-20261128-03）")


def _c_v5x_stop_kind(c: Ctx) -> tuple[bool, str, str, str]:
    """V5X 离场原因细分真实接线（CL-20261124-05）。

    要挡的失效模式：有人为了「文案好看」把 reason 从 stop 改成 trail，
    于是成交层（靠 reason 区分止损/止盈）与所有历史对拍瞬间错位；或者
    有人拿 net_yuan>0 反推吊灯，于是吊灯小亏、保本锁盈全被误标。
    因此本守卫同时断言：
      1. 纯判据 classify_stop_kind 存在且与 on_bar 三条候选线同式（六例对拍）；
      2. reason 取值仍是 stop/tp，stop_kind 是**并列**的诊断字段、不顶替 reason；
      3. 落库 INSERT / 读回 SELECT / 文案渲染三处都真实引用 stop_kind；
      4. 迁移文件存在且列在库里——否则「代码写了但列没加」会静默丢字段。
    """
    label = "V5X 离场原因细分（吊灯/初始/保本）真实接线"
    bad: list[str] = []
    observed: list[str] = []

    engine_src = _5m_src("app", "strategies", "v5x", "engine.py")
    live_src = _5m_src("app", "strategies", "v5x", "live.py")
    migrations = _REPO_ROOT / "migrations"

    # 1) 纯判据存在 + on_bar 仍用原三条候选线（防止「改判据」）
    has_cls = "def classify_stop_kind(" in engine_src
    observed.append(f"classifier={has_cls}")
    if not has_cls:
        bad.append("engine.py 缺少 classify_stop_kind 纯判据")
    for needle in ("cfg.SL_ATR", "cfg.TRAIL_ATR", "self.be_done and self.entry_px"):
        if needle not in engine_src:
            bad.append(f"engine.py 离场判据丢失 {needle}（判据被改动）")
    # reason 仍只有 stop/tp 两档，_exit 不产生新 reason
    if "'tp'" not in engine_src or "'stop'" not in engine_src:
        bad.append("engine.py reason 取值不再是 stop/tp 两档")
    observed.append("reason_two_tier=ok")

    # 2) 六例对拍：直接 import 纯判据，逐例验证三种来源 × 两个方向
    try:
        from app.strategies.v5x.engine import V5XConfig, classify_stop_kind

        cfg = V5XConfig()
        cases = [
            (1, 1000.0, 1000.0, 10.0, 1000.0, False, "initial"),
            (1, 1000.0, 1060.0, 10.0, 1000.0, False, "trail"),
            (1, 1000.0, 1060.0, 10.0, 1050.0, True, "be"),
            (-1, 1000.0, 1000.0, 10.0, 1000.0, False, "initial"),
            (-1, 1000.0, 940.0, 10.0, 1000.0, False, "trail"),
            (-1, 1000.0, 940.0, 10.0, 950.0, True, "be"),
        ]
        wrong = []
        for dirn, avg, ext, atr, entry, be, want in cases:
            got = classify_stop_kind(dirn, avg, ext, atr, entry, be, cfg)
            if got != want:
                wrong.append(f"dir={dirn} want={want} got={got}")
        observed.append(f"cases={len(cases)} wrong={len(wrong)}")
        if wrong:
            bad.append("classify_stop_kind 对拍失败：" + "; ".join(wrong))
    except Exception as exc:                                   # noqa: BLE001
        bad.append(f"import/对拍 classify_stop_kind 异常：{type(exc).__name__}: {exc}")

    # 3) _exit 把 stop_kind 作为并列诊断字段写入，且只挂在 stop 上
    if "stop_kind=stop_kind" not in engine_src or "if reason == 'stop'" not in engine_src:
        bad.append("_exit 未把 stop_kind 作为 stop 专属诊断字段透传")

    # 4) live.py 落库 / 读回 / 文案三处真实引用
    for needle in (":stop_kind", '"stop_kind": s.stop_kind',
                   '"stop_kind" in r.keys()', "stop_kind_cn"):
        if needle not in live_src:
            bad.append(f"live.py 缺少 stop_kind 引用：{needle}")
    # 绝不能用 net_yuan 反推机制（文案里不能出现 net 判据分支）
    if "net_yuan" in live_src and "net_yuan > 0" in live_src:
        bad.append("live.py 疑似用 net_yuan>0 反推吊灯（机制与盈亏必须正交）")
    observed.append("live_refs=ok")

    # 5) 迁移文件 + 库列
    has_mig = any(p.name.startswith("086_") and "stop_kind" in p.read_text(encoding="utf-8")
                  for p in migrations.glob("*.sql")) if migrations.exists() else False
    observed.append(f"migration086={has_mig}")
    if not has_mig:
        bad.append("缺少 migrations/086_* 的 stop_kind 加列迁移")
    try:
        n = c.scalar("""SELECT count(*) FROM information_schema.columns
                        WHERE table_schema='public' AND table_name='v5x_signal_log'
                          AND column_name='stop_kind'""") or 0
        observed.append(f"db_column={n}")
        if not n:
            bad.append("生产库 v5x_signal_log 无 stop_kind 列（迁移未应用）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"查 stop_kind 列异常：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。离场原因若被改成新 reason 或用盈亏反推 = 成交层/对拍错位（CL-20261124-05）")


def _c_v5x_signal_backfill_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """V5X 漏扫补扫工具真实存在且接线正确（CL-20261211-03；CL-20270101-07 退役态对齐）。

    要挡的失效模式：补扫脚本写了却没人能跑（缺 main/缺 scan_range）、或补扫
    被错误地做成「推送」而不是「只落库 replay」——历史 bar 价格过时，补推会
    误导下单。做源码级 AST/文本断言 + 行为级 dry-run 导入对拍。

    CL-20270101-07：用户拍板 V5X 整体退役、S2 接管唯一策略后，调度字典行
    ``v5x_backfill.enabled=false`` 是正确的物理下线态（与 CL-20261212-07 对
    ``v5x_hourly_brief`` 的范式一致），不再判失败；缺行仍 FAIL（fail-closed），
    「V5X 全停 + S2 全开」由 STRATEGY-PRIMARY-PUSH-S2 字典层独立钉死。
    """
    label = "V5X 漏扫补扫工具接线（scan_range/只落库/不推送）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts" / "ops" / "v5x_signal_backfill.py"
    if not script.exists():
        return False, label, "missing", "缺少 scripts/ops/v5x_signal_backfill.py（CL-20261211-03）"
    src = script.read_text(encoding="utf-8", errors="ignore")
    for needle in ("scan_range", "_persist", "source=\"replay\"", "--dry-run",
                   "def main(", "PNL_SINCE"):
        if needle not in src:
            bad.append(f"补扫脚本缺 {needle}")
    # 绝不能推送：补扫脚本里不许出现 send_notify / format_message 实际发送
    for banned in ("send_notify(", "format_message("):
        if banned in src:
            bad.append(f"补扫脚本含推送调用 {banned}（历史 bar 补推会误导下单）")
    obs.append(f"script={script.stat().st_size}B")
    # 行为级：模块可导入、scan_range 是 live 真函数（同一重放实现）
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_v5x_backfill", str(script))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)                     # noqa: B018
        from app.strategies.v5x.live import scan_range as real_scan
        if mod.scan_range is not real_scan:
            bad.append("补扫脚本的 scan_range 不是 live.py 的真函数（重放实现分叉）")
        obs.append("import=ok")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"补扫脚本导入/接线异常：{type(exc).__name__}: {exc}")
    # CL-20261211-04：脚本存在 ≠ 常态化跑起来。必须同时钉住调度接线与判据时刻，
    # 否则「写了工具但没人跑」「判据停在旧入库时刻」两类静默失效仍会复发。
    # ① 调度字典：v5x_backfill 行必须存在（保可恢复性）；CL-20270101-07
    #    V5X 整体退役后 enabled=f 是合法物理下线态（resync 据此移除作业），
    #    仿 CL-20261212-07 对 v5x_hourly_brief 的处理不判失败。
    #    「V5X 三作业全禁用」由 STRATEGY-PRIMARY-PUSH-S2 字典层独立钉死，
    #    二者组合闭环；缺行仍 FAIL，防物理删行绕过守卫。
    try:
        rows = c.rows("SELECT enabled, executor FROM ops.scheduled_task "
                      "WHERE task_id = 'v5x_backfill'")
        if not rows:
            bad.append("ops.scheduled_task 缺 v5x_backfill（补扫未纳入调度/破坏可恢复性）")
        elif rows[0][0]:
            obs.append(f"sched=on/{rows[0][1]}")
        else:
            obs.append("DB 行存在 disabled(V5X已下线)")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"调度字典查询失败：{type(exc).__name__}: {exc}")
    # ② scheduler.py AST：真实注册 _v5x_backfill_job 作业（防「字典有行、代码没接线」）
    try:
        import ast
        from app.jobs.source_tree import find_function_def, has_registered_job
        has_def = find_function_def(root, "_v5x_backfill_job") is not None
        has_reg = has_registered_job(root, "v5x_backfill")
        obs.append(f"job_def={has_def}/reg={has_reg}")
        if not has_def or not has_reg:
            bad.append("scheduler.py 未真实定义/注册 _v5x_backfill_job")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"scheduler.py 检查失败：{type(exc).__name__}: {exc}")
    # ③ 日线判据时刻对齐真实入库作业（ingest_pre_night 20:00），防止 19:00~20:00 假告警复发
    try:
        mon_src = (root / "scripts" / "ops" / "ops_monitor.py").read_text(encoding="utf-8")
        m = __import__("re").search(r"^SETTLE_HOUR\s*=\s*(\d+)", mon_src, __import__("re").M)
        settle = int(m.group(1)) if m else None
        obs.append(f"SETTLE_HOUR={settle}")
        if settle != 20:
            bad.append(f"SETTLE_HOUR={settle}，与 ingest_pre_night 20:00 入库错位"
                       f"（19:00~20:00 会误报日线落后，CL-20261211-04）")
        # 真实写入方 cron 若漂移也要发现
        cron_rows = c.rows("SELECT schedule FROM ops.scheduled_task WHERE task_id = 'ingest_pre_night'")
        if cron_rows and "20" not in str(cron_rows[0][0]):
            bad.append(f"ingest_pre_night cron 已漂离 20 点：{cron_rows[0][0]}")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"SETTLE_HOUR 检查失败：{type(exc).__name__}: {exc}")
    return not bad, label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。漏扫补扫失效 = 作业失败那根 bar 的信号永久丢失（CL-20261211-03/04）")


def _c_v5x_pnl_scope_label(c: Ctx) -> tuple[bool, str, str, str]:
    """累计盈亏必须分 live/replay 两口径展示（CL-20261211-03）。

    要挡：-8,797 里混入从未推送的 replay（-1,742.85）却仍显示成「实盘总账」，
    造成「抽查推送都在赚、总账却亏」的错觉。源码要求 live.py/brief.py 都真实
    调用 pnl_by_source + format_cumulative_pnl；旧 cumulative_signal_pnl 保留
    （守卫 V5X-PUSH-TRADE-ONLY 依赖），但不得作为唯一展示口径。
    """
    label = "V5X 累计盈亏分 live/replay 两口径展示"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    snapshot_src = (root / "app" / "strategies" / "v5x" / "snapshot.py").read_text(
        encoding="utf-8", errors="ignore")
    live_src = (root / "app" / "strategies" / "v5x" / "live.py").read_text(
        encoding="utf-8", errors="ignore")
    brief_src = (root / "app" / "strategies" / "v5x" / "brief.py").read_text(
        encoding="utf-8", errors="ignore")
    for needle in ("def pnl_by_source(", "def format_cumulative_pnl(",
                   "GROUP BY source", 'out = {"live"', 'out["replay"]'):
        if needle not in snapshot_src:
            bad.append(f"snapshot.py 缺 {needle}")
    for fname, src in (("live.py", live_src), ("brief.py", brief_src)):
        for needle in ("pnl_by_source", "format_cumulative_pnl"):
            if needle not in src:
                bad.append(f"{fname} 未接线 {needle}")
    # 文案必须同时出现「已推送」与「回放补录」两个区分词
    if "已推送交易盈亏" not in snapshot_src or "含回放补录" not in snapshot_src:
        bad.append("文案缺「已推送交易盈亏」/「含回放补录」区分词")
    obs.append("scope_split=wired")
    # 行为级：format_cumulative_pnl 对两口径返回两行，且金额各自独立
    try:
        from app.strategies.v5x.snapshot import format_cumulative_pnl
        lines = format_cumulative_pnl({"live": -100.0, "replay": -50.0, "total": -150.0})
        if len(lines) != 2 or "+(-100)" in "".join(lines):
            bad.append(f"format_cumulative_pnl 行为异常：{lines}")
        if not any("-100" in x for x in lines) or not any("-150" in x for x in lines):
            bad.append("format_cumulative_pnl 未分别显示 live 与 total")
        obs.append("format_2lines=ok")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"format_cumulative_pnl 对拍异常：{type(exc).__name__}: {exc}")
    return not bad, label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。分口径失效 = 没推过的补录混进实盘观感（CL-20261211-03）")


def _c_v5x_position_reconcile(c: Ctx) -> tuple[bool, str, str, str]:
    """V5X 持仓必须双口径展示：系统理论持仓 + 按已推送信号跟随持仓（CL-20261212-01）。

    要挡的失效模式：把「当前代码重放出的理论持仓」直接当成用户实盘持仓展示 ——
    2026-12-12 实证两者在 5 个共有品种上方向/手数全部不符，且跟随者流有 26 处
    孤儿事件。引擎无状态回放 + 代码变更会回溯改写历史路径，这个分叉只能靠
    「两条路径都显示、差异如实报」来约束，不能靠偷偷抹平。

    断言三面：
      1. 源码级：snapshot 真实实现 follower_positions + format_position_reconciliation，
         且 FOLLOWER_EVENTS_SQL 只认 source=live AND notify_ok IS TRUE；
      2. 接线级：live.py 与 brief.py 都调用对账函数并把结果渲染进消息；
      3. 行为级：合成两条持仓，format_position_reconciliation 必须报出方向/手数差异，
         且不得伪造（sys 有/push 无、push 有/sys 无要分开说）。
    """
    label = "V5X 持仓双口径对账（系统理论 vs 已推送跟随）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    snap_src = (root / "app" / "strategies" / "v5x" / "snapshot.py").read_text(
        encoding="utf-8", errors="ignore")
    live_src = (root / "app" / "strategies" / "v5x" / "live.py").read_text(
        encoding="utf-8", errors="ignore")
    brief_src = (root / "app" / "strategies" / "v5x" / "brief.py").read_text(
        encoding="utf-8", errors="ignore")

    for needle in ("def follower_positions(", "def format_position_reconciliation(",
                   "FOLLOWER_EVENTS_SQL", "notify_ok IS TRUE", "source = 'live'"):
        if needle not in snap_src:
            bad.append(f"snapshot.py 缺 {needle}")
    # 跟随者流绝不能混入 replay（未推送）或 notify_ok=false（推送失败）
    m = re.search(r"FOLLOWER_EVENTS_SQL\s*=\s*\((.*?)\)", snap_src, re.S)
    sql_block = m.group(1) if m else ""
    if "notify_ok IS NOT TRUE" in sql_block or "source <> 'live'" in sql_block \
            or "!= 'live'" in sql_block:
        bad.append("FOLLOWER_EVENTS_SQL 出现排除 live/notify_ok 的反向条件（应只取正向）")
    if "notify_ok IS TRUE" not in sql_block or "source = 'live'" not in sql_block:
        bad.append("FOLLOWER_EVENTS_SQL 未完整限定 source=live AND notify_ok IS TRUE")
    # 两处消息链路都必须接线
    for fname, src in (("live.py", live_src), ("brief.py", brief_src)):
        for needle in ("follower_positions", "format_position_reconciliation"):
            if needle not in src:
                bad.append(f"{fname} 未接线 {needle}")
    obs.append("wiring=ok")

    # 行为级：合成一对方向/手数不符的持仓，必须报差异且区分两个方向
    try:
        from app.strategies.v5x.snapshot import format_position_reconciliation
        theo = {"rows": [
            {"symbol": "AP888", "dir": "SHORT", "lots": 1.0},   # 两边一致
            {"symbol": "BU888", "dir": "SHORT", "lots": 2.0},   # 仅系统有
            {"symbol": "CT888", "dir": "SHORT", "lots": 3.0},   # 方向/手数不符
        ]}
        foll = {
            "rows": [
                {"symbol": "AP888", "dir": "SHORT", "lots": 1.0},
                {"symbol": "HC888", "dir": "SHORT", "lots": 2.0},  # 仅推送有
                {"symbol": "CT888", "dir": "LONG", "lots": 1.0},
            ],
            "n_orphans": 3,
        }
        lines = format_position_reconciliation(theo, foll)
        joined = "\n".join(lines)
        if "方向/手数不符" not in joined:
            bad.append("对账文案未报出方向/手数差异")
        if "系统持有、推送无" not in joined or "按推送持有、系统已无" not in joined:
            bad.append("对账文案未区分两个单边方向（不能把未推送开仓说成脚本已无）")
        if "3 处无法配对" not in joined:
            bad.append("对账文案未如实报出 orphan 数")
        obs.append("behavior=ok")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"format_position_reconciliation 对拍异常：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。双口径失效 = 理论持仓被当成实盘持仓，用户照单核对处处无仓（CL-20261212-01）")


def _c_v5x_signal_pairing(c: Ctx) -> tuple[bool, str, str, str]:
    """推送信号必须带账本配对标注，孤儿信号不得静默当可执行指令（CL-20261212-03）。

    要挡：引擎无状态重放 + 代码改写历史路径 → 推送流出现「无仓加仓/无仓却平/
    数量不符/方向相反」。2026-12-12 实证仍在持续（最近 12-10 HC888 无仓加仓，
    12-04 CLOSE 2 手但账本仅 1 手）。修法只允许「标注不拦截」——补推历史 OPEN
    用过时价误导下单，拦截孤儿信号等于变相改策略，均越界。

    断言三面：
      1. 源码：snapshot 实现 annotate_signal_pairing + PAIRING_LABELS；
         live.py 接线 annotate_signal_pairing 并传入 format_message 的 pairing；
      2. 行为：合成 OPEN→ADD→CLOSE 序列 + 空账本，ADD/CLOSE 必须被标 orphan，
         且文案含「勿照此」提示；
      3. 纪律：PAIRING_LABELS 的 ok 必须为空串（不打扰正常信号），
         且所有非 ok 状态都含「勿照此」警示。
    """
    label = "V5X 推送信号账本配对标注（孤儿信号勿照单操作）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    snap_src = (root / "app" / "strategies" / "v5x" / "snapshot.py").read_text(
        encoding="utf-8", errors="ignore")
    live_src = (root / "app" / "strategies" / "v5x" / "live.py").read_text(
        encoding="utf-8", errors="ignore")

    for needle in ("def annotate_signal_pairing(", "PAIRING_LABELS",
                   "orphan_add", "orphan_close", "qty_short", "side_mismatch"):
        if needle not in snap_src:
            bad.append(f"snapshot.py 缺 {needle}")
    for needle in ("annotate_signal_pairing", "pairing="):
        if needle not in live_src:
            bad.append(f"live.py 未接线 {needle}")
    obs.append("wiring=ok")

    try:
        from app.strategies.v5x.snapshot import annotate_signal_pairing, PAIRING_LABELS

        class _S:
            def __init__(self, k, sym, act, side, lots):
                self.dedupe_key, self.symbol, self.action = k, sym, act
                self.side, self.lots, self.bar_ts = side, lots, "2026-12-10 22:00"

        # 空账本下 ADD/CLOSE 都是孤儿；OPEN 建仓后同轮 CLOSE 可执行。
        empty = {"rows": []}
        sigs = [
            _S("k1", "HC888", "ADD", "SHORT", 1.0),
            _S("k2", "OI888", "CLOSE", "LONG", 2.0),
        ]
        got = annotate_signal_pairing(sigs, empty)
        if got.get("k1") != "orphan_add" or got.get("k2") != "orphan_close":
            bad.append(f"空账本孤儿判定错误：{got}")
        # 有账本：持仓充足的同向 CLOSE 可执行；手数不足标 qty_short。
        ledger = {"rows": [
            {"symbol": "BU888", "dir": "SHORT", "lots": 1.0},
            {"symbol": "HC888", "dir": "SHORT", "lots": 1.0},
        ]}
        sigs2 = [
            _S("k3", "BU888", "CLOSE", "SHORT", 2.0),   # 手数不足（1<2）
            _S("k4", "HC888", "ADD", "LONG", 1.0),       # 方向不符（账本 SHORT）
        ]
        got2 = annotate_signal_pairing(sigs2, ledger)
        if got2.get("k3") != "qty_short":
            bad.append(f"手数不足判定错误：{got2}")
        if got2.get("k4") != "orphan_add":
            bad.append(f"方向不符 ADD 判定错误：{got2}")
        # 纪律：ok 文案为空；非 ok 必含「勿照此」
        if PAIRING_LABELS.get("ok", "x") != "":
            bad.append("PAIRING_LABELS['ok'] 非空（会打扰正常信号）")
        for st, txt in PAIRING_LABELS.items():
            if st != "ok" and "勿照此" not in txt:
                bad.append(f"PAIRING_LABELS[{st}]={txt!r} 缺「勿照此」警示")
        obs.append("behavior=ok")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"annotate_signal_pairing 对拍异常：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。配对标注失效 = 用户照孤儿信号下单处处失败（CL-20261212-03）")


def _c_v5x_stop_kind_label_honest(c: Ctx) -> tuple[bool, str, str, str]:
    """离场机制文案不得暗示盈利方向（CL-20261211-03）。

    trail/be 只是「哪条止损线更紧」的机制名，不代表该笔盈利：实测 13 笔 trail
    中 11 笔实亏。挡住「（锁盈）」后缀回流——那会让用户抽查时把机制名当成盈亏。
    """
    label = "V5X 离场文案中性（不含误导性「锁盈」后缀）"
    bad: list[str] = []
    live_src = _5m_src("app", "strategies", "v5x", "live.py")
    # 只看 stop_kind_cn 字典的**渲染值**，不扫描注释（注释里解释历史是允许的）。
    try:
        import ast
        tree = ast.parse(live_src)
        mapping: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id == "stop_kind_cn" \
                            and isinstance(node.value, ast.Dict):
                        for k, v in zip(node.value.keys, node.value.values):
                            if isinstance(k, ast.Constant) and isinstance(v, ast.Constant):
                                mapping[str(k.value)] = str(v.value)
        if not mapping:
            bad.append("未找到 stop_kind_cn 字典字面量")
        for kind, text in mapping.items():
            if "锁盈" in text:
                bad.append(f"离场文案 stop_kind_cn[{kind}]={text!r} 含误导性「锁盈」")
        obs = f"labels={mapping}"
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"AST 解析 stop_kind_cn 异常：{type(exc).__name__}: {exc}")
        obs = "ast=error"
    # 本笔盈亏字段必须仍在（机制中性后，盈亏只能靠它表达）
    if "本笔盈亏" not in live_src:
        bad.append("live.py 缺「本笔盈亏」字段（机制中性后无盈亏表达）")
    return not bad, label, obs, (
        "" if not bad else "；".join(bad)
        + "。机制名暗示盈利 = 用户抽查把 trail 当成锁盈单（CL-20261211-03）")


def _c_v5x_close_scan_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """V5X 收盘即时扫描链真实接线（CL-20261109-17）。

    为什么这条值得 block

    用户要求「每小时 K 线结束后 +10s 扫描推送」。这件事有四个**都可以悄悄错**的
    接缝，任何一处断掉，表现都是「照常运行、就是不推」：

      1. 收盘标签与合成器网格不同源 → 扫的时点不对（历史上 30m 漏 14:45、
         5m/15m 退回自然整点桶都是「两边各写一份」造成的）；
      2. 触发器没注册 → 作业永远不跑（`v5x_snapshot` 就踩过「模块写好了没人调」）；
      3. 字典里被写成 5 段 cron → `scheduler_resync` 每 30 分钟用整分触发覆盖，
         second=10 静默消失（skill 坑 #2，062 已栽过一次）；
      4. 完备性门丢了 → 对**在途半截桶**出信号，且 `dedupe_key` 把错误结果永久固化。

    断言五面（零 DB 全表扫，时间窗 ≤ 20 天）：
      A. `live.CLOSE_HM` 的日盘部分 == 由 `_SESSION_DAY_BOUNDS[60]` 推出的标签；
      B. 生产近 20 天池内实际出现的 60m 标签 ⊆ `CLOSE_HM`（网格变了标签没跟会红）；
      C. `live.SCAN_SECOND` 的语义：对每个标签，`label+10s` 必须命中、
         `label+5s` 与 `label+4min` 必须不命中（触发器窗口的唯一定义）；
      D. `scheduler.py` 里 `id="v5x_close_scan"` 的 add_job 用 OrTrigger，
         且 trigger 子树引用 `_V5X_CLOSE_HM` / `_V5X_SCAN_SECOND`（同源，不抄常量）；
      E. 字典行存在、schedule 不是 5 段 cron 且经 S3 ``task_registry._parse_db_trigger``
         实测解析返回 ``None``（证明 resync 机制上无法拿 DB schedule 重建触发器去覆盖
         OrTrigger 的 second=10），meta.code_cron 非空。S3 起 executor 如实为 apscheduler。
    """
    label = "V5X 收盘即时扫描链真实接线（+10s → 采集/L1/BA/扫描）"
    try:
        import ast

        from app.strategies.v5x import live
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "live 模块不可导入（CL-20261109-17）")

    bad: list[str] = []
    observed: list[str] = []
    root = Path(__file__).resolve().parents[2]

    # A. 日盘标签与合成器网格同源
    try:
        from app.ingest.synthesizer import _SESSION_DAY_BOUNDS as _grid
        want_day = tuple((9 + b // 60, b % 60) for b in _grid[60])
        have_day = tuple(sorted(live._DAY_CLOSE_HM))
        observed.append(f"day={have_day}")
        if have_day != tuple(sorted(want_day)):
            bad.append(f"日盘收盘标签 {have_day} != 合成器网格推出 {tuple(sorted(want_day))}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"日盘标签同源检查失败：{type(exc).__name__}: {exc}")

    # B. 生产实际出现的 60m 标签必须在 CLOSE_HM 里
    #    只查**白名单 ×888 的最近 10 天**：那正是 V5X 扫描覆盖的范围。
    #    扩到全 scope（含 8888 指数层与持仓豁免品种）会把「本轮重建范围之外的历史
    #    残留」算进来 —— 那不是收盘链的缺口，而是一条永远转不绿的断言。
    #    ★ 必须排除「还没结算」的在途桶（2026-11-09，CL-20261109-19）：
    #      合成器夜盘分支把在途桶标签钳到 ``seg_last + 1min``，夜盘实跑会写出
    #      22:07/22:08/21:31 这类标签（日盘分支不会，恒落在网格边界）。这不是
    #      「CLOSE_HM 没跟上网格」，而是「这根 K 线还没收完」—— 桶完成后
    #      下一轮 purge+re-synth 会把它改写成 23:00。不排除的话，本断言在每个
    #      夜盘时段都会假红（白天 09:10 的 cron 反而是绿的，最难查的那种）。
    try:
        rows = c.rows(
            "SELECT DISTINCT to_char(b.bucket, 'HH24:MI') FROM l1_mkt.bar_60m b "
            "WHERE b.symbol = ANY(:syms) AND b.bucket > now() - interval '10 days' "
            "  AND b.bucket < now() - interval '2 hours'",
            syms=sorted({w + "888" for w in c.whitelist}))
        seen = {str(r[0]) for r in rows}
        known = {f"{hh:02d}:{mm:02d}" for hh, mm in live.CLOSE_HM}
        extra = sorted(seen - known)
        observed.append(f"seen={len(seen)} extra={extra[:3]}")
        if extra:
            bad.append(f"生产出现未登记的 60m 收盘标签 {extra}（CLOSE_HM 没跟上网格）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"生产标签核对失败：{type(exc).__name__}: {exc}")

    # C. 触发器窗口语义：label+10s 命中，label+5s / label+4min 不命中
    try:
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        from app.ingest.close_pipeline import current_close_label

        tz = ZoneInfo("Asia/Shanghai")
        base = datetime(2026, 11, 9, 0, 0, tzinfo=tz)   # 周一，避免周末门干扰
        miss = []
        for hh, mm in live.CLOSE_HM:
            lab = base.replace(hour=hh, minute=mm)
            ok_hit = current_close_label(lab + timedelta(seconds=live.SCAN_SECOND)) == lab
            ok_early = current_close_label(lab + timedelta(seconds=5)) is None
            ok_late = current_close_label(lab + timedelta(minutes=4)) is None
            if not (ok_hit and ok_early and ok_late):
                miss.append(f"{hh:02d}:{mm:02d}(hit={ok_hit},early={ok_early},late={ok_late})")
        observed.append(f"window_miss={len(miss)}")
        if miss:
            bad.append(f"收盘窗口语义不符：{miss[:3]}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"窗口语义检查失败：{type(exc).__name__}: {exc}")

    # D. scheduler 注册：OrTrigger + 同源常量引用
    try:
        from app.jobs.source_tree import find_job_declaration, trigger_of_decl
        node = find_job_declaration(root, "v5x_close_scan")
        if node is None:
            bad.append("scheduler.py 未注册 v5x_close_scan 作业")
        else:
            trig = trigger_of_decl(node)
            is_or = (isinstance(trig, ast.Call)
                     and (getattr(trig.func, "id", None) or
                          getattr(trig.func, "attr", None)) == "OrTrigger")
            names = ({x.id for x in ast.walk(trig) if isinstance(x, ast.Name)}
                     if trig is not None else set())
            same_src = {"_V5X_CLOSE_HM", "_V5X_SCAN_SECOND"} <= names
            observed.append(f"OrTrigger={is_or} same_src={same_src}")
            if not is_or:
                bad.append("v5x_close_scan 的 trigger 不是 OrTrigger（多标签无法表达）")
            if not same_src:
                bad.append("trigger 未引用 CLOSE_HM/SCAN_SECOND（另抄常量会漂移）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"scheduler 注册检查失败：{type(exc).__name__}: {exc}")

    # E. 字典行：必须存在且保持惰性
    try:
        rows = c.rows(
            "SELECT executor, coalesce(schedule,''), coalesce(meta->>'code_cron','') "
            "FROM ops.scheduled_task WHERE task_id = 'v5x_close_scan'")
        if not rows:
            bad.append("ops.scheduled_task 缺 v5x_close_scan 行（migrations/068）")
        else:
            executor, schedule, code_cron = rows[0][0], rows[0][1], rows[0][2]
            observed.append(f"dict={executor}/{schedule!r}")
            if len(schedule.split()) == 5:
                bad.append(f"schedule={schedule!r} 是合法 5 段 cron，会被 resync 覆盖")
            # S3 行为级断言：resync 只能经 _parse_db_trigger 解析 DB schedule 改触发器，
            # 直接调用证明返回 None（不可解析为 cron/interval），OrTrigger 原样保留。
            try:
                from app.ops.task_registry import _parse_db_trigger
                parsed = _parse_db_trigger(schedule, "Asia/Shanghai")
                observed.append(f"db_parse_trigger_none={parsed is None}")
                if parsed is not None:
                    bad.append(f"_parse_db_trigger({schedule!r}) 返回 {parsed}（resync 会改触发器）")
            except Exception as exc:                              # noqa: BLE001
                bad.append(f"_parse_db_trigger 校验异常: {type(exc).__name__}: {exc}")
            if not code_cron:
                bad.append("meta.code_cron 为空（真实节奏意图丢失）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"字典核对失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。收盘链断 = 信号晚到甚至永远不到（CL-20261109-17）")


def _c_v5x_engine_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """C1 / CL-20261108-22：V5X.3 引擎移植后必须与冻结参数一致、门控仍生效。

    为什么这条必须存在
    ------------------
    V5X.3 的移植价值全部建立在「逐位复现冻结版」上：参数默认值改一个、门控顺序
    挪一下，回测数字（+244,742 / 2022 占 88%）就不可比了，而且**不报错**。
    历史教训（CL-20261108-08）就是「参数口径只存在于人脑子里」。

    断言（全是「此刻的行为」，零 DB）：
      · ``check_defaults()`` 为空 —— ``V5XConfig`` 默认值逐项等于 ``FROZEN_V5X3``；
      · 合成趋势序列必须触发突破开仓（信号层没被改坏）；
      · ``hvol=True`` / ``blocked=True`` → 不开仓（P2 静态门与簇冲击门生效）；
      · ``regime=2 且 vol_z>=2.5`` → 不开仓，``vol_z=1.0`` → 仍开仓
        （V5X.3 的核心增量就是这条「只削极端高波尾」）；
      · ``sess_last_hours`` 命中当根小时 → 不开仓（P6）。
    """
    label = "V5X.3 引擎移植：默认值=冻结参数且五道门控仍生效"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import numpy as np
        import pandas as pd

        from app.strategies.v5x.engine import (
            CostCfg,
            DailyCtx,
            SymbolEngine,
            V5XConfig,
        )
        from app.strategies.v5x.params import check_defaults
    except Exception as exc:                                 # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "V5X 包不可导入 → 移植断言不可用（CL-20261108-22）")

    drift = check_defaults()
    observed.append(f"param_drift={len(drift)}")
    if drift:
        bad.append(f"V5XConfig 默认值偏离冻结参数：{drift[:4]}")

    # ---------- 合成趋势序列（必然触发突破支路）----------
    n = 200
    c_arr = 100.0 + 0.2 * np.arange(n)
    o_arr = c_arr - 0.15
    h_arr = c_arr + 0.1
    l_arr = c_arr - 0.2
    ts_list = pd.date_range("2026-01-05 09:00", periods=n, freq="h")

    cost = CostCfg(fee_row={"OPEN": (0.0, 0.0), "CLOSE_TODAY": (0.0, 0.0),
                            "CLOSE_YEST": (0.0, 0.0)},
                   slip_price=0.0, mult=10.0, tick=1.0)

    def _run(cfg: V5XConfig, ctx: DailyCtx) -> int:
        eng = SymbolEngine("RB888", cfg, cost)
        eng.set_daily_ctx(ctx)
        n_open = 0
        for i in range(n):
            orders = eng.on_bar(ts_list[i], float(o_arr[i]), float(h_arr[i]),
                                float(l_arr[i]), float(c_arr[i]), 1000.0,
                                float(c_arr[i]), allow=True)
            n_open += sum(1 for o in orders if o.get("type") == "OPEN")
        return n_open

    base_ctx = dict(td=None, hvol=False, member_z=float("nan"), blocked=False,
                    sess_last_hours=frozenset(), regime=None, vol_z=None,
                    pos_scale=1.0)
    try:
        cfg = V5XConfig()
        n_base = _run(cfg, DailyCtx(**base_ctx))
        observed.append(f"base_open={n_base}")
        if n_base < 1:
            bad.append("合成趋势序列未触发开仓（信号层被改坏）")

        for name, kw in (("hvol", {"hvol": True}), ("blocked", {"blocked": True})):
            n_g = _run(cfg, DailyCtx(**{**base_ctx, **kw}))
            observed.append(f"{name}_open={n_g}")
            if n_g != 0:
                bad.append(f"{name}=True 仍开仓（门控失效）")

        n_p2 = _run(cfg, DailyCtx(**{**base_ctx, "regime": 2, "vol_z": 3.0}))
        n_p2_lo = _run(cfg, DailyCtx(**{**base_ctx, "regime": 2, "vol_z": 1.0}))
        observed.append(f"p2_hi={n_p2} p2_lo={n_p2_lo}")
        if n_p2 != 0:
            bad.append("regime=2 且 vol_z=3.0 未禁开仓（REGIME_P2_AUTO 失效）")
        if n_p2_lo < 1:
            bad.append("regime=2 但 vol_z=1.0 也被禁（P2 应只削极端高波尾）")

        # P6：命中会话末根小时 → 当根不开仓。
        # 合成序列的小时是 9,10,…,23,0,1,… 连续递增，因此必须把 24 个小时
        # 全部纳入集合才等价于「每根都是会话末根」；只写 {9} 会漏掉大部分 bar
        # （本断言第一版就是这么写成 FAIL 的）。
        n_p6 = _run(cfg, DailyCtx(**{**base_ctx,
                                     "sess_last_hours": frozenset(range(24))}))
        observed.append(f"p6_open={n_p6}")
        if n_p6 != 0:
            bad.append("会话末根小时全覆盖仍开仓（P6 失效）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"引擎行为对拍异常 {type(exc).__name__}: {exc}")

    # ---------- 供数层：三种 td 入参必须都能查到上下文 ----------
    # 2026-11-08 实测踩过：dict 用 Timestamp 作 key、查表用 datetime64，
    # 结果 hvol / blocked / regime 三组配置跑出**完全相同**的数字（8,916 笔
    # / +249,726），三道门全部静默 miss。这种错不报错，只能靠断言抓。
    try:
        from datetime import date as _date

        from app.strategies.v5x.context import V5XMarketData, build_ctx

        md = V5XMarketData(src="bar_60m_ba")
        d = _date(2026, 1, 5)
        md.hvol = {"RB888": {d: True}}
        md.blocked = {"黑色": {d}}
        md.regime = {("RB888", d): (2, 3.1)}
        md.sess_last_hours = {"RB888": frozenset({15})}
        probes = ((d, "date"), (np.datetime64("2026-01-05"), "datetime64"),
                  (pd.Timestamp("2026-01-05 00:00"), "Timestamp"))
        miss = []
        for probe, tag in probes:
            ctx = build_ctx(md, "RB888", probe)
            if not (ctx.hvol and ctx.blocked and ctx.regime == 2
                    and abs(float(ctx.vol_z) - 3.1) < 1e-9):
                miss.append(tag)
        observed.append(f"ctx_key_types={3 - len(miss)}/3")
        if miss:
            bad.append(f"build_ctx 在 {miss} 入参下查不到上下文"
                       "（dict key 类型与查询类型不一致 → 门控静默失效）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"供数层 key 类型检查异常 {type(exc).__name__}: {exc}")

    # ---------- 供数层不得偷偷用横截面 z ----------
    try:
        from pathlib import Path
        src = (Path(__file__).resolve().parents[2] / "app" / "strategies"
               / "v5x" / "context.py").read_text(encoding="utf-8")
        if "member_net_z" in src and "member_net_ts_z" not in src:
            bad.append("context.py 引用了横截面 member_net_z（应为 top20 时序 z）")
        if "top20" not in src:
            bad.append("context.py 未用 top20 净持仓（V5X M5 门口径）")
        observed.append("ctx_member_z=top20_ts")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"context 源码检查失败 {type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。V5X.3 移植已偏离冻结口径，历史回测数字不再可比（CL-20261108-22）")


def _c_v5x_data_safety(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-04：官方日历真源 + 会员 z 过期阻断 + 定稿异常 fail-closed。"""
    label = "V5X 数据安全：日历不降级、会员 z 有效、定稿异常全部压住"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import numpy as np
        import pandas as pd
        from app.strategies.v5x.context import V5XMarketData, assign_td, build_ctx, load_open_days
        from app.strategies.v5x.engine import CostCfg, DailyCtx, SymbolEngine, V5XConfig
        from app.strategies.v5x.live import _live_cfg

        class _CalendarSession:
            def __init__(self):
                self.sql = ""
            def execute(self, statement, params):
                self.sql = str(statement)
                return self
            def all(self):
                return []

        fake = _CalendarSession()
        try:
            load_open_days(fake, date(2026, 12, 1), date(2026, 12, 10))
            bad.append("空 futures_rule 未 fail-loud")
        except ValueError:
            pass
        if "public.futures_rule" not in fake.sql or "trade_calendar" in fake.sql:
            bad.append("V5X 日历未真实引用官方 futures_rule")
        try:
            assign_td(pd.Series(pd.to_datetime(["2026-12-04 23:00"])),
                      np.array(["2026-12-04"], dtype="datetime64[D]"))
            bad.append("夜盘缺下一交易日仍静默钳制")
        except ValueError:
            pass

        days = np.array(["2026-12-04", "2026-12-07", "2026-12-08"], dtype="datetime64[D]")
        md = V5XMarketData(src="bar_60m_ba", open_days=days)
        md.member_z = {"RB888": (np.array(["2026-12-03"], dtype="datetime64[D]"),
                                 np.array([2.0]))}
        ctx = build_ctx(md, "RB888", date(2026, 12, 7))
        if ctx.member_z_ok or not np.isnan(ctx.member_z):
            bad.append("过期会员 z 仍被当作有效数据")
        try:
            _live_cfg({"M5_FAIL_CLOSED": False, "M5_MAX_LAG_TD": 99})
            bad.append("live 配置可关闭数据安全阀")
        except ValueError:
            pass
        try:
            _live_cfg({"M5_FAIL_CLOSED": "False"})
            bad.append("live 字符串布尔被静默强转")
        except ValueError:
            pass
        cfg = _live_cfg({"M5_FAIL_CLOSED": True, "M5_MAX_LAG_TD": 1})
        if not cfg.M5_FAIL_CLOSED or cfg.M5_MAX_LAG_TD != 1:
            bad.append("live 安全配置值不正确")
        eng = SymbolEngine("RB888", V5XConfig(M5_FAIL_CLOSED=True),
                           CostCfg({}, 0.0, 10.0, 1.0))
        eng.ctx = DailyCtx(td=date(2026, 12, 7))
        if eng._regime_pass(1, 0, 1, 1, 1, 1, 1):
            bad.append("M5_FAIL_CLOSED 下缺失会员 z 仍放行")
        eng.ctx = DailyCtx(td=date(2026, 12, 7), member_z=2.0, member_z_ok=True)
        if not eng._regime_pass(1, 0, 1, 1, 1, 1, 1):
            bad.append("M5_FAIL_CLOSED 误杀有效强会员 z")
        observed.append("calendar=futures_rule member_z=fail_closed")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"数据安全行为检查异常 {type(exc).__name__}: {exc}")

    try:
        from pathlib import Path
        from app.jobs.source_tree import find_function_def, find_function_file
        _vr = Path(__file__).resolve().parents[2]
        fn = find_function_def(_vr, "_v5x_scan_job")
        fn_src_text = find_function_file(_vr, "_v5x_scan_job").read_text(encoding="utf-8")
        fail_closed = False
        default_closed = False
        if fn is not None:
            default_closed = any(
                isinstance(n, ast.AnnAssign)
                and isinstance(n.target, ast.Name) and n.target.id == "finalized"
                and isinstance(n.value, ast.Call)
                and isinstance(n.value.func, ast.Name) and n.value.func.id == "set"
                and not n.value.args
                for n in ast.walk(fn))
            for handler in (n for n in ast.walk(fn) if isinstance(n, ast.ExceptHandler)):
                text = ast.get_source_segment(fn_src_text, handler) or ""
                if "定稿判定失败" in text:
                    fail_closed = any(
                        isinstance(n, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "finalized" for t in n.targets)
                        and isinstance(n.value, ast.Call)
                        and isinstance(n.value.func, ast.Name) and n.value.func.id == "set"
                        and not n.value.args
                        for n in ast.walk(handler))
        if not default_closed:
            bad.append("定稿目标未知时默认值不是 finalized=set()")
        if not fail_closed:
            bad.append("定稿判定异常未显式设置 finalized=set()")
        observed.append(f"finalized_default_closed={default_closed} finalized_exception_closed={fail_closed}")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"定稿异常语义检查失败 {type(exc).__name__}: {exc}")
    return not bad, label, " ".join(observed), "；".join(bad)


def _c_v5x_t1_gate_no_leak(c: Ctx) -> tuple[bool, str, str, str]:
    """C3 / CL-20261108-08：``gate_lag=1``（t-1 口径）三道门不得看到当日数据。

    为什么这条必须存在
    ------------------
    小时级扫描要在盘中任意整点算信号，而回测口径（``gate_lag=0``）的三道日频门
    都用到**当日**日线聚合（振幅 / 簇收益 / 已实现波动），收盘前算不出来。
    于是切 t-1。但「切了参数」≠「真不偷看」：``shift`` 加错位置（例如只挪阈值
    不挪被比较的值）会让代码看起来是 t-1、实际仍在用当日 —— 这类错误不报错，
    只会让回测好看起来。本断言用合成序列把方向钉死。

    断言（纯合成数据，零 DB）：
      · 只有**当日**振幅极端时，``lag=0`` 判禁开（True），``lag=1`` **不**判禁开；
      · 只有**当日**簇收益极端时，``lag=0`` 封禁，``lag=1`` **不**封禁；
      · 只有**当日**波动极端时，``lag=0`` 判高波体制 2，``lag=1`` **不**判 2；
      · 极端值出现在**前一天**时，``lag=1`` 必须能判出来（否则门等于关掉）。
    """
    label = "V5X t-1 门控不得使用当日日线（小时级实盘前提）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import pandas as pd

        from app.strategies.v5x.context import (
            _cluster_shock,
            _hvol_flags,
            _regime_table,
        )
    except Exception as exc:                                 # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "V5X 供数层不可导入 → t-1 口径断言不可用（CL-20261108-08）")

    n = 320
    TD = list(range(n))
    SYM = "RB888"        # 必须在 CLUSTER 里：簇冲击只对登记品种生效
    CL = "黑色"

    # ---------- hvol：极端振幅只出现在最后一天 ----------
    try:
        amp = [0.01] * (n - 1) + [0.99]
        d = pd.DataFrame({"symbol": SYM, "td": TD, "amp": amp,
                          "c": 100.0, "vol": 0.01})
        hv0 = bool(_hvol_flags(d, 0)[SYM][n - 1])
        hv1 = bool(_hvol_flags(d, 1)[SYM][n - 1])
        observed.append(f"hvol_lastday lag0={hv0} lag1={hv1}")
        if not hv0:
            bad.append("hvol lag=0 未用当日振幅（判定口径与预期不符）")
        if hv1:
            bad.append("hvol lag=1 仍用当日振幅（前视未消除）")

        # 极端值挪到倒数第二天 → lag=1 必须判出最后一天禁开
        amp2 = [0.01] * (n - 2) + [0.99, 0.01]
        d2 = d.assign(amp=amp2)
        hv1b = bool(_hvol_flags(d2, 1)[SYM][n - 1])
        observed.append(f"hvol_prevday lag1={hv1b}")
        if not hv1b:
            bad.append("hvol lag=1 对「昨日极端」不生效（门被关掉了）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"hvol 合成检查异常 {type(exc).__name__}: {exc}")

    # ---------- 簇冲击：极端日收益只出现在最后一天 ----------
    # 注意基线必须是 0 收益：若用常数非零收益，(r.abs() > 3*sd) 在 sd=0 时恒真，
    # 整段历史会被判封禁，测试就失去区分力。
    try:
        lret = [0.0] * (n - 1) + [0.5]
        d = pd.DataFrame({"symbol": SYM, "td": TD, "c": 100.0, "lret": lret,
                          "amp": 0.01, "vol": 0.01})
        b0 = _cluster_shock(d, 0).get(CL, set())
        b1 = _cluster_shock(d, 1).get(CL, set())
        observed.append(f"blocked_lastday lag0={n - 1 in b0} lag1={n - 1 in b1}")
        if not b0:
            bad.append("簇冲击 lag=0 未用当日收益（判定口径与预期不符）")
        if b1:
            bad.append("簇冲击 lag=1 仍用当日收益（前视未消除）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"簇冲击合成检查异常 {type(exc).__name__}: {exc}")

    # ---------- 体制：最后一天波动极端 ----------
    try:
        vol = [0.01] * (n - 1) + [9.9]
        d = pd.DataFrame({"symbol": SYM, "td": TD, "amp": 0.01,
                          "c": 100.0, "vol": vol})
        r0 = _regime_table(d, "strict", 0).get((SYM, n - 1), (None, None))[0]
        r1 = _regime_table(d, "strict", 1).get((SYM, n - 1), (None, None))[0]
        observed.append(f"regime_lastday lag0={r0} lag1={r1}")
        if r0 != 2:
            bad.append("体制 lag=0 未判高波（判定口径与预期不符）")
        if r1 == 2:
            bad.append("体制 lag=1 仍用当日波动（前视未消除）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"体制合成检查异常 {type(exc).__name__}: {exc}")

    # ---------- frozen + lag 必须 fail loud ----------
    try:
        from app.strategies.v5x.context import _regime_table as _rt
        try:
            _rt(pd.DataFrame({"symbol": SYM, "td": [0], "amp": [0.1],
                              "c": [1.0], "vol": [0.1]}), "frozen", 1)
            bad.append("frozen + gate_lag=1 未抛错（会产生既不复现也不可实盘的第三口径）")
        except ValueError:
            pass
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"frozen+lag 组合检查异常 {type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。t-1 口径失守 → 小时级扫描可能在偷看当日收盘（CL-20261108-08）")


def _c_v5x_live_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """C3 / CL-20261108-08：V5X 小时扫描链路必须真接线，且**不得对外给 BA 价**。

    为什么这条必须存在
    ------------------
    1. 「表建了没人读」与「注册表加了没人跑」在本项目已各犯过一次。
       本断言检查的是**接线**：注册表有 v5x3、SIGNAL_WIRED_KEYS 认它、
       调度里存在 v5x_scan 作业、扫描器常量仍为 t-1 口径。
    2. V5X 信号价活在 BA 后复权空间（JD888 实测 ba.close = -462），
       推送必须已反解。若某次改动把反解漏掉，人收到的是负价格，
       而系统不会报错。故用真实表数据校验 ``price_real = price_ba - adj_offset``。
    """
    label = "V5X 小时扫描接线 + 出口价格反解"
    bad: list[str] = []
    observed: list[str] = []

    # ---------- 1) 注册表接线 ----------
    try:
        from app.strategies.registry import REGISTRY, SIGNAL_WIRED_KEYS

        observed.append(f"registry={'v5x3' in REGISTRY}")
        if "v5x3" not in REGISTRY:
            bad.append("registry 未登记 v5x3")
        if "v5x3" not in SIGNAL_WIRED_KEYS:
            bad.append("v5x3 未在 SIGNAL_WIRED_KEYS（会被当成静默空转）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"注册表检查异常 {type(exc).__name__}: {exc}")

    # ---------- 2) 扫描器常量仍为 t-1 ----------
    try:
        from app.strategies.v5x import live as _live

        observed.append(f"gate_lag={_live.GATE_LAG} regime={_live.REGIME_MODE} "
                        f"scan_minutes={_live.SCAN_MINUTES}")
        if _live.GATE_LAG != 1:
            bad.append(f"扫描器 GATE_LAG={_live.GATE_LAG}（小时级实盘必须为 1）")
        if _live.REGIME_MODE != "strict":
            bad.append(f"扫描器 REGIME_MODE={_live.REGIME_MODE}（必须 strict 才无前视）")
        # CL-20261108-28：节奏必须是 :05/:35 双时刻。只跑 :05 会漏掉 11:15 / 14:15
        # 这两根非整点收盘的日盘 bar（实测 2026-11-06 14:15 的 FU888 平仓信号从未产出）。
        mins = tuple(_live.SCAN_MINUTES)
        if len(mins) < 2:
            bad.append(f"SCAN_MINUTES={mins}（必须至少 :05/:35 两个时刻，"
                       "单时刻会漏掉非整点收盘的 bar）")
        if 5 not in mins or 35 not in mins:
            bad.append(f"SCAN_MINUTES={mins} 缺 :05 或 :35")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"扫描器导入异常 {type(exc).__name__}: {exc}")

    # ---------- 3) 调度作业存在 ----------
    try:
        from pathlib import Path
        from app.jobs.source_tree import find_function_def, has_registered_job
        _r = Path(__file__).resolve().parents[2]
        has_job = find_function_def(_r, "_v5x_scan_job") is not None and has_registered_job(_r, "v5x_scan")
        observed.append(f"sched_job={has_job}")
        if not has_job:
            bad.append("scheduler 缺少 v5x_scan 作业注册（扫描永不触发）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"scheduler 源码检查失败 {type(exc).__name__}: {exc}")

    # ---------- 4) 表与开关 ----------
    try:
        n_tbl = c.scalar("""SELECT count(*) FROM information_schema.tables
                            WHERE table_schema='public' AND table_name='v5x_signal_log'""")
        observed.append(f"signal_log_table={bool(n_tbl)}")
        if not n_tbl:
            bad.append("缺少 public.v5x_signal_log（去重与留痕无处落）")
        sw = c.scalar("SELECT enabled FROM cfg_feature_switch "
                      "WHERE switch_key='v5x_live_enabled'")
        observed.append(f"switch={'missing' if sw is None else bool(sw)}")
        if sw is None:
            bad.append("cfg_feature_switch 缺少 v5x_live_enabled（扫描无法开关）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"表/开关检查异常 {type(exc).__name__}: {exc}")

    # ---------- 5) 已推信号必须已反解 ----------
    try:
        row = c.session.execute(text("""
            SELECT count(*) AS n,
                   count(*) FILTER (WHERE abs(price_real - (price_ba - adj_offset)) > 1e-6) AS bad,
                   count(*) FILTER (WHERE abs(adj_offset) > 1e-9
                                      AND abs(price_real - price_ba) < 1e-9) AS not_inverted
            FROM public.v5x_signal_log
        """)).one()
        n, n_bad, n_not_inv = int(row[0]), int(row[1]), int(row[2] or 0)
        observed.append(f"sig_rows={n} invert_mismatch={n_bad} ba_leak={n_not_inv}")
        if n_bad:
            bad.append(f"{n_bad} 条信号的 price_real 与 ba-offset 不一致")
        if n_not_inv:
            bad.append(f"{n_not_inv} 条信号 offset≠0 却 price_real==price_ba（BA 价泄漏）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"信号表反解校验异常 {type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。V5X 只推送链路已断或价格未反解（CL-20261108-08 C3-min）")


def _c_strategy_single_push_source(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-27：同一时刻只能有一个生产推送源。

    V3.4 与 V5X.3 的持仓假设互不相容（前者维护 ``fusion_position`` 意图台账，
    后者无状态回放、不认任何台账）。两个开关同时开 = 微信里会同时收到
    「开多 RB」和「平空 RB」，而且两边都自认为是对的。这比只推一个更糟。
    """
    label = "V3.4 与 V5X.3 不得同时作为生产推送源"
    rows = c.rows(
        "SELECT switch_key, enabled FROM cfg_feature_switch "
        "WHERE switch_key IN ('fusion_v34_live_enabled', 'v5x_live_enabled')")
    got = {r[0]: bool(r[1]) for r in rows}
    v34 = got.get("fusion_v34_live_enabled", False)
    v5x = got.get("v5x_live_enabled", False)
    observed = f"v34={'on' if v34 else 'off'} v5x={'on' if v5x else 'off'}"
    ok = not (v34 and v5x)
    detail = "" if ok else (
        "两个开关同时为 true：V3.4 与 V5X.3 会各推一套互相矛盾的开平信号，"
        "且 V3.4 的 fusion_position 台账与 V5X 的无状态回放无法互相校验")
    return ok, label, observed, detail


def _c_strategy_primary_push_s2(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261212-07：用户授权 S2 接管唯一推送源、V5X 下线后，
    生产必须真实处于「S2 推、V5X 停」状态，且 S2 推送链真接线。

    为什么这条必须存在（skill 坑 #7「表建了没人读」的推送版）：
      单纯把 ``v5x_live_enabled`` 改成 off，既有 V5X 守卫全部检查的是
      「代码接线存在」而非开关值 —— 它们照样 PASS，于是守卫无法证明
      「推送源真的切了」。而 S2 侧若四段推送没真接线，切完就是「谁都不推」，
      而且没有任何断言会红。这正是本项目反复踩过的失效模式。

    故判据分三层，全部衡量「此刻」：
      1. 开关层：v5x_live_enabled=off 且 fusion_v34_live_enabled=off；
         five_min_s2_push_enabled / sim_enabled = on；near_enabled = off
         （CL-20261214-02：模拟盘阶段接近预警停推，用户拍板只留开仓/离场回执）。
      2. 字典层（CL-20270101-07 扩展至 V5X 全部自动作业）：v5x_hourly_brief /
         v5x_close_scan / v5x_backfill / v5x_snapshot 四行必须存在且 enabled=f
         （缺行也 FAIL，防物理删行绕过守卫、保 V5X 可恢复性）；S2 四段任务
         （brief/eod/scan）enabled=t —— 防「关开关没关字典」或「V5X 作业复活」。
      3. 接线层：scheduler 源码里 S2 四段 job 注册 + 主开关门控 +
         brief.py 账本驱动（execution_order / 到价≠成交文案），
         防「推送源名义切了、实则没接线」。
    """
    label = "S2 为唯一生产推送源（V5X 已停 + S2 四段真接线）"
    bad: list[str] = []
    obs: list[str] = []

    # ---- 1) 开关层 ----
    try:
        rows = c.rows(
            "SELECT switch_key, enabled FROM cfg_feature_switch WHERE switch_key IN "
            "('v5x_live_enabled','fusion_v34_live_enabled','five_min_s2_push_enabled',"
            "'five_min_s2_sim_enabled','five_min_s2_near_enabled')")
        sw = {str(r[0]): bool(r[1]) for r in rows}
        want = {"v5x_live_enabled": False, "fusion_v34_live_enabled": False,
                "five_min_s2_push_enabled": True, "five_min_s2_sim_enabled": True,
                # CL-20261214-02：模拟盘接近预警停推（只留开仓/离场回执），期望=off
                "five_min_s2_near_enabled": False}
        for k, v in want.items():
            if k not in sw:
                bad.append(f"缺开关 {k}")
            elif sw[k] != v:
                bad.append(f"{k}={'on' if sw[k] else 'off'}（应={'on' if v else 'off'}）")
        obs.append("v5x=" + ("off" if not sw.get("v5x_live_enabled", True) else "on")
                   + " s2push=" + ("on" if sw.get("five_min_s2_push_enabled") else "off"))
    except Exception as exc:  # noqa: BLE001
        bad.append(f"开关层查询失败 {type(exc).__name__}: {exc}")

    # ---- 2) 字典层（字典优先于代码注册，skill 坑 #2/#3）----
    try:
        rows = c.rows(
            "SELECT task_id, enabled FROM ops.scheduled_task WHERE task_id IN "
            "('v5x_hourly_brief','v5x_close_scan','v5x_backfill','v5x_snapshot',"
            "'five_min_s2_brief','five_min_s2_eod','five_min_s2_scan')")
        tk = {str(r[0]): bool(r[1]) for r in rows}
        # CL-20270101-07：V5X 整体退役后四条自动作业全部应禁用且行必须存在
        for k in ("v5x_hourly_brief", "v5x_close_scan", "v5x_backfill", "v5x_snapshot"):
            if k not in tk:
                bad.append(f"字典缺 {k} 行（物理删行破坏可恢复性/绕过守卫）")
            elif tk[k]:
                bad.append(f"字典 {k} 仍 enabled=True（resync 会重新注册 V5X 作业）")
        for k in ("five_min_s2_brief", "five_min_s2_eod", "five_min_s2_scan"):
            if not tk.get(k, False):
                bad.append(f"字典 {k} 未 enabled=True（S2 推送链被移除）")
        retired = ("v5x_hourly_brief", "v5x_close_scan", "v5x_backfill", "v5x_snapshot")
        obs.append(f"v5x={'on' if any(tk.get(k) for k in retired) else 'off'}"
                   f" s2={'on' if all(tk.get(k) for k in ('five_min_s2_brief','five_min_s2_eod','five_min_s2_scan')) else 'off'}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"字典层查询失败 {type(exc).__name__}: {exc}")

    # ---- 3) 接线层（真实引用，防名义切换）----
    try:
        sched = _5m_src("app", "scheduler.py")
        brief = _5m_src("app", "strategies", "five_min", "brief.py")
        checks = {
            "brief_job": __import__("app.jobs.source_tree", fromlist=["has_registered_job"]).has_registered_job(Path(__file__).resolve().parents[2], "five_min_s2_brief") and "def _five_min_s2_brief_job(" in sched,
            "eod_job": __import__("app.jobs.source_tree", fromlist=["has_registered_job"]).has_registered_job(Path(__file__).resolve().parents[2], "five_min_s2_eod") and "def _five_min_s2_eod_job(" in sched,
            "scan_job": __import__("app.jobs.source_tree", fromlist=["has_registered_job"]).has_registered_job(Path(__file__).resolve().parents[2], "five_min_s2_scan") and "def _five_min_s2_scan_job(" in sched,
            "master_switch": '_switch_on("five_min_s2_push_enabled"' in sched,
            "ledger_driven": "execution_order" in brief,
            "not_instruction": "不是指令" in brief,
            "dedup": "ops.notify_dedup" in brief,
        }
        miss = [k for k, okv in checks.items() if not okv]
        if miss:
            bad.append("S2接线缺失：" + ",".join(miss))
        obs.append("wired=" + ("ok" if not miss else "miss:" + ",".join(miss)))
    except Exception as exc:  # noqa: BLE001
        bad.append(f"接线层检查失败 {type(exc).__name__}: {exc}")

    return not bad, label, " ".join(obs), ("；".join(bad) if bad else "")


def _c_v5x_replay_seeded(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-28：V5 的统计起点必须真的落在库里，而不是只写在文档里。

    用户拍板起点 = 2026-11-05 夜盘。回放结果以 ``source='replay'`` 落
    ``v5x_signal_log``。若这列/这些行不存在，「V5 从哪天开始算」就只是记忆，
    下次统计仍然要从零解释一遍。
    """
    label = "V5X 回放补录已落库（source 列 + replay 行）"
    col = c.scalar(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='v5x_signal_log' "
        "AND column_name='source'")
    if not col:
        return False, label, "source列缺失", \
            "v5x_signal_log 无 source 列（migrations/060 未应用），回放与实盘不可区分"
    n = c.scalar("SELECT count(*) FROM public.v5x_signal_log WHERE source='replay'") or 0
    first = c.scalar("SELECT min(bar_ts) FROM public.v5x_signal_log WHERE source='replay'")
    observed = f"replay={int(n)} first={first}"
    if not n:
        return False, label, observed, \
            "尚无 source='replay' 的行（回放未执行），V5 的统计起点未落地"
    return True, label, observed, ""


def _c_push_log_retired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-18：已退役的 `fusion_push_log` 必须「真的没了」，且无人再查它。

    三段衡量的都是**现在的行为**，不是流水账：
      A 库：任何 schema 下都不存在名为 fusion_push_log 的表/视图；
      B 码：``app/`` ``scripts/`` 下没有以 SQL 形式引用它的语句（FROM/INTO/JOIN/UPDATE/
        TABLE 前缀）—— 迁移目录豁免：迁移是历史记录，不回改；
      C 判据：ops_monitor 的推送活性语句必须查真实发送流水 ops.push_send_ledger，
        且不得再拿已下线的 v5x_signal_log 当活性源（CL-20261215-02）。

    B 的后果不是「报错」而是「静默」：查一张不存在的表会让整条多列 SELECT 失败 →
    ``cols`` 为空 → ``silence_h=None`` → push_silence 既不告警也不报错，判据凭空消失。

    C 单独断言的道理同上：删表时最省事的做法是把整段判据一起注释掉，那会把
    「推送发不出去」从「每 10 分钟误报」变成「永远沉默」——而沉默没人会抱怨，
    也就永远不会被发现。12-12 后 V5X 已停，v5x_signal_log 只剩 replay 回放行，
    继续拿它当活性源会双向失效：回放补录→误报，回放补完→永久沉默。
    """
    label = "已退役的 fusion_push_log 无残留（库对象/代码引用/监控判据仍在）"
    bad: list[str] = []
    observed: list[str] = []

    # A. 库对象（表或视图，任何 schema）
    n = c.scalar(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        " WHERE c.relname = 'fusion_push_log'") or 0
    observed.append(f"db_objects={int(n)}")
    if n:
        bad.append(f"库里仍有 {int(n)} 个 fusion_push_log 对象（表/视图）"
                   "→ 069 未执行，或有人从归档恢复了它")

    # B. 代码引用（SQL 形式；注释与文档提及不算）
    pat = re.compile(
        r"\b(?:FROM|INTO|JOIN|UPDATE|TABLE)\s+(?:public\.)?fusion_push_log\b",
        re.IGNORECASE)
    root = Path(__file__).resolve().parents[2]
    hits: list[str] = []
    for sub in ("app", "scripts"):
        d = root / sub
        if not d.exists():
            continue
        for p in d.rglob("*.py"):
            if "migrations" in p.parts:
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if pat.search(txt):
                hits.append(str(p.relative_to(root)))
    observed.append(f"code_refs={len(hits)}")
    if hits:
        bad.append(f"{len(hits)} 个文件仍以 SQL 引用该表（查不存在的表 → 判据静默消失）："
                   f"{hits[:3]}")

    # C. 监控判据不许被顺手删掉
    mon = root / "scripts" / "ops" / "ops_monitor.py"
    src = ""
    try:
        src = mon.read_text(encoding="utf-8")
    except OSError as exc:                                   # noqa: BLE001
        bad.append(f"读不到 ops_monitor.py：{type(exc).__name__}: {exc}")
    if src:
        has_ledger = "FROM ops.push_send_ledger" in src
        stale_v5x = "FROM v5x_signal_log" in src
        observed.append("monitor_push_source={0}{1}".format(
            "push_send_ledger" if has_ledger else "MISSING",
            "/stale:v5x_signal_log" if stale_v5x else ""))
        if not has_ledger:
            bad.append("ops_monitor 的推送活性判据不查 ops.push_send_ledger → "
                       "「推送发不出去」将永久沉默（比误报更危险）")
        if stale_v5x:
            bad.append("ops_monitor 仍拿已下线的 v5x_signal_log 当推送活性源 → "
                       "回放补录会被误判为推送需求（CL-20261215-02）")

    return (not bad), label, " ".join(observed), ("" if not bad else "；".join(bad))


def _c_push_log_revival_guard(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261113-05：退役表不得被「旧版 ensure_fusion_table」复活。

    ``PUSH-LOG-RETIRED`` 只查「现在库里有没有对象 / 代码有没有 SQL 引用」，
    它抓不到**复活机制**：11-13 15:10 研究影子引擎
    （/tmp/shadow_engine，由 /home/ubuntu/wb_run/_shadow_run.sh 从分支
    cb/entry-gate-candidate 组装）里那份 11-01 旧版 fusion_signal.py 仍把
    ``FusionPushLog.__table__`` 列进 ``ensure_fusion_table`` 的 tables 元组；
    影子脚本 sys.path.insert(0, _ENGINE) 命中它 → 069 DROP 掉的
    public.fusion_push_log 被 create_all 重建为 0 行空壳表。

    两段衡量的都是**现在的行为/状态**，不是历史流水：
      A DB 门禁：migration 080 的 event trigger 存在且启用，函数体仍拒绝重建；
      B 代码防线：所有可达的 fusion_signal.py 副本（生产 app / 容器影子镜像 /
        宿主研究 worktree）里都不许再出现 FusionPushLog.__table__。

    A 是兜底：/tmp 下还有多份退役前旧副本，任何一份被 sys.path 命中都能复活，
    只有 DB 层能让「无论谁、用哪份旧代码都建不出来」。
    """
    label = "退役表无复活路径（DB 门禁启用 + 可达引擎副本无旧 ORM）"
    bad: list[str] = []
    observed: list[str] = []

    # A. DB 门禁（migration 080）
    n_trg = c.scalar(
        "SELECT count(*) FROM pg_event_trigger "
        " WHERE evtname = 'trg_forbid_fusion_push_log_revival' "
        "   AND evtenabled <> 'D'") or 0
    observed.append(f"ddl_gate={'on' if n_trg else 'off'}")
    if not n_trg:
        bad.append("080 的 event trigger 缺失或被禁用 → 任何旧版 create_all 都能重建退役表")
    n_fn = c.scalar(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        " WHERE n.nspname = 'ops' AND p.proname = 'forbid_fusion_push_log_revival' "
        "   AND p.prosrc LIKE '%RAISE EXCEPTION%'") or 0
    observed.append(f"gate_fn={'ok' if n_fn else 'missing'}")
    if not n_fn:
        bad.append("门禁函数缺失或不再抛异常（被改成空壳）")

    # B. 代码防线：可达的引擎副本不许再带旧 ORM 建表项
    root = Path(__file__).resolve().parents[2]      # 容器 /app；宿主 /Docker/qhyc
    candidates = [
        root / "app" / "strategies" / "fusion_signal.py",
        Path("/tmp/shadow_engine/app/strategies/fusion_signal.py"),
        Path("/Docker/qhyc-wt/eg/app/strategies/fusion_signal.py"),
    ]
    dirty: list[str] = []
    checked = 0
    for p in candidates:
        if not p.exists():
            continue
        checked += 1
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:                                   # noqa: BLE001
            bad.append(f"读不到 {p}：{type(exc).__name__}")
            continue
        if "FusionPushLog.__table__" in txt:
            dirty.append(str(p))
    observed.append(f"engine_copies_checked={checked}")
    observed.append(f"engine_copies_stale={len(dirty)}")
    if dirty:
        bad.append(f"{len(dirty)} 份可达 fusion_signal.py 仍把退役的 "
                   f"FusionPushLog.__table__ 列入 ensure_fusion_table 的 tables："
                   f"{dirty[:3]} → 影子扫描会 create_all 复活空壳表")

    return (not bad), label, " ".join(observed), ("" if not bad else "；".join(bad))


def _c_5m_push_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-16：S2 四段推送必须**真接线**，不只是「模块写了」。

    四段：08:45 盘前清单 / 盘中接近预警 / 开平仓回执 / 14:45 收盘前小结。
    防的失效模式（本项目真实出现过）：
      · 模块建了没人调（brief.py 写完但 scheduler 没引用）→ 全静默无人知；
      · 作业注册了但字典没有 → 心跳不查、resync 之后行为不明；
      · 字典 schedule 与代码 cron 不一致 → resync 用字典覆盖，实际触发时点漂移；
      · 开关名与 meta.switch_key 不一致 → 用户关了开关却不知关的是哪一个。
    故断言分三层：**代码函数/调用点**、**字典行与 schedule**、**开关行**。
    """
    sched = _5m_src("app", "scheduler.py")
    brief = _5m_src("app", "strategies", "five_min", "brief.py")

    def _block(job_id: str) -> str:
        from app.jobs.source_tree import get_job_decl_source
        return get_job_decl_source(Path(__file__).resolve().parents[2], job_id)

    b_brief = _block("five_min_s2_brief")
    b_eod = _block("five_min_s2_eod")
    checks = {
        "brief_fn": "def _five_min_s2_brief_job(" in sched,
        "eod_fn": "def _five_min_s2_eod_job(" in sched,
        "brief_cron_0845": "hour=8, minute=45" in b_brief,
        "eod_cron_1445": "hour=14, minute=45" in b_eod,
        "master_switch": '_switch_on("five_min_s2_push_enabled"' in sched,
        "near_switch": '"five_min_s2_near_enabled"' in sched,
        "watch_out_wired": "watch_out=watch" in sched,
        "near_called": "brief.push_near(" in sched,
        "entry_called": "brief.push_entry(" in sched,
        "exit_called": "brief.push_exit(" in sched,
        "module_four_pushes": all(fn in brief for fn in (
            "push_premarket", "push_near", "push_entry", "push_exit", "push_eod")),
        "dedup_table": "ops.notify_dedup" in brief,
        "near_threshold_05": "NEAR_ATR = 0.5" in brief,
        "single_source_row": "def watch_row(" in brief
                             and "from app.strategies.five_min.brief import watch_row" in _5m_src(
                                 "app", "strategies", "five_min", "runner.py"),
    }
    try:
        rows = c.rows(
            "SELECT task_id, schedule, enabled, coalesce(meta->>'switch_key','') "
            "FROM ops.scheduled_task "
            "WHERE task_id IN ('five_min_s2_brief','five_min_s2_eod')")
        d = {str(r[0]): (str(r[1] or "").strip(), bool(r[2]), str(r[3] or ""))
             for r in rows}
        checks["db_brief_row"] = d.get("five_min_s2_brief", ("",))[0] == "45 8 * * 0-4"
        checks["db_eod_row"] = d.get("five_min_s2_eod", ("",))[0] == "45 14 * * 0-4"
        checks["db_both_enabled"] = len(d) == 2 and all(v[1] for v in d.values())
        checks["db_switch_key"] = len(d) == 2 and all(
            v[2] == "five_min_s2_push_enabled" for v in d.values())
        sw = c.rows(
            "SELECT switch_key FROM cfg_feature_switch "
            "WHERE switch_key IN ('five_min_s2_push_enabled','five_min_s2_near_enabled')")
        checks["db_switches"] = len({str(r[0]) for r in sw}) == 2
    except Exception:  # noqa: BLE001
        checks["db_brief_row"] = checks["db_eod_row"] = False
        checks["db_both_enabled"] = checks["db_switch_key"] = checks["db_switches"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m S2 四段推送接线完整（代码调用+字典行+开关）", obs, \
        ("漂移：" + ",".join(bad) if bad else "")


def _c_v5x_stop_mode_default_atr(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-18：结构止损只是研究开关，实盘止损必须仍是纯 ATR。

    为什么要钉
    ----------
    结构止损（``STOP_MODE='struct'``）检验的是这样一个假设：``1.75×ATR`` 是固定
    宽度的盒子，常正好切在结构位外侧被打掉、然后价格沿原方向走。一旦这个实验
    开关被误设为默认，实盘每笔的风险口径就从「1.75ATR」整体变成「结构距离
    （上限 4ATR）」，而所有回测锚点（8580 笔 / +342,152）**静默失效**——
    数字还能跑出来，只是不再是同一个策略。

    断言（零 DB）：
      · ``config_from({}).STOP_MODE == 'atr'``；
      · ``check_defaults()`` 为空（结构字段没顺手改掉冻结值）；
      · ``live.py`` 不引用 STOP_MODE（实盘路径不覆盖）；
      · ``engine.py`` 三条结构分支 token 仍在（防止研究脚本静默测了个空壳）。
    """
    label = "V5X 默认止损仍为纯 ATR（结构止损仅研究开关）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    try:
        from app.strategies.v5x.params import check_defaults, config_from

        mode = str(getattr(config_from({}), "STOP_MODE", "<缺失>"))
        obs.append(f"默认STOP_MODE={mode}")
        if mode != "atr":
            bad.append(f"默认 STOP_MODE={mode!r}，实盘止损口径已被研究开关替换")
        diff = check_defaults()
        if diff:
            bad.append(f"V5X 默认值与冻结参数不一致：{diff[:3]}")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"默认值检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    try:
        live_src = (root / "app" / "strategies" / "v5x" / "live.py").read_text(
            encoding="utf-8", errors="ignore")
        if "STOP_MODE" in live_src:
            bad.append("live.py 覆盖了 STOP_MODE（实盘路径不得受研究开关影响）")
        eng = (root / "app" / "strategies" / "v5x" / "engine.py").read_text(
            encoding="utf-8", errors="ignore")
        for tok in ("STOP_MODE", "STRUCT_MAX_ATR", "self.struct_px"):
            if tok not in eng:
                bad.append(f"engine.py 缺结构止损 token {tok}（研究分支已失效）")
        obs.append("engine 结构分支在位 / live 未覆盖")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"源码检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_push_spool_writable(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-04：spool 降级目录必须宿主 scheduler(uid 1000) 与
    容器 appuser(uid 10001) **双方**可写。

    M7 伴生故障：pushplus 失败时 spool_write 抛 PermissionError，消息直接丢失，
    ``via=none`` 被误判成「推送通道挂了」。此前守卫只查 spool 脚本接线，不查
    落盘目录权限——「表建了没人读 / 目录建了没人能写」同源。
    """
    import os  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    label = "spool 降级目录宿主/容器双写权限"
    bad: list[str] = []
    obs: list[str] = []
    d = Path(os.getenv("PUSH_SPOOL_DIR")
             or (Path(os.getenv("QHYC_RUNTIME_DIR") or "/app/runtime") / "push_spool"))
    if not d.is_dir():
        bad.append(f"spool 目录不存在: {d}")
    else:
        st = d.stat()
        def _writable(uid: int, gid: int) -> bool:
            return bool(
                (st.st_uid == uid and st.st_mode & 0o200)
                or (st.st_gid == gid and st.st_mode & 0o020)
                or (st.st_mode & 0o002))
        host_ok = _writable(1000, 1001)     # ubuntu / ubuntu(scheduler)
        app_ok = _writable(10001, 10001)    # appuser / appuser(container)
        obs.append(f"owner={st.st_uid} group={st.st_gid} mode={oct(st.st_mode & 0o777)} "
                   f"host={host_ok} app={app_ok}")
        if not host_ok:
            bad.append("宿主 scheduler(uid1000) 不可写 spool → 推送失败时消息丢失")
        if not app_ok:
            bad.append("容器 appuser(uid10001) 不可写 spool")
        if not os.access(str(d / "_guard_probe"), os.W_OK) and not os.access(str(d), os.W_OK):
            bad.append("当前进程对 spool 目录无写权限")

    return (
        not bad,
        "spool 目录宿主 scheduler 与容器 appuser 双方可写",
        "; ".join(bad) if bad else " | ".join(obs),
        "CL-20261207-04 目录 owner/mode 静态判据（此刻可判定）",
    )


def _c_notify_category_routed(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-02：推送三级分级接线，交易时段 state 不得实发。

    静态判据保证「代码真接线」，动态判据以最近一条 ``suppressed`` 流水为界，
    只衡量抑制生效**之后**有没有交易时段实发 state——不拿改造前的历史流水
    凑数，也不需要等时间窗口衰减（skill 铁律 #6）。
    """
    from datetime import datetime  # noqa: PLC0415

    from app.ingest.trading_window import is_collection_window  # noqa: PLC0415

    label = "推送三级分级（交易时段仅信号 / 状态盘前盘后汇总）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]

    def _src(rel: str) -> str:
        return (root / rel).read_text(encoding="utf-8", errors="ignore")

    nt = _src("app/notify/pushplus.py")
    for needle in ('CAT_SIGNAL = "signal"', 'CAT_STATE = "state"',
                   'CAT_ALERT = "alert"', "category: str = \"\"",
                   'category == CAT_STATE and _state_suppressed_now()',
                   '"suppressed"'):
        if needle not in nt:
            bad.append(f"pushplus.py 缺分级接线 {needle}")

    brief = _src("app/strategies/v5x/brief.py")
    if brief.count("send_notify(") < 3:
        bad.append("brief.py 分级后 send_notify 调用不足 3 处（交易/状态/汇总）")
    if "category=CAT_SIGNAL" not in brief or "category=CAT_STATE" not in brief:
        bad.append("brief.py 交易/状态未分别标注 category")
    if "def push_state_digest" not in brief or "_KIND_STATE_DIGEST" not in brief:
        bad.append("brief.py 缺盘前盘后状态汇总入口")
    obs.append(f"brief_send_notify_x{brief.count('send_notify(')}")

    for rel, needle in (
        ("app/strategies/v5x/live.py", "category=CAT_SIGNAL"),
        ("app/strategies/v5x/snapshot.py", "category=CAT_STATE"),
        ("app/strategies/five_min/brief.py", "category=CAT_SIGNAL"),
        ("app/strategies/five_min/manual.py", "category=CAT_STATE"),
        ("app/ops/alerting.py", "category=CAT_ALERT"),
    ):
        if needle not in _src(rel):
            bad.append(f"{rel} 缺 {needle}")

    # CL-20261226-34（S2）：push_state_digest 调用随 handler 迁入 app/jobs/ 域模块，
    # 在统一调度源树（scheduler.py + app/jobs/*.py）中按 AST Call 断言真实调用。
    try:
        from app.jobs.source_tree import iter_scheduler_trees
        digest_call = any(
            isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Name) and n.func.id == "push_state_digest")
                or (isinstance(n.func, ast.Attribute) and n.func.attr == "push_state_digest"))
            for tree in iter_scheduler_trees(root) for n in ast.walk(tree)
        )
        obs.append(f"push_state_digest_call={digest_call}")
        if not digest_call:
            bad.append("调度源树未真实调用 push_state_digest（状态汇总未接线）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"调度源树 AST 解析失败：{type(exc).__name__}: {exc}")

    # 动态：以最近一条抑制流水为界，其后不得有交易时段实发状态。
    try:
        boundary = c.session.execute(text("""
            SELECT sent_at FROM ops.push_send_ledger
            WHERE channel = 'suppressed'
            ORDER BY sent_at DESC LIMIT 1
        """)).scalar()
        if boundary is None:
            obs.append("抑制流水=0（尚无交易时段 state，仅静态判定）")
        else:
            rows = c.session.execute(text("""
                SELECT sent_at, title FROM ops.push_send_ledger
                WHERE sent_at > :t AND title LIKE '[系统状态]%'
                  AND channel IN ('pushplus', 'webhook')
                ORDER BY sent_at DESC LIMIT 20
            """), {"t": boundary}).fetchall()
            leaked = []
            for ts, title in rows:
                t = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
                if is_collection_window(t):
                    leaked.append(str(title)[:40])
            if leaked:
                bad.append(f"抑制生效后交易时段仍实发 state: {leaked[:3]}")
            obs.append(f"抑制后实发样本={len(rows)} 违规={len(leaked)}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"流水核查失败 {type(exc).__name__}: {str(exc)[:100]}")

    return (
        not bad,
        "交易时段 state 抑制 + 盘前盘后汇总全接线，抑制后零实发",
        "; ".join(bad) if bad else " | ".join(obs),
        "CL-20261207-02 静态接线 + suppressed 流水之后的动态判据",
    )

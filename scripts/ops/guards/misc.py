# -*- coding: utf-8 -*-
"""misc 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, __file__, _cache, _FIVE_MIN_ROOT  # noqa: F401


def _c_bar_grid_valid(c: Ctx) -> tuple[bool, str, str, str]:
    """L1/L2 近 14 天不得有非网格「在途半截桶」，BA 桶集必须是 L1 的子集。

    CL-20261110-02：``synthesizer._session_insert_sql`` 的夜盘分支用
    ``LEAST(网格上界, seg_last + 1min)`` 截断残段。残段若由**数据缺失**（而非
    自然收盘）造成，桶标签会落在 21:01 / 22:31 / 22:59 / 00:38 这类位置：
    实测 11-09 的 8888 指数层品种写出 32 根，另有 57 根 BA 幽灵桶在 L1 里
    已不存在（L1 被 purge 重建后没同步清 BA）。V5X 读的是 BA，而
    ``check_cross_tf_consistency.py`` 只查 L1 → 这层污染完全没人看见。

    合法会话网格标签的分钟数一律是 5 的倍数，故 ``%5<>0`` 能精准抓残段、
    不误杀 10:00/11:15/02:30 等合法桶。BA ⊆ L1 单独判，防「L1 修好了但
    BA 还留着幽灵」。窗口 14 天覆盖 V5X 回看，且靠 Timescale chunk 剪枝。
    """
    bad = {tf: int(n) for tf, n in c.rows("""
        SELECT tf, count(*) FROM (
          SELECT 'l1_5m'  tf FROM l1_mkt.bar_5m    WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
          UNION ALL SELECT 'l1_15m' FROM l1_mkt.bar_15m   WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
          UNION ALL SELECT 'l1_30m' FROM l1_mkt.bar_30m   WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
          UNION ALL SELECT 'l1_60m' FROM l1_mkt.bar_60m   WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
          UNION ALL SELECT 'ba_5m'  FROM l2_adj.bar_5m_ba  WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
          UNION ALL SELECT 'ba_15m' FROM l2_adj.bar_15m_ba WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
          UNION ALL SELECT 'ba_30m' FROM l2_adj.bar_30m_ba WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
          UNION ALL SELECT 'ba_60m' FROM l2_adj.bar_60m_ba WHERE bucket >= now() - interval '14 days' AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5) <> 0
        ) x GROUP BY 1
    """) if n}
    orphan = int(c.scalar("""
        SELECT count(*) FROM l2_adj.bar_60m_ba a
        WHERE a.bucket >= now() - interval '14 days'
          AND NOT EXISTS (SELECT 1 FROM l1_mkt.bar_60m l
                          WHERE l.symbol = a.symbol AND l.bucket = a.bucket)
    """) or 0)
    ok = not bad and orphan == 0
    detail = ", ".join(f"{k}:{v}" for k, v in sorted(bad.items()))
    obs = (f"非网格桶 {sum(bad.values())} 根"
           + (f"（{detail}）" if detail else "")
           + f"；BA_60m 孤儿 {orphan} 根")
    return ok, "L1/L2 近 14 天桶标签合法且 BA_60m ⊆ L1_60m", obs, (
        "" if ok else f"网格污染：{obs}；V5X 直接读 BA，幽灵桶会占状态机的桶位")


def _c_ba_nonpositive_guarded(c: Ctx) -> tuple[bool, str, str, str]:
    """非正价只能是加法后复权的产物，且必须可被 V5X 反解回真实价。

    CL-20261110-04 核实结论：**不修数据**。``sp_build_l2_back_adjusted`` 用
    ``ba = raw + adj_offset``（等差后复权），2013 年以来多次换月的累计偏移
    可达 -9465 点，于是 BA 出现负价（近月 600 根，白名单 JD888 连续 23 个
    交易日每日 4 根、最低 -820）；``synth_8888`` 同样产出负的 8888 指数连
    （L1 近 30 天 496 根，全部是 ``*8888``）。把它们「改成正数」会破坏
    后复权连续性与全部回测基准，是错的修复。

    真正要防的是「在 BA 空间做比例运算」：CL-20261108-25 已让
    ``v5x/context._daily_frame`` 先用 ``raw_c`` 反解真实价再算
    ``amp=(hh-ll)/c`` 与 ``lret=log(c/c.shift(1))``。本断言锁住三件事：
      · 白名单**主连 888** 的 L1 原始价不得有非正价（负价只允许在复权/指数层）；
      · 白名单 BA 非正价行的 ``adj_offset`` 必须非空（否则反解不出真实价）；
      · ``_daily_frame`` 仍在用 ``raw_c``（防未来有人改回 BA 空间）。
    """
    root = Path(__file__).resolve().parents[2]
    ctx_src = (root / "app" / "strategies" / "v5x" / "context.py").read_text(
        encoding="utf-8", errors="ignore")
    guard = ('"close": bars["raw_c"]' in ctx_src
             and "np.log(" in ctx_src)
    raw_bad = int(c.scalar("""
        SELECT count(*) FROM l1_mkt.bar_60m
        WHERE bucket >= now() - interval '30 days'
          AND symbol ~ '^[A-Za-z]+888$'
          AND (high < low OR open <= 0 OR close <= 0 OR low <= 0)
    """) or 0)
    no_off = int(c.scalar("""
        SELECT count(*) FROM l2_adj.bar_60m_ba b
        WHERE b.bucket >= now() - interval '30 days'
          AND (b.high < b.low OR b.open <= 0 OR b.close <= 0 OR b.low <= 0)
          AND b.symbol IN (SELECT symbol FROM l3_ref.v_tradable_scope)
          AND b.adj_offset IS NULL
    """) or 0)
    ok = guard and raw_bad == 0 and no_off == 0
    obs = (f"V5X 真实价反解={'在' if guard else '丢失'}；"
           f"主连 L1 非正价 {raw_bad} 根；白名单 BA 负价缺 adj_offset {no_off} 根")
    return ok, "非正价仅在复权层且 V5X 已反解真实价", obs, (
        "" if ok else f"比例运算风险：{obs}；log/除法类因子会因负价符号翻转或除零")


def _c_futures_rule_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """官方交易日历真源 futures_rule 必须新鲜（CL-20261111-03 / P0-1）。

    诊断实证：遗留的 l3_ref.trade_calendar(INF) 止于 2026-10-08，但生产逻辑
    （data_selfcheck / extend_index_8888 / trading_window）早已改读 futures_rule 的
    distinct trade_date（akshare 每日 08:00 由 seed_futures_rule.py 播种，并回写
    cfg_calendar_seed_meta.seeded_through）。真源若停止播种，extend_index_8888 的坏日门
    会静默失能、换月检测停摆。本断言锁住「真源新鲜度」——这比修那张孤儿表更有价值。
    """
    cal_max = c.scalar("SELECT max(trade_date) FROM futures_rule")
    if cal_max is None:
        return (False, "futures_rule 已播种且覆盖到近 3 个自然日",
                "futures_rule 无数据", "先跑 scripts/seed_futures_rule.py")
    try:
        cal_max_d = date.fromisoformat(str(cal_max)[:10])
    except ValueError:
        return (False, "futures_rule 最新交易日可解析", str(cal_max), "日期格式异常")
    today = c.scalar("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date")
    if today is None:
        today = date.today()
    lag = (today - cal_max_d).days
    ok = lag <= 3
    return (ok, "futures_rule 覆盖到近 3 个自然日（容差含周末）",
            f"max(trade_date)={cal_max_d} lag={lag}d",
            "" if ok else
            f"官方日历真源落后 {lag} 天 → 指数扩展坏日门静默失能（CL-20261111-03）")


def _c_l0_no_offhours_bar(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-04：l0 不得出现时间戳落在**非交易时段**的 bar。

    休市期新浪 ``futures_zh_minute_sina`` 会返回一根「时间戳 = 当前时刻」的合成 bar
    （实测 ag0 末尾 11-07 02:30 后紧跟 2026-11-09 00:00，volume=121，OHLC 齐全），
    而 11-09 是周一、**周一凌晨无夜盘**。这根 bar 一路进 l0 → bar_60m → bar_60m_ba，
    占住 V5X 状态机「上一根」的位置参与 EMA/ATR/开平判定，且全程不报错。

    只看近 7 天：固定触发点是「每周一凌晨」，7 天足以覆盖一次；
    不让远古 CSV 导入残留常红（历史脏数据由清理脚本处理，不该挡住当前发布）。
    """
    label = "l0 无时间戳落在非交易时段的 bar（CL-20261109-04）"
    try:
        n = c.scalar("""
            SELECT count(*) FROM (
              SELECT (ts AT TIME ZONE 'Asia/Shanghai') AS lts
              FROM l0_raw.minute_bar
              WHERE layer='continuous' AND ts >= now() - interval '7 days'
            ) b
            WHERE extract(dow FROM lts) = 0                                  -- 周日全天
               OR (extract(dow FROM lts) = 1 AND lts::time < TIME '08:50')   -- 周一开盘前
               OR (lts::time > TIME '02:40' AND lts::time < TIME '08:50')
               OR (lts::time > TIME '15:20' AND lts::time < TIME '20:50')
        """)
        n = int(n or 0)
        ok = n == 0
        return ok, label, f"offhours_bars={n}", (
            "" if ok else
            f"{n} 根 bar 落在非交易时段 → 会污染 60m 与 V5X 状态机。"
            "先确认 _minute_and_bars_job 的 is_collection_window 门没被绕过，"
            "再清理 l0_raw.minute_bar 与 public.bar_60m 的对应行")
    except Exception as exc:                                    # noqa: BLE001
        return False, label, "", f"查询失败 {type(exc).__name__}: {exc}"


def _c_minute_collect_window_gated(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-04：两个采集入口都必须真实调用时段门（AST 级，防被删/被注释）。

    为什么要断言源码而不是只看数据：幽灵 bar 只在**每周一凌晨**出现，
    数据侧断言要等到下周一才会转红；若期间有人把门删了，中间几天全是假绿。
    这里直接钉住「作业层 + 采集器层」两处调用点，改坏了当场 FAIL。
    """
    label = "分钟采集作业与采集器都调用 is_collection_window（CL-20261109-04）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]

        def _calls_gate(path: Path, func: str) -> tuple[bool, int]:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and node.name == func:
                    hits = 0
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call):
                            fn = sub.func
                            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                            if name == "is_collection_window":
                                hits += 1
                    return hits > 0, hits
            return False, -1            # 函数本身不存在

        ok_job, n_job = _calls_gate(root / "app" / "scheduler.py", "_minute_and_bars_job")
        ok_col, n_col = _calls_gate(root / "app" / "ingest" / "minute_collector.py",
                                    "_fetch_akshare")
        observed.append(f"job_calls={n_job} collector_calls={n_col}")
        if n_job == -1:
            bad.append("scheduler.py 找不到 _minute_and_bars_job（改名了？断言需同步）")
        elif not ok_job:
            bad.append("_minute_and_bars_job 未调用 is_collection_window → "
                       "休市期会再写幽灵 bar")
        if n_col == -1:
            bad.append("minute_collector.py 找不到 _fetch_akshare（改名了？）")
        elif not ok_col:
            bad.append("MinuteCollector._fetch_akshare 未逐根过滤非交易时段 bar → "
                       "其他调用方可绕过作业层门")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(observed), (
        "" if not bad else "；".join(bad))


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
        p = root / "app" / "scheduler.py"
        src = p.read_text(encoding="utf-8", errors="ignore")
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
        sc = (root / "app" / "scheduler.py").read_text(
            encoding="utf-8", errors="ignore")
        if 'id="push_spool_replay"' not in sc:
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


def _c_exit_engine_nonzero_eval(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-01：离场作业必须真的推进评估，不能 success 却零评估。

    根因（2026-12-13 实证）：``_five_min_exit_job`` 用 ``bars["dt"]``，而
    ``barstore.load`` 返回列名 ``ts``（runner.py/brief.py 均显式 rename ts->dt，
    唯独离场作业 a640f4f 遗漏）→ ``"dt" not in bars`` 恒真 → 每个 plan 静默
    skip → 作业每 5min success 但 19 plan 全 ``bars_held=0``、``exit_action=0``。

    断言两面：
      A. 代码层（block，立即生效、不受非交易时段影响）：离场作业在 load 后
         必须存在 ts->dt 的 rename，且 gate 检查仍引用 dt。
      B. 数据层（detail 说明）：历史窗口内出现过评估写入证据（exit_action 或
         last_eval_bar_ts 非空）。修复前为 0，属已知欠债；修复后下一交易
         时段即产生记录。代码层回归是本守卫的核心拦截目标。
    """
    src = (_REPO_ROOT / "app" / "scheduler.py").read_text(encoding="utf-8", errors="replace")
    start = src.find("def _five_min_exit_job")
    seg = src[start:src.find("\ndef ", start + 10)] if start >= 0 else ""
    checks = {
        "rename_ts_to_dt": 'bars.rename(columns={"ts": "dt"})' in seg,
        "gate_checks_dt": '"dt" not in bars' in seg and 'bars["dt"].iloc[-1]' in seg,
    }
    try:
        n_action = int(c.scalar("SELECT count(*) FROM public.five_min_exit_action") or 0)
        n_eval = int(c.scalar(
            "SELECT count(*) FROM public.five_min_exit_plan WHERE last_eval_bar_ts IS NOT NULL") or 0)
        evidence = f"exit_action={n_action},last_eval_plans={n_eval}"
    except Exception:  # noqa: BLE001
        evidence = "evidence query failed"
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2离场作业评估真实推进（success非零评估）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f"[{evidence}]", \
        ("离场评估链路漂移：" + ",".join(bad) if bad else "")


def _c_fee_whitelist_unique(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-02：白名单品种的同条件 active 费率必须唯一。

    实证：dim_trading_cost 有 15 组同 (variety_code, action) 多条 active 费率，
    LU/AG/PS/SC 的 OPEN 费率相差 5~10 倍（如 LU OPEN 0.1% vs 1.0%，同
    effective_from 同源），cost.py 按 effective_from DESC,id DESC 取 id 最大者。
    这些冲突品种当前都不在 S2 白名单，故不影响 S2；但一旦扩散到白名单，
    成本会被静默放大/缩小。本守卫阻断扩散；非白名单冲突仅在 detail 展示。
    """
    try:
        wl = list(c.whitelist)
        if not wl:
            return False, "白名单费率同条件唯一", "白名单为空", "无法判定：白名单为空"
        rows = c.rows("""
            SELECT variety_code, action, count(*) AS n
            FROM l3_ref.dim_trading_cost
            WHERE effective_to IS NULL AND instrument_kind='FUTURE'
              AND upper(variety_code) = ANY(:wl)
            GROUP BY 1,2 HAVING count(*) > 1
        """, wl=wl)
        wl_bad = [(r[0], r[1], int(r[2])) for r in rows]
        all_bad = int(c.scalar("""
            SELECT count(*) FROM (
              SELECT variety_code, action FROM l3_ref.dim_trading_cost
              WHERE effective_to IS NULL AND instrument_kind='FUTURE'
              GROUP BY 1,2 HAVING count(*) > 1
            ) t
        """) or 0)
        obs = f"白名单冲突={len(wl_bad)},全表冲突组={all_bad}"
        detail = "" if not wl_bad else "白名单费率冲突：" + ",".join(f"{v}/{a}×{n}" for v, a, n in wl_bad)
        return not wl_bad, "白名单品种同条件 active 费率唯一", obs, detail
    except Exception as e:  # noqa: BLE001
        return False, "白名单品种同条件 active 费率唯一", "查询失败", str(e)[:200]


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


def _c_roll_gap_aware(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261107-15 / CL-20261108-04：换月映射必须跨休市感知，且 SP 不能再漏 n_bars。

    054 用「事件落在 [bucket, next_bucket)」判归属，60m 网格上 15:00→22:00
    的休市空隙被算进 15:00 那根，把 21:15 的夜盘换月归到日盘收盘桶。
    055 把上界 clamp 到 min(next_bucket, bucket+名义周期)，并补一个归
    next_bucket 的分支；同时补上漏写的 n_bars 列。

    这里直接读**当前生效的 SP 定义**做防回退检查（与 VAR-SCOPE-WIRED 同思路）：
    以前 CL-15 挂 high 却没有任何断言覆盖，重跑一次错归就会静默复发。
    """
    label = "L2 换月映射跨休市感知（055 未回退）"
    try:
        d = c.scalar(
            "SELECT pg_get_functiondef("
            "'public.sp_build_l2_roll_segment(text,boolean,text)'::regprocedure)") or ""
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "055 三参签名不存在 → SP 已回退到 054，跨休市错归会静默复发")
    tokens = {
        "上界clamp": "least(t.bucket +",
        "空隙分支": "SELECT t.next_bucket AS bar_ts",
        "单品种参数": "p_symbol",
        "n_bars补齐": "fs.n_bars",
    }
    missing = [k for k, t in tokens.items() if t not in d]
    return not missing, label, (
        f"sig=(text,boolean,text) ddl_len={len(d)} 缺失标记={missing or '无'}"), (
        "" if not missing else
        "SP 定义缺少 " + ", ".join(missing) +
        " → 055 被回退或部分覆盖，跨休市错归 / INSERT 漏列会静默复发"
        "（CL-20261107-15 / CL-20261108-04）")


def _c_roll_gap_data(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-15 回归哨兵：2026-11-04 PF888 21:15 夜盘换月必须归到夜盘首桶。

    近 120 天 min60/min30 各 17,933 个跨休市空隙里只有这 1 件换月事件落入，
    故固定作为回归样本。判的是**当前主表状态**（不靠时间窗口衰减）：
    只要有人重跑出 15:00 桶或后复权没重建，立刻 block FAIL。
    """
    label = "PF888 夜盘换月段落在夜盘首桶且后复权已抹平"
    try:
        segs = c.rows("""
            SELECT freq, seg_start::text, cum_offset::text
            FROM l2_adj.roll_segment
            WHERE symbol = 'PF888' AND freq IN ('min30', 'min60')
              AND seg_start >= '2026-11-04 00:00+08'::timestamptz
              AND seg_start <  '2026-11-05 00:00+08'::timestamptz
            ORDER BY freq
        """)
        off = c.scalar("""
            SELECT adj_offset::text FROM l2_adj.bar_60m_ba
            WHERE symbol = 'PF888'
              AND bucket = '2026-11-04 22:00+08'::timestamptz
        """)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", "主表查询失败"
    got = {r[0]: (r[1], r[2]) for r in segs}
    want_start = {"min30": "2026-11-04 21:30", "min60": "2026-11-04 22:00"}
    bad: list[str] = []
    for f, want in want_start.items():
        if f not in got:
            bad.append(f"{f} 缺段")
        elif not got[f][0].startswith(want):
            bad.append(f"{f} seg_start={got[f][0]}（应为 {want} 之后，不得是 15:00）")
        elif not got[f][1] or float(got[f][1]) <= 0:
            # ★ 不再硬编码 320（2026-11-09，CL-20261109-19）。换会话网格后，换月检测
            #   的锚点 15m 桶价格变了一档，检出的缺口随之 320→340（PF tick=2，20=10 跳）。
            #   硬编码的数字一改网格就失效，而本断言的意图只有两条：
            #   ① 换月必须落在夜盘首桶（上面已断言）；② 后复权按该段 cum_offset 抹平。
            #   所以这里只要求「累计缺口为正」——具体数值由 ROLL-MIN5-NO-FAKE-JUMP 的
            #   恒等式（ba 与 raw 的价差恰等于 -roll_delta）来保证自洽。
            bad.append(f"{f} cum_offset={got[f][1]}（应为正数：该品种的累计换月缺口）")
    # ② 后复权已抹平：22:00 那根的 adj_offset 必须等于 min60 段的 cum_offset。
    want_off = float(got["min60"][1]) if "min60" in got and got["min60"][1] else None
    if off is None or want_off is None or abs(float(off) - want_off) > 1e-6:
        bad.append(f"bar_60m_ba@22:00 adj_offset={off}"
                   f"（应与 min60 段 cum_offset={want_off} 相等，断层未抹平）")
    return not bad, label, f"segs={got} ba_adj_offset={off}", (
        "" if not bad else
        "；".join(bad) + " → 换月又归到日盘收盘桶或后复权未重建（CL-20261107-15）")


def _c_roll_positivity_shortcircuit(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261107-16 / C2：默认路径必须短路 shift 计算，否则 min5 会再 OOM。

    055 及以前 `low_off` 对每根 bar 跑相关子查询、`shift_calc` 再做一次
    `max(low)-min(low)` 全表聚合；结果却只在 p_positivity=true 才被使用，
    生产所有调用都走 false。bar_5m = 3477 MB / 82 品种，PG 容器只有 3 GiB，
    全量 min5 重跑两次 OOM（42/71 分钟）、堵 `ALTER TABLE fusion_position` 58 分钟。
    056 用 `AND 'f'::boolean` 让优化器常数折叠成空集，并把 true 分支改成区间 JOIN。
    """
    label = "min5 后复权 shift 默认路径短路（056 未回退）"
    try:
        d = c.scalar(
            "SELECT pg_get_functiondef("
            "'public.sp_build_l2_roll_segment(text,boolean,text)'::regprocedure)") or ""
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", "读取 SP 定义失败"
    must = {
        "常数短路": "AND %4$L::boolean",
        "区间JOIN": "LEFT JOIN full_segs s",
        "取消二次全表聚合": "greatest(max(low) - min(low), 1.0)",
    }
    missing = [k for k, t in must.items() if t not in d]
    legacy = "ORDER BY s.seg_start DESC LIMIT 1" in d
    ok = not missing and not legacy
    return ok, label, (
        f"ddl_len={len(d)} 缺失={missing or '无'} 旧相关子查询残留={legacy}"), (
        "" if ok else
        "056 被回退或只改了一半 → p_positivity=false 仍会全表扫 bar_5m，"
        "min5 重跑可能再次打满 3 GiB 容器内存并堵锁（CL-20261107-16）")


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

    for rel, need in (("app/strategies/v5x/snapshot.py", "_replay_orders"),
                      ("app/scheduler.py", "push_snapshot")):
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

    # 调度注册：id="v5x_snapshot" 必须出现（否则快照永远不会被定时调用）
    try:
        sched_src = (root / "app/scheduler.py").read_text(encoding="utf-8")
        registered = 'id="v5x_snapshot"' in sched_src or "id='v5x_snapshot'" in sched_src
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
    if brief_src.count("send_notify(") < 2:
        bad.append("brief.py 未分别推送交易/状态两条消息")
    obs.append(f"send_notify_x{brief_src.count('send_notify(')}")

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
    """V5X 漏扫补扫工具真实存在且接线正确（CL-20261211-03）。

    要挡的失效模式：补扫脚本写了却没人能跑（缺 main/缺 scan_range）、或补扫
    被错误地做成「推送」而不是「只落库 replay」——历史 bar 价格过时，补推会
    误导下单。做源码级 AST/文本断言 + 行为级 dry-run 导入对拍。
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
    # ① 调度字典：v5x_backfill 已登记且 enabled；
    try:
        rows = c.rows("SELECT enabled, executor FROM ops.scheduled_task "
                      "WHERE task_id = 'v5x_backfill'")
        if not rows:
            bad.append("ops.scheduled_task 缺 v5x_backfill（补扫未纳入调度）")
        elif not rows[0][0]:
            bad.append("v5x_backfill.enabled=false（补扫被字典关停）")
        else:
            obs.append(f"sched=on/{rows[0][1]}")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"调度字典查询失败：{type(exc).__name__}: {exc}")
    # ② scheduler.py AST：真实注册 _v5x_backfill_job 作业（防「字典有行、代码没接线」）
    try:
        import ast
        sch_src = (root / "app" / "scheduler.py").read_text(encoding="utf-8")
        tree = ast.parse(sch_src)
        has_def = any(isinstance(n, ast.FunctionDef) and n.name == "_v5x_backfill_job"
                      for n in ast.walk(tree))
        has_reg = "id=\"v5x_backfill\"" in sch_src or "id='v5x_backfill'" in sch_src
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
      E. 字典行存在、executor≠apscheduler、schedule 不是 5 段 cron、meta.code_cron 非空。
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
        tree = ast.parse((root / "app/scheduler.py").read_text(encoding="utf-8"))
        node = None
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            name = getattr(n.func, "attr", None) or getattr(n.func, "id", None)
            if name != "add_job":
                continue
            idv = dict((kw.arg, kw.value) for kw in n.keywords if kw.arg).get("id")
            if isinstance(idv, ast.Constant) and idv.value == "v5x_close_scan":
                node = n
                break
        if node is None:
            bad.append("scheduler.py 未注册 v5x_close_scan 作业")
        else:
            trig = dict((kw.arg, kw.value) for kw in node.keywords if kw.arg).get("trigger")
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
            if executor == "apscheduler":
                bad.append("executor=apscheduler → resync 会用 5 段 cron 覆盖 second=10")
            if len(schedule.split()) == 5:
                bad.append(f"schedule={schedule!r} 是合法 5 段 cron，会被 resync 覆盖")
            if not code_cron:
                bad.append("meta.code_cron 为空（真实节奏意图丢失）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"字典核对失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。收盘链断 = 信号晚到甚至永远不到（CL-20261109-17）")


def _c_cfg_strategy_override(c: Ctx) -> tuple[bool, str, str, str]:
    """`strategies.<key>.params` 覆盖层必须真的生效（CL-20261108-09）。

    这条防的是「文档说能改、代码里没人读」：`YamlConfig` 一度**没有**
    `strategies` 字段，而 `registry.params_for` 用
    `getattr(get_settings(), "strategies", None)` 取覆盖 —— 恒为 None，
    于是 scheduler 里「只有 config 显式写了才会覆盖」的注释是反的。

    三面同时判（零 DB、零时间衰减）：
      1. **字段存在**：`YamlConfig.model_fields` 有 `strategies`，
         `Settings` 有同名属性；
      2. **返回纯 dict**：给 pydantic 模型会让 `registry` 的 `isinstance(ov, dict)`
         判假 → 覆盖再次静默失效（这比死代码更隐蔽）；
      3. **端到端合并**：临时替换 `get_settings`，验证 `params_for` 真的合并了
         覆盖值，且 `_fusion_params` 把它落到 FusionConfig。
    """
    label = "策略 config 覆盖层真实生效（strategies.<key>.params）"
    try:
        import app.core.config as cfgmod
        from app.core.config import EnvSettings, Settings, YamlConfig
        from app.strategies.registry import params_for
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "配置/注册表不可导入（CL-20261108-09）")

    bad: list[str] = []
    observed: list[str] = []

    if "strategies" not in YamlConfig.model_fields:
        bad.append("YamlConfig 缺 strategies 字段 → 覆盖层永远是 None")
    if not hasattr(Settings, "strategies"):
        bad.append("Settings 未暴露 strategies 属性")

    def _mk(strategies: dict | None) -> Settings:
        y = YamlConfig.model_validate({"strategies": strategies} if strategies else {})
        return Settings(env=EnvSettings(), yaml=y)

    try:
        s = _mk({"fusion_v34": {"params": {"sl_atr": 1.5}}})
        st = s.strategies
        plain = isinstance(st.get("fusion_v34"), dict)
        observed.append(f"plain_dict={plain}")
        if not plain:
            bad.append("Settings.strategies 返回的不是原生 dict → registry 会静默跳过")

        orig = cfgmod.get_settings
        try:
            cfgmod.get_settings = lambda: s
            merged = params_for("fusion_v34")
        finally:
            cfgmod.get_settings = orig
        observed.append(f"params_for={merged}")
        if merged.get("sl_atr") != 1.5:
            bad.append(f"params_for 未合并覆盖值：{merged!r}")

        # 无覆盖时必须为空（生产现状：cloud.yaml 没有 strategies 段）
        orig = cfgmod.get_settings
        try:
            cfgmod.get_settings = lambda: _mk(None)
            empty = params_for("fusion_v34")
        finally:
            cfgmod.get_settings = orig
        if empty:
            bad.append(f"无 strategies 段时 params_for 应为空，实得 {empty!r}")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"端到端合并异常 {type(exc).__name__}: {exc}", (
            "覆盖层接线不完整（CL-20261108-09）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。按注释改配置调参会静默无效（CL-20261108-09）")


def _c_factor_z_ts_distinct(c: Ctx) -> tuple[bool, str, str, str]:
    """A1 / CL-20261108-20：横截面 z 与时序 z 必须是两个因子、两种语义。

    为什么这条值得一条 block 断言
    ----------------------------
    `member_net_z`（横截面 z，groupby trade_date）长期被当成「单品种择时门」使用，
    拿错语义不报错、只静默失效。实测 38 白名单近 365 日：
    **19/38 个品种 |z|>=1 占比为 0%**（avg|z| 0.150~5.858），门控 100% 误杀。
    这种错配属于「同名不同义」——与 `dim_variety.is_active` 同一类坑，
    只靠 code review 挡不住，必须机器判定「两种 z 真的不是同一个东西」。

    断言分两层，全部衡量「此刻的行为」：
      · 行为级（零 DB）：AST 抽出 `_zscore` 真身，用确定性序列验证
        ① 横截面模式：每个 trade_date 的 z 均值≈0、std≈1；
        ② 时序模式：前 min_periods-1 期必须无值（不许拿不足样本硬算）；
        ③ 两模式在同一 (symbol, date) 上 >=90% 不相等（防又合并回一套）；
        ④ **无前视**：只用前 60 期算出的 z 与用全量算出的前 60 期逐位相同
           （防「用全样本均值/标准差」这种最隐蔽的前视）；
      · 数据级：`member_net_ts_z` 已注册（version=1.1）、近 90 日有值，
        且逐品种 |z|>=1 占比为 0 的品种数 < 一半（与横截面 19/38 形成对照）。
    """
    label = "因子 z 语义可辨：member_net_z=横截面 / member_net_ts_z=时序"
    bad: list[str] = []
    observed: list[str] = []

    # ---------- ① 行为级：AST 抽出 _zscore 真身（不 import 整个脚本）----------
    try:
        import ast
        from datetime import date as _date, timedelta as _td

        import numpy as np
        import pandas as pd

        path = (Path(__file__).resolve().parents[2] / "scripts"
                / "compute_factor_value.py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        node = next((nd for nd in tree.body
                     if isinstance(nd, ast.FunctionDef) and nd.name == "_zscore"), None)
        if node is None:
            return (False, label, "compute_factor_value.py 找不到 _zscore",
                    "_zscore 缺失说明 z 口径实现被删/改名（CL-20261108-20）")
        consts = {"TS_Z_WINDOW": 60, "TS_Z_MIN_PERIODS": 20}
        for nd in tree.body:
            if (isinstance(nd, ast.Assign) and len(nd.targets) == 1
                    and isinstance(nd.targets[0], ast.Name)
                    and nd.targets[0].id in consts):
                try:
                    consts[nd.targets[0].id] = int(ast.literal_eval(nd.value))
                except Exception:                            # noqa: BLE001
                    pass
        ns: dict = {"pd": pd, "np": np, **consts}
        exec(compile(ast.Module(body=[node], type_ignores=[]),
                     "<_zscore>", "exec"), ns)               # noqa: S102
        _zscore = ns["_zscore"]
        min_p = int(consts["TS_Z_MIN_PERIODS"])
        observed.append(f"ts_window={consts['TS_Z_WINDOW']} min_periods={min_p}")

        n_days = 90
        rows = []
        for k, sym in enumerate(("A888", "B888", "C888")):
            base = 100.0 * (k + 1)
            for d in range(n_days):
                # A 逐日 +1 陡升，B/C 近乎横盘 -> 两种 z 必然给出不同结论
                v = base + d * (1.0 if k == 0 else 0.1) + (d % 7) * 0.5
                rows.append({"symbol": sym,
                             "trade_date": _date(2026, 1, 1) + _td(days=d),
                             "raw": float(v)})
        df = pd.DataFrame(rows)

        cs = _zscore(df, "raw", mode="cross_section")
        ts = _zscore(df, "raw", mode="time_series")
        d0 = _date(2026, 1, 1)
        d59 = d0 + _td(days=59)
        _df = df[(df["trade_date"] == d0)]
        d0_cs = _df.merge(cs[["symbol", "trade_date", "z"]],
                          on=["symbol", "trade_date"])["z"]
        if abs(float(d0_cs.mean())) > 1e-9 or abs(float(d0_cs.std(ddof=0)) - 1.0) > 1e-6:
            bad.append("横截面模式未按 trade_date 标准化（day0 mean/std 偏离 0/1）")
        else:
            observed.append("cs_day0_mean0_std1")

        early = ts[ts["trade_date"] < d0 + _td(days=min_p - 1)]
        if early["z"].notna().any():
            bad.append(f"时序模式在 min_periods={min_p} 之前就给了 z（样本不足硬算）")
        else:
            observed.append(f"ts_first_{min_p - 1}_null")

        a = cs.set_index(["symbol", "trade_date"])["z"]
        b = ts.set_index(["symbol", "trade_date"])["z"]
        both = a.notna() & b.notna()
        if not bool(both.any()):
            bad.append("两模式无可比样本")
        else:
            diff_ratio = float((abs(a[both] - b[both]) > 1e-9).sum()) / int(both.sum())
            observed.append(f"cs_vs_ts_diff={diff_ratio:.3f}")
            if diff_ratio < 0.9:
                bad.append(f"横截面 z 与时序 z 几乎相同（差异比 {diff_ratio:.2f} < 0.9）"
                           "——疑似又合并回同一套实现")

        part_ts = _zscore(df[df["trade_date"] <= d59], "raw", mode="time_series")
        j = part_ts.set_index(["symbol", "trade_date"])["z"]
        k2 = ts.set_index(["symbol", "trade_date"])["z"]
        idx = j.index.intersection(k2.index)
        idx = [t for t in idx if t[1] <= d59]
        if not idx:
            bad.append("无前视校验无样本")
        else:
            m = float(np.nanmax(np.abs(j.loc[idx].to_numpy(float)
                                      - k2.loc[idx].to_numpy(float))))
            observed.append(f"no_lookahead_maxdiff={m:.2e}")
            if not np.isfinite(m) or m > 1e-9:
                bad.append(f"时序模式存在前视（截断重算 maxdiff={m:.2e}）"
                           "——窗口不得依赖未来样本")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"行为级对拍异常 {type(exc).__name__}: {exc}")

    # ---------- ② 数据级：注册 + 落库 + 分布对照 ----------
    try:
        reg = {r[0]: (r[1], r[2]) for r in c.rows(
            "SELECT factor_id, version, enabled FROM l2_adj.factor_registry "
            "WHERE factor_id IN ('member_net_z','member_net_ts_z')")}
        observed.append(f"registry={sorted(reg)}")
        if set(reg) != {"member_net_z", "member_net_ts_z"}:
            bad.append(f"factor_registry 缺注册项：实得 {sorted(reg)}（migrations/058）")
        elif str(reg["member_net_ts_z"][0]) != "1.1":
            bad.append(f"member_net_ts_z version={reg['member_net_ts_z'][0]!r} != '1.1'")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"注册表检查失败：{type(exc).__name__}: {exc}")

    try:
        n_ts = int(c.scalar(
            "SELECT count(*) FROM l2_adj.factor_value "
            "WHERE factor_id='member_net_ts_z' AND trade_date >= CURRENT_DATE - 90") or 0)
        observed.append(f"ts_rows_90d={n_ts}")
        if n_ts <= 0:
            bad.append("member_net_ts_z 近 90 日 0 行（口径注册了但从未计算）")
        else:
            row = c.rows("""
                WITH w AS (SELECT variety_code||'888' AS s FROM l3_ref.tradable_variety
                           WHERE effective_from <= CURRENT_DATE
                             AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)),
                v AS (SELECT f.symbol, f.z_value FROM l2_adj.factor_value f
                        JOIN w ON w.s = f.symbol
                       WHERE f.factor_id='member_net_ts_z'
                         AND f.trade_date >= CURRENT_DATE - 90),
                g AS (SELECT symbol, count(*) FILTER (WHERE abs(z_value) >= 1) AS k
                        FROM v GROUP BY symbol)
                SELECT count(*), count(*) FILTER (WHERE k = 0) FROM g
            """)[0]
            n_sym, n_zero = int(row[0]), int(row[1])
            observed.append(f"ts_syms={n_sym} zero_ratio_syms={n_zero}")
            if n_sym == 0:
                bad.append("member_net_ts_z 未覆盖白名单任何品种")
            elif n_zero * 2 >= n_sym:
                bad.append(f"{n_zero}/{n_sym} 个品种 |z|>=1 占比为 0 —— 时序 z 退化"
                           "（横截面 z 的历史症状是 19/38）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"分布检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。横截面 z / 时序 z 语义再次混用，单品种择时门会静默失效（CL-20261108-20）")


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
        path = Path(__file__).resolve().parents[2] / "app" / "scheduler.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == "_v5x_scan_job"), None)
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
                text = ast.get_source_segment(path.read_text(encoding="utf-8"), handler) or ""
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
        src = (Path(__file__).resolve().parents[2] / "app" / "scheduler.py").read_text(
            encoding="utf-8")
        has_job = "def _v5x_scan_job" in src and 'id="v5x_scan"' in src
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


def _c_ci_same_source_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-4 / E3 / CL-20261108-17：CI 同源断言必须真接线且**此刻真通过**。

    衡量「现在的行为」，不查历史流水、也不只查字符串：
      · 两个 E3 测试文件存在，且 AST 里确有关键用例（防文件被掏空）；
      · 根 ``conftest.py`` 确实把 ``scripts/`` 加进 ``sys.path``
        （``235711a`` 误删它导致 GitHub 侧 pytest 整轮 0 用例）；
      · ``compute_factor_v1v6`` 顶层 import 的 ``factor_ic_scan`` / ``pgconn``
        在磁盘上可解析（防「清理未使用脚本」再次打断收集阶段）；
      · **直接执行 pytest 跑这两个文件**：rc=0、passed≥20、零 skipped。

    ⚠ 容器 ``/app`` 没有 ``.github/``，``ci.yml`` 的接线由 CI 自身的显式
      E3 step 自检，并由 C1–C5 三方同 sha 保证 GitHub/生产/本地配置一致。
    """
    import ast
    import subprocess

    label = "CI 同源断言已接线且真实通过（E3 / P2-4）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []
    tests = root / "tests"

    # ① 文件 + 关键用例（AST，防注释字符串假阳性）
    required = {
        "test_data_same_source.py": (
            "test_backtest_and_live_read_identical_bars",
            "test_source_drift_sentinel_fires",
            "test_both_chains_wired_to_single_entry",
        ),
        "test_signal_parity.py": (
            "test_same_params_hash_same_direction",
            "test_params_drift_is_detected",
            "test_execution_fork_contract_declared",
        ),
    }
    for name, funcs in required.items():
        p = tests / name
        if not p.is_file():
            bad.append(f"{name} 缺失")
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
            defined = {n.name for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef)}
            miss = [f for f in funcs if f not in defined]
            observed.append(f"{name}:{len(defined)}funcs")
            if miss:
                bad.append(f"{name} 关键用例缺失 {miss}")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"{name} 解析失败：{type(exc).__name__}: {exc}")

    # ② 根 conftest.py：scripts/ 必须在 sys.path 上
    cf = root / "conftest.py"
    if not cf.is_file():
        bad.append("根 conftest.py 缺失（235711a 误删事故复发）")
    else:
        try:
            src = cf.read_text(encoding="utf-8")
            has_insert = any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "insert"
                for n in ast.walk(ast.parse(src)))
            if not (has_insert and "scripts" in src):
                bad.append("conftest.py 未把 scripts/ 加进 sys.path")
            else:
                observed.append("conftest=sys.path+scripts")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"conftest.py 解析失败：{type(exc).__name__}: {exc}")

    # ③ 顶层 import 可达性：被误删一个就会让 pytest 收集整轮中断
    cf2 = root / "scripts" / "compute_factor_v1v6.py"
    if cf2.is_file():
        try:
            mods = {
                n.module for n in ast.walk(ast.parse(cf2.read_text(encoding="utf-8")))
                if isinstance(n, ast.ImportFrom)
                and n.module in ("factor_ic_scan", "pgconn")
            }
            for m in sorted(mods):
                ok = (root / "scripts" / f"{m}.py").is_file()
                observed.append(f"{m}.py={'ok' if ok else 'MISSING'}")
                if not ok:
                    bad.append(f"scripts/{m}.py 缺失 → pytest 收集会整轮中断")
            if not mods:
                bad.append("compute_factor_v1v6 顶层依赖清单为空，检查逻辑需复核")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"compute_factor_v1v6 解析失败：{type(exc).__name__}: {exc}")
    else:
        observed.append("compute_factor_v1v6=absent")

    # ④ 行为级：此刻真的执行 E3 两个测试文件
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest",
             str(tests / "test_data_same_source.py"),
             str(tests / "test_signal_parity.py"),
             "-q", "-rs", "-p", "no:cacheprovider"],
            cwd=str(root), capture_output=True, text=True, timeout=180)
        lines = [x for x in proc.stdout.strip().splitlines() if x.strip()]
        tail = lines[-1] if lines else "(no stdout)"
        observed.append(f"pytest_rc={proc.returncode} {tail[:90]}")
        if proc.returncode != 0:
            bad.append(f"E3 pytest rc={proc.returncode}：{tail[:160]}")
        m = re.search(r"(\d+) passed", proc.stdout)
        if not m or int(m.group(1)) < 20:
            bad.append("E3 passed 用例数 <20（疑似 0 用例假绿）")
        if re.search(r"\d+ skipped", proc.stdout):
            bad.append("E3 出现 skipped（CI/容器都不该跳过同源断言）")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"E3 pytest 执行失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。CI 同源断言未真实生效，E3 结论不可信（CL-20261108-17）")


def _c_ba_real_price_derived(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-25：日频派生必须回到真实价，不得在 BA 偏移空间做**比例**运算。

    为什么这条必须存在
    ------------------
    ``l2_adj.bar_60m_ba`` 是**等差**后复权（BA = 真实 + offset）。等差偏移的
    平移不变量只有**差值**（EMA / ATR / 枢轴 / 点数）；振幅率 ``(hh-ll)/c`` 与
    对数收益 ``log(c/c_prev)`` 都**不是**平移不变的。而全库有 23,940 根 BA 价为
    非正（FB888 35.2% / CJ888 33.2% / RU888 32.5%），于是：
      · ``amp`` 在 ``c < 0`` 时**符号翻转** → hvol 判据整体反向（实测 3,336 天）；
      · ``log`` 遇 0/负价 → ``-inf`` / NaN，污染簇冲击与日已实现波动。
    这些都不抛异常，只会让回测数字悄悄变形。故用合成序列把方向钉死。
    """
    label = "BA 空间的日频派生已回真实价（振幅不翻转 / 换月收益不冒充）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import numpy as np
        import pandas as pd

        from app.strategies.v5x.context import _cluster_shock, _daily_frame
    except Exception as exc:                                 # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "V5X 供数层不可导入 → BA 价格空间断言不可用（CL-20261108-25）")

    # 构造：真实价 100→98，偏移 -3300 让 BA 价为负；最后一根换月（偏移变化）
    try:
        real = np.array([100.0, 99.0, 98.0, 97.0])
        off = np.array([-3300.0, -3300.0, -3300.0, -3400.0])
        bars = pd.DataFrame({
            "symbol": ["FB888"] * 4,
            "bucket": pd.to_datetime(["2024-01-02 10:00", "2024-01-02 11:00",
                                      "2024-01-02 14:00", "2024-01-03 10:00"]),
            "open": real + off,
            "high": real + 1.0 + off,
            "low": real - 1.0 + off,
            "close": real + off,
            "volume": np.ones(4),
            "raw_c": real,
        })
        open_days = np.array([np.datetime64("2024-01-02"),
                              np.datetime64("2024-01-03")])
        d = _daily_frame(bars, open_days)
        d1 = d.iloc[0]
        d2 = d.iloc[1]

        observed.append(f"ba_min={float(bars['close'].min()):.0f}")
        observed.append(f"amp={float(d1['amp']):.6f} expect={4 / 98:.6f}")
        observed.append(f"close={float(d1['c']):.1f}")
        observed.append(f"roll_lret_nan={bool(pd.isna(d2['lret']))}")
        observed.append(f"neg_amp_days={int((d['amp'] < 0).sum())}")

        if not (bars["close"] <= 0).all():
            bad.append("合成数据未构造出负 BA 价，本断言失去意义")
        if abs(float(d1["amp"]) - 4.0 / 98.0) > 1e-9:
            bad.append(f"振幅未回真实价：{float(d1['amp']):.6f} != {4 / 98:.6f}"
                       "（在 BA 空间算 (hh-ll)/c 会符号翻转）")
        if float(d1["c"]) != 98.0:
            bad.append(f"日收盘不是真实价：{float(d1['c'])}")
        if int((d["amp"] < 0).sum()) != 0:
            bad.append("出现负振幅 → 振幅仍在 BA 空间计算")
        if not pd.isna(d2["lret"]):
            bad.append("换月日对数收益未置 NaN → 换月跳空会冒充真实收益")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"合成检查异常 {type(exc).__name__}: {exc}")

    # 防止回退：_cluster_shock 不得再自己用 BA 收盘取 log
    try:
        fake = pd.DataFrame({"symbol": ["RB888"], "td": [1], "c": [-3200.0],
                             "amp": [0.01], "vol": [0.01]})
        try:
            _cluster_shock(fake, 0)
        except ValueError:
            observed.append("cluster_shock_requires_lret=ok")
        else:
            bad.append("_cluster_shock 在缺 lret 列时未报错 → 可能已回退为 BA 空间取 log")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"簇冲击契约检查异常 {type(exc).__name__}: {exc}")

    return (not bad), label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。日频门控将读取失真的振幅/波动，历史回测数字不可信（CL-20261108-25）")


def _c_loguru_fmt_braces(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-24：loguru 只认 ``{}``，写成 ``%s`` 会原样打印占位符并丢参数。

    关键前提：**只检查 loguru 的调用方**。本项目同时存在标准库 ``logging``
    （``logger = logging.getLogger(__name__)``），那里 ``%s`` 是正确写法 ——
    盲改会把对的改坏（首版台账把 23 处标准库用法误计为缺陷，已订正）。

    ★ 2026-11-08 修守卫本身的漏检（CL-20261108-26 收尾时发现）：
      旧实现逐行跑正则，**跨行拼接的调用全部漏掉**——``logger.warning(\\n
      "第一段"\\n "（候选=%s）..."\\n, keys)`` 在这类写法下匹配不到，于是
      上一轮「已修复 4 处」其实还剩 6 处没修，而守卫一直 PASS。
      现改用 **AST**：隐式字符串拼接在 AST 里已合并成一个 Constant，跨行天然覆盖；
      并且只在**存在额外位置参数**时才判为「丢值」（单条消息里的 ``%`` 只是文本）。
    """
    import ast

    label = "loguru 调用不得使用 % 占位符（标准库 logging 不在此列）"
    bad: list[str] = []
    observed: list[str] = []
    _METHODS = ("info", "warning", "error", "debug", "exception", "critical", "trace")
    try:
        import re as _re

        root = Path(__file__).resolve().parents[2]
        pct = _re.compile(r"%[-+ 0#]*\d*(?:\.\d+)?[sdfr]")
        n_loguru = n_std = 0
        for p in list((root / "app").rglob("*.py")) + list((root / "scripts").rglob("*.py")):
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            try:
                tree = ast.parse(txt)
            except SyntaxError:
                continue
            # CL-20261124-04：旧实现用全文子串匹配 marks，而本守卫的
            # marks 常量与 docstring 自身就含 "from app.core.logging import"，
            # 导致本文件被误判为 loguru、把标准库 %s 误报为缺陷。
            # 改为 AST 检测真实 import（只认 from/import 语句，不看注释与字符串）。
            is_loguru = p.as_posix().endswith("app/core/logging.py") or any(
                (isinstance(n, ast.ImportFrom) and n.module
                 and ("app.core.logging" in n.module or n.module == "loguru"))
                or (isinstance(n, ast.Import)
                    and any(a.name == "loguru" or a.name.startswith("app.core.logging")
                            for a in n.names))
                for n in ast.walk(tree))
            rel = p.relative_to(root).as_posix()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if not (isinstance(fn, ast.Attribute) and fn.attr in _METHODS):
                    continue
                if not (isinstance(fn.value, ast.Name) and fn.value.id == "logger"):
                    continue
                if not node.args:
                    continue
                first = node.args[0]
                if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                    continue
                fmt = first.value
                if not pct.search(fmt) or "%(" in fmt:
                    continue
                if is_loguru:
                    # 只有「既有 % 占位符、又传了额外参数」才会真的丢值
                    if len(node.args) > 1:
                        n_loguru += 1
                        bad.append(f"{rel}:{node.lineno} 用 % 占位符并丢了 "
                                   f"{len(node.args) - 1} 个参数")
                else:
                    n_std += 1
        observed.append(f"loguru_bad={n_loguru}")
        observed.append(f"stdlib_ok={n_std}")
        if n_loguru:
            bad.insert(0, f"loguru 误用 {n_loguru} 处")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(observed), (
        "" if not bad else "；".join(bad[:6])
        + "。日志会原样打印 %s 并丢掉变量值，事故排查时最需要的信息恰好丢失")


def _c_position_sync_single_entry(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-26：写实盘持仓只允许有一条路。

    2026-11-08 事故形状：``upsert_position`` 有两个同名实现（一个写
    ``execution_position``、一个写 ``fusion_position``），``apply_fill`` 零调用方，
    ``bridge_report`` 的注释却声称持仓已被维护。**没有一处报错**，因为「没接线」
    本身不会抛异常 —— 只有断言能发现。

    断言（此刻可判，不查历史流水）：
      · 写 ``execution_position`` 的调用（``persistence.upsert_position(``，或
        文件内已 import ``app.execution.persistence`` 后的裸调用）只能出现在
        ``app/execution/position_manager.py`` 与 ``app/execution/position_sync.py``；
      · ``apply_fill(`` 的调用点只能出现在 ``position_sync.py``；
      · 两者都不许出现在 ``app/api/`` / ``app/scheduler.py`` / ``app/strategies/``
        —— 接口层和策略层直接写持仓正是要收口掉的东西。

    ⚠ 必须区分两个同名函数（这是本断言最容易写错的地方）：
      ``app.execution.persistence.upsert_position`` 写 **execution_position**（实盘持仓），
      ``app.strategies.fusion_signal.upsert_position`` 写 **fusion_position**（V3.4
      策略意图台账）。后者是策略内部状态机，不属本次收口范围 —— 首版断言没区分，
      把 scheduler 里两处 fusion 台账写入误判成违规。
    """
    label = "写实盘持仓只有 position_sync 一个业务入口（CL-20261108-26）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []

    allow_upsert = {"app/execution/position_manager.py",
                    "app/execution/position_sync.py"}
    allow_apply = {"app/execution/position_sync.py"}
    hits_upsert: list[str] = []
    hits_apply: list[str] = []

    for p in list((root / "app").rglob("*.py")):
        rel = p.relative_to(root).as_posix()
        txt = p.read_text(encoding="utf-8", errors="ignore")
        # 该文件是否把 execution 层持仓写函数带进了命名空间
        touches_exec_pos = (
            "from app.execution import persistence" in txt
            or "from app.execution.persistence import" in txt
            or "app.execution.position_manager" in txt
        )
        for i, line in enumerate(txt.splitlines(), 1):
            s = line.strip()
            if s.startswith("def ") or s.startswith("#"):
                continue
            if "upsert_position(" in s and "def upsert_position" not in s:
                is_exec_pos = ("persistence.upsert_position(" in s
                               or "position_manager.upsert_position(" in s
                               or touches_exec_pos)
                if not is_exec_pos:
                    continue                     # fusion_signal 的台账写入，不在此列
                hits_upsert.append(f"{rel}:{i}")
                if rel not in allow_upsert:
                    bad.append(f"{rel}:{i} 直接写 execution_position（应经 position_sync）")
            if "apply_fill(" in s and "def apply_fill" not in s:
                hits_apply.append(f"{rel}:{i}")
                if rel not in allow_apply:
                    bad.append(f"{rel}:{i} 绕过 position_sync 直接调 apply_fill")

    observed.append(f"upsert_calls={len(hits_upsert)} apply_fill_calls={len(hits_apply)}")
    if not hits_apply:
        bad.append("position_sync 里没有 apply_fill 调用 —— 收口了但没人用，等于没做")
    if (root / "app/execution/position_sync.py").is_file():
        observed.append("module=ok")
    else:
        bad.append("app/execution/position_sync.py 缺失（收口模块被删）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad[:6])
        + "。多入口写同一张持仓表，迟早出现「两个数都自称是真的」")


def _c_position_sync_switch_declared(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-26/27：两个新开关必须**在表里存在**，不能只靠代码默认值。

    区分两件事：①「故意关着」= 表里 enabled=false，是设计；②「行都不存在」=
    迁移没跑，此时 :func:`app.core.feature_switch.is_enabled` 回退默认值 false，
    **行为看起来一模一样**，但没人知道到底是哪一种。所以要断言行必须在。
    """
    label = "持仓同步/策略单源两个开关已在 cfg_feature_switch 登记"
    need = ("position_sync_enabled", "fusion_v34_live_enabled")
    rows = c.rows(
        "SELECT switch_key, enabled FROM cfg_feature_switch "
        "WHERE switch_key = ANY(:ks)", ks=list(need))
    got = {r[0]: bool(r[1]) for r in rows}
    miss = [k for k in need if k not in got]
    observed = " ".join(f"{k}={'on' if v else 'off'}" for k, v in sorted(got.items())) \
        or "(none)"
    bad = [f"开关缺失 {miss}（migrations/060 未应用？）"] if miss else []
    return not bad, label, observed, "" if not bad else "；".join(bad)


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
      2. 字典层：v5x 自动推送任务（v5x_hourly_brief）enabled=f，
         S2 四段任务（brief/eod/scan）enabled=t —— 防「关开关没关字典」。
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
            "('v5x_hourly_brief','five_min_s2_brief','five_min_s2_eod','five_min_s2_scan')")
        tk = {str(r[0]): bool(r[1]) for r in rows}
        if tk.get("v5x_hourly_brief", False):
            bad.append("字典 v5x_hourly_brief 仍 enabled=True（resync 会重新注册 V5X 推送）")
        for k in ("five_min_s2_brief", "five_min_s2_eod", "five_min_s2_scan"):
            if not tk.get(k, False):
                bad.append(f"字典 {k} 未 enabled=True（S2 推送链被移除）")
        obs.append(f"v5x_brief={'on' if tk.get('v5x_hourly_brief') else 'off'}"
                   f" s2={'on' if all(tk.get(k) for k in ('five_min_s2_brief','five_min_s2_eod','five_min_s2_scan')) else 'off'}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"字典层查询失败 {type(exc).__name__}: {exc}")

    # ---- 3) 接线层（真实引用，防名义切换）----
    try:
        sched = _5m_src("app", "scheduler.py")
        brief = _5m_src("app", "strategies", "five_min", "brief.py")
        checks = {
            "brief_job": 'id="five_min_s2_brief"' in sched and "def _five_min_s2_brief_job(" in sched,
            "eod_job": 'id="five_min_s2_eod"' in sched and "def _five_min_s2_eod_job(" in sched,
            "scan_job": 'id="five_min_s2_scan"' in sched and "def _five_min_s2_scan_job(" in sched,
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


def _c_roll_finer_anchor_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-06：min5 锚点必须取「15m 桶内第一根」，且 SQL/Python 双真源一致。

    为什么这条必须存在
    ------------------
    换月映射有两份实现：生产走 ``sp_build_l2_roll_segment``（SQL），
    人工/研究走 ``scripts/build_roll_segments.py::map_roll_to_freq``（Python）。
    历史上两份各写各的，044/055/056 三次都是「改了一边忘另一边」。
    更糟的是 063 首次实施时**从 055 的文本** CREATE OR REPLACE，把 056 的
    ``%4$L::boolean`` 常数折叠一起覆盖掉——性能从秒级退化到 166s/品种，
    且把 min5 全量重建重新推回 OOM 路径。这种事必须有断言盯。

    判据（都是「此刻的行为」）：
      1. pg_proc 里过程体同时含 ① 新分支 ``interval '15 minutes'``/``%5$L``
         和 ② 056 的短路 ``%4$L::boolean``（缺任何一个都是回归）；
      2. Python 侧 ``map_roll_to_freq`` 含 finer 分支（``freq_min < ANCHOR_MIN``）。
    """
    label = "min5 锚点取桶内第一根（SQL 含 056 短路 + Python 双真源一致）"
    bad: list[str] = []
    observed: list[str] = []

    src = c.scalar(
        "SELECT prosrc FROM pg_proc WHERE proname = 'sp_build_l2_roll_segment'") or ""
    sql_finer = "interval '15 minutes'" in src and "%5$L" in src
    sql_short = "%4$L::boolean" in src
    observed.append(f"sql_finer={sql_finer} sql_shortcircuit={sql_short}")
    if not sql_finer:
        bad.append("存储过程缺 CL-20261108-06 的「桶内第一根」分支")
    if not sql_short:
        bad.append("存储过程缺 056 的 shift 常数折叠（%4$L::boolean）→ 性能/内存回归")

    try:
        from pathlib import Path
        py = (Path(__file__).resolve().parents[2] / "scripts"
              / "build_roll_segments.py").read_text(encoding="utf-8")
        py_finer = "freq_min < ANCHOR_MIN" in py
    except Exception as exc:                              # noqa: BLE001
        py_finer = False
        bad.append(f"读 build_roll_segments.py 失败：{type(exc).__name__}")
    observed.append(f"py_finer={py_finer}")
    if not py_finer:
        bad.append("Python 侧 map_roll_to_freq 缺 finer 分支（双真源已分叉）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad) + " → 见 migrations/063（CL-20261108-06）")


def _c_roll_min5_no_fake_jump(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-06：5m 后复权序列的换月 delta 必须**精确**落在段首那根 bar 上。

    为什么从「阈值启发式」换成「精确恒等式」（2026-11-09 修正）：

    原判据是「``|ba_cc|>50`` 且 ``raw_cc < 10% * ba_cc``」——拿 close-to-close 比。
    它把 **116 根**旧映射（取桶末根）的假跳空抓了出来，但留下 2 根疑似：
    OI888@2012-11-02 09:50（ba 10052−10110=−58，raw 10024−10020=+4，delta=62）、
    SF888@2016-09-28 14:40（−154 / +6 / 160）。查下去发现**它们都是对的**：
    换月缺口落在段首那根 bar 的**开盘**里（open 从 4640 跳到 4800），close 只动 +6，
    于是 close-to-close 看着像大跳，实际上 delta 正好在段首兑现 —— 这是 063 的目标形态。
    阈值法无法区分「delta 在该兑现的 bar 兑现」与「delta 晚一根兑现」，只会误伤。

    新判据（精确、无阈值、无尺度依赖）：
        对每个 min5 段边界 T：
        ``(ba.close(T) - ba.close(T-)) - (raw.close(T) - raw.close(T-)) == -roll_delta``
    后复权 = raw + offset，且 offset 走 ``seg_start <= bucket`` 的 as-of join ——
    **只要 ba 是按当前段表重建的，delta 就必然正好在 T 兑现**，上式恒等成立。
    所以它真正衡量的是「ba 与当前 roll_segment 是否自洽」，抓的是
    **段表已改 / ba 没重建**（价格序列整体错位但 adj_offset 看着没事，正是
    CL-20261109-12 的静默形态），以及「offset 被算到别的 bar 上」。
    旧判据只在 |Δ|>50 时才看得见，且分不清「合法的大缺口」与「错位」。

    ⚠ 它**不**能替代 ROLL-FINER-ANCHOR-WIRED：段若被记错到桶末根，delta 照样
    在「错误的 T」上自洽，本断言看不出来——两者是互补的，缺一不可。

    ⚠ 只统计**已存在**的边界。边界整条丢失（上游门控把换月事件丢了）时这根 bar
    根本不在样本里，本断言看不见——那是 CL-20261108-05 的另一半（min5 与 min15
    段数差），根因是 ``idx_delta`` 门控依赖的 8888 指数在早年缺失，重跑只会
    得到更少事件，需要单独拍板，暂不并入这条断言。
    """
    # CL-20261211-02：窗口收窄到近 1 年，须在 label/detail 显式标注，
    # 避免把「近 1 年无假跳空」误读成「全历史无假跳空」。
    label = "5m 换月 delta 精确落在段首（近1年窗口，无假跳空）"
    if not c.whitelist:
        return False, label, "白名单为空", "l3_ref.tradable_variety 无有效品种"
    # CL-20261211-02：静态防回退——本函数源码必须保留 chunk 剪枝写法，
    # 否则退回开放区间 LATERAL 会重现 109s 慢查询 + signal 9 OOM。
    _self_src = Path(__file__).read_text(encoding="utf-8", errors="ignore")
    _fn_src = _self_src.split("def _c_roll_min5_no_fake_jump", 1)[-1].split("\ndef ", 1)[0]
    _regress = []
    if "b.bucket = ANY(ARRAY(SELECT seg_start FROM bd))" not in _fn_src:
        _regress.append("缺 =ANY(seg_start) 点查（会退回全表解压）")
    if "interval '3 days'" not in _fn_src:
        _regress.append("缺前收 3 天窗口（开放区间会 OOM）")
    if "seg_start >= now() - interval '1 year'" not in _fn_src:
        _regress.append("缺 bd 近 1 年下界")
    # CL-20261214-01：ba_at/raw_at 也必须有独立的时间下界。只靠 bd 下界 +
    # ANY(seg_start) 时，38 品种×95 段戳的 ANY 数组无法下推到压缩块 min/max，
    # 规划器放弃剪枝 → DecompressChunk×1070/扫 1240 万行 → 偶发 signal 9 OOM。
    # 2026-12-13 两次 OOM 即此因（其中一次由全量守卫自身触发）。
    if _fn_src.count("bucket >= now() - interval '1 year'") < 2:
        _regress.append("ba_at/raw_at 缺显式时间下界（chunk 剪枝失效会 OOM）")
    if _regress:
        return False, label, "静态防回退失败", "；".join(_regress)
    syms = sorted({w if w.endswith("888") else w + "888" for w in c.whitelist})
    # CL-20261211-02 + CL-20261214-01：原写法两个 LATERAL 用开放区间
    # x.bucket < seg_start，TimescaleDB 无法剪枝 → 全量解压 3700 万行压缩块 →
    # 109s 慢查询 + signal 9。12-11 修复为 =ANY(seg_start) 点查 + 前收 3 天窗口，
    # 但誊写时 ba_at/raw_at 漏加时间下界：38 品种×95 段戳的 ANY 数组无法下推，
    # 12-13 两次全量守卫规划出 DecompressChunk×1070/扫 1240 万行，触发 signal 9
    # （14:23/15:55 UTC，后者为跑守卫本身所致）。12-14 补 ba_at/raw_at 的
    # bucket >= now()-1year 下界：纯 EXPLAIN cost 214534→16242(-92%)、
    # Decompress 1070→23；实测 3.75s，n=101/bad=0/skipped=0 与守卫 PASS 逐项一致。
    # 时间下界同时满足 skill「断言衡量当下」（老历史段漂移不该每天扛 OOM）。
    sql = """
        WITH bd AS (
            SELECT symbol, seg_start, roll_delta FROM l2_adj.roll_segment
            WHERE freq = 'min5' AND symbol = ANY(:syms)
              AND seg_start >= now() - interval '1 year'
        ),
        ba_at AS (
            SELECT b.symbol, b.bucket, b.close FROM l2_adj.bar_5m_ba b
            WHERE b.symbol = ANY(:syms)
              AND b.bucket >= now() - interval '1 year'
              AND b.bucket = ANY(ARRAY(SELECT seg_start FROM bd))
        ),
        raw_at AS (
            SELECT r.symbol, r.bucket, r.close FROM l1_mkt.bar_5m r
            WHERE r.symbol = ANY(:syms)
              AND r.bucket >= now() - interval '1 year'
              AND r.bucket = ANY(ARRAY(SELECT seg_start FROM bd))
        )
        SELECT bd.symbol,
               count(*) AS n,
               count(*) FILTER (
                 WHERE abs((ba_at.close - p.close) - (raw_at.close - q.close)
                           + bd.roll_delta) > 1e-6) AS bad,
               max(abs((ba_at.close - p.close) - (raw_at.close - q.close)
                       + bd.roll_delta))::float AS mx,
               count(*) FILTER (WHERE abs(ba_at.close - p.close) > 50) AS big
          FROM bd
          JOIN ba_at  ON ba_at.symbol = bd.symbol AND ba_at.bucket = bd.seg_start
          JOIN raw_at ON raw_at.symbol = bd.symbol AND raw_at.bucket = bd.seg_start
          JOIN LATERAL (SELECT close FROM l2_adj.bar_5m_ba x
                         WHERE x.symbol = bd.symbol AND x.bucket < bd.seg_start
                           AND x.bucket >= bd.seg_start - interval '3 days'
                         ORDER BY x.bucket DESC LIMIT 1) p ON true
          JOIN LATERAL (SELECT close FROM l1_mkt.bar_5m y
                         WHERE y.symbol = bd.symbol AND y.bucket < bd.seg_start
                           AND y.bucket >= bd.seg_start - interval '3 days'
                         ORDER BY y.bucket DESC LIMIT 1) q ON true
         GROUP BY bd.symbol
    """
    try:
        # 64MB /dev/shm 装不下并行 worker 段（实测 DiskFull），关并行再跑
        c.session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
        rows = c.rows(sql, syms=syms)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {str(exc).splitlines()[0][:90]}", (
            "查询失败 → 无法判定（不要当成通过）")
    tot = sum(int(r[2]) for r in rows)
    mx = max((float(r[3] or 0) for r in rows), default=0.0)
    n_bd = sum(int(r[1]) for r in rows)
    n_big = sum(int(r[4]) for r in rows)
    worst = [f"{r[0]}={int(r[2])}" for r in rows if int(r[2])]
    return tot == 0, label, (
        f"近1年边界 {n_bd} 根 / 残差违约 {tot} 根 / 最大 {mx:.3f}"
        f"（|Δba|>50 的段首 {n_big} 根，均已由 roll_delta 解释）"
        + (f"（{','.join(worst)}）" if worst else "")
    ), ("" if tot == 0 else
        "delta 没在段首 bar 兑现（晚一根或记在桶末根）→ 见 migrations/063 + "
        "CL-20261108-06，需重算该品种 roll_segment 并重建 ba")


def _c_roll_segment_pending(c: Ctx) -> tuple[bool, str, str, str]:
    """换月事件必须落段，且 roll_segment_build 周期作业在位（CL-20261216-11）。

    背景（CL-20261216-09 / P0-2）：``sp_build_l2_roll_segment`` 此前无周期作业
    调用，roll_segment 全表停在 2026-11-04，11-05~12-16 已检出 26 次换月事件
    全部不落段。修复后由 scheduler 的 roll_segment_build（每 5 分钟）用**同一双门**
    预检：15m 锚点 ``|cc| > amp + 1e-6 AND coalesce(idx_delta, 1e9) < 0.40*|cc|``，
    桶 > 该符号 min15 末段 seg_start 即命中。

    本断言用与调度器同式的 SQL（90 天物化窗 + jit=off，实测 ~0.8s）直接看数据：
      * 存在双门检出、但超过 2 小时仍未落段的候选 → FAIL（覆盖「作业停摆/被禁」）；
      * 同时校验 ops.scheduled_task 中 roll_segment_build enabled 且 executor=
        apscheduler，且 app/scheduler.py 真注册了该作业并调用存储过程 → 防「字典
        被关」或「代码回退删掉注册」。2 小时宽限 = 12 个调度周期，避免刚换月
        那几分钟误报。
    """
    label = "换月事件全部落段且 roll_segment_build 作业在位（待落候选=0）"
    if not c.whitelist:
        return False, label, "白名单为空", "l3_ref.tradable_variety 无有效品种"
    syms = sorted({w if w.endswith("888") else w + "888" for w in c.whitelist})
    try:
        meta = c.rows(
            "SELECT enabled, executor FROM ops.scheduled_task "
            "WHERE task_id = 'roll_segment_build'")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {str(exc).splitlines()[0][:90]}", (
            "查 ops.scheduled_task 失败 → 无法判定")
    dict_ok = bool(meta and meta[0][0] and meta[0][1] == "apscheduler")
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "scheduler.py").read_text(
            encoding="utf-8", errors="ignore")
    except Exception:                                     # noqa: BLE001
        src = ""
    src_ok = ('id="roll_segment_build"' in src
              and "sp_build_l2_roll_segment" in src
              and "_roll_segment_build_job" in src)
    sql = """
        WITH w AS (
            SELECT unnest(CAST(:syms AS text[])) AS sym
        ), wm AS (
            SELECT w.sym,
                   coalesce((SELECT max(r.seg_start) FROM l2_adj.roll_segment r
                              WHERE r.symbol = w.sym AND r.freq = 'min15'),
                            '-infinity'::timestamptz) AS last_start
            FROM w
        ), recent AS MATERIALIZED (
            SELECT m.symbol, m.bucket, m.high, m.low, m.close
            FROM l1_mkt.bar_15m m
            WHERE m.bucket >= now() - interval '90 days'
              AND (m.symbol IN (SELECT sym FROM w)
                   OR m.symbol IN (SELECT replace(sym, '888', '8888') FROM w))
        ), cont AS (
            SELECT symbol, bucket,
                   (close - lag(close) OVER (
                        PARTITION BY symbol ORDER BY bucket)) AS cc,
                   ((high - low)
                    + coalesce(lag(high - low) OVER (
                        PARTITION BY symbol ORDER BY bucket), 0)) AS amp
            FROM recent
            WHERE symbol ~ '^[A-Za-z]+888$'
        ), idx AS (
            SELECT symbol, bucket,
                   abs(close - lag(close) OVER (
                        PARTITION BY symbol ORDER BY bucket)) AS idx_delta
            FROM recent
            WHERE symbol ~ '^[A-Za-z]+8888$'
        ), hits AS (
            SELECT c.symbol, c.bucket
            FROM cont c
            JOIN idx i ON i.symbol = replace(c.symbol, '888', '8888')
                      AND i.bucket = c.bucket
            JOIN wm ON wm.sym = c.symbol
            WHERE c.bucket > wm.last_start
              AND c.cc IS NOT NULL
              AND abs(c.cc) > c.amp + 1e-6
              AND coalesce(i.idx_delta, 1e9) < 0.40 * abs(c.cc)
        )
        SELECT symbol,
               count(*) AS n,
               max(bucket) AS latest_bucket,
               bool_or(bucket < now() - interval '2 hours') AS stale
        FROM hits
        GROUP BY symbol
        ORDER BY latest_bucket DESC
    """
    try:
        c.session.execute(text("SET LOCAL jit = off"))
        c.session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
        rows = c.rows(sql, syms=syms)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {str(exc).splitlines()[0][:90]}", (
            "预检查询失败 → 无法判定（不要当成通过）")
    stale = [r for r in rows if r[3]]
    fresh = [r for r in rows if not r[3]]
    ok = dict_ok and src_ok and not stale
    detail = (f"待落候选品种 stale={len(stale)} fresh={len(fresh)}，"
              f"字典在位={dict_ok} 代码注册={src_ok}")
    if stale:
        detail += "；超2h未落：" + ",".join(str(r[0]) for r in stale[:8])
    reason = ""
    if not dict_ok:
        reason = "ops.scheduled_task 的 roll_segment_build 缺失/禁用/非 apscheduler → 恢复字典型行"
    elif not src_ok:
        reason = "app/scheduler.py 缺 roll_segment_build 注册或存储过程调用 → 代码回退"
    elif stale:
        reason = ("双门已检出换月事件但 2h 未落段 → 跑 scripts/ops/rebuild_roll_all_freqs.py "
                  "或排查 roll_segment_build 作业失败日志")
    return ok, label, detail, reason


def _c_minute_continuous_continuity(c: Ctx) -> tuple[bool, str, str, str]:
    """交易时段内主连(continuous)分钟无长段缺口，且自愈作业在位（CL-20261216-12）。

    背景：主连 1min 由 akshare 新浪单源采集（MinuteCollector），单品种接口失败/
    空返回只记 warning 即跳过该分钟，无重试。按 (品种,分钟) 对拍 contract 有而
    continuous 无的缺口，30 天内几乎每日发生（集中在交易时段边界，少量品种持续
    数分钟）。continuous_gap_backfill 自愈作业（*/5 :03/:08/...）会从 contract
    主力派生补齐；本断言判「自愈后仍存在的长段缺口」——同一品种连续 ≥10 分钟缺
    失（≥2 个自愈周期）才算 FAIL，容忍边界 5 分钟内抖动。

    只判「已收盘的分钟」(ts < now()) 且 1 天窗口（与自愈作业同窗）；用 gaps-and-
    islands 算每个品种最长连续缺口段。同时校验 ops.scheduled_task 字典行在位且
    enabled + executor=apscheduler，防作业被禁/被删的静默失效。
    """
    label = "主连分钟无 ≥10 分钟连续缺口且 continuous_gap_backfill 在位"
    meta = c.rows(
        "SELECT enabled, executor FROM ops.scheduled_task "
        "WHERE task_id = 'continuous_gap_backfill'")
    dict_ok = bool(meta and meta[0][0] and meta[0][1] == "apscheduler")
    sql = r"""
        WITH w AS (
            SELECT regexp_replace(symbol, '888$', '') AS v
            FROM l3_ref.v_tradable_scope
            WHERE symbol LIKE '%888' AND symbol NOT LIKE '%8888'
        ), m AS (
            SELECT date_trunc('minute', ts) AS ts,
                   CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                        ELSE variety_code END AS v,
                   bool_or(layer = 'contract') AS hc,
                   bool_or(layer = 'continuous') AS h888
            FROM l0_raw.minute_bar
            WHERE ts >= now() - interval '1 day' AND ts < now()
              AND (CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                        ELSE variety_code END) IN (SELECT v FROM w)
            GROUP BY 1, 2
        ), gaps AS (
            SELECT v, ts FROM m WHERE hc AND NOT h888
        ), islands AS (
            SELECT v, ts,
                   ts - (row_number() OVER (PARTITION BY v ORDER BY ts)
                         * interval '1 minute') AS grp
            FROM gaps
        ), runs AS (
            SELECT v, count(*) AS n, min(ts) AS first_ts, max(ts) AS last_ts
            FROM islands GROUP BY v, grp
        )
        SELECT v, n, first_ts, last_ts FROM runs WHERE n >= 10
        ORDER BY n DESC LIMIT 12
    """
    try:
        bad = list(c.rows(sql) or [])
    except Exception as exc:  # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {str(exc).splitlines()[0][:90]}", (
            "缺口径检查询失败 → 不能当成通过")
    obs = (f"字典在位={dict_ok}；≥10min 连续缺口 {len(bad)} 段"
           + ("：" + ", ".join(f"{r[0]}({r[1]}min,{r[2]})" for r in bad[:6]) if bad else ""))
    ok = dict_ok and not bad
    reason = ""
    if not dict_ok:
        reason = "ops.scheduled_task 的 continuous_gap_backfill 缺失/禁用/非 apscheduler → 恢复字典行"
    elif bad:
        reason = ("主连分钟出现 ≥10min 连续缺口（≥2 个自愈周期未补）→ 查 continuous_gap_backfill "
                  "作业日志/采集源；必要时手动跑 scripts/ops/backfill_continuous_gaps.py --apply")
    return ok, label, obs, reason


def _c_roll_freq_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-05：四个频率的换月段必须由**同一组事件**派生。

    换月事件只在 15m 锚点上检测一次（``roll_events``），再映射到各目标频率；
    映射只能把落进同一根 bar 的多个事件**合并**（``sum(gap)``），不能凭空增删。
    因此两条恒等式必须同时成立：

    1. **``Σ roll_delta`` 跨频相等**。合并是求和运算，所以总量守恒；某一频偏小 =
       事件在映射中被静默丢弃（锚点落在目标表覆盖之外 / 门控多杀一行），偏大 =
       同一事件被重复计入。这是唯一能抓住"丢事件"的廉价聚合。
       ⚠ 注意不能用 ``Σ|roll_delta|``：相邻两笔符号相反的事件合并后会被抵消，
       绝对值之和必然变小，那是合法行为（38 品种里 5 个就是这么不同的）。
    2. **段数单调**：``min5 / min30 / min60 ≤ min15``。分辨率只会合并、不可能
       拆出更多段；违反说明某个频率混进了不属于当前口径的旧段。

    2026-11-09 四频统一重算后实测：38 品种两条全部成立。BU/FU/OI/SF/SM 段数在
    四频间不同（如 FU 138/144/142/139）是**合法的分辨率合并**，Σ 总量仍然相等。
    """
    label = "四频换月段同源（Σroll_delta 跨频相等 + 段数单调）"
    if not c.whitelist:
        return False, label, "白名单为空", "l3_ref.tradable_variety 无有效品种"
    syms = sorted({w if w.endswith("888") else w + "888" for w in c.whitelist})
    sql = """
        SELECT symbol,
               coalesce(sum(roll_delta) FILTER (WHERE freq = 'min5'),  0),
               coalesce(sum(roll_delta) FILTER (WHERE freq = 'min15'), 0),
               coalesce(sum(roll_delta) FILTER (WHERE freq = 'min30'), 0),
               coalesce(sum(roll_delta) FILTER (WHERE freq = 'min60'), 0),
               count(*) FILTER (WHERE freq = 'min5'),
               count(*) FILTER (WHERE freq = 'min15'),
               count(*) FILTER (WHERE freq = 'min30'),
               count(*) FILTER (WHERE freq = 'min60')
          FROM l2_adj.roll_segment
         WHERE symbol = ANY(:syms)
         GROUP BY symbol
         ORDER BY symbol
    """
    try:
        rows = c.rows(sql, syms=syms)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {str(exc).splitlines()[0][:90]}", (
            "查询失败 → 无法判定（不要当成通过）")
    if not rows:
        return False, label, "无段表数据", "l2_adj.roll_segment 为空"

    bad_sum, bad_mono = [], []
    for r in rows:
        vals = [float(x or 0) for x in r[1:5]]
        if max(vals) - min(vals) > 1e-6:
            bad_sum.append(f"{r[0]}({'/'.join(f'{v:.1f}' for v in vals)})")
        n5, n15, n30, n60 = (int(r[5]), int(r[6]), int(r[7]), int(r[8]))
        if n15 and (n5 > n15 or n30 > n15 or n60 > n15):
            bad_mono.append(f"{r[0]}({n5}/{n15}/{n30}/{n60})")

    ok = not bad_sum and not bad_mono
    detail = (f"{len(rows)} 品种 / 总量不符 {len(bad_sum)} / 段数单调违反 {len(bad_mono)}"
              + (f"；总量异常：{','.join(bad_sum[:4])}" if bad_sum else "")
              + (f"；段数异常：{','.join(bad_mono[:4])}" if bad_mono else ""))
    return ok, label, detail, ("" if ok else
                               "某频率的事件被丢/重复计入，或混入旧口径段 → "
                               "跑 scripts/ops/rebuild_roll_all_freqs.py 统一重算")


def _c_ba_price_identity(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-12：后复权行必须满足 ``ba.close - adj_offset == raw.close``。

    为什么这条不平凡：``sp_build_l2_back_adjusted`` 的**增量**模式只补
    ``bucket > max_bucket`` 的新桶。l1 侧历史一旦被修订（补数、888 连重算、
    口径回补），旧行会静默保留**错误的 close**，而 ``adj_offset`` 仍是对的——
    于是价格序列整体错位几十到几百点，整条链路不报任何错。

    2026-11-09 实测（252 交易日 A/B 对拍时发现）：**37/38 品种**在
    ``2026-10-21 09:15 ~ 2026-10-28 01:00`` 区间违约，60m 最大偏差 215 点
    （BR888）。修法是全量重建（``--force-ba``），不是改口径。

    窗口取 45 天：够抓"上个月刚被静默改坏"的情况，又不至于每天扫 12 年数据。
    """
    label = "后复权行与原始价自洽（ba.close - adj_offset == raw.close）"
    if not c.whitelist:
        return False, label, "白名单为空", "l3_ref.tradable_variety 无有效品种"
    syms = sorted({w if w.endswith("888") else w + "888" for w in c.whitelist})
    parts = []
    for freq, ba, raw in (("min5", "bar_5m_ba", "bar_5m"),
                          ("min15", "bar_15m_ba", "bar_15m"),
                          ("min30", "bar_30m_ba", "bar_30m"),
                          ("min60", "bar_60m_ba", "bar_60m")):
        parts.append(f"""
            SELECT '{freq}' AS freq,
                   count(*) FILTER (
                     WHERE abs(r.close - (a.close - a.adj_offset)) > 1e-6) AS n_bad,
                   max(abs(r.close - (a.close - a.adj_offset)))::float AS mx
              FROM l2_adj.{ba} a
              JOIN l1_mkt.{raw} r ON r.symbol = a.symbol AND r.bucket = a.bucket
             WHERE a.symbol = ANY(:syms)
               AND a.bucket >= now() - interval '45 days'
               -- 排除当日：盘中/收盘前生成的桶本身会随 l1 推进（半成品），
               -- 那是正常状态，不该在日常巡检里报红。历史桶必须自洽。
               AND a.bucket < date_trunc('day', now())""")
    sql = " UNION ALL ".join(parts)
    try:
        rows = c.rows(sql, syms=syms)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {str(exc).splitlines()[0][:90]}", (
            "查询失败 → 无法判定（不要当成通过）")
    tot = sum(int(r[1]) for r in rows)
    worst = max((float(r[2] or 0) for r in rows), default=0.0)
    per = ", ".join(f"{r[0]}={int(r[1])}" for r in rows if int(r[1]))
    return tot == 0, label, (
        f"45 天内违约定价 {tot} 根 / 最大偏差 {worst:.1f} 点"
        + (f"（{per}）" if per else "")
    ), ("" if tot == 0 else
        "l1 历史被修订而后复权只增量补新桶 → 跑 "
        "scripts/ops/rebuild_roll_all_freqs.py --force-ba "
        "（--symbols 可限定品种）重建；脚本在 scripts/ops/ 下，"
        "不在仓库根目录（CL-20261112-12 修正过时处方）")


def _c_mig_proc_baseline(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-13：关键过程的多迁移 token 必须同时存在（防旧基线覆盖新迁移）。"""
    label = "关键过程未被旧基线覆盖（迁移 token 集合完整）"
    dead: list[str] = []
    checked = 0
    for sig, tokens in MIG_PROC_BASELINE.items():
        try:
            ddl = c.scalar(
                "SELECT pg_get_functiondef(CAST(:sig AS regprocedure))", sig=sig) or ""
        except Exception:                                 # noqa: BLE001
            dead.append(f"{sig.split('(')[0]} 不存在")
            continue
        checked += 1
        miss = [f"{src}" for tok, src in tokens.items() if tok not in ddl]
        if miss:
            short = sig.split("(")[0].split(".")[-1]
            dead.append(f"{short} 缺[{', '.join(miss)}]")
    return not dead, label, (
        f"校验 {checked}/{len(MIG_PROC_BASELINE)} 个过程，缺失 {len(dead)} 处"
        + (f"：{'；'.join(dead)}" if dead else "")
    ), ("" if not dead else
        "有人用旧迁移作基线 CREATE OR REPLACE 了过程体 → 上面列出的迁移改动已被静默回退。"
        "修法：以**最新**一份重定义该过程的迁移为基线重写（不是最早那份），"
        "并核对本条断言全绿（CL-20261109-13 / 同型前例 20261107-16、20261109-12）")


def _c_l1_session_grid(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-14：白名单品种 2015 起的 L1 bucket 必须全部落在**会话网格**上。

    背景：库内 2004-12-22~2026-10-20 共 5,742 个交易日是旧网格
    （``time_bucket`` 左沿：60m = 09:00/10:00/11:00/13:00/14:00），
    2026-10-21~10-28 新旧两套并存（一天 15 根 30m），只有 10-29 之后才是会话网格。
    旧网格「内部自洽」——``30m 09:00 = 15m 09:00 + 09:15`` 同样精确成立 ——
    所以 ``check_cross_tf_consistency`` 只在**两套并存**时才报红，纯旧网格日抓不到。
    要把「口径已统一」变成可验证的事实，只能直接检 bucket 的墙钟时刻。

    判据：按频率列出**只可能出现在旧网格**的墙钟标签，命中即判红。
    不用「必须等于白名单标签集」，因为夜盘收盘时刻随品种而变（23:00/01:00/02:30），
    白名单会把合法的截断尾段也算成违规。

    | 频率 | 旧网格独有标签（日盘 + 夜盘起点） |
    |---|---|
    | 60m | 09:00 11:00 13:00 14:00 21:00 |
    | 30m | 09:00 10:30 11:00 11:30 13:30 14:00 21:00 |
    | 15m | 09:00 10:30 13:30 21:00 |
    | 5m  | 09:00 10:20 10:25 10:30 13:30 21:00 |

    ⚠ 只查 2015-01-01 起：那是本轮重建的边界，2015 年前**有意**保留旧网格
    （CL-20261109-14 决策 A/B/C 中选了 B：只统一回测窗口）。
    ⚠ 只查白名单 38 品种（×888 与 ×8888）：非白名单品种不在重建范围内。
    """
    label = "白名单 2015+ L1 bucket 全落在会话网格（无旧网格残留）"
    if not c.whitelist:
        return False, label, "白名单为空", "l3_ref.tradable_variety 无有效品种"
    base = sorted({w[:-3] if w.endswith("888") else w for w in c.whitelist})
    syms = sorted({v + suf for v in base for suf in ("888", "8888")})

    bad_labels: dict[str, list[str]] = {
        "bar_60m": ["09:00", "11:00", "13:00", "14:00", "21:00"],
        "bar_30m": ["09:00", "10:30", "11:00", "11:30", "13:30", "14:00", "21:00"],
        "bar_15m": ["09:00", "10:30", "13:30", "21:00"],
        "bar_5m":  ["09:00", "10:20", "10:25", "10:30", "13:30", "21:00"],
    }
    hits: list[str] = []
    total = 0
    for tbl, labs in bad_labels.items():
        try:
            n = c.scalar(
                f"SELECT count(*) FROM l1_mkt.{tbl} "
                " WHERE symbol = ANY(:syms) "
                "   AND bucket >= timestamptz '2015-01-01 00:00+08' "
                "   AND to_char(bucket, 'HH24:MI') = ANY(:labs)",
                syms=syms, labs=labs) or 0
        except Exception as exc:                          # noqa: BLE001
            return False, label, f"{tbl} 查询失败 {type(exc).__name__}: {str(exc)[:70]}", (
                "查询失败 → 无法判定（不要当成通过）")
        total += int(n)
        if n:
            hits.append(f"{tbl}={int(n):,}")
    return total == 0, label, (
        f"{len(syms)} 个 symbol / 2015-01-01 起 / 旧网格残留 {total:,} 根"
        + (f"（{', '.join(hits)}）" if hits else "")
    ), ("" if total == 0 else
        "仍有旧网格 bucket（time_bucket 左沿）→ 该区间未按会话网格重建，"
        "或重建脚本的 DELETE 窗口漏了边界。见 CL-20261109-14 / "
        "scripts/ops/rebuild_l1_grid.py")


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


def _c_backfill_gap_calendar_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-07：5m 缺口探测必须接交易日历、按「前后夜盘形态」分组。

    旧判据按星期几求众数，把节后首日（2026-10-08）80 根误判成缺口，
    导致 AO/SS 被补进新浪凌晨合成脏 bar。断言做三件事：
      1) 动态加载判据模块，用真实历史交易日跑**正反哨兵**；
      2) 检查探测脚本真实 import 了该模块、且已不再用 ``extract(dow``；
      3) 检查真源 ``public.futures_rule`` 近 30 天确实有交易日
         （``l3_ref.trade_calendar`` 实测停更到 10-08，不可用）。
    """
    label = "5m 缺口探测接 futures_rule 日历（防节后首日假阳性）"
    bad, obs = [], []
    root = Path(__file__).resolve().parents[2]
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "trading_day_caliber", root / "scripts/ops/trading_day_caliber.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001
        return False, label, f"判据模块加载失败 {type(e).__name__}", str(e)[:200]

    # 用 2026-09-28~11-10 的**真实**交易日集合（futures_rule 实测），稀疏集合
    # 会让「下一交易日」距离失真，把普通周五也算成长假。
    td = {date.fromisoformat(s) for s in (
        "2026-09-28 2026-09-29 2026-09-30 2026-10-08 2026-10-09 "
        "2026-10-12 2026-10-13 2026-10-14 2026-10-15 2026-10-16 "
        "2026-10-19 2026-10-20 2026-10-21 2026-10-22 2026-10-23 "
        "2026-10-26 2026-10-27 2026-10-28 2026-10-29 2026-10-30 "
        "2026-11-02 2026-11-03 2026-11-04 2026-11-05 2026-11-06 "
        "2026-11-09 2026-11-10").split()}
    for d, exp, tag in ((date(2026, 10, 8), False, "节后首日"),
                        (date(2026, 10, 9), True, "节后次日"),
                        (date(2026, 10, 12), False, "周一"),
                        (date(2026, 11, 10), True, "周二")):
        got = bool(mod.has_prev_session(d, td))
        obs.append(f"{tag}={got}")
        if got != exp:
            bad.append(f"{tag} {d} 期望 {exp} 实得 {got}")
    for d, exp, tag in ((date(2026, 9, 30), (True, False), "节前末日"),
                        (date(2026, 10, 8), (False, True), "节后首日"),
                        (date(2026, 11, 6), (True, True), "周五"),
                        (date(2026, 11, 10), (True, False), "窗口末端")):
        got = tuple(mod.session_shape(d, td))
        obs.append(f"shape_{tag}={got}")
        if got != exp:
            bad.append(f"{tag} {d} 期望形态 {exp} 实得 {got}")
    obs.append(f"src={mod.TRADING_DAY_TABLE}")
    if mod.TRADING_DAY_TABLE != "public.futures_rule":
        bad.append("交易日真源不是 public.futures_rule（停更的 trade_calendar 不可用）")
    try:
        src = (root / "scripts/ops/backfill_bars_from_5m.py").read_text(
            encoding="utf-8", errors="ignore")
    except OSError as e:
        return False, label, "读探测脚本失败", str(e)[:200]
    # 四形态判据：只有 has_prev_session（二分）仍会把节前末日误判成缺口
    wired = "trading_day_caliber" in src and "session_shape(" in src
    legacy = "extract(dow" in src or "GROUP BY dow" in src
    obs.append(f"wired={wired} legacy_dow={legacy}")
    if not wired:
        bad.append("探测脚本未真实引用交易日历判据模块")
    if legacy:
        bad.append("探测脚本仍按星期几分组（节后首日会复发假阳性）")
    n = c.scalar("SELECT count(DISTINCT trade_date) FROM public.futures_rule "
                 "WHERE trade_date >= CURRENT_DATE - interval '30 days'") or 0
    obs.append(f"calendar_30d={n}")
    if n < 5:
        bad.append(f"futures_rule 近 30 天仅 {n} 个交易日 → 日历真源可能停更")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-07")


def _c_bs_schema_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261116-01：blindspot 独立分区必须「表存在 + 有数据 + API 注册 + 视图存在」。

    专治「表建了没人读」——光有 schema 不算落地，必须证明数据进来了、
    API 路由在读、视图在聚合。任一环断裂即 block。
    """
    label = "少数面分区真实接线（表+数据+API+视图）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        ns = c.scalar("SELECT to_regnamespace('blindspot') IS NOT NULL")
        if not ns:
            return False, label, "schema 不存在", "blindspot schema 缺失（082 未应用或被 DROP）"
        obs.append("schema 在")

        ntab = c.scalar(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema='blindspot' AND table_type='BASE TABLE'")
        if (ntab or 0) < 7:
            bad.append(f"基表仅 {ntab} 张（应 >=7）")
        else:
            obs.append(f"基表 {ntab}")

        nitems = c.scalar("SELECT count(*) FROM blindspot.items")
        if not nitems or nitems < 1:
            bad.append("items 无数据（同步脚本没跑过）")
        else:
            obs.append(f"items {nitems} 行")

        nview = c.scalar(
            "SELECT count(*) FROM information_schema.views WHERE table_schema='blindspot'")
        if not nview or nview < 1:
            bad.append("展示视图缺失")
        else:
            obs.append(f"视图 {nview}")

        # 真实引用：API 路由源码必须显式读 blindspot schema
        api_src = Path(__file__).resolve().parents[2] / "app" / "api" / "routers" / "blindspot.py"
        if not api_src.exists():
            bad.append("API 路由文件缺失")
        else:
            body = api_src.read_text(encoding="utf-8", errors="replace")
            if "blindspot." not in body:
                bad.append("API 路由未引用 blindspot schema")
            else:
                obs.append("API 在读")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/读源码失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_bs_isolated_from_trading(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261116-01：blindspot（L0 阅读线索）不得渗入任何交易链路。

    检查两侧：① 交易 schema 的函数/视图定义不得引用 blindspot.*；
    ② blindspot API 路由不得写交易表（只读护栏）。避免「研究数据被当交易信号」。
    """
    label = "少数面分区与交易链路硬隔离"
    bad: list[str] = []
    obs: list[str] = []
    try:
        # ① 交易 schema 的函数/视图里不得出现 blindspot 引用
        hits = c.rows("""
            SELECT n.nspname, p.proname FROM pg_proc p
            JOIN pg_namespace n ON p.pronamespace=n.oid
            WHERE n.nspname IN ('l1_mkt','l2_adj','l3_ref','public')
              AND p.prokind IN ('f','p')
              AND pg_get_functiondef(p.oid) ILIKE '%blindspot.%'
            UNION ALL
            SELECT n.nspname, c.relname FROM pg_class c
            JOIN pg_namespace n ON c.relnamespace=n.oid
            WHERE c.relkind='v' AND n.nspname IN ('l1_mkt','l2_adj','l3_ref','public')
              AND pg_get_viewdef(c.oid) ILIKE '%blindspot.%'
        """)
        if hits:
            bad.append(f"交易对象引用 blindspot: {[tuple(r) for r in hits][:3]}")
        else:
            obs.append("交易对象零引用")

        # ② blindspot API 路由只读：不得出现 INSERT/UPDATE/DELETE 到交易表
        api_src = Path(__file__).resolve().parents[2] / "app" / "api" / "routers" / "blindspot.py"
        if api_src.exists():
            body = api_src.read_text(encoding="utf-8", errors="replace").upper()
            if any(kw in body for kw in ("INSERT INTO", "UPDATE ", "DELETE FROM", "L0_RAW.", "L1_MKT.", "L2_ADJ.", "L3_REF.")):
                bad.append("API 路由含写操作或交易表引用")
            else:
                obs.append("API 只读")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_synth_watermark_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261125-04：L1 增量水位表必须「建了且真有人读、真有人写」。

    qhyc 最隐蔽的失效模式是「表建好了却没有代码引用」（VAR-SCOPE-WIRED 的事故原型）。
    本断言从两侧锁死：
      1) schema：ops.bar_synth_watermark 存在且迁移 089 的关键列齐备；
      2) 生产代码真实引用：synthesizer 定义 resolve_synth_window/advance_watermark，
         且**两个调用方**（scheduler 主调度 + close_pipeline 收盘链）都调用了
         resolve_synth_window —— 只在一个地方接不算接通；
      3) 运行痕迹：一旦跑过至少一轮，runs 必须 > 0 且 covered_until 非空
         （防「代码 import 了、函数定义了，但从没真正推进过水位」）。
    """
    bad: list[str] = []
    seen: list[str] = []

    # 1) schema
    try:
        cols = {r[0] for r in c.rows(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='ops' AND table_name='bar_synth_watermark'")}
    except Exception as exc:  # noqa: BLE001
        cols = set()
        bad.append(f"水位表探测失败({type(exc).__name__})")
    need = {"key", "covered_until", "overlap_days", "runs", "last_success_at"}
    if not cols:
        bad.append("ops.bar_synth_watermark 不存在（migration 089 未应用）")
    elif not need.issubset(cols):
        bad.append(f"水位表缺列 {sorted(need - cols)}")
    else:
        seen.append("schema")

    # 2) 代码真实引用（读源码，不靠 import 猜测）
    synth_src = _repo_src("app", "ingest", "synthesizer.py")
    sched_src = _repo_src("app", "scheduler.py")
    close_src = _repo_src("app", "ingest", "close_pipeline.py")
    if "def resolve_synth_window(" not in synth_src:
        bad.append("synthesizer 未定义 resolve_synth_window")
    if "def advance_watermark(" not in synth_src:
        bad.append("synthesizer 未定义 advance_watermark")
    if "ops.bar_synth_watermark" not in synth_src:
        bad.append("synthesizer 未真正读写水位表")
    if "resolve_synth_window" not in sched_src:
        bad.append("scheduler 主调度未调用 resolve_synth_window")
    if "resolve_synth_window" not in close_src:
        bad.append("close_pipeline 收盘链未调用 resolve_synth_window")
    if not bad:
        seen += ["synthesizer", "scheduler", "close_pipeline"]

    # 3) 运行痕迹（仅在 schema 正常时判；冷启动刚部署允许 runs=0）
    if cols and need.issubset(cols):
        try:
            row = c.rows(
                "SELECT runs, covered_until IS NOT NULL AS has_cov "
                "FROM ops.bar_synth_watermark WHERE key='l1_bar_synth'")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"水位行探测失败({type(exc).__name__})")
            row = []
        if row:
            runs, has_cov = row[0]
            seen.append(f"runs={runs}")
            if not has_cov:
                bad.append("水位行存在但 covered_until 为空（从未成功推进）")
        else:
            seen.append("冷启动(无水位行，允许)")

    return not bad, "水位表建了且被主调度+收盘链真实读写", (
        f"{len(seen)} 处已接线: {', '.join(seen)}"), (
        "水位未真正接通：" + "; ".join(bad) if bad else "")


def _c_synth_watermark_safe(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261125-04：水位不得越过 L0 实际分钟（前移 = 静默漏桶）。

    水位 covered_until 表示「已追平校验通过覆盖到的 L0 最新分钟」。若它 > 当前
    L0 max(ts) 一个交易日以上，说明水位因时钟异常/误写前移，下次合成会从未来
    时点起算 → 中间桶再也不重算 = 静默漏桶。这是水位方案最致命的失效模式，
    必须 block 级钉死。冷启动（无水位行）本断言按 PASS 放行（由 WIRED 断言负责
    检查是否真的接通）。
    """
    try:
        row = c.rows("""
            SELECT w.covered_until, m.mx
            FROM (SELECT covered_until FROM ops.bar_synth_watermark
                  WHERE key='l1_bar_synth') w
            CROSS JOIN (SELECT max(ts) AS mx FROM l0_raw.minute_bar
                        WHERE ts > now() - interval '3 days') m
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "水位不超过 L0 实际最新分钟", f"读取失败 {type(exc).__name__}", str(exc)[:180]
    if not row:
        return True, "水位不超过 L0 实际最新分钟", "冷启动(无水位行)", ""
    cov, mx = row[0]
    if cov is None or mx is None:
        return True, "水位不超过 L0 实际最新分钟", "水位/L0 尚未就绪", ""
    # 允许水位比 L0 最新分钟领先不超过 1 小时（追平时的并发写入边界）；
    # 超过 36h = 水位跑到未来一个交易日以上 = 判定前移漏桶。
    lead_h = (cov - mx).total_seconds() / 3600
    ok = lead_h <= 36
    return ok, "水位不超过 L0 实际最新分钟（防前移漏桶）", (
        f"covered={cov:%Y-%m-%d %H:%M} L0max={mx:%Y-%m-%d %H:%M} lead={lead_h:.1f}h"), (
        "" if ok else "水位领先 L0 超过 36h，疑似前移漏桶——检查 advance_watermark 是否只在追平后调用")


def _c_5m_bar_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """逐品种 bar_5m 必须追平该品种 minute_bar 的「最后一根已收完桶」。

    CL-20261121-04：合成作业的聚合 max 追平校验会被一个活跃品种"代表"过去，
    CU888/SC888 停更 14 天照样全绿。这里按策略池逐 symbol 比对，且拒绝
    bar 标签跑到已收完桶之后（在途半截桶）。

    ★ 2026-12-14（CL-20261214-13）：期望桶改为「**已收盘且留足合成宽限**的最后一根」。
    旧式把 ``max(minute_bar.ts)`` 所在桶当「已收完桶」，但 09:10:0x 写的是 09:10 分钟的
    **在途**分钟行，其所属 5m 桶要到 09:15:00 才收盘 → 每个 5 分钟边界后必有 4 分钟
    结构性假红（实测 2026-12-11 09:10 对 UR888 期望 09:10、实际 09:05，同日 22:02
    全量 PASS）。现口径：``exp = min(floor5(minute_bar.max), floor5(now-180s)-5min)``
    —— 只要求「收盘满 180s 且分钟层已支撑」的桶，跨边界不再必然红，同时保留真落后检测。
    """
    try:
        rows = c.rows("""
            WITH p(symbol) AS (VALUES """ + ",".join(f"('{s}')" for s in FIVE_MIN_POOL) + """),
            m AS (SELECT p.symbol, max(b.ts) AS ts FROM p
                  LEFT JOIN public.minute_bar b ON b.symbol = p.symbol
                      AND b.ts >= now() - interval '3 days' GROUP BY 1),
            k AS (SELECT p.symbol, max(b.bucket) AS bk FROM p
                  LEFT JOIN l1_mkt.bar_5m b ON b.symbol = p.symbol
                      AND b.bucket >= now() - interval '3 days' GROUP BY 1)
            SELECT p.symbol, m.ts, k.bk
            FROM p JOIN m USING(symbol) JOIN k USING(symbol)
            WHERE m.ts IS NULL OR k.bk IS NULL
               OR k.bk <> date_trunc('hour', m.ts)
                    + floor(extract(minute from m.ts)::int / 5) * interval '5 minutes'
            ORDER BY 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
            "查询失败", f"{type(exc).__name__}: {str(exc)[:180]}"

    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz

    def _floor5(dt):
        return dt.replace(minute=(dt.minute // 5) * 5, second=0, microsecond=0)

    def _aware(dt):
        return dt if getattr(dt, "tzinfo", None) else dt.replace(tzinfo=_tz.utc)

    # ★ 2026-12-15（CL-20261215-07）：期望基准与容差口径三次修正后定稿。
    # 旧口径 now-180s-5min（"理论实时"）：合成作业按 :07/:37 跑 → 守卫 :20 跑时
    # :10 桶必然未合成（结构性假红；09:20 实测 FG888/MA888 bar=09:05 vs 期望 09:10）。
    # 改锚合成水位后仍假红：合成器**写在途桶**，水位领先已收完桶一根
    # （14:23 实测 MA888 bar=14:05 vs 水位 14:15）。
    # 定稿口径（与在途状态、时段、与日历都无关）：
    #   exp = 该品种分钟层已支撑的最后一根桶；
    #   bar 滞后 ≤ 30 分钟（= 合成作业一轮节奏，6 格）→ 不红（正常中间态）；
    #   bar 滞后 > 30 分钟 → 真落后，红；
    #   合成停摆（分钟层领先水位 > 75 分钟）→ 独立判红（避免"水位停摆→全绿"）；
    #   水位落后于已产出 bar > 10 分钟 → 水位记账滞后，红。
    try:
        now = _dtm.now(_tz.utc)
    except Exception:  # noqa: BLE001
        now = None
    if now is None:
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", "时钟不可用", ""
    try:
        water = c.scalar(
            "SELECT covered_until FROM ops.bar_synth_watermark WHERE key = 'l1_bar_synth'")
    except Exception:  # noqa: BLE001
        water = None
    try:
        # 最后一根「已收盘且过合成宽限」的桶（保留为水位缺失时的兜底基准）
        ref = _floor5(now - _td(seconds=180)) - _td(minutes=5)
    except Exception:  # noqa: BLE001
        ref = None
    if water is None:
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
            "合成水位缺失", "ops.bar_synth_watermark 无 l1_bar_synth 行 → 合成作业异常"
    w_rows = _aware(water)
    # 「合成水位停滞」改用**与日历无关**的双锚判定（CL-20261215-07 修正）：
    #   A. 水位落后于**已实际产出**的 bar 超过 10 分钟 → 水位记账滞后（FAIL）；
    #   B. 某品种的**分钟层**领先水位超过 75 分钟 → 合成作业停摆（FAIL）。
    # 为什么不按"距今多少分钟"判：午间休市（11:30-13:30）与非交易时段本来就不产
    # bar，水位不前进是正常的（2026-12-15 12:46/12:50 实测误判「停滞 73/78 分钟」）；
    # 而 is_hourly_collection_allowed 是小时线采集窗口，不含午休语义，不可直接用。
    try:
        max_bar = c.scalar("SELECT max(bucket) FROM l1_mkt.bar_5m")
    except Exception:  # noqa: BLE001
        max_bar = None
    if max_bar is not None:
        mb = _aware(max_bar)
        if _floor5(mb) - w_rows > _td(minutes=10):
            return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
                "合成水位落后于已产出的 bar", \
                f"bar_5m 最新={mb:%Y-%m-%d %H:%M} 而水位 covered_until={w_rows:%Y-%m-%d %H:%M}（差>10min）→ 水位记账滞后"
    # CL-20261124-02：合成器 DO UPDATE 写在途桶（bar 领先已收完桶）属正常中间态：
    # 不可出信号，但不算 block 故障。扫描器已由 require_fresh_safe 跳过这类品种。
    in_progress = []
    hard_bad = []
    for r in rows:
        sym, mts, bk = r[0], r[1], r[2]
        if mts is None or bk is None or ref is None:
            hard_bad.append((sym, mts, bk, ref))
            continue
        m_rows = _aware(mts)
        # 期望桶 = 该品种**分钟层已支撑**的最后一根（与在途状态无关）。
        # 容差 6 格 = 30 分钟 = 合成作业 minute_and_bars 的一轮节奏（:07/:37）：
        # 合成只在 :07/:37 跑两轮，期间分钟层会继续走（:40/:45/:50/:55…），
        # 而 bar_5m 停在上一轮写到的桶 → 固有滞后最大可达 5~6 格，属正常中间态。
        # 合成器还会在 :37 写入**在途桶**（水位领先已收完桶一根），所以水位不能直接
        # 当期望桶用（2026-12-15 14:23 实测 MA888 bar=14:05 vs 水位 14:15 假红）。
        # 真落后 = 滞后超过一整轮合成节奏；停摆 = 由下面的双锚 B 单独判定。
        exp = _floor5(m_rows)
        bk_f = _floor5(bk)
        # 合成停摆双锚 B：分钟层已领先水位 75 分钟以上 → 水位根本没跟着分钟走
        # （必须在"追平判定"之前独立评估，否则会被 continue 跳过）
        if _floor5(m_rows) - w_rows > _td(minutes=75):
            hard_bad.append((sym, mts, bk, f"分钟层 {_floor5(m_rows):%m-%d %H:%M} 领先水位 75min+"))
            continue
        if bk_f >= exp - _td(minutes=30):
            if bk_f < exp:
                in_progress.append((sym, mts, bk, exp))
            continue
        hard_bad.append((sym, mts, bk, exp))
    # CL-20261124-04：不再单独 logger.info —— 本文件无 logger 定义，
    # 盘中 in_progress 非空时会 NameError；在途数量已在下方返回值 observed 中。
    if hard_bad:
        bad = ", ".join(f"{r[0]}(bar={r[2]}, expected={r[3]})" for r in hard_bad[:6])
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
            f"异常 {len(hard_bad)} 个", bad + " → 5m 策略必须跳过（CL-20261121-04）"
    return True, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
        f"{len(FIVE_MIN_POOL)}/{len(FIVE_MIN_POOL)} 追平(在途{len(in_progress)}, 基准桶={ref:%H:%M})", ""


def _c_5m_bar_grid(c: Ctx) -> tuple[bool, str, str, str]:
    """5m 桶标签必须落在 5 分钟网格（含时区），杜绝半截桶被当成完整 K 线。"""
    try:
        bad = c.scalar("""
            SELECT count(*) FROM l1_mkt.bar_5m
            WHERE symbol = ANY(:syms) AND bucket >= now() - interval '14 days'
              AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5 <> 0
                   OR extract(second FROM bucket) <> 0)
        """, syms=list(FIVE_MIN_POOL))
    except Exception as exc:  # noqa: BLE001
        return False, "策略池 bar_5m 标签全在合法网格", "查询失败", f"{type(exc).__name__}"
    n = int(bad or 0)
    return n == 0, "策略池 bar_5m 标签全在合法网格", f"非法标签 {n} 根", \
        ("" if n == 0 else f"{n} 根非网格标签 → CL-20261121-04 完备性门失效")


def _c_5m_freshness_isolated(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-08：扫描新鲜度门逐品种隔离，严格门与独立数据守卫仍保留。"""
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    safe = gate[gate.find("def require_fresh_safe"):gate.find("def load_minute_max")]
    strict = gate[gate.find("def require_fresh("):gate.find("def require_fresh_safe")]
    checks = {
        "safe_no_raise": "raise BarFreshnessError" not in safe,
        "safe_warns_each": "for row in rows" in safe and "logger.warning" in safe,
        "safe_returns_ok_only": "return [r.symbol for r in checked if r.ok], checked" in safe,
        "runner_uses_safe": "require_fresh_safe(" in runner,
        "strict_gate_kept": "raise BarFreshnessError" in strict,
        "independent_guard_kept": "def _c_5m_bar_fresh" in (_FIVE_MIN_ROOT / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8"),
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 扫描新鲜度门逐品种隔离且严格门保留", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_gate_index_layer(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-02：新鲜度门按层取分钟 + 盘中时段跨零点判据正确。

    实证 2026-12-15：日盘 09:00-16:00 共 75 条 ERROR、夜间每 5 分钟 27/76
    「XXXX8888:NO_MINUTE」刷屏。根因：load_minute_max 只查 public.minute_bar
    （仅 continuous 层），scope 里指数符号恒无分钟；且 in-session 判据
    `(st<=now<et) or (nd and (now>=st or now<et))` 对 next_day_flag=t 但
    非跨零点时段（21:00-23:00）恒真。本断言锁住两处修复 + 指数层有近期数据。
    """
    label = "5m 新鲜度门指数层分层取值且跨零点时段判据正确"
    gate = _5m_src("app", "data", "bar5m_gate.py")
    synth = _5m_src("app", "ingest", "synthesizer.py")
    checks = {
        "gate.index_sql": "_INDEX_MINUTE_SQL" in gate
                          and "layer = 'index' AND symbol = ANY(:syms)" in gate,
        "gate.splits_8888": 'str(s).endswith("8888")' in gate,
        "synth.wrap_window": "(st <= _now < et) if et > st" in synth,
        "synth.next_day_guard": "nd and (_now >= st or _now < et)" in synth,
    }
    try:
        n = int(c.scalar(
            "SELECT count(DISTINCT symbol) FROM l0_raw.minute_bar "
            "WHERE layer='index' AND ts > now() - interval '3 days'") or 0)
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    checks["index_layer_recent_symbols"] = n > 0
    bad = [k for k, v in checks.items() if not v]
    return not bad, label, \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f", idx_syms={n}", \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_complete_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """完备性门必须真实接线：判定模块存在、扫描器调用、守卫逐品种（防建了没人读）。"""
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    checks = {
        "gate.complete_bucket": "def complete_bucket" in gate,
        "gate.require_fresh": "def require_fresh" in gate,
        # CL-20261124-02：扫描器改用 require_fresh_safe（跳过在途桶），
        # 严格版 require_fresh 仍在门模块中保留，供严格口径调用方使用。
        "runner.calls_gate": "require_fresh_safe(" in runner,
        "gate.has_safe": "def require_fresh_safe" in gate,
        "guard.per_symbol": "FIVE_MIN_POOL" in (_FIVE_MIN_ROOT / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8"),
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 完备性门存在且被扫描器真实调用", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_exit_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """5m 离场口径（CL-20261129-02）：fixed 模式 1R≙3ATR/TP1.5R/tp1禁用（白盘逐字不变）；
    evx 模式（S2）1.75ATR初损+2ATR吊灯+1ATR保本、无止盈。两条路径必须同时在线且互斥。"""
    src = _5m_src("app", "strategies", "five_min", "engine.py")
    checks = {
        "r_unit_sl_atr": bool(re.search(r"sl_atr\s*\*\s*self\.atr", src)),
        "fixed_tp_1_5r": "return self.tp_atr / self.sl_atr" in src,
        "tp1_disabled": '"tp1_r": None' in src,
        "risk_lots": bool(re.search(r"risk_r\s*/\s*\(sl_atr\s*\*\s*atr\s*\*\s*mult\)", src)),
        # EVX 分支（CL-20261129-02）真实存在且互斥
        "evx_mode_branch": 'exit_mode == "evx"' in src,
        "evx_no_tp": '"tp2_r": None' in src,
        "evx_trail": "trail_atr" in src and "be_atr" in src,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 离场口径 fixed(1R=3ATR/TP1.5R) + evx(吊灯+保本) 双路互斥", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("口径漂移：" + ",".join(bad) + " → fixed 误改或 EVX 分支缺失" if bad else "")


def _c_5m_limit_order(c: Ctx) -> tuple[bool, str, str, str]:
    """price_type 必须贯穿 API → DB → payload；DB 未迁移且开关关闭时记为待办通过。"""
    api = _5m_src("app", "api", "routers", "execution.py")
    runtime = _5m_src("app", "execution", "execution_runtime.py")
    checks = {
        "api_field": 'price_type: str = Field("LIMIT"' in api,
        "payload": '"price_type": order.get("price_type") or "LIMIT"' in runtime,
    }
    bad = [k for k, v in checks.items() if not v]
    db_state = "列未迁移"
    try:
        rows = c.rows("""
            SELECT column_default FROM information_schema.columns
            WHERE table_schema='public' AND table_name='execution_order'
              AND column_name='price_type'
        """)
        if rows:
            db_state = f"列存在 default={rows[0][0]}"
            if "LIMIT" not in str(rows[0][0] or ""):
                bad.append("db_default_not_limit")
        elif _5m_switch(c, "five_min_pool_position_enabled"):
            bad.append("migration_083_pending_while_switch_on")
    except Exception as exc:  # noqa: BLE001
        db_state = f"查询失败 {type(exc).__name__}"
    return not bad, "限价单 price_type 全链路（API/DB/payload）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + ";" + db_state, \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_exec_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """上线门禁：开关打开时 EXECUTION_ENABLED=1 且 broker 不能是 sim。"""
    api = _5m_src("app", "api", "routers", "execution.py")
    on = _5m_switch(c, "five_min_pool_position_enabled")
    enabled = os.getenv("EXECUTION_ENABLED", "0") == "1"
    broker = os.getenv("EXECUTION_BROKER", "sim").lower()
    wired = "def _require_enabled" in api and "503" in api
    obs = (f"5m_switch={'on' if on else 'off'} EXECUTION_ENABLED={enabled} "
           f"broker={broker} gate_wired={wired}")
    if not on:
        return wired, "5m 实盘门禁存在；策略未启用", obs + "（未启用，允许 sim）", \
            ("" if wired else "_require_enabled 丢失")
    bad = []
    if not enabled:
        bad.append("EXECUTION_ENABLED!=1")
    if broker in ("sim", "simnow", "paper"):
        bad.append("broker=sim（不可真盘下单）")
    if not wired:
        bad.append("门禁未接线")
    return not bad, "5m 启用时实盘门禁与 broker 非 sim", obs, ";".join(bad)


def _c_5m_schedule_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """调度真源一致：five_min_scan 作业一旦注册，DB/代码/函数三处必须齐。

    CL-20261123-02 修正：原实现有两个缺陷——
      1) 只在实盘开关 open 时才校验，导致 sim 作业注册后守卫仍显示"尚未注册"；
      2) SQL 查 ``job_id`` 列（不存在，真列是 ``task_id``），异常被吞后 db_job 恒 N。
    现改为：只要三处任一出现 five_min_scan 痕迹（DB 行 / JobSpec / 函数），
    就要求三处齐全；三处都没有才返回"尚未注册"。实盘开关语义由 5M-EXEC-GATE 管。
    """
    jobs = _5m_src("app", "scheduler_jobs.py")
    sched = _5m_src("app", "scheduler.py")
    try:
        rows = c.rows("SELECT enabled, schedule FROM ops.scheduled_task "
                      "WHERE task_id = 'five_min_scan'")
    except Exception:  # noqa: BLE001
        rows = []
    checks = {
        "db_job": bool(rows),
        "job_spec": 'JobSpec("five_min_scan"' in jobs,
        "scheduler_fn": "def _five_min_scan_job(" in sched,
    }
    if not any(checks.values()):
        return True, "5m 扫描调度注册与开关一致", "三处均未注册（P3 前不做）", ""
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 扫描作业 DB/代码/函数三处一致", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_single_pos(c: Ctx) -> tuple[bool, str, str, str]:
    """池级单持仓：开关打开时同一 pool_id 不能有两笔未终态 OPEN 单。"""
    if not _5m_switch(c, "five_min_pool_position_enabled"):
        return True, "池级单持仓闸默认关闭，现状逐位不变", "switch off", ""
    try:
        rows = c.rows("""
            SELECT pool_id, count(*) FROM execution_order
            WHERE pool_id IS NOT NULL AND action = 'OPEN'
              AND status IN ('NEW','SENT','PARTIAL','FILLED')
            GROUP BY 1 HAVING count(*) > 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "同一 5m 池最多一笔在场单", "查询失败", f"{type(exc).__name__}"
    bad = [f"{r[0]}={r[1]}" for r in rows]
    return not bad, "同一 5m 池最多一笔在场单", f"越界池 {len(bad)} 个", \
        ("；".join(bad) if bad else "")


def _c_5m_risk_r(c: Ctx) -> tuple[bool, str, str, str]:
    """单笔风险 R=500 且成本含 mult（P0 漏乘 bug 的防复发断言）。"""
    cfg = _5m_src("app", "strategies", "five_min", "indicators.py")
    eng = _5m_src("app", "strategies", "five_min", "engine.py")
    checks = {
        "r500": '"risk_r": 500.0' in cfg,
        "lots_floor": bool(re.search(r"floor\(risk_r\s*/\s*\(sl_atr", eng)),
        "cost_mult": "slip_ticks * tick * mult" in eng,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 单笔 R=500 / 整数手 / 成本含 mult", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("漂移：" + ",".join(bad) if bad else "")


def _c_5m_sim_scan_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261123-02：5m 模拟盘必须走 sim 端点、作业复用端点、实盘开关不动。

    真实引用断言（防「端点建了没人读」与「配置漂移送单到真柜」两类静默失效）：
      * sim 端点存在且强制 channel=SIM + broker==sim 校验；
      * 扫描作业函数存在、DB 任务登记、JobSpec 三处齐；
      * 作业源码真实调用 scan_once 与 submit_sim_order（同源，非另起落单逻辑）；
      * 实盘开关 five_min_pool_position_enabled 必须仍 off（模拟盘不得打开实盘闸）。
    """
    api = _5m_src("app", "api", "routers", "execution.py")
    sched = _5m_src("app", "scheduler.py")
    jobs = _5m_src("app", "scheduler_jobs.py")
    checks = {
        "sim_endpoint": "def submit_sim_order(" in api and '@router.post("/sim/orders"' in api,
        "force_sim_channel": 'channel = "SIM"' in api and "非 sim → 拒绝模拟盘下单" in api,
        "job_fn": "def _five_min_scan_job(" in sched,
        "job_spec": 'JobSpec("five_min_scan"' in jobs,
        "uses_scan_once": "from app.strategies.five_min.runner import" in sched
                          and "scan_once(" in sched,
        "reuses_endpoint": "submit_sim_order" in sched,
        "broker_guard_in_job": "EXECUTION_BROKER" in sched and "非 sim" in sched,
    }
    try:
        rows = c.rows("SELECT enabled FROM ops.scheduled_task WHERE task_id='five_min_scan'")
        checks["db_job"] = bool(rows)
        live = c.rows("SELECT enabled FROM cfg_feature_switch "
                      "WHERE switch_key='five_min_pool_position_enabled'")
        checks["live_switch_off"] = bool(live) and not bool(live[0][0])
        sim_sw = c.rows("SELECT enabled FROM cfg_feature_switch "
                        "WHERE switch_key='five_min_sim_scan_enabled'")
        checks["sim_switch_registered"] = bool(sim_sw)
    except Exception:  # noqa: BLE001
        checks["db_job"] = checks["live_switch_off"] = checks["sim_switch_registered"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m 模拟盘 sim 端点/作业同源且实盘隔离", obs, \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_exit_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261124-06：5m 离场执行链路两环真实接线（防「建了没人读」）。

    真实引用断言：
      * migration 087 建 five_min_exit_plan / five_min_exit_action 两表 + 开关 + 任务；
      * 开仓作业落单成功后真实调用 persist_plan 写计划；
      * 离场作业 _five_min_exit_job 存在、DB 任务登记、JobSpec 三处齐；
      * 作业真实调用 exit_executor.decide 与 submit_sim_order(action=CLOSE)；
      * 口径未污染：exit_executor 固定 tp_r=1.5（CL-20261128-01）、tp1/time_stop/trail 置空；
      * 平仓只走 sim（EXECUTION_BROKER 非 sim fail-loud）+ 实盘池闸开关仍 off。
    """
    sched = _5m_src("app", "scheduler.py")
    jobs = _5m_src("app", "scheduler_jobs.py")
    executor = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    api = _5m_src("app", "api", "routers", "execution.py")
    # migration 全文：087 建表/任务登记 + 088 开关改名（错位避双开关冲突）
    mig = ""
    try:
        from pathlib import Path as _P
        mdir = _P(__file__).resolve().parents[2] / "migrations"
        for _mn in ("087_five_min_exit_chain.sql", "088_five_min_exit_switch_name.sql"):
            mp = mdir / _mn
            if mp.exists():
                mig += mp.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    checks = {
        "table_plan": "CREATE TABLE IF NOT EXISTS five_min_exit_plan" in mig,
        "table_action": "CREATE TABLE IF NOT EXISTS five_min_exit_action" in mig,
        "switch": "_switch_on(\"five_min_exit_sim_enabled\"" in sched,
        "switch_decoupled": "five_min_exit_sim_enabled" in mig,
        "task_seed": "five_min_exit_scan" in mig,
        "open_writes_plan": "persist_plan(sp, plan)" in sched,
        "job_fn": "def _five_min_exit_job(" in sched,
        "job_spec": 'JobSpec("five_min_exit_scan"' in jobs,
        "uses_decide": "exit_executor.decide(" in sched,
        "action_close": "action=close_action" in sched and 'close_action = "CLOSE_TODAY"' in sched,
        "reuses_sim_endpoint": "submit_sim_order(req)" in sched,
        "broker_guard": "EXECUTION_BROKER" in sched and "离场扫描 broker 非 sim" in sched,
        "caliber_tp_1_5": "abs(float(tp_r) - 1.5)" in executor,
        "tp1_disabled": '"tp1_px": None' in executor and '"rest_lots": 0' in executor,
        "sim_endpoint_exists": "def submit_sim_order(" in api,
    }
    try:
        rows = c.rows("SELECT enabled FROM ops.scheduled_task WHERE task_id='five_min_exit_scan'")
        checks["db_task"] = bool(rows)
        sw = c.rows("SELECT enabled FROM cfg_feature_switch "
                    "WHERE switch_key='five_min_exit_sim_enabled'")
        checks["db_switch"] = bool(sw)
        # 双开关错位：开关映射后的 task 名不得真实存在（否则 OPS-SWITCH-JOB-CONSIST 冲突）
        checks["switch_not_collide"] = not bool(c.rows(
            "SELECT 1 FROM ops.scheduled_task WHERE task_id='five_min_exit_sim'"))
        live = c.rows("SELECT enabled FROM cfg_feature_switch "
                      "WHERE switch_key='five_min_pool_position_enabled'")
        checks["live_switch_off"] = bool(live) and not bool(live[0][0])
        checks["plan_table_db"] = bool(c.rows(
            "SELECT to_regclass('five_min_exit_plan') IS NOT NULL"))
    except Exception:  # noqa: BLE001
        checks["db_task"] = checks["db_switch"] = False
        checks["live_switch_off"] = checks["plan_table_db"] = False
        checks["switch_not_collide"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m 离场执行两环接线且口径/实盘隔离", obs, \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_s2_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-02：S2 口径改成「最终策略」= W_TREND + EVX + 38 品种（用户拍板）。

    实证来源：生产库只读 216 组原子规则对拍，W_TREND|NO|EVX 为收益/回撤最优
      （IS +92,617 / OOS +112,399 / 回撤 7,588 / Calmar 5.12）。
    新口径（与旧 EB 夜盘动能逐条相反）：
      * S2_PRESET：families=trend_pullback、session=(9,15)、MACD12/27、
        sl=1.75、tp=None、exit_mode=evx、trail=2、be=1、limit_off=0；
      * S2_SYMBOLS：白名单全 38 品种（不再 EB 独有）；
      * engine/runner/exit_executor 真实消费 EVX 参数；
      * 默认白盘两族（DEFAULT_CFG）逐字不污染。
    """
    ind = _5m_src("app", "strategies", "five_min", "indicators.py")
    eng = _5m_src("app", "strategies", "five_min", "engine.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    executor = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    signals = _5m_src("app", "strategies", "five_min", "signals.py")
    # 提取 S2_PRESET 与 S2_SYMBOLS 定义体做字面断言
    preset = ind[ind.find("S2_PRESET"):ind.find("S2_SYMBOLS")] if "S2_PRESET" in ind else ""
    syms = ind[ind.find("S2_SYMBOLS"):] if "S2_SYMBOLS" in ind else ""
    syms = syms[:syms.find("def ")] if "def " in syms else syms
    checks = {
        "s2_preset": 'S2_PRESET: dict[str, Any]' in ind,
        "trend_pullback": '"families": ("trend_pullback",)' in preset,
        "session_white": '"session": (9, 15)' in preset,
        "macd_12_27": bool(re.search(r'"macd_fast":\s*12,\s*"macd_slow":\s*27', preset)),
        "sl_1_75": '"sl_atr": 1.75' in preset,
        "tp_none": '"tp_atr": None' in preset,
        "exit_mode_evx": '"exit_mode": "evx"' in preset,
        "trail_be": '"trail_atr": 2.0' in preset and '"be_atr": 1.0' in preset,
        "limit_off_0": '"limit_off_atr": 0.0' in preset,
        # 38 品种：数 S2_SYMBOLS 里的 888 代码个数
        "symbols_38": syms.count('888') == 38,
        "engine_evx_branch": 'exit_mode == "evx"' in eng,
        "runner_evx_payload": 'exit_mode = str(p.get("exit_mode"' in runner,
        "executor_evx_update": "update_evx_stop" in executor and "decide_evx" in executor,
        # CL-20261129-09 · 白盘时段门必须是半开区间 [9,15)：bar 是收盘标签，
        # 15:00 那根是当日最后一根，其 next_open 落到夜盘 21:05（跨夜跳空）。
        "session_half_open": ("(hours >= lo) & (hours < hi)" in signals
                              and "(hours <= hi)" not in signals),
        # CL-20261129-09 · 全池并发上限 10（历史峰值 9，cap=10 零扣减）。
        "max_open_10": '"max_open": 10' in preset,
        "runner_cap_wired": ("apply_open_cap" in runner
                             and "count_open_plans" in runner),
        "executor_count_open": "def count_open_plans" in executor,
        # CL-20261129-17 · 信号时效门：缺它时 sigs[-1] 会把几周前的旧信号当本轮
        # 信号反复下单（靠订单幂等兜住），并建出无人看管的裸仓（6 笔 5m-sim
        # 计划即此产物，实测多亏约 3.08 万）。两处 cfg 都必须显式写 2。
        "signal_age_gate": ("max_signal_age_bars" in runner and "age_cap" in runner
                            and ind.count('"max_signal_age_bars": 2') == 2),
        # 默认两族不被污染：仍含 macd_cross
        "default_unpolluted": '"families": ("trend_pullback", "macd_cross")' in ind,
    }
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m S2 口径（W_TREND+EVX+38品种）真接线且默认两族未污染", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_s2_exec_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-04/05：S2 执行链必须与回测同源，且 EVX 计划可真实落库。"""
    sched = _5m_src("app", "scheduler.py")
    start = sched.find("def _five_min_s2_scan_job(")
    end = sched.find("def _five_min_exit_job(", start)
    helper_start = sched.find("def _submit_five_min_sim_order(")
    helper_end = sched.find("def _five_min_scan_job(", helper_start)
    helper = sched[helper_start:helper_end] if helper_start >= 0 and helper_end > helper_start else ""
    fn = (sched[start:end] if start >= 0 and end > start else "") + helper
    api = _5m_src("app", "api", "routers", "execution.py")
    runtime = _5m_src("app", "execution", "execution_runtime.py")
    broker = _5m_src("app", "execution", "sim_broker.py")
    persistence = _5m_src("app", "execution", "persistence.py")
    executor = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    mig = ""
    try:
        from pathlib import Path as _P
        mp = _P(__file__).resolve().parents[2] / "migrations" / "099_s2_execution_parity.sql"
        if mp.exists():
            mig = mp.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    checks = {
        "intent_lots": fn.count('lots=int(it["lots"])') >= 2,
        "no_target_risk_override": "if s2_caliber:" in helper
                                   and 'lots=int(it["lots"])' in helper
                                   and "s2_caliber=True" in fn,
        "next_open_guard": "S2 fill_mode 漂移" in fn and '!= "next_open"' in fn,
        "market_order": 'price_type="MARKET"' in fn,
        "sim_slip_wired": "sim_slip_ticks=" in fn and "sim_tick_size=" in fn,
        "open_fee_contract_date": "contract=order.real_symbol, on_date=date.today()" in helper,
        "actual_fill_plan": "filled_lots = int(res.get(\"filled_lots\")" in fn
                            and "entry_px=float(fill_px)" in fn,
        "duplicate_fill_lookup": "get_fill_summary" in fn,
        "open_plan_upsert": "ON CONFLICT (signal_id) DO UPDATE SET" in executor,
        "evx_state_preserved": "THEN five_min_exit_plan.peak_px" in executor
                               and "THEN five_min_exit_plan.be_done" in executor
                               and "THEN five_min_exit_plan.cur_stop" in executor,
        "api_sim_fields": "sim_slip_ticks" in api and "sim_tick_size" in api,
        "runtime_sim_payload": '"sim_slip_ticks": order.get("sim_slip_ticks"' in runtime
                              and '"sim_tick_size": order.get("sim_tick_size")' in runtime,
        "persist_sim_fields": "sim_slip_ticks, sim_tick_size" in persistence,
        "broker_market_slip": 'ptype == "MARKET"' in broker and "sim_slip_ticks" in broker,
        "migration_tp_nullable": "ALTER COLUMN tp_px DROP NOT NULL" in mig,
        "migration_tp_mode_check": "five_min_exit_plan_tp_mode_chk" in mig,
        "migration_sim_columns": mig.count("ADD COLUMN IF NOT EXISTS sim_") == 2,
    }
    db_obs = []
    try:
        rows = c.rows("""
            SELECT is_nullable FROM information_schema.columns
            WHERE table_schema='public' AND table_name='five_min_exit_plan'
              AND column_name='tp_px'
        """)
        checks["db_tp_nullable"] = bool(rows) and rows[0][0] == "YES"
        db_obs.append(f"tp_nullable={rows[0][0] if rows else 'missing'}")
        checks["db_tp_mode_check"] = bool(c.rows("""
            SELECT 1 FROM pg_constraint
            WHERE conrelid='public.five_min_exit_plan'::regclass
              AND conname='five_min_exit_plan_tp_mode_chk'
        """))
        n_sim_cols = int(c.scalar("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema='public' AND table_name='execution_order'
              AND column_name IN ('sim_slip_ticks','sim_tick_size')
        """) or 0)
        checks["db_sim_columns"] = n_sim_cols == 2
        db_obs.append(f"sim_cols={n_sim_cols}")
        orphan = int(c.scalar("""
            SELECT count(*) FROM execution_order o
            WHERE o.pool_id='5m-s2-sim' AND o.action='OPEN'
              AND o.status IN ('FILLED','PARTIAL')
              AND NOT EXISTS (
                SELECT 1 FROM five_min_exit_plan p WHERE p.open_order_id=o.id
              )
        """) or 0)
        checks["no_orphan_filled"] = orphan == 0
        db_obs.append(f"orphan_filled={orphan}")
        mismatch = int(c.scalar("""
            SELECT count(*) FROM five_min_exit_plan p
            JOIN execution_order o ON o.id=p.open_order_id
            LEFT JOIN LATERAL (
                SELECT fill_lots AS lots, fill_price AS avg_px
                FROM execution_fill WHERE order_id=o.id ORDER BY id DESC LIMIT 1
            ) f ON true
            WHERE p.pool_id='5m-s2-sim'
              AND (p.lots <> COALESCE(f.lots,0)
                   OR abs(p.entry_px - f.avg_px) > 0.000001)
        """) or 0)
        checks["plan_matches_fill"] = mismatch == 0
        db_obs.append(f"plan_fill_mismatch={mismatch}")
    except Exception as exc:  # noqa: BLE001
        for k in ("db_tp_nullable", "db_tp_mode_check", "db_sim_columns",
                  "no_orphan_filled", "plan_matches_fill"):
            checks[k] = False
        db_obs.append(f"db_error={type(exc).__name__}")
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    if db_obs:
        obs += ";" + ",".join(db_obs)
    return not bad, "S2 手数/成交/离场计划与回测同源且 EVX 可落库", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_dt_beijing_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261130-02 · 5m 时间戳必须按北京墙钟判时段，且夜盘不出订单意图。

    实证实错（2026-11-30）：
      * DB ``bar_5m.bucket = 2026-11-27 23:00+08 close=8781``，barstore 读成
        ``15:00+00 close=8781``（pandas ``pd.read_sql`` 把 timestamptz 归一 UTC）；
      * 研究脚本 ``prod_combo_research.py:127`` 用 ``tz_localize(None)`` 得
        北京墙钟；生产 ``signals.py``/``indicators.py`` 却直接取 ``.dt.hour``
        → 白盘门 [9,15) 实际选中北京 17–23 的 bar；
      * 生产 6 笔 5m-sim 计划 signal_id 全为 13/14 点 UTC（北京 21/22 点）可证。

    真引用断言：必须看到归一函数被 indicators/signals **实际调用**、runner
    有扫描时段硬门；另用当前 DB 最新桶做一次数据级校验（防 pandas 行为漂移）。
    """
    ind = _5m_src("app", "strategies", "five_min", "indicators.py")
    sig = _5m_src("app", "strategies", "five_min", "signals.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    checks = {
        "beijing_helper": ("def beijing_naive(" in ind
                           and 'BEIJING_TZ = "Asia/Shanghai"' in ind),
        "indicators_normalized": 'd["dt"] = beijing_naive(d["dt"])' in ind,
        "trading_date_tz": "t.tz_convert(BEIJING_TZ)" in ind,
        "signals_hour_tz": 'beijing_naive(ctx["dt"]).dt.hour' in sig,
        "signals_dt_tz": 'list(beijing_naive(ctx["dt"]))' in sig,
        "runner_session_gate": (
            "def session_now_ok(" in runner
            and "trade_now = session_now_ok(now, p)" in runner
            and "if not trade_now:" in runner),
        "db_bucket_beijing": False,
    }
    try:
        import pandas as pd

        from app.strategies.five_min.indicators import beijing_naive

        raw = c.scalar("SELECT bucket FROM public.bar_5m "
                       "WHERE symbol='PP888' ORDER BY bucket DESC LIMIT 1")
        local_h = c.scalar(
            "SELECT to_char(bucket AT TIME ZONE 'Asia/Shanghai','HH24')::int "
            "FROM public.bar_5m WHERE symbol='PP888' ORDER BY bucket DESC LIMIT 1")
        if raw is not None and local_h is not None:
            got_h = int(beijing_naive(pd.Series([raw])).iloc[0].hour)
            checks["db_bucket_beijing"] = got_h == int(local_h)
    except Exception:  # noqa: BLE001 —— 数据不可判定时 FAIL，不用豁免掩盖
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m dt 按北京墙钟判时段且夜盘扫描不出订单意图", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_exit_poll_cadence(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-09：离场作业每 5 分钟轮询，与回测的 5m bar 决策粒度对齐。

    实证（2026-11-29）：离场作业原 cron 为 ``5,35 * * * *``，而分钟管线
    ``minute_and_bars`` 在 ``:07/:37`` 才落库（akshare 1min → bar_5m 视图）。
    作业恒**早于**当轮采集触发，于是每轮都在消费上一批数据，止损/吊灯的实际
    决策延迟≈30 分钟；回测里同一信号是按每根 5m bar 收盘判定离场。

    本守卫钉三处（缺一即漂移）：
      1. 代码 ``CronTrigger(minute="*/5")``，且不再出现 30 分钟写法；
      2. 任务字典 ``ops.scheduled_task.schedule='*/5 * * * *'``（频率单一真相，
         ``scheduler_resync`` 每 30 分钟用字典覆盖代码）；
      3. 字典 ``meta.switch_key`` 指向真实开关名 ``five_min_exit_sim_enabled``
         （087 旧名 ``five_min_exit_scan_enabled`` 已被 088 改名，历史漂移）。
    """
    sched = _5m_src("app", "scheduler.py")
    anchor = sched.find('id="five_min_exit_scan"')
    # 只取本作业自己的 add_job(...) 块：固定窗口会把上一个作业的 :05/:35 写法带进来
    block = sched[sched.rfind("sched.add_job(", 0, anchor):anchor] if anchor >= 0 else ""
    checks = {
        "job_block_found": bool(block),
        "cron_every5": 'CronTrigger(minute="*/5"' in block,
        "no_30min_cron": 'minute="5,35"' not in block,
        "db_schedule": False,
        "db_switch_key": False,
    }
    try:
        rows = c.rows("SELECT schedule, coalesce(meta->>'switch_key','') "
                      "FROM ops.scheduled_task WHERE task_id='five_min_exit_scan'")
        if rows:
            checks["db_schedule"] = str(rows[0][0] or "").strip() == "*/5 * * * *"
            checks["db_switch_key"] = str(rows[0][1] or "") == "five_min_exit_sim_enabled"
    except Exception:  # noqa: BLE001
        checks["db_schedule"] = checks["db_switch_key"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m 离场作业每 5 分钟轮询（代码/字典一致，开关名对齐）", obs, \
        ("漂移：" + ",".join(bad) if bad else "")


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
        anchor = sched.find(f'id="{job_id}"')
        return sched[sched.rfind("sched.add_job(", 0, anchor):anchor] if anchor >= 0 else ""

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


def _c_5m_data_cadence(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-16：bar_5m 的刷新粒度必须与 5m 决策作业同为 5 分钟。

    这是本轮改造的核心事实：``public.bar_5m`` 是 ``l1_mkt.bar_5m`` 的实体表视图，
    由 ``minute_and_bars`` 从 ``minute_bar`` 合成 —— **作业频率就是数据刷新粒度**。
    原 30 分钟节奏下，离场作业与扫描作业即使都改成 */5，读到的仍是同一批 bar，
    「止损被打穿 30 分钟才发现」依旧成立。故三处必须同频：

      1. 代码 ``minute_and_bars`` 的 ``CronTrigger(minute="*/5")``；
      2. 字典 ``ops.scheduled_task.minute_and_bars.schedule='*/5 * * * *'``
         （resync 每 30 分钟用字典覆盖代码）；
      3. 指数层 ``_extend_index_8888``：CL-20261129-16 曾限到 30 分钟一次，
        CL-20261209-02 恢复每轮；CL-20261215-10 因热路径必须无阻塞，把指数层
        扩展（≈33s、依赖全市场合约分钟）移出 */5 热路径，改由冷层窗口
        （02:45-08:50 / 12:00-13:00 / 16:00-20:00）的
        ``fetch_contract_1min.py --cold-only --with-index`` 执行。
        本守卫钉死「热路径无内联调用 + 冷脚本已接线」。

    另附：S2 扫描作业同频（*/5），否则「信号在下一轮被消费」不成立。
    """
    sched = _5m_src("app", "scheduler.py")

    def _block(job_id: str) -> str:
        anchor = sched.find(f'id="{job_id}"')
        return sched[sched.rfind("sched.add_job(", 0, anchor):anchor] if anchor >= 0 else ""

    mb = _block("minute_and_bars")
    s2 = _block("five_min_s2_scan")
    fetch = _5m_src("scripts", "fetch_contract_1min.py")
    mb_job = _5m_fn(sched, "_minute_and_bars_job")
    checks = {
        "mb_cron_every5": 'CronTrigger(minute="*/5"' in mb,
        "mb_no_30min": 'minute="7,37"' not in mb,
        # CL-20261215-10：指数层扩展（≈33s，依赖全市场合约分钟）已移出 5 分钟热路径，
        # 改由冷层窗口（02:45-08:50 / 12:00-13:00 / 16:00-20:00）的
        # fetch_contract_1min.py --cold-only --with-index 执行。热路径只留采集+合成。
        "hot_no_index_extend": (
            _5m_calls(sched, "_minute_and_bars_job", "_extend_index_8888") is False),
        "mb_hot_fast_collect": "workers=6" in mb_job and "collected_max_ts" in mb_job,
        "cold_index_wired": ("--cold-only" in fetch and "--with-index" in fetch
                             and "extend_index_8888.py" in fetch),
        "s2_cron_every5": 'CronTrigger(minute="*/5"' in s2,
        "s2_no_30min": 'minute="5,35"' not in s2,
        "db_mb_every5": False,
        "db_s2_every5": False,
    }
    try:
        rows = c.rows("SELECT task_id, schedule FROM ops.scheduled_task "
                      "WHERE task_id IN ('minute_and_bars','five_min_s2_scan')")
        d = {str(r[0]): str(r[1] or "").strip() for r in rows}
        checks["db_mb_every5"] = d.get("minute_and_bars") == "*/5 * * * *"
        checks["db_s2_every5"] = d.get("five_min_s2_scan") == "*/5 * * * *"
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "数据刷新与 5m 决策同频（*/5），指数层转冷层窗口", obs, \
        ("漂移：" + ",".join(bad) if bad else "")


def _c_5m_closed_bar_lag(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-10：策略池 bar_5m 必须在闭合桶后 90s 内追平分钟层最后一根收完桶。

    ``minute_and_bars`` 改为「闭合桶时点采集 + 6 并发 + 目标分钟短重试」后，正常
    一轮应在桶收盘后 60-90s 内完成；扫描作业另等水位就绪再评估。本守卫独立于
    5M-BAR-FRESH（30 分钟容差，防旧作业节奏假红），把「热路径不阻塞」变成数据断言：
      * 期望桶 = 该品种 minute_max 推得的最后一根已收完桶（complete_bucket）；
      * 距期望桶收盘已 >90s 而 bar_5m 仍落后 → FAIL（合成/等待链路停摆）；
      * bar 领先期望桶 1 格（在途桶）只计入 in_progress 观测；领先 >=2 格 FAIL。
    非采集时段跳过（休市不产 bar，避免午休/收盘后误判）。
    """
    try:
        from app.ingest.trading_window import is_collection_window  # noqa: PLC0415
        in_window = bool(is_collection_window())
    except Exception:  # noqa: BLE001  取不到时段判据时不跳过，按 DB 实况判
        in_window = True
    label = "策略池闭合桶 90s 内合成追平（热路径不阻塞）"
    if not in_window:
        return True, label, "非采集时段，跳过", ""
    try:
        rows = c.rows("""
            WITH p(symbol) AS (VALUES """ + ",".join(f"('{s}')" for s in FIVE_MIN_POOL) + """),
            m AS (SELECT p.symbol, max(b.ts) AS ts FROM p
                  LEFT JOIN public.minute_bar b ON b.symbol = p.symbol
                      AND b.ts >= now() - interval '3 days' GROUP BY 1),
            k AS (SELECT p.symbol, max(b.bucket) AS bk FROM p
                  LEFT JOIN l1_mkt.bar_5m b ON b.symbol = p.symbol
                      AND b.bucket >= now() - interval '3 days' GROUP BY 1)
            SELECT p.symbol, m.ts, k.bk
            FROM p JOIN m USING(symbol) JOIN k USING(symbol)
            ORDER BY 1
        """)
        now_db = c.scalar("SELECT now() AT TIME ZONE 'Asia/Shanghai'")
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:160]}"
    if not rows:
        return False, label, "查询空结果", "策略池查询返回 0 行"
    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz
    from zoneinfo import ZoneInfo as _ZI

    _sh = _ZI("Asia/Shanghai")

    def _naive(dt):
        if dt is None:
            return None
        if getattr(dt, "tzinfo", None) is not None:
            return dt.astimezone(_sh).replace(tzinfo=None)
        return dt

    def _floor5(dt):
        return dt.replace(minute=(dt.minute // 5) * 5, second=0, microsecond=0)

    now_sh = _naive(now_db) or _dtm.now(_sh).replace(tzinfo=None)
    bad: list[str] = []
    in_prog = 0
    ok_n = 0
    max_lat = 0.0
    for r in rows:
        sym, mts, bk = str(r[0]), _naive(r[1]), _naive(r[2])
        if mts is None or bk is None:
            bad.append(f"{sym}(无分钟/bar)")
            continue
        exp = _floor5(mts)
        bkf = _floor5(bk)
        lat = (now_sh - exp).total_seconds()
        if bkf < exp:
            max_lat = max(max_lat, lat)
            if lat > 90.0:
                bad.append(
                    f"{sym}(bar={bkf:%H:%M} 落后收完桶 {exp:%H:%M} {lat:.0f}s>90s)")
            continue
        if bkf == exp:
            ok_n += 1
            continue
        if bkf == exp + _td(minutes=5):
            ok_n += 1
            in_prog += 1
            continue
        bad.append(f"{sym}(bar={bkf:%H:%M} 领先期望 {exp:%H:%M} ≥2 格)")
    obs = f"追平={ok_n}/{len(rows)} 在途={in_prog} 最大落后={max_lat:.0f}s"
    if bad:
        return False, label, obs, "；".join(bad[:6])
    return True, label, obs, ""


def _c_5m_hot_contract_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-10：热路径合约分钟必须每 5 分钟跟上（主力+离场计划 real_symbol）。

    合约抓取全市场 629 合约（70-150s/轮）移冷层后，热路径只采 S2∪默认池当前
    主力合约 + 开放离场计划 ``real_symbol``（约 50 个）。本守卫防「热层漏接导致
    离场取价/换月推断读到隔夜合约分钟」：
      1. 采集时段内，每个热路径解析出的真实合约（与 ``resolve_hot_contracts`` 同源，
         不再盲信可能停更的 ``dim_main_contract_inferred``）的最新 contract 分钟，
         与同品种 continuous 最新分钟差距 ≤15 分钟（continuous 停更的品种跳过）；
      2. 最近一个 5m 闭合桶时点之后，``ops.l0_ingest_audit`` 必须有 ``mode=hot``
         的新记录（本轮进行中留 120s 宽限；开盘首 20 分钟宽限）；
      3. 最近一次热抓取 ``diag.missing_varieties`` 必须为空（有品种解析不到主力）。
    非采集时段跳过（休市无新分钟，cold 层负责补齐）。
    """
    label = "热路径合约分钟 5m 新鲜（主力+离场计划）"
    try:
        from app.ingest.trading_window import (
            is_bucket_close_boundary, is_collection_window,
        )
        from app.ingest.contract_hot import hot_varieties
    except Exception as exc:  # noqa: BLE001
        return False, label, "导入失败", f"{type(exc).__name__}: {exc}"
    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz
    from zoneinfo import ZoneInfo as _ZI

    _sh = _ZI("Asia/Shanghai")
    now_sh = _dtm.now(_sh)
    if not is_collection_window(now_sh):
        return True, label, "非采集时段，跳过", ""

    def _aware(dt):
        if dt is None:
            return None
        if getattr(dt, "tzinfo", None) is None:
            return dt.replace(tzinfo=_tz.utc).astimezone(_sh)
        return dt.astimezone(_sh)

    vs = list(hot_varieties())
    try:
        from app.core.db import session_scope as _scope
        from app.ingest.contract_hot import resolve_hot_contracts as _resolve
        with _scope() as _s:
            contracts, diag = _resolve(_s, varieties=tuple(vs))
        targets: list[tuple[str, str]] = []
        for ct in contracts:
            sym = str(ct.get("symbol") or "").strip().upper()
            vc = str(ct.get("variety_code") or "").strip().upper()
            if sym and vc:
                targets.append((vc, sym))
        # 去重后保持稳定
        targets = sorted(set(targets))
        all_vs = sorted({v for v, _ in targets} | set(vs))
        cont_syms = [f"{v}888" for v in all_vs]
        krow = c.rows(
            "SELECT symbol, max(ts) FROM l0_raw.minute_bar "
            "WHERE layer='contract' AND symbol = ANY(:syms) "
            "AND ts >= now() - interval '2 days' GROUP BY symbol",
            syms=sorted({s for _, s in targets}))
        km = {str(s).upper(): _aware(t) for s, t in krow if t is not None}
        crow = c.rows(
            "SELECT symbol, max(ts) FROM public.minute_bar "
            "WHERE symbol = ANY(:syms) AND ts >= now() - interval '2 days' "
            "GROUP BY symbol", syms=cont_syms)
        cm = {str(s)[:-3].upper(): _aware(t) for s, t in crow if t is not None}
        hot_last = c.rows("""
            SELECT run_at, coalesce(extra->>'missing_varieties', '[]')
            FROM ops.l0_ingest_audit
            WHERE chain = 'contract' AND extra->>'mode' = 'hot'
            ORDER BY run_at DESC LIMIT 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:160]}"

    bad: list[str] = []
    missing_var = list(diag.get("missing_varieties") or []) if isinstance(diag, dict) else []
    if missing_var:
        bad.append(f"热主力解析缺 {len(missing_var)} 品种：{','.join(map(str, missing_var[:8]))}")
    fresh_n = recent_n = 0
    max_gap = 0.0
    for v, csym in targets:
        cont = cm.get(v)
        if cont is None:
            continue
        if (now_sh - cont).total_seconds() > 20 * 60:
            continue  # 该品种自身已收盘/停牌（非交易时段），不做热新鲜要求
        recent_n += 1
        con = km.get(csym)
        if con is None:
            bad.append(f"{v}/{csym} 无 contract 分钟")
            continue
        gap = (cont - con).total_seconds() / 60.0
        max_gap = max(max_gap, gap)
        if gap > 15.0:
            bad.append(f"{v}/{csym} contract 落后 continuous {gap:.0f}min")
        else:
            fresh_n += 1

    hm = now_sh.hour * 60 + now_sh.minute
    grace = (530 <= hm < 550) or (1250 <= hm < 1270)  # 08:50-09:10 / 20:50-21:10
    lb = now_sh.replace(second=0, microsecond=0)
    for _ in range(288):
        if is_bucket_close_boundary(lb):
            break
        lb -= _td(minutes=5)
    else:
        lb = None
    heartbeat = "skip"
    if not grace and lb is not None and (now_sh - lb).total_seconds() >= 120:
        if not hot_last:
            bad.append("ops.l0_ingest_audit 无 mode=hot 采集记录")
            heartbeat = "missing"
        else:
            audit_at = _aware(hot_last[0][0])
            miss_txt = str(hot_last[0][1] or "").strip()
            heartbeat = "ok"
            if audit_at is not None and audit_at < lb - _td(seconds=30):
                bad.append(
                    f"最近热抓取 {audit_at:%H:%M:%S} 早于最近闭合桶 {lb:%H:%M}")
                heartbeat = "stale"
            if miss_txt not in ("", "[]", "null"):
                bad.append(f"热抓取 missing_varieties={miss_txt[:120]}")
                heartbeat = "missing_var"
    elif grace:
        heartbeat = "grace"

    obs = (f"热品种={len(vs)} 合约数={len(targets)} 活跃中={recent_n} 新鲜={fresh_n} "
           f"最大落后={max_gap:.0f}min 心跳={heartbeat}")
    if bad:
        return False, label, obs, "；".join(bad[:8])
    return True, label, obs, ""


def _c_5m_minute_value_settled(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-17：源分钟非落定值必须被拦/修订，且热路径等值落定再合成。

    事故根因（2026-12-15）：新浪 ``futures_zh_minute_sina(period='1')`` 返回的
    分钟是**非落定数据**：
      1. 在途/未来分钟（实测 22:35:34 已返回 22:36 行，volume 仅 8/590）被旧
         ``_valid_minute_row``（允许 now+2min）放行；
      2. 边界分钟首次返回残值，后续几十秒~几分钟仍修订 volume/OHLC；
      3. 两链路 ``ON CONFLICT DO NOTHING`` 把首写残值永久冻结 → 日盘逐品种
         36-73/225 根分钟与源最终值不一致，bar_5m / 5m 信号失真。
    本守卫钉死修复接线：
      * 两条采集器都存在同源近期 ``DO UPDATE``（带上值差异 WHERE，跨源 keep-first）；
      * 连续采集器暴露 ``collected_symbol_ohlc``；
      * ``minute_and_bars`` 用目标分钟 OHLC 连续两轮一致判定落定（5 轮/45s 上限）；
      * 合约热路径就绪判据为 5/5 分钟齐全 + 目标 OHLC 连续两轮一致；
      * 运行时 ``minute_bar`` 不得出现未来戳行（在途行过滤真生效）。
    """
    label = "5m 分钟值落定（在途丢弃/同源修订/热路径两轮一致）"
    mc = _5m_src("app", "ingest", "minute_collector.py")
    cc = _5m_src("app", "ingest", "contract_minute_collector.py")
    sched = _5m_src("app", "scheduler.py")
    fetch = _5m_src("scripts", "fetch_contract_1min.py")
    mb_body = _5m_fn(sched, "_minute_and_bars_job")
    hot_body = _5m_fn(fetch, "_run_hot")
    checks = {
        "mc_drop_inprogress": "now_floor" in mc and "on_conflict_do_update" in mc,
        "mc_ohlc_exposed": "def collected_symbol_ohlc(" in mc,
        "mc_update_diff_guard": "is_distinct_from" in mc,
        "cc_update_diff_guard": ("DO UPDATE" in cc and "REVISION_WINDOW" in cc
                                 and "IS DISTINCT FROM EXCLUDED" in cc),
        "mb_settle_gate": ("collected_symbol_ohlc" in mb_body
                           and "settled_syms" in mb_body
                           and "attempts >= 5" in mb_body
                           and "time.sleep(2.0)" in mb_body),
        "hot_settle_gate": ("prev_target_ohlc" in hot_body
                            and "expected.issubset" in hot_body),
        "hot_retry_5": "range(1, 6)" in hot_body,
        "no_future_rows": False,
    }
    obs_f = "future_rows=?"
    try:
        r = c.rows("SELECT count(*) FROM l0_raw.minute_bar "
                   "WHERE ts > now() + interval '5 seconds'")
        n_future = int(r[0][0] or 0) if r else 0
        checks["no_future_rows"] = n_future == 0
        obs_f = f"future_rows={n_future}"
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f" {obs_f}"
    return not bad, label, obs, ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_scan_timing_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-10：热路径（5m 扫描/离场/采集/合成）必须无阻碍、无错位接线。

    实证 2026-12-15：``minute_and_bars`` 每轮 60-80s（串行采集 53 品种 37s +
    extend_index 33s），与 ``five_min_s2_scan`` / ``five_min_exit_scan`` 同在
    ``*/5`` 整点同秒触发 → 扫描读上一桶/在途桶，14 次整池空扫（67-72/76 品种被
    IN_PROGRESS 跳过）。本守卫钉死修复的真实接线：
      1. 闭合桶门 + 合成水位等待存在，且在 ``scan_once`` 之前（S2 与离场都接）；
      2. 等不到水位超时 fail-loud（raise），``round_done`` 干净跳过；
      3. 采集 6 并发 + 目标分钟到达短重试（``collected_max_ts``）；
      4. 热路径不再内联调 ``_extend_index_8888()``（移冷层）；
      5. 离场合约价按 ``complete_bucket`` 截断 + 回看 6 桶；
      6. 合约采集 CLI 具备 ``--hot`` / ``--cold-only`` / ``--with-index`` 与
         ``contract_hot`` 模块；
      7. 字典 ``cron_fetch_contract_hot`` 存在且 ``*/5`` 启用；
         ``cron_fetch_1min`` 冷层命令含 ``--cold-only --with-index`` 且启用。
    """
    label = "5m 热路径闭合桶定时/采集/等待/离场接线完整"
    sched = _5m_src("app", "scheduler.py")
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    fetch = _5m_src("scripts", "fetch_contract_1min.py")
    hot = _5m_src("app", "ingest", "contract_hot.py")
    tw = _5m_src("app", "ingest", "trading_window.py")
    mc = _5m_src("app", "ingest", "minute_collector.py")
    s2_body = _5m_fn(sched, "_five_min_s2_scan_job")
    exit_body = _5m_fn(sched, "_five_min_exit_job")
    mb_body = _5m_fn(sched, "_minute_and_bars_job")
    wait_pos = s2_body.find("wait_closed_bucket_ready(")
    scan_pos = s2_body.find("scan_once(")
    checks = {
        "boundary_fn": "def is_bucket_close_boundary(" in tw,
        "cold_window_fn": "def is_cold_layer_window(" in tw,
        "cold_window_0245": "165 <= hm < 530" in tw,
        "wait_fn": "def wait_closed_bucket_ready(" in gate,
        "s2_gate_wired": ("is_bucket_close_boundary(" in s2_body
                          and wait_pos >= 0 and scan_pos >= 0 and wait_pos < scan_pos),
        "s2_fail_loud": "round_done" in s2_body and "fail-loud" in s2_body,
        "exit_gate_wired": ("is_bucket_close_boundary(" in exit_body
                            and "wait_closed_bucket_ready(" in exit_body
                            and "complete_bucket(" in exit_body
                            and ("range(6)" in exit_body or "range(1, 6)" in exit_body)
                            and "fail-loud" in exit_body),
        "mb_gate_wired": ("is_bucket_close_boundary(" in mb_body
                          and "workers=6" in mb_body
                          and "collected_max_ts" in mb_body),
        "mb_fast_retry": "attempts >= 5" in mb_body and "time.sleep(2.0)" in mb_body,
        "mb_no_inline_extend": (
            _5m_calls(sched, "_minute_and_bars_job", "_extend_index_8888") is False),
        "runner_closed_truncate": ("complete_bucket(" in runner
                                   and "beijing_naive" in runner),
        "collector_max_ts": "def collected_max_ts(" in mc,
        "hot_contract_module": ("def resolve_hot_contracts(" in hot
                                and "def hot_varieties(" in hot),
        "cli_hot_cold": all(x in fetch for x in (
            "--hot", "--cold-only", "--with-index", "extend_index_8888.py",
            "resolve_hot_contracts")),
        "gate_in_progress_pass": ("session is not None" in gate
                                  and "IN_PROGRESS" in gate),
        "db_hot_task": False,
        "db_cold_task": False,
    }
    try:
        rows = c.rows(
            "SELECT task_id, schedule, enabled, coalesce(target,'') "
            "FROM ops.scheduled_task "
            "WHERE task_id IN ('cron_fetch_contract_hot','cron_fetch_1min')")
        d = {str(r[0]): (str(r[1] or "").strip(), bool(r[2]), str(r[3] or ""))
             for r in rows}
        hot_row = d.get("cron_fetch_contract_hot", ("", False, ""))
        cold_row = d.get("cron_fetch_1min", ("", False, ""))
        checks["db_hot_task"] = bool(
            hot_row[0] == "*/5 * * * *" and hot_row[1] and "--hot" in hot_row[2])
        checks["db_cold_task"] = bool(
            cold_row[1] and "--cold-only" in cold_row[2]
            and "--with-index" in cold_row[2])
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, label, obs, ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_orphan_plan_free(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-17：不得残留「建了没人托管」的离场计划。

    失效模式（本项目 2026-11-29 真实发生，非假设）：
      ``five_min_exit_plan`` 里 6 笔 ``pool_id='5m-sim'`` 的计划，用 11-02~11-20
      的**旧信号**在 11-25~11-27 建仓（runner.scan_once 当时取 ``sigs[-1]`` 且无
      信号时效门），而 ``five_min_exit_sim_enabled`` 直到 11-29 16:59（CL-20261129-03）
      才打开 ⇒ 建了但没人管；5 笔击穿 init_stop 也没平，按 11-27 收盘结算
      毛浮亏 -37,950，比按止损结算的 -7,144 多亏约 **3.08 万**。

    断言（任一不满足即 FAIL）：
      1. 旧白盘池 ``5m-sim`` 无 OPEN 残留（migration 097 已清空）；
      2. 任何 OPEN 计划的 ``created_at`` 不得早于 7 天前 —— 策略最长持仓
         240 根 5m bar（≈1 个交易日），7 天足够宽松，只用来抓「挂死的僵尸计划」
         （离场作业停摆/计划没被任何作业消费）。
    """
    checks = {"no_5msim_open": False, "no_zombie_open": False}
    try:
        rows = c.rows(
            "SELECT "
            " count(*) FILTER (WHERE pool_id='5m-sim') AS orphan, "
            " count(*) FILTER (WHERE created_at < now() - interval '7 days') AS zombie "
            "FROM five_min_exit_plan WHERE status='OPEN'")
        if rows:
            orphan = int(rows[0][0] or 0)
            zombie = int(rows[0][1] or 0)
            checks["no_5msim_open"] = orphan == 0
            checks["no_zombie_open"] = zombie == 0
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "无无人托管的离场计划残留（旧白盘池清空、无超 7 天僵尸计划）", obs, \
        ("残留：" + ",".join(bad) if bad else "")


def _c_5m_s2_scan_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-02：S2 独立扫描作业真接线（防「预设建了没人扫」与「污染白盘」）。

    实证来源：CL-20261128-02@592aad7 上线 S2 独立扫描作业；CL-20261129-02
    把 S2 口径改成最终策略后，扫描接线机制不变（仍独立作业 + pool 隔离），
    仅离场计划要写 EVX 字段。本守卫钉死：
      * 三处注册齐：DB task five_min_s2_scan / JobSpec / scheduler 函数；
      * 作业源码真实调用 scan_once(s, S2_SYMBOLS, cfg=S2_PRESET, pool_id=5m-s2-sim)
        与 submit_sim_order（同一落单端点，非另起逻辑）；
      * 独立开关 five_min_s2_sim_enabled 注册（默认 off，打开由 CL-20261129-03 控制）；
      * broker 非 sim fail-loud、信号前缀 5M-S2: 隔离、离场前缀 5M-S2-EXIT:；
      * EVX 离场计划字段真实落库（exit_mode=evx + trail/be/atr）；
      * **白盘未被污染**：_five_min_scan_job 仍传 DEFAULT_SYMBOLS、开关名未变。
    """
    import ast as _ast

    sched = _5m_src("app", "scheduler.py")
    jobs = _5m_src("app", "scheduler_jobs.py")
    checks = {
        "s2_job_fn": "def _five_min_s2_scan_job(" in sched,
        "job_spec": 'JobSpec("five_min_s2_scan"' in jobs,
        "cron_register": 'id="five_min_s2_scan"' in sched,
        # CL-20261129-16：新增 watch_out 后调用跨两行，改为分两段断言（口径不变）
        "passes_s2_symbols": ("scan_once(s, S2_SYMBOLS, cfg=S2_PRESET" in sched
                              and 'pool_id="5m-s2-sim"' in sched),
        "watch_out_wired": "watch_out=watch" in sched and "brief.push_near(" in sched,
        "imports_s2_preset": "from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS" in sched,
        "reuses_submit_sim": "submit_sim_order(req)" in sched,
        "switch_guard": '_switch_on("five_min_s2_sim_enabled"' in sched,
        "broker_fail_loud": "5m S2 模拟盘 broker 非 sim" in sched,
        "signal_prefix_isolated": '"signal_id": f"5M-S2:' in sched or 'signal_id=f"5M-S2:' in sched,
        "exit_prefix_isolated": "5M-S2-EXIT:" in sched,
        "pool_isolated": 'pool_id="5m-s2-sim"' in sched,
        "exit_plan_written": "build_exit_plan(" in sched and 'pool_id="5m-s2-sim"' in sched,
        # CL-20261129-02 · EVX 离场字段真实落库 + 盘中动态更新
        "evx_plan_written": 'exit_mode="evx"' in sched and "trail_atr=float(ep" in sched,
        "evx_dynamic_update": "update_evx_stop" in sched and "persist_evx_stop" in sched,
        # CL-20261202-06：白盘时段门必须在 scan_once 之前（夜盘 STALE 误报）。
        # 用 s2_fn 函数体内源码位置断言真实顺序，防「import 了但在 gate 之后」。
        "session_gate_wired": "session_now_ok(now, S2_PRESET)" in sched
        and "from app.strategies.five_min.runner import scan_once, session_now_ok" in sched,
    }
    # 白盘作业逐位不动：函数仍在，且仍传 DEFAULT_SYMBOLS（未被改成 S2_SYMBOLS）。
    checks["white_job_intact"] = "def _five_min_scan_job(" in sched and \
        "scan_once(s, DEFAULT_SYMBOLS, pool_id=\"5m-sim\")" in sched
    # AST 级：_five_min_s2_scan_job 函数体内必须真实出现 S2_PRESET/S2_SYMBOLS
    # 与 submit_sim_order 调用（防注释/字符串糊弄字面匹配）。
    try:
        tree = _ast.parse(sched)
        s2_fn = next((n for n in _ast.walk(tree)
                      if isinstance(n, _ast.FunctionDef)
                      and n.name == "_five_min_s2_scan_job"), None)
        if s2_fn is None:
            checks["ast_s2_fn"] = False
            checks["ast_s2_cfg"] = False
            checks["ast_reuse_endpoint"] = False
        else:
            checks["ast_s2_fn"] = True
            names = {x.id for x in _ast.walk(s2_fn) if isinstance(x, _ast.Name)}
            checks["ast_s2_cfg"] = "S2_PRESET" in names and "S2_SYMBOLS" in names
            checks["ast_reuse_endpoint"] = "_submit_five_min_sim_order" in names
            # CL-20261202-06：函数体内白盘门必须先于 scan_once 调用
            _body = _ast.get_source_segment(sched, s2_fn) or ""
            checks["ast_session_gate_before_scan"] = (
                "session_now_ok(now, S2_PRESET)" in _body
                and "session_now_ok" in names
                and _body.index("session_now_ok(now, S2_PRESET)")
                < _body.index("scan_once(s, S2_SYMBOLS")
            )
    except SyntaxError:
        checks["ast_s2_fn"] = checks["ast_s2_cfg"] = checks["ast_reuse_endpoint"] = False
        checks["ast_session_gate_before_scan"] = False
    try:
        sw = c.rows("SELECT enabled FROM cfg_feature_switch "
                    "WHERE switch_key='five_min_s2_sim_enabled'")
        checks["switch_registered"] = bool(sw)
        # CL-20261129-03 打开开关后 enabled=true 属预期；守卫只要求注册，不再要求 off
        task = c.rows("""
            SELECT expected_gap_days,
                   coalesce(jsonb_array_length(meta->'symbols'), 0) AS n_sym,
                   coalesce(meta->>'exit_mode', '') AS exit_mode
            FROM ops.scheduled_task WHERE task_id='five_min_s2_scan'
        """)
        checks["db_job"] = bool(task)
        if task:
            gap, n_sym, ex_mode = task[0]
            checks["db_gap_kept"] = gap is not None            # 高频作业保留心跳
            checks["db_symbols_38"] = int(n_sym) == 38          # 口径同步：38 品种
            checks["db_exit_evx"] = str(ex_mode) == "evx"
        else:
            checks["db_gap_kept"] = checks["db_symbols_38"] = checks["db_exit_evx"] = False
    except Exception:  # noqa: BLE001
        checks["switch_registered"] = checks["db_job"] = False
        checks["db_gap_kept"] = checks["db_symbols_38"] = checks["db_exit_evx"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m S2 独立扫描作业真接线且白盘未污染", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_startup_recovery_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-06：启动恢复必须在真实启动链被调用，且 SIM 按进程归属隔离。"""
    rt = _5m_src("app", "execution", "execution_runtime.py")
    main = _5m_src("app", "main.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "role_policy": "def recover_on_startup" in rt and "SIM_MODES" in rt,
        "api_sim_skip": 'str(role).lower() == "api"' in rt,
        "api_wired": "recover_on_startup(role=settings.env.ROLE or \"api\")" in main,
        "scheduler_wired": "recover_on_startup(role=settings.env.ROLE or \"scheduler\")" in sched,
        "api_before_yield": main.find("recover_on_startup(role=") >= 0
                              and main.find("recover_on_startup(role=") < main.find("    yield"),
        "scheduler_before_start": sched.find("recover_on_startup(role=") >= 0
                                   and sched.find("recover_on_startup(role=") < sched.find("        sched.start()"),
        "no_auto_resubmit": "submit_order(" not in rt[rt.find("def recover_on_boot"):],
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "启动恢复在 API/scheduler 真实接线且 SIM 不跨进程回查", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_exec_cost_audit_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-07：费用来源可区分，SIM 估算落库，订单汇总跟随最新成交快照。"""
    ps = _5m_src("app", "execution", "persistence.py")
    rt = _5m_src("app", "execution", "execution_runtime.py")
    sim = _5m_src("app", "execution", "sim_broker.py")
    api = _5m_src("app", "api", "routers", "execution.py")
    bridge = _5m_src("app", "api", "routers", "execution_bridge.py")
    reporting = _5m_src("app", "execution", "reporting.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "fee_source_enum": '"actual", "estimated", "unknown"' in ps,
        "actual_not_overwritten": "WHEN execution_fill.fee_source = 'actual' THEN execution_fill.fee" in ps,
        "order_summary_latest": "UPDATE execution_order o" in ps and "max(f2.id)" in ps,
        "sim_fee_payload": '"sim_fee_per_side": order.get("sim_fee_per_side", 0.0)' in rt,
        "sim_fee_estimated": 'fee_source = "estimated" if fee is not None else "unknown"' in sim,
        "api_field": "sim_fee_per_side: float" in api,
        "bridge_actual": "fee_source=req.fee_source" in bridge and "fee_source=src" in reporting,
        "scheduler_intent_fee": "sim_fee_per_side=sim_fee" in sched and "fee_yuan_per_lot(" in sched,
    }
    try:
        cols = {r[0] for r in c.rows(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name IN ('execution_fill','execution_order')")}
        checks["db_columns"] = {"fee", "fee_source", "sim_fee_per_side"}.issubset(cols)
        mismatches = c.rows("""
            SELECT o.id FROM execution_order o
            JOIN LATERAL (
                SELECT fill_lots, fill_price, fee, fee_source FROM execution_fill
                WHERE order_id=o.id ORDER BY id DESC LIMIT 1
            ) f ON true
            WHERE o.filled_lots <> f.fill_lots
               OR o.avg_fill_price IS DISTINCT FROM f.fill_price
               OR o.fee IS DISTINCT FROM f.fee
               OR o.fee_source <> f.fee_source
            LIMIT 20
        """)
        checks["summary_consistent"] = not mismatches
    except Exception:  # noqa: BLE001
        checks["db_columns"] = checks["summary_consistent"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "费用来源与订单成交汇总闭环", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_fill_writeback_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261123-03：成交回报必须在 ACK 与查单**两个入口**都写 execution_fill。

    真实引用断言（防「save_fill 函数存在但没人调用」与「写了 fill 却没幂等键」）：
      * submit_order 的 ACK 分支调用 _record_broker_fill；
      * reconcile_order 的 FILLED/PARTIAL 分支也调用（挂单 on_tick / 重启回查入口）；
      * 幂等键由 broker_order_id + 累计手数 + 均价 合成，persistence 侧 ON CONFLICT；
      * DB 侧 UNIQUE(order_id, broker_fill_id) 约束真实存在；
      * 运行时不碰 position_sync（持仓同步默认 false，口径未变）。
    """
    rt = _5m_src("app", "execution", "execution_runtime.py")
    ps = _5m_src("app", "execution", "persistence.py")
    checks = {
        "ack_entry": "filled_saved = _record_broker_fill(order, resp)" in rt,
        "reconcile_entry": "fill_lots_saved = _record_broker_fill(order, resp)" in rt,
        "idempotent_key": "_broker_fill_id(" in rt and "broker_order_id" in rt,
        "save_call": "persistence.save_fill(" in rt,
        "db_conflict_guard": "ON CONFLICT (order_id, broker_fill_id) DO UPDATE" in ps,
        "no_position_write": "position_sync.sync_from_fill(" not in rt
                             and "from app.execution import position_sync" not in rt,
    }
    try:
        rows = c.rows(
            "SELECT 1 FROM pg_constraint "
            "WHERE conname='execution_fill_order_id_broker_fill_id_key' "
            "AND conrelid='execution_fill'::regclass")
        checks["db_unique"] = bool(rows)
    except Exception:  # noqa: BLE001
        checks["db_unique"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "成交回报 ACK/查单双入口写库且幂等", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_s2_variety_exposure(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：S2 同品种门在扫描与最终落单两层真实接线。"""
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    exposure = _5m_src("app", "strategies", "five_min", "exposure.py")
    api = _5m_src("app", "api", "routers", "execution.py")
    pool = _5m_src("app", "strategies", "five_min", "pool_position.py")
    checks = {
        "scan_gate": 'pool_id == "5m-s2-sim"' in runner and "check_open(" in runner,
        "rebuild": "def rebuild_exposures" in exposure and "reserved.add" in exposure,
        "submit_gate": 'req.pool_id == "5m-s2-sim"' in api and "VARIETY_POSITION_BLOCKED" in api,
        "atomic_lock": "pg_advisory_xact_lock" in api and "save_order(order, session=s)" in api,
        "legacy_pool_not_enabled": "PoolPositionGuard" in api and "five_min_pool_position_enabled" in pool,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "S2 same-variety exposure gate wired at scan and submit",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_s2_time_exit(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：S2 240 根 TIME 在预设、回测、计划与调度四处同源。"""
    ind = _5m_src("app", "strategies", "five_min", "indicators.py")
    eng = _5m_src("app", "strategies", "five_min", "engine.py")
    ex = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "preset_240": '"max_bars": 240' in ind,
        "replay_shared": "bars_held=k - fill_i)" in eng and '"max_bars": cap_bars' in eng
                          and 'kind == "TIME"' in eng,
        "decision": 'return "TIME"' in ex and "int(bars_held) >= int(cap)" in ex,
        "plan_fields": '"max_bars": int(max_bars)' in ex and '"entry_bar_ts": entry_bar_ts' in ex,
        "scheduler_eval": "persist_eval(" in sched and "bars_held=held" in sched
                          and "entry_bar_ts=floor_5m(now) + timedelta(minutes=5)" in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "S2 240-bar TIME shared by replay and production",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_exit_fill_closed(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：ACK 不关计划，累计成交覆盖 remaining 才 CLOSED。"""
    ex = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "apply_service": "def apply_close_order_state" in ex and "get_fill_summary(order_id, session=session)" in ex,
        "full_fill_only": "if remain == 0" in ex and '"state": "CLOSED"' in ex,
        "partial_stays_pending": 'if order["status"] not in ("REJECTED", "CANCELED")' in ex
                                 and "if delta > remaining" in ex,
        "terminal_partial_rejected": 'order["status"] in ("FILLED", "CLOSED")' in ex
                                     and "终态 {order['status']} 成交未覆盖剩余手数" in ex,
        "fill_avg_returned": '"avg_px": summary["avg_fill_price"]' in ex,
        "fill_idempotent": "delta = filled - already" in ex
                           and "close_order_filled_lots" in ex,
        "open_fill_reconciles": "lots_open = EXCLUDED.lots - five_min_exit_plan.exit_filled_lots" in ex,
        "plan_failure_isolated": "单计划失败不得饿死整池离场" in sched,
        "pending_state": '"state": "EXIT_PENDING"' in ex,
        "scheduler_uses_service": "apply_close_order_state(" in sched,
        "no_ack_close": "exit_executor.close_plan(" not in sched,
        "no_double_subtract": 'lots_open - int(plan.get("exit_filled_lots")' not in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "exit plan closes only after cumulative fill covers remaining",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_bucket_minute_set(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-04：完整桶必须校验五个分钟标签集合，入场/离场都调用。"""
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "set_check": "def bucket_minute_status" in gate and "expected - actual" in gate,
        "missing_detected": '"MINUTE_SET_MISSING"' in gate,
        "entry_wired": "max_age_min=max_age_min, session=session" in runner,
        "exit_wired": "max_age_min=90, session=s" in sched and "data gate blocked" in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "5m bucket minute-set gate wired at entry and exit",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_exit_real_contract_price(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：CLOSE 价格来自 contract 层完整桶并显式带费用/滑点。"""
    cp = _5m_src("app", "data", "contract_price.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "contract_layer": "layer='contract'" in cp and "len(rows) != 5" in cp,
        "exit_uses_contract": "load_contract_5m_close(" in sched,
        "market_and_slip": 'price_type="MARKET"' in sched and "sim_slip_ticks=1.0" in sched,
        "close_fee": "sim_fee_per_side=close_fee" in sched and "contract=plan[\"real_symbol\"]" in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "CLOSE uses real-contract 5m price plus explicit cost",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_bridge_scope(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-02：桥接 pending/claim/report/health 必须绑定服务端作用域。"""
    b = _5m_src("app", "api", "routers", "execution_bridge.py")
    checks = {
        "scope_helper": "def _bridge_scope" in b and "def _scope_sql" in b,
        "pending_scoped": "WHERE status = 'NEW'" in b and "_scope_sql()" in b,
        "claim_scoped": "AND COALESCE(retry_count, 0) = 0" in b and "_scope_sql()" in b,
        "report_service": "reporting.apply_bridge_report" in b,
        "no_bridge_direct_write": "persistence.update_status(" not in b and "persistence.save_fill(" not in b,
        "health_scoped": '"channel": channel' in b and '"account": account' in b,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "bridge channel+account scope on every endpoint",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_fill_atomic(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-02：订单锁、累计fill、状态、持仓增量必须同事务且幂等。"""
    r = _5m_src("app", "execution", "reporting.py")
    p = _5m_src("app", "execution", "position_sync.py")
    pm = _5m_src("app", "execution", "position_manager.py")
    checks = {
        "row_lock": "get_order(order_id, session=s, lock=True)" in r,
        "same_session": r.count("session=s") >= 4,
        "previous_snapshot": "get_fill_summary(order_id, session=s)" in r,
        "delta": "delta = cumulative - previous_lots" in r and "previous_filled_lots=previous_lots" in r,
        "position_lock": "pg_advisory_xact_lock" in r,
        "position_delta": "delta = cumulative - previous" in p and "fill_lots=delta" in p,
        "regression_guard": "fill_snapshot_regression" in p and "累计成交回退" in r,
        # CL-20261206-13：订单快照价按增量加权；持仓同步必须传增量价 px，
        # 传 snapshot_px 会让 apply_fill 二次加权（旧断言固化了这个 bug，已纠正）。
        "weighted_snapshot_price": "snapshot_px = (" in r and "fill_price=px," in r,
        "sync_rejection_atomic": "成交已受理但持仓同步被拒" in r,
        "trading_day_rollover": "get_latest_position" in pm and "snapshot_date=snapshot_date" in p,
        "close_quantity_guard": "超过可平" in pm and "超过今仓" in pm and "超过昨仓" in pm,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "atomic report with cumulative snapshot delta",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_fill_idempotent(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-13：成交快照幂等键只含 broker 单号+累计手数，重复回报沿用落库均价。

    价格是派生量，绝不能进幂等键：broker 重发带不同 avg_price 时若生成新快照行，
    订单均价被覆盖但 delta=0 不触发持仓同步，账实立即分叉。
    """
    r = _5m_src("app", "execution", "reporting.py")
    p = _5m_src("app", "execution", "persistence.py")
    checks = {
        "key_no_price": 'fill_id = f"{bid}#{cumulative}"' in r,
        "no_price_in_key": "@{snapshot_px}" not in r and "@{px}" not in r,
        "duplicate_keeps_prev": 'elif delta == 0 and previous["avg_fill_price"] is not None' in r,
        "duplicate_uses_prev_px": 'snapshot_px = float(previous["avg_fill_price"])' in r,
        "incremental_semantics": "本次增量均价" in r,
        "persistence_doc_aligned": "broker 单号+累计手数" in p,
        # apply_fill 按增量价自行加权，桥报必须传 px 而非累计快照价，否则二次加权。
        "incremental_px_to_position": "fill_price=px," in r and "fill_price=snapshot_px," not in r,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "fill idempotency key excludes price; duplicate reuses stored snapshot",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_bridge_fill_units(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-01 哨兵：桥接停运期不得出现「口径未对齐却已启用」的静默漂移。

    真实网关 `QhycBridge.onTrade` 上报 filled_lots=trade.volume（本次成交手数），
    而服务端 `apply_bridge_report` 把 filled_lots 当**累计**手数用（累计回退判定、
    delta 增量、FILLED 要求累计==订单手数）。多笔成交的第二笔按「本次手数」上报
    会与累计假设冲突。该契约尚未对齐，故桥接必须保持停运。

    本断言钉住「现在的行为」（不是历史流水凑数）：
      1. 网关源码不在当前工作树（停运）；
      2. execution_fill 无新幂等键（bid#cumulative，不含 @）的真实成交；
      3. 近 30 天无非 SIM 通道的成交回报（真实桥接一旦启用必落此类行）。
    任一「桥接已恢复」信号出现 → FAIL，强制先完成 filled_lots 口径对齐（CL-20261207-01）。
    服务端累计口径本身也被钉住：若有人改成「本次增量」却没同步网关，同样漂移告警。
    """
    repo = _FIVE_MIN_ROOT
    gateway = repo / "scripts" / "infinitrader" / "QhycBridge.py"
    r = _5m_src("app", "execution", "reporting.py")
    # 事实锚点：网关停运（源码已删）+ 服务端仍是累计口径 + 增量均价口径未变。
    checks = {
        "gateway_absent": not gateway.exists(),
        "server_cumulative_lots": "累计成交手数" in r
                                  and "累计成交回退" in r
                                  and "FILLED 必须累计成交全部" in r,
        "server_incremental_price": "本次增量均价" in r,
    }
    bad_src = [k for k, v in checks.items() if not v]
    # 流量锚点：新幂等键成交（bid#cumulative 无 @）= 桥接恢复的硬证据；
    # 近 30 天非 SIM 通道订单 = 真实网关回报的硬证据。二者都不该在停运期出现。
    try:
        new_key = int(c.scalar(
            "SELECT count(*) FROM execution_fill "
            "WHERE broker_fill_id NOT LIKE '%@%'") or 0)
        non_sim = int(c.scalar(
            "SELECT count(*) FROM execution_order "
            "WHERE upper(coalesce(channel,'')) <> 'SIM' "
            "AND created_at >= now() - interval '30 days'") or 0)
    except Exception:  # noqa: BLE001 —— 查询失败不伪装成 PASS
        return (False, "bridge fill units sentinel: DB probe failed",
                "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
                "数据库探测失败，无法判定桥接是否停运")
    checks["no_new_key_fills"] = new_key == 0
    checks["no_recent_non_sim"] = non_sim == 0
    bad = [k for k, v in checks.items() if not v]
    observed = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) \
               + f"; new_key_fills={new_key}, recent_non_sim={non_sim}"
    if bad:
        detail = ("桥接口径未对齐却出现启用信号（" + ",".join(bad)
                  + "）：须先按真实网关实测统一 filled_lots 本次/累计契约并加守卫，"
                    "再恢复桥接（CL-20261207-01）")
    else:
        detail = ""
    return (not bad, "bridge dormant; filled_lots units contract unresolved but gated",
            observed, detail)


def _c_exec_fill_no_orphan(c: Ctx) -> tuple[bool, str, str, str]:
    """近 30 天 FILLED/PARTIAL 订单必须在 execution_fill 有对应明细。"""
    try:
        rows = c.rows("""
            SELECT o.id, o.status FROM execution_order o
            WHERE o.status IN ('FILLED','PARTIAL')
              AND o.created_at >= now() - interval '30 days'
              AND NOT EXISTS (SELECT 1 FROM execution_fill f WHERE f.order_id = o.id)
            ORDER BY o.id
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "近30天成交订单均有成交明细", "查询失败", f"{type(exc).__name__}"
    bad = [f"id={r[0]}:{r[1]}" for r in rows]
    return not bad, "近30天成交订单均有成交明细", f"缺明细 {len(bad)} 笔", \
        ("；".join(bad[:10]) if bad else "")


def _c_universe_not_stale(c: Ctx) -> tuple[bool, str, str, str]:
    """active 合约清单不得被陈旧批次污染（CL-20261126-02）。

    2026-11-25 22:15 上游快照返回 2024/2025 合约，覆盖正确的 2026 批次；
    watermarked 归零后单轮采集耗时超过调度间隔，flock 抢锁失败 11 次。
    这里同时锁三层：DB 中 active 合约近 8 日水位覆盖、``refresh()`` 真实调用
    闸门且 fail-loud、行为对拍（陈旧拒绝/正常放行）。
    """
    problems: list[str] = []
    seen: list[str] = []
    try:
        n_active = int(c.scalar(
            "SELECT count(*) FROM l3_ref.contract_universe WHERE is_active") or 0)
        recent = {str(r[0]) for r in c.rows(
            "SELECT DISTINCT symbol FROM l0_raw.minute_bar "
            "WHERE layer = 'contract' AND ts >= now() - interval '8 days'")}
        actives = {str(r[0]) for r in c.rows(
            "SELECT symbol FROM l3_ref.contract_universe WHERE is_active")}
    except Exception as exc:  # noqa: BLE001
        return False, "active 合约多数近8日有水位且 refresh 拒绝陈旧批次", \
            "查询失败", f"{type(exc).__name__}: {exc}"

    if n_active < 100:
        problems.append(f"active 仅 {n_active}")
    cover = len(actives & recent)
    ratio = cover / n_active if n_active else 0.0
    if ratio < 0.5:
        problems.append(f"水位覆盖 {cover}/{n_active}={ratio:.0%}")

    wired, has_gate, has_raise = False, False, False
    try:
        import ast  # noqa: PLC0415
        tree = ast.parse((_REPO_ROOT / "app/ingest/contract_universe.py").read_text(
            encoding="utf-8", errors="ignore"))
        fn = next((n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "refresh"), None)
        if fn is not None:
            calls = set()
            for n in ast.walk(fn):
                if isinstance(n, ast.Call):
                    if isinstance(n.func, ast.Attribute):
                        calls.add(n.func.attr)
                    elif isinstance(n.func, ast.Name):
                        calls.add(n.func.id)
            has_gate = "plausible_universe" in calls
            has_raise = any(isinstance(n, ast.Raise) for n in ast.walk(fn))
            wired = has_gate and has_raise
    except Exception as exc:  # noqa: BLE001
        problems.append(f"AST 检查失败 {type(exc).__name__}")

    behavior = False
    try:
        from datetime import timezone as _tz  # noqa: PLC0415
        from app.ingest.contract_universe import plausible_universe  # noqa: PLC0415
        probe_now = datetime(2026, 11, 26, tzinfo=_tz.utc)
        stale = [{"symbol": f"A{yy}03"} for yy in (24, 24, 25)] * 40
        fresh = ([{"symbol": "A2612"}] * 50 + [{"symbol": "A2701"}] * 50)
        ok_stale, _ = plausible_universe(stale, now=probe_now)
        ok_fresh, _ = plausible_universe(fresh, now=probe_now)
        behavior = (not ok_stale) and ok_fresh
    except Exception as exc:  # noqa: BLE001
        problems.append(f"行为探针失败 {type(exc).__name__}: {exc}")

    if not wired:
        problems.append(f"refresh 未接闸门(call={has_gate}/raise={has_raise})")
    if not behavior:
        problems.append("陈旧批次未被拒绝或正常批次被误拒")
    seen.append(f"active={n_active} 水位覆盖={cover}/{n_active}({ratio:.0%})")
    seen.append(f"wired={wired} behavior={behavior}")
    return not problems, "active 合约多数近8日有水位且 refresh 拒绝陈旧批次", \
        "; ".join(seen), ("；".join(problems) if problems else "")


def _c_spot_basis_unknown_variety(c: Ctx) -> tuple[bool, str, str, str]:
    """akshare 未知品种兜底补丁真实接线且只影响未知品种（CL-20261127-02）。

    2026-11-28 实证：akshare 1.18.94 的 chinese_list 缺「氢氧化锂」，
    futures_spot_price_daily 解析到该品种即抛 ValueError，重试 5 次返回 0 行，
    整个日频派生链停更。锁三层：①源码接线（fetch 调用包在 tolerant 上下文里、
    上下文有 finally 恢复）；②行为对拍（已知品种映射不变、未知品种占位、
    退出后原函数复原）；③历史口径（11-26 补丁后 spot 与库内逐位吻合，纯函数
    无需连库，用已知常量对拍占位逻辑）。
    """
    problems: list[str] = []
    seen: list[str] = []
    src_path = _REPO_ROOT / "app/ingest/spot_basis.py"
    try:
        import ast  # noqa: PLC0415
        src = src_path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)
        # fetch_spot_basis 函数体里必须With调用 tolerant 上下文，且调用 ak 接口
        fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == "fetch_spot_basis"), None)
        ctx_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                       and n.name == "_akshare_unknown_variety_tolerant"), None)
        called, uses_ctx, restored = False, False, False
        if fn is not None:
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                    if n.func.attr == "futures_spot_price_daily":
                        called = True
                if isinstance(n, ast.Name) and n.id == "_akshare_unknown_variety_tolerant":
                    uses_ctx = True
        if ctx_fn is not None:
            restored = any(isinstance(n, ast.Try) and n.finalbody
                           for n in ast.walk(ctx_fn))
        wired = called and uses_ctx and restored
        if not wired:
            problems.append(f"接线不全 call={called}/with={uses_ctx}/finally={restored}")
        seen.append(f"wired={wired}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"AST 检查失败 {type(exc).__name__}: {exc}")

    # 行为对拍：已知品种不变、未知品种占位、上下文退出后 orig 复原。
    # 用假函数模拟 sv.chinese_to_english 抛错，不依赖真实 akshare 版本。
    behavior = False
    try:
        import akshare.futures.symbol_var as sv  # noqa: PLC0415
        from app.ingest.spot_basis import (  # noqa: PLC0415
            _akshare_unknown_variety_tolerant,
            _AKSHARE_UNKNOWN_VARIETY_PLACEHOLDER as PH,
        )
        orig = sv.chinese_to_english
        known_before = orig("铜")
        with _akshare_unknown_variety_tolerant():
            known_inside = sv.chinese_to_english("铜")
            unknown_out = sv.chinese_to_english("氢氧化锂")
        after = sv.chinese_to_english
        restored = after is orig
        behavior = (known_before == known_inside and unknown_out == PH and restored)
        seen.append(f"known={known_before}/{known_inside} unknown={unknown_out} "
                    f"restored={restored}")
        if not behavior:
            problems.append(f"行为对拍失败 known={known_before}/{known_inside} "
                            f"unknown={unknown_out} restored={restored}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"行为探针失败 {type(exc).__name__}: {exc}")

    return not problems, \
        "akshare 未知品种兜底仅影响未知项且上下文退出后复原", \
        "; ".join(seen), ("；".join(problems) if problems else "")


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


def _c_cal_rule_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-03：V5X 交易日历不得被 futures_rule 的发布节奏掐死。

    为什么钉
    --------
    ``futures_rule`` 兼任「规则表」与「交易日历」，其当日行由 akshare 逐日发布。
    2026-12-07 上游漏发（``akshare.futures_rule(date='20261207')`` → ``No tables
    found``），表止于 12-04，而同一天明明有 152 根 60m bar —— 旧实现里
    ``assign_td`` 直接 fail-loud，``v5x_scan`` 全天 13 次失败、``v5x_close_scan``
    4 次、``v5x_hourly_brief`` 4 次，现役策略整天没有快照。

    断言（两道，都衡量**此刻**的行为）
      · ① 规则表滞后：近 15 天有 bar 的工作日里，晚于 ``max(futures_rule)`` 的
        不超过 2 个（超过 = seed 上游真的断了，系统正在靠 bar 证据兜底）；
      · ② 兜底真生效：对「有 bar 但表里没有」的最近一日调用
        ``context._open_day_set``，该日必须出现在返回集合中（防「补丁写了没接线」）。
    """
    from datetime import date, timedelta  # noqa: PLC0415

    label = "V5X 日历：futures_rule 未发布当日时由 bar 证据补齐"
    bad: list[str] = []
    obs: list[str] = []

    t_rule = c.scalar("SELECT max(trade_date) FROM public.futures_rule")
    rows = c.rows(
        "SELECT DISTINCT bucket::date AS d FROM l2_adj.bar_60m_ba "
        "WHERE bucket >= now() - interval '15 days'")
    bar_days = sorted({r[0] for r in rows if r[0] is not None})
    if not t_rule or not bar_days:
        return True, label, "规则表或 bar 为空，跳过", "规则表/bar 无数据，无法判定（不计失败）"

    t_bar = max(bar_days)
    missing = [d for d in bar_days if d.weekday() < 5 and d > t_rule]
    obs.append(f"rule≤{t_rule} / bar≤{t_bar} / 待补 {[str(x) for x in missing]}")
    if len(missing) > 2:
        bad.append(
            f"futures_rule 落后于 bar 证据 {len(missing)} 个交易日（{missing[-1]}），"
            "疑似 seed_futures_rule 上游断供，日历已在靠 bar 兜底")

    if missing:
        target = missing[-1]
        try:
            from app.strategies.v5x.context import _open_day_set  # noqa: PLC0415

            days, synth = _open_day_set(
                c.session, target - timedelta(days=1), target + timedelta(days=1), [target])
            if target in days:
                obs.append(f"{target} 由 bar 证据解析成功（synth={[str(x) for x in synth]}）")
            else:
                bad.append(f"{target} 有 bar 却仍解析不出交易日（补丁未接线）")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"兜底解析失败 {type(exc).__name__}: {str(exc)[:120]}")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_calendar_forward_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-04：夜盘 bar 映射到**下一交易日**，日历必须有前向覆盖。

    M7 盲点：旧 ``DATA-CALENDAR-FRESH`` 只比「日历 vs daily_bar」，12-07 白天
    两者同为 12-04 → lag=0 且播种新鲜 → PASS，但 V5X 夜盘 bar 需要 12-07/12-08
    映射，``assign_td`` fail-loud 全天失败。此处直接判「此刻」：夜盘窗口内必须
    有晚于今天的交易日，且近 2h 无日历未覆盖失败。
    """
    from datetime import date, datetime  # noqa: PLC0415
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    label = "交易日历前向覆盖（夜盘下一交易日映射）"
    bad: list[str] = []
    obs: list[str] = []
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    seeded = c.scalar(
        "SELECT value FROM cfg_calendar_seed_meta WHERE key='seeded_through'")
    cal_max = c.scalar("SELECT max(trade_date) FROM futures_rule")

    if not seeded or not cal_max:
        bad.append("日历种子或 futures_rule 为空")
    else:
        try:
            seed_d = date.fromisoformat(str(seeded)[:10])
            # CL-20261210-03：seeded_through 落后今天在白天是**结构性预期**——
            # akshare 次日规则 20:25 前后才发布（scheduler.py 补种窗口注释实证），
            # 白天 08:xx 补种拿不到次日、按非交易日跳过，seeded 停在昨天属正常；
            # 19–23 点每 15 分钟重试会在 21:00 夜盘前补齐。旧判据白天也硬卡
            # seeded>=today，与「夜盘双源并集」判据打架 → 每天白天假阳性 FAIL。
            # 真故障只在夜盘窗口内才有意义（那时才真需要次日映射），故把该检查
            # 下沉到夜盘分支（下方 in_night），白天只校验格式合法 + 非空。
            obs.append(f"seeded={seed_d} cal_max={cal_max}")
        except ValueError:
            bad.append(f"seeded_through 格式非法: {seeded}")

        # 夜盘窗口（20:45–02:40）必须有晚于今天的交易日，否则今晚映射必失败。
        # CL-20261208-01：阈值由 20:50 提前到 20:45 —— 补种的最后一个傍晚窗口是
        # 20:45，此后若仍无次日交易日，只剩 5 分钟就开盘，必须立刻阻断而非等 20:50。
        t = now.time()
        in_night = t >= __import__("datetime").time(20, 45) or t <= __import__("datetime").time(2, 40)
        if in_night:
            # CL-20261210-03：seeded_through 落后今天只在夜盘窗口内才是真故障
            # （此刻必须能映射下一交易日；白天落后是 akshare 发布时点所致，属预期）。
            try:
                _sd = date.fromisoformat(str(seeded)[:10])
                if _sd < now.date():
                    bad.append(
                        f"夜盘窗口内 seeded_through={_sd} 仍落后今天 {now.date()}"
                        "（19–23 点补种窗口未补上次日规则）")
            except ValueError:
                pass  # 格式非法已在上方 bad 登记
            # CL-20261209-12：判据必须与 context._open_day_set 的真实并集语义对齐。
            # 旧判据只查 futures_rule（规则源发布晚，20:45 常拿不到次日），但
            # CL-20261208-09 已把「日期存在性」解耦到独立日历 l3_ref.trade_date_calendar：
            # 它只并入 seeded_through 之后、非周末的日期（官方已确认区间仍以规则表为准）。
            # 因此夜盘映射的可用日 = 官方源次日 ∪ 独立日历次日，两源皆无才是真故障。
            n_official = c.scalar(
                "SELECT count(*) FROM futures_rule WHERE trade_date > :t",
                t=now.date())
            # 2026-12-09 实证：21:26 夜盘窗口内 futures_rule max=12-09、无次日 →
            # 旧判据 FAIL，但独立日历覆盖到 12-31（12-10/11 存在），v5x_scan
            # 20:05/20:35 success、近 3h 零 failed、assign_td 无 fail-loud → 假阳性。
            # psycopg3 坑：SQL 里写 `:seed IS NULL` 会让参数类型无法推断
            # （AmbiguousParameter），污染整个事务。NULL 分支改在 Python 侧处理。
            try:
                if seeded:
                    n_calendar = c.scalar("""
                        SELECT count(*) FROM l3_ref.trade_date_calendar
                        WHERE trade_date > :t
                          AND trade_date > CAST(:seed AS date)
                          AND extract(isodow FROM trade_date) < 6
                    """, t=now.date(), seed=str(seeded)[:10])
                else:
                    n_calendar = c.scalar("""
                        SELECT count(*) FROM l3_ref.trade_date_calendar
                        WHERE trade_date > :t
                          AND extract(isodow FROM trade_date) < 6
                    """, t=now.date())
            except Exception as exc:  # noqa: BLE001 —— 迁移 106 未应用时退化为官方源
                n_calendar = 0
                obs.append(f"独立日历查询失败={type(exc).__name__}")
            nxt = int(n_official or 0) + int(n_calendar or 0)
            if not nxt:
                bad.append(
                    "夜盘窗口内 futures_rule 与 l3_ref.trade_date_calendar "
                    "均无晚于今天的交易日（下一交易日映射必失败）")
            obs.append(f"夜盘前向交易日=官方{n_official}+独立日历{n_calendar}={nxt}")

    # 静态接线（CL-20261208-01）：补种作业**必须**前瞻 + 必须含傍晚窗口。
    # 根因教训：scheduler._seed_futures_rule_job 曾只传 --since，脚本 --end 默认
    # today → 结构上永远补不到「明天」，夜盘每晚必缺口。这是「代码里的一句话」，
    # 若不加断言，下次重构删掉 --end 又会静默复发。
    try:
        _root = Path(__file__).resolve().parents[2]
        _sched = (_root / "app/scheduler.py").read_text(encoding="utf-8")
        _need = {
            '"--end"': "补种未传 --end（无法前瞻到次日交易日）",
            "SEED_RULE_FORWARD_DAYS": "缺前瞻天数开关",
            # CL-20261208-08：窗口必须铺到 23:45。20:45 收尾的方案有真实盲区——
            # 源晚于 20:45 发布时当晚无任何补救窗口，而 assign_td 缺次日即 fail-loud
            # （is_futures_trading_day 的周一~周五兜底救不了它，是两套判据）。
            'SEED_RULE_CRON_HOURS", "8,19,20,21,22,23"':
                "傍晚补种窗口未覆盖到 23:45（源可能晚于 20:45 才发布次日规则）",
        }
        _miss = [msg for needle, msg in _need.items() if needle not in _sched]
        if _miss:
            bad.extend(_miss)
        obs.append("补种接线=前瞻(--end)+傍晚窗口" if not _miss else "补种接线缺失")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"补种接线静态核查异常 {type(exc).__name__}: {str(exc)[:60]}")

    # 静态：日历源分离接线（CL-20261208-09）。日期存在性不得被合约规则表绑架：
    # context 必须并集 l3_ref.trade_date_calendar，seed 必须同步 sina 源。
    try:
        _root = Path(__file__).resolve().parents[2]
        _ctx = (_root / "app/strategies/v5x/context.py").read_text(encoding="utf-8")
        _sd = (_root / "scripts/seed_futures_rule.py").read_text(encoding="utf-8")
        _need2 = {
            (_ctx, "l3_ref.trade_date_calendar"):
                "context 未并集独立交易日历（日期存在性仍被 futures_rule 绑架）",
            (_ctx, "seeded is not None and d <= seeded"):
                "日历并集未限定 seeded_through 之后（会反客为主覆盖官方休市判定）",
            (_sd, "tool_trade_date_hist_sina"):
                "播种脚本未同步 sina 交易日历源",
            (_sd, "l3_ref.trade_date_calendar"):
                "播种脚本未写入 l3_ref.trade_date_calendar",
        }
        _miss2 = [msg for (blob, needle), msg in _need2.items() if needle not in blob]
        if _miss2:
            bad.extend(_miss2)
        obs.append("日历源分离接线=calendar并集+sina播种" if not _miss2 else "日历源分离接线缺失")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"日历源分离接线静态核查异常 {type(exc).__name__}: {str(exc)[:60]}")

    # 动态：近 2h 不得有日历未覆盖导致的 V5X 失败（窗口化，不等历史衰减）
    try:
        n_fail = c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE started_at > now() - interval '2 hours'
              AND task_id LIKE 'v5x%'
              AND status = 'failed'
              AND message LIKE '%官方交易日历未覆盖%'
        """)
        if n_fail:
            bad.append(f"近 2h 有 {n_fail} 条 V5X 日历未覆盖失败")
        obs.append(f"近2h失败={n_fail}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"失败流水核查异常 {type(exc).__name__}: {str(exc)[:80]}")

    return (
        not bad,
        "日历覆盖夜盘下一交易日且近 2h 无映射失败",
        "; ".join(bad) if bad else " | ".join(obs),
        "CL-20261207-04 前向覆盖 + CL-20261208-09 独立日历解耦 + CL-20261209-12 双源判据",
    )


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
        ("app/scheduler.py", "push_state_digest"),
    ):
        if needle not in _src(rel):
            bad.append(f"{rel} 缺 {needle}")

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


def _c_calendar_coverage_horizon(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-11：交易日历确认边界必须领先今天 ≥ 30 天，且跨年锚点判定正确。

    为什么必须锁：`futures_rule` 对未来日期恒无表（实测 2026-12-16 起一律
    ValueError: No tables found），`seeded_through` 永远停在「今天+1」；旧三分判定
    对任何未来日期都落到「周一~周五」兜底，实测 is_trading_day(2027-01-01)=True
    （元旦·周五·休市）——节假日会继续跑盘前计划/复盘/扫描并推送无行情计划。

    四个子判据：① calendar_through horizon ≥ 30 天；② 派生日历与法定节假日不重叠；
    ③ 真跑 app 判定函数对 11 个 2027 锚点给出官方结果；④ 静态接线（模块真的读
    节假日表与边界键，防「表建了没人读」）。
    """
    bad: list[str] = []
    horizon = None
    ct = None
    try:
        ct = c.scalar(
            "SELECT value FROM cfg_calendar_seed_meta WHERE key='calendar_through'")
        if ct:
            from datetime import date as _d
            horizon = (_d.fromisoformat(str(ct)[:10]) - _d.today()).days
        if horizon is None:
            bad.append("calendar_through 缺失（无法判断日历确认边界）")
        elif horizon < 30:
            bad.append(
                f"日历仅确认到 {str(ct)[:10]}（距今 {horizon} 天 < 30 天，"
                "跨年/节假日必失守）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"读取 calendar_through 失败 {type(exc).__name__}")

    try:
        overlap = c.scalar("""
            SELECT count(*) FROM l3_ref.trade_date_calendar t
            JOIN l3_ref.calendar_holiday h ON h.holiday_date = t.trade_date
            WHERE t.trade_date >= date '2027-01-01'
        """)
        if int(overlap or 0):
            bad.append(f"{overlap} 个日期同时登记为交易日与法定节假日（口径自相矛盾）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"节假日/派生日历重叠核查失败 {type(exc).__name__}")

    anchors = [
        ("2027-01-01", False, "元旦·周五·休市"),
        ("2027-01-04", True, "元旦后首个交易日"),
        ("2027-02-05", False, "春节除夕·周五·休市"),
        ("2027-02-12", False, "春节初七·周五·休市"),
        ("2027-02-15", True, "春节后首个交易日"),
        ("2027-04-05", False, "清明·周一·休市"),
        ("2027-05-03", False, "劳动节·周一·休市"),
        ("2027-06-09", False, "端午·周三·休市"),
        ("2027-09-15", False, "中秋·周三·休市"),
        ("2027-10-01", False, "国庆·周五·休市"),
        ("2027-10-08", True, "国庆后首个交易日"),
    ]
    got: list[str] = []
    try:
        from app.data.trade_calendar import is_futures_trading_day

        for iso, want, why in anchors:
            v = bool(is_futures_trading_day(iso))
            got.append(f"{iso}={'T' if v else 'F'}")
            if v != want:
                bad.append(f"{iso} 判定 {v} ≠ 期望 {want}（{why}）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"交易日判定真跑失败 {type(exc).__name__}: {str(exc)[:80]}")

    try:
        src = _repo_src("app", "data", "trade_calendar.py")
        for needle, msg in (
            ("l3_ref.calendar_holiday", "trade_calendar 未真实读取法定节假日表"),
            ("calendar_through", "trade_calendar 未使用 calendar_through 边界"),
            ("l3_ref.trade_date_calendar", "trade_calendar 未并集独立交易日历"),
        ):
            if needle not in src:
                bad.append(msg)
    except Exception as exc:  # noqa: BLE001
        bad.append(f"静态接线核查失败 {type(exc).__name__}")

    return (not bad), "交易日历确认边界≥30天且2027节假日判定正确", (
        f"calendar_through={str(ct)[:10] if ct else 'MISSING'} horizon={horizon}天 "
        f"锚点{len(anchors)}处={','.join(got[:3])}…"), (
        "" if not bad else "日历覆盖失守：" + "；".join(bad))


def _c_flow_overlay_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-05：路径 A/B 叠加视图真实引用影子换月视图与分档画像表，防「表建了没人读」。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        v = c.scalar("""
            SELECT count(*) FROM pg_views
            WHERE schemaname='l3_ref' AND viewname='v_flow_roll_overlay'
              AND replace(lower(definition),' ','') LIKE '%v_plf_mi_roll_events%'
              AND replace(lower(definition),' ','') LIKE '%flow_roll_gap_profile%'
        """)
        tbls = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref'
              AND table_name IN ('flow_margin_snapshot','flow_roll_gap_profile','flow_params')
        """)
        data_src = (_REPO_ROOT / "app/strategies/flow/data.py").read_text(
            encoding="utf-8", errors="ignore")
        code_wired = all(k in data_src for k in (
            "v_plf_mi_roll_events", "flow_roll_gap_profile", "flow_margin_snapshot"))
        if not v or tbls != 3 or not code_wired:
            return False, "叠加视图与取数源码真实引用影子换月视图+分档表+保证金快照", \
                f"view={v} tables={tbls}/3 code_wired={code_wired}", \
                "缺表/视图未引用/取数层未引用；检查 migrations/120 与 app/strategies/flow/data.py"
        wl = sorted(c.whitelist)
        stat = c.rows("""
            SELECT count(*) FILTER (WHERE gap_p90 IS NOT NULL) AS n_ok,
                   count(*) AS n_all,
                   count(*) FILTER (WHERE window_days =
                       CASE WHEN gap_p90 >= 0.05 THEN 3
                            WHEN gap_p90 >= 0.01 THEN 2 ELSE 1 END) AS n_tier
            FROM l3_ref.flow_roll_gap_profile WHERE product = ANY(:wl)
        """, wl=wl)
        n_ok, n_all, n_tier = stat[0]
        ok = (n_all >= int(len(wl) * 0.95) and n_ok == n_all and n_tier == n_all)
        return ok, "分档画像覆盖>=95%白名单且 W 与 gap_p90 分档一致", \
            f"gap_p90={n_ok}/{n_all}, 分档合规={n_tier}/{n_all}, 白名单={len(wl)}", (
                "" if ok else "画像缺失或分档漂移；执行 scripts/ops/build_flow_gap_profile.py --apply")
    except Exception as exc:  # noqa: BLE001
        return False, "路径 A/B 叠加真实引用", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_flow_margin_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-05：用户保证金率快照口径钉死（38 品种均值 14.61%，AO=12% 兜底）。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        wl = sorted(c.whitelist)
        stat = c.rows("""
            SELECT count(*) AS n_all,
                   avg(margin_rate) AS avg_m,
                   max(margin_rate) FILTER (WHERE variety_code='AO') AS ao,
                   max(margin_rate) FILTER (WHERE variety_code='FU') AS fu
            FROM l3_ref.flow_margin_snapshot WHERE variety_code = ANY(:wl)
        """, wl=wl)
        n_all, avg_m, ao, fu = stat[0]
        psrc = (_REPO_ROOT / "app/strategies/flow/params.py").read_text(
            encoding="utf-8", errors="ignore")
        code_ok = ("MARGIN_RATE_SNAPSHOT_20261204" in psrc and '"AO": 0.12' in psrc
                   and "禁止回退统一 10%" in psrc)
        ok = (n_all == len(wl) and avg_m is not None
              and abs(float(avg_m) - 0.14605) < 0.0005
              and ao is not None and abs(float(ao) - 0.12) < 1e-9
              and fu is not None and abs(float(fu) - 0.29) < 1e-9
              and code_ok)
        return ok, "用户保证金率快照覆盖全白名单且均值14.605%、AO=12%、FU=29%，源码口径一致", \
            f"n={n_all}/{len(wl)}, 均值={None if avg_m is None else round(float(avg_m), 5)}, " \
            f"AO={ao}, FU={fu}, code_ok={code_ok}", (
                "" if ok else "保证金率口径漂移（禁止统一10%或数据库多空分开均值）")
    except Exception as exc:  # noqa: BLE001
        return False, "用户保证金率快照口径钉死", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_flow_exec_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-05：流畅策略默认隔离，不接实盘下单/生产调度，且门禁代码存在。"""
    try:
        n_on = c.scalar("SELECT count(*) FROM l3_ref.flow_params WHERE execution_enabled = true")
        n_task = c.scalar("""
            SELECT count(*) FROM ops.scheduled_task
            WHERE enabled = true AND (task_id LIKE 'flow%' OR name LIKE 'flow%')
        """)
        adp = (_REPO_ROOT / "app/strategies/flow/adapter.py").read_text(
            encoding="utf-8", errors="ignore")
        prm = (_REPO_ROOT / "app/strategies/flow/params.py").read_text(
            encoding="utf-8", errors="ignore")
        gate_ok = ("FLOW-EXEC-GATE" in adp and "assert_execution_allowed" in adp
                   and "execution_enabled: bool = False" in prm
                   and "paper_only: bool = True" in prm
                   and "require_pre_entry_proof: bool = True" in prm)
        ok = n_on == 0 and n_task == 0 and gate_ok
        return ok, "流畅策略 execution_enabled 全 false、无生产调度、门禁代码在位", \
            f"enabled_params={n_on}, flow_tasks={n_task}, gate_code={gate_ok}", (
                "" if ok else "隔离被打破：须另立CL并过事前信号关后才允许实盘启用")
    except Exception as exc:  # noqa: BLE001
        return False, "流畅策略实盘门禁", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_flow_plf_baseline(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-06：plf 基准统计已注入、与锁定口径一致且无逐根K线落库。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        tbls = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref'
              AND table_name IN ('flow_plf_baseline','flow_plf_baseline_pervar')
        """)
        bad_cols = c.scalar("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema='l3_ref'
              AND table_name IN ('flow_plf_baseline','flow_plf_baseline_pervar')
              AND lower(column_name) IN ('close','open','high','low','volume','ts','bucket')
        """)
        v = c.scalar("""
            SELECT count(*) FROM pg_views
            WHERE schemaname='l3_ref' AND viewname='v_flow_plf_baseline'
              AND replace(lower(definition),' ','') LIKE '%flow_plf_baseline%'
              AND replace(lower(definition),' ','') LIKE '%flow_params%'
        """)
        rows = c.rows("""
            SELECT preset_key, n_segments, coverage_pct, products, valuation_basis
            FROM l3_ref.flow_plf_baseline
            WHERE window_key='B0' AND preset_key IN ('flow_15pct_plf','flow_20pct_plf')
        """)
        got = {r[0]: r for r in rows}
        expect = {"flow_15pct_plf": (19475, 33.41), "flow_20pct_plf": (12608, 24.31)}
        matched = True
        detail = []
        for k, (n_exp, cov_exp) in expect.items():
            r = got.get(k)
            if not r:
                matched = False
                detail.append(f"{k}=MISSING")
                continue
            n_ok = abs(int(r[1]) - n_exp) <= max(5, int(n_exp * 0.01))
            cov_ok = r[2] is not None and abs(float(r[2]) - cov_exp) <= 0.35
            matched = matched and n_ok and cov_ok and r[4] == "ideal_segment"
            detail.append(f"{k}={r[1]}段/{r[2]}%")
        n_pv = c.scalar("SELECT count(*) FROM l3_ref.flow_plf_baseline_pervar")
        bt = (_REPO_ROOT / "scripts/ops/flow_backtest.py").read_text(
            encoding="utf-8", errors="ignore")
        ij = (_REPO_ROOT / "scripts/ops/inject_flow_plf_baseline.py").read_text(
            encoding="utf-8", errors="ignore")
        code_ok = ("--bars-stdin" in bt and "_load_bars_stdin" in bt
                   and "_check_no_raw_bars" in ij and "inject_baseline" in ij)
        ok = (tbls == 2 and bad_cols == 0 and v == 1 and matched
              and n_pv >= int(len(c.whitelist) * 0.95) and code_ok)
        return ok, "plf基准统计已注入且与锁定口径一致、无逐根K线落库、内存管道代码在位", \
            f"tables={tbls}/2 bad_cols={bad_cols} view={v} pervar={n_pv} " \
            f"code={code_ok} | {', '.join(detail)}", (
                "" if ok else "执行 plf-cli history 内存管道 + flow_backtest.py --bars-stdin --inject-baseline")
    except Exception as exc:  # noqa: BLE001
        return False, "plf 基准统计注入与无K线落库", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"

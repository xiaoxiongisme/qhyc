# -*- coding: utf-8 -*-
"""scope 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, __file__, _cache, _FIVE_MIN_ROOT  # noqa: F401


def _c_whitelist_nonempty(c: Ctx) -> tuple[bool, str, str, str]:
    n = len(c.whitelist)
    return n > 0, "白名单有效品种 >= 1", f"{n} 个", (
        "" if n else "l3_ref.tradable_variety 为空或全部过期——所有依赖白名单的断言将失效")


def _c_signal_in_whitelist(c: Ctx) -> tuple[bool, str, str, str]:
    """策略产出的信号品种必须 ⊆ 白名单 ∪ 持仓豁免。

    ★ 口径演进（2026-11-09，CL-20261107-01 收口）
    ------------------------------------------------
    旧版只看 ``fusion_signal_log`` **近 7 天**。V3.4 于 2026-11-08 23:58 停用后，
    这个窗口里剩下的 6 个越界品种（AU/CS/LC/PB/RU/ZN）全是停用前写的**历史流水**，
    要从 11-14 才自然滚出去。用「等时间衰减」来让断言转绿，正是本 skill 第 6 条
    铁律禁止的形状（断言必须衡量「现在的行为」）。

    改法：
      1. V3.4 若已停用 → 起点取开关的 ``updated_at``（停用那一刻），而不是 7 天窗口。
         停用之后还冒出新行 = 有人偷偷绕开关跑 V3.4，这比越界更严重。
      2. V3.4 若在跑 → 仍用 7 天窗口（此时的窗口是「当前写入行为」的合理代理）。
      3. **同时检查 ``v5x_signal_log``**：V5X 是 2026-11-08 起的唯一生产推送源，
         老断言只盯 V3.4 的表，等于盯着一台已停机的机器。

    ★ 持仓豁免（CL-20261107-01）：扫描池允许「非白名单但有持仓」的品种继续扫描，
      否则它既不会产出平仓/止损信号，持仓会被永久冻结。所以这类品种出现在信号表里
      是**正确行为**，不是越界。不加这一项，断言会在口径正确时永远 FAIL。
    """
    sw = c.rows("SELECT enabled, updated_at FROM cfg_feature_switch "
                "WHERE switch_key = 'fusion_v34_live_enabled'")
    v34_on = bool(sw[0][0]) if sw else True
    since = (sw[0][1] if sw else None)

    v5x_part = """
        UNION
        SELECT DISTINCT regexp_replace(symbol, '888$', '') AS v, 'v5x' AS src
        FROM v5x_signal_log
        WHERE symbol ~ '^[A-Za-z]+888$' AND bar_ts >= now() - interval '7 days'
    """
    if v34_on or since is None:
        sql = ("SELECT DISTINCT regexp_replace(symbol, '888$', '') AS v, "
               "'fusion' AS src FROM fusion_signal_log "
               "WHERE symbol ~ '^[A-Za-z]+888$' "
               "AND signal_at >= now() - interval '7 days'") + v5x_part
        rows = c.rows(sql)
        scope = "近 7 天"
    else:
        sql = ("SELECT DISTINCT regexp_replace(symbol, '888$', '') AS v, "
               "'fusion' AS src FROM fusion_signal_log "
               "WHERE symbol ~ '^[A-Za-z]+888$' AND signal_at >= :since") + v5x_part
        rows = c.rows(sql, since=since)
        scope = f"V3.4 停用后（{since:%m-%d %H:%M}）"

    got = {r[0] for r in rows}
    held = {r[0] for r in c.rows("""
        SELECT DISTINCT regexp_replace(symbol, '8888?$', '')
        FROM fusion_position WHERE COALESCE(position, 'FLAT') <> 'FLAT'
    """)}
    label = f"策略信号品种 ⊆ 白名单 ∪ 持仓豁免（{scope} + V5X 近 7 天）"
    if not got:
        return True, label, "窗口内无信号（真空通过）", ""
    extra = sorted(got - c.whitelist - held)
    return not extra, label, (
        f"{len(got)} 个品种（持仓豁免 {len(held)}），越界 {len(extra)}"), (
        f"越界品种：{','.join(extra)}" if extra else "")


def _c_config_in_whitelist(c: Ctx) -> tuple[bool, str, str, str]:
    extra = sorted(c.cfg_products - c.whitelist)
    unknown = sorted(set(extra) - COLLECT_ONLY_VARIETIES)
    return not unknown, "cloud.yaml 采集超集 ⊆ 白名单 ∪ 已登记采集专用品种", (
        f"{len(c.cfg_products)} 个配置，超集 {len(extra)} 个"
        f"（已登记 {len(COLLECT_ONLY_VARIETIES)}）"), (
        f"新增未登记的采集专用品种：{','.join(unknown)}"
        "（如属有意扩采，同步登记 COLLECT_ONLY_VARIETIES 并开 CL）"
        if unknown else "")


def _c_whitelist_in_config(c: Ctx) -> tuple[bool, str, str, str]:
    miss = sorted(c.whitelist - c.cfg_products)
    return not miss, "白名单 ⊆ cloud.yaml 主连（不漏扫）", (
        f"缺失 {len(miss)}"), (f"未进配置、永远不会被扫描：{','.join(miss)}" if miss else "")


def _c_l1_in_whitelist(c: Ctx) -> tuple[bool, str, str, str]:
    """L1 主连**新数据**不得来自「非白名单 且 无持仓」。

    ★ 为什么不用「近 N 天窗口」（2026-11-07 修正）
    ------------------------------------------------
    停派生只阻止**新增**，历史行仍在表里；而 ``purge_recent_buckets`` 现在也
    跟着口径收窄（不删非白名单，避免「停派生」偷偷变成「分批删除」）。于是
    「近 3 天存在非白名单行」在停派生后会继续为真好几天 —— 那是**时间衰减**，
    不是「现在的行为」。用窗口断言的后果是：明明已经收口，却要等一周才能
    转 PASS，等的这段时间只能靠豁免遮住。

    改为与**口径生效时刻**比较：非白名单品种的最新桶必须不晚于该时刻。
    生效之后任何一天又给它派生了数据 → 立刻 FAIL。此刻就成立，不依赖衰减。

    ★ 持仓豁免（CL-20261107-01）：非白名单但有持仓的品种必须继续派生，
      否则它不再有新 bar，止损/平仓判定拿不到最新价，持仓被永久冻结。
      不加这一项，断言会在「口径正确」时永远 FAIL。
    """
    eff = c.scalar(
        "SELECT COALESCE(verified_at, updated_at) FROM ops.change_log "
        "WHERE change_id = 'CL-20261107-01'")
    if eff is None:
        # 台账缺失（新环境）→ 退化为保守窗口，宁可晚一点转 PASS 也不误判 PASS
        eff = c.scalar("SELECT now() - interval '3 days'")

    held = {r[0] for r in c.rows("""
        SELECT DISTINCT regexp_replace(symbol, '8888?$', '')
        FROM fusion_position WHERE COALESCE(position, 'FLAT') <> 'FLAT'
    """)}
    rows = c.rows("""
        SELECT regexp_replace(symbol, '888$', '') AS v, max(bucket) AS mx
        FROM l1_mkt.bar_60m
        WHERE symbol ~ '^[A-Za-z]+888$'
        GROUP BY 1
    """)
    late = sorted(
        f"{v}@{mx:%Y-%m-%d %H:%M}" for v, mx in rows
        if v not in c.whitelist and v not in held and mx is not None and mx > eff)
    return not late, "L1 主连新数据 ⊆ 白名单 ∪ 持仓豁免", (
        f"{len(rows)} 个品种，口径生效({eff:%m-%d %H:%M})后仍有新数据的 {len(late)} 个"), (
        f"口径生效后仍在派生：{','.join(late[:15])}" if late else "")


def _c_index_in_scope(c: Ctx) -> tuple[bool, str, str, str]:
    """L1 的 ``*8888`` 指数层新数据必须 ⊆ 口径（CL-20261110-03）。

    为什么单列一条：``VAR-L1-IN-WHITELIST`` 的 SQL 写死 ``symbol ~ '...888$'``，
    **只覆盖主连**，指数层 8888 完全在视野之外。11-10 数据体检实测
    ``l1_mkt.bar_60m`` 基表近 3 天 103 个 symbol、兼容视图 80 个，
    其中 15 个口径外 8888（AG/AL/AU/B/CS/CU/J/LC/LH/NI/PB/RU/SC/SN/ZN）
    在口径生效（11-09 07:43）后一直派生到 11-10 10:00。

    ⚠ 更正体检报告的一处误判：基表 103 / 视图 80 **不是**「断言查了被过滤的
    视图所以假绿」—— ``public.bar_*`` 本来就是按口径过滤的兼容视图，基表保留
    全量是 D1「只导出不删」的要求。真正的盲区是断言只看 ``888$``，
    以及 ``synthesizer._synth_one(layer='index')`` 在 CL-20261107-13 被有意
    设为「不过口径」。CL-20261110-03 已把指数层派生/purge/追平校验统一收窄。

    判据与口径生效时刻比较，衡量「现在是否还在派生」，不靠历史窗口衰减。
    """
    eff = c.scalar(
        "SELECT COALESCE(verified_at, updated_at) FROM ops.change_log "
        "WHERE change_id = 'CL-20261107-01'")
    if eff is None:
        eff = c.scalar("SELECT now() - interval '3 days'")
    n_scope = c.scalar(
        "SELECT count(*) FROM l3_ref.v_tradable_scope WHERE symbol LIKE '%8888'")
    if not n_scope:
        return True, "L1 指数层新数据 ⊆ 口径", (
            "口径视图无 8888 符号（fail-open），跳过本断言"), ""
    rows = c.rows("""
        SELECT symbol, max(bucket) AS mx
        FROM l1_mkt.bar_60m
        WHERE symbol LIKE '%8888' AND bucket >= :eff
          AND symbol NOT IN (SELECT symbol FROM l3_ref.v_tradable_scope)
        GROUP BY 1 ORDER BY 1
    """, eff=eff)
    bad = [f"{s}@{mx:%m-%d %H:%M}" for s, mx in rows]
    return not bad, "L1 指数层新数据 ⊆ 口径", (
        f"口径内 8888 {n_scope} 个，生效({eff:%m-%d %H:%M})后口径外仍在派生的 "
        f"{len(bad)} 个"), (
        f"口径外指数连仍在派生：{','.join(bad[:15])}" if bad else "")


def _c_scope_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """口径**真的被引用**了吗？——直接针对本次事故的根因断言。

    2026-11-07 之前 ``l3_ref.tradable_variety`` 已落库 38 行，但 L1 派生、
    L2 复权、7 个兼容视图**没有一处引用它**。结果「白名单已生效」是一句
    没有任何证据支撑的话，四套口径继续并存。

    本断言检查关键路径的定义文本里是否出现口径来源标识：
      · L2 复权存储过程  → tradable_scope_array
      · public.bar_* 视图 → tradable_variety / tradable_filter_on
    （L1 派生自 2026-11-09 / 067 起已无库层生产者，改由 Python 侧接入，见下方注释）
    任何一处丢失引用即 block FAIL ——「表建了却没人读」不许再静默通过。
    """
    checks = [
        # L1 派生：2026-11-09 CL-20261109-14 / 067 起库层不再有 L1 生产者
        # （sp_build_l1_from_minute 已弃用为「调用即报错」空壳），口径接入点转移到
        # app/ingest/synthesizer.py（scope= 传参，由 tests/ 覆盖）。故此处只剩 L2 复权。
        # 弃用态本身由 MIG-PROC-BASELINE 的 SESSION_GRID_RETIRED token 兜住。
        ("L2 复权 sp_build_l2_back_adjusted",
         "SELECT pg_get_functiondef('l2_adj.sp_build_l2_back_adjusted(text,text,boolean)'::regprocedure)",
         "tradable_scope_array"),
    ]
    bad, seen = [], []
    for label, sql, token in checks:
        try:
            d = c.scalar(sql) or ""
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{label} 读取失败({type(exc).__name__})")
            continue
        if token in d:
            seen.append(label)
        else:
            bad.append(f"{label} 未引用 {token}")

    views = ["public.bar_60m", "public.bar_15m", "access.v_bar_60m_main"]
    for v in views:
        try:
            d = c.scalar(f"SELECT pg_get_viewdef('{v}'::regclass, true)") or ""
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{v} 读取失败({type(exc).__name__})")
            continue
        if "tradable_variety" in d or "tradable_filter_on" in d:
            seen.append(v)
        else:
            bad.append(f"{v} 未引用白名单")

    return not bad, "口径被 L1/L2/视图真实引用", (
        f"{len(seen)}/{len(seen) + len(bad)} 处已接入口径"), (
        "口径未接入（表建了没人读）：" + "; ".join(bad) if bad else "")


def _c_scope_view_healthy(c: Ctx) -> tuple[bool, str, str, str]:
    """口径视图必须存在、非空，且覆盖全部有效白名单品种。

    视图为空 = 所有消费方 fail-open = 收口静默失效。这种「不报错、只是不生效」
    的退化最难发现，所以单独一条 block 断言。
    """
    try:
        n = c.scalar("SELECT count(*) FROM l3_ref.v_tradable_scope") or 0
    except Exception as exc:  # noqa: BLE001
        return False, "口径视图存在且非空", f"读取失败 {type(exc).__name__}", str(exc)[:200]
    if n == 0:
        return False, "口径视图存在且非空", "0 行", (
            "口径视图为空 → 所有消费方 fail-open → 收口静默失效")
    miss = c.rows("""
        SELECT v.variety_code FROM l3_ref.tradable_variety v
        WHERE v.effective_from <= CURRENT_DATE
          AND (v.effective_to IS NULL OR v.effective_to >= CURRENT_DATE)
          AND (v.variety_code || '888') NOT IN (SELECT symbol FROM l3_ref.v_tradable_scope)
    """)
    miss = [r[0] for r in miss]
    return not miss, "口径视图存在且非空", (
        f"{n} 个 symbol，白名单覆盖缺失 {len(miss)}"), (
        f"白名单品种未进口径视图：{','.join(miss)}" if miss else "")


def _c_l2_no_index(c: Ctx) -> tuple[bool, str, str, str]:
    """L2 后复权层不得含任何指数(8888)符号（CL-20261111-03 / P1）。

    sp_build_l2_back_adjusted 的正则是 ^[A-Za-z]+888$（只处理主连 888），8888 指数连
    本就不进 BA（fusion_kline.py:17 注释明确）。L2 由「888 主连 + roll_segment」构成，
    roll_segment 才以 8888 当换月 ratio 门的输入。故「L2 含 8888」是设计违反：任何读 BA
    的策略会把指数当主连复权，污染实盘/回测。本断言把这条设计契约钉死。
    """
    n = c.scalar("""
        SELECT count(*) FROM (
          SELECT symbol FROM l2_adj.bar_5m_ba  WHERE symbol LIKE '%8888' UNION ALL
          SELECT symbol FROM l2_adj.bar_15m_ba WHERE symbol LIKE '%8888' UNION ALL
          SELECT symbol FROM l2_adj.bar_30m_ba WHERE symbol LIKE '%8888' UNION ALL
          SELECT symbol FROM l2_adj.bar_60m_ba WHERE symbol LIKE '%8888'
        ) x
    """)
    n = int(n or 0)
    ok = n == 0
    return (ok, "l2_adj.bar_*m_ba 不含任何 *8888 指数符号",
            f"命中 {n} 行",
            "" if ok else f"L2 后复权层出现 {n} 个 8888 指数符号 → 设计违反（P1）")

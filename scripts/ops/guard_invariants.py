#!/usr/bin/env python
"""qhyc 不变量守卫（Invariant Guard）。

为什么要有这个脚本
==================
2026-11-07 审计反复出现同一类失败模式：**「系统应该是什么样」只存在于人的脑子里**
或一份讨论过但没落地的方案里，于是偏差只能靠人偶然发现。

实测案例（每条都真实发生过）：
  · 白名单 38 vs cloud.yaml 50 vs L1 主连 81 vs 融合信号 41 —— 四套品种口径并存，
    白名单表已落库但下游过滤从未实施，无人察觉；
  · portfolio_equity 建表后写入方从未实现（0 行），组合熔断恒放行；
  · data_selfcheck 双开关打架（switch=t 而 task.enabled=f），日检从未执行；
  · 周度作业 DB 写 `* * 6`（apscheduler 语义=周日），与代码 `day_of_week="sat"` 相反；
  · l0_raw.minute_bar 的 layer='index' 停更 6 个交易日，全套日检零提示。

机制
====
1. 每条**不变量**是一个可执行断言：expected（承诺）vs observed（实测）。
2. 违反时不是一律报红：若 `ops.change_log` 里存在状态为
   proposed/approved/in_progress/deferred 的台账项声明了该 key，
   则降级为 **WAIVED（已知缺口，附台账 ID）**——诚实但不刷屏。
3. 台账项一旦改成 implemented，豁免自动失效，不变量必须真通过。
   → 「欠债可以，但必须挂账；挂账不许假装已还」。
4. 只有 severity=block 且真实 FAIL 才让退出码非零（可接 cron 告警/部署门禁）。

用法
====
    python scripts/ops/guard_invariants.py                # 全部检查，人读表格
    python scripts/ops/guard_invariants.py --json          # 机器读
    python scripts/ops/guard_invariants.py --record        # 结果落库 ops.invariant_check
    python scripts/ops/guard_invariants.py --alert         # FAIL 时推送（带冷却）
    python scripts/ops/guard_invariants.py --only VAR-    # 只跑匹配前缀
    python scripts/ops/guard_invariants.py --no-waiver     # 验收模式：豁免失效

退出码：0 = 无 block 级 FAIL（WAIVED 视为通过但会列出）；1 = 有 block 级 FAIL；2 = 脚本自身异常。
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

# `__file__` 在「把本脚本经 stdin 送进容器做只读校验」时不存在；
# 这种情况下以当前工作目录（容器内 /app）为仓库根，避免 IndexError 直接崩掉。
_REPO_ROOT = (Path(__file__).resolve().parents[2] if "__file__" in globals()
             and "<stdin>" not in str(__file__) else Path.cwd())
sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import text  # noqa: E402

def _sh_day_utc_bounds(target):
    """上海自然日 D 映射为 UTC 半开区间 [D 00:00+08, (D+1) 00:00+08)。

    CL-20261225-14：在 l0_raw.minute_bar 上用
    ``(ts AT TIME ZONE 'Asia/Shanghai')::date = CAST(:target AS date)``
    包裹列会使索引与 TimescaleDB chunk 剪枝失效（实测 112.29 s/次，
    pg_stat_statements 第一）。改为 ``ts >= :lo AND ts < :hi`` 后 0.05 s
    （2080x），2026-12-24 影子对拍 (53,53)/missing=0 逐位一致。
    """
    from datetime import time as _dtime, timezone
    from zoneinfo import ZoneInfo
    d = (target if isinstance(target, date) and not isinstance(target, datetime)
         else date.fromisoformat(str(target)[:10]))
    sh0 = datetime.combine(d, _dtime.min, tzinfo=ZoneInfo("Asia/Shanghai"))
    return sh0.astimezone(timezone.utc), (sh0 + timedelta(days=1)).astimezone(timezone.utc)


from app.core.db import session_scope  # noqa: E402

# 未完成状态 = 允许豁免（欠债已挂账）
OPEN_STATUS = ("proposed", "approved", "in_progress", "deferred")
WHITELIST_SQL = """
    SELECT variety_code FROM l3_ref.tradable_variety
    WHERE effective_from <= CURRENT_DATE
      AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)
"""


@dataclass
class Result:
    key: str
    title: str
    severity: str
    ok: bool
    expected: str
    observed: str
    detail: str = ""
    status: str = "PASS"
    waiver_ref: str = ""


def _hkey(v):
    """把 SQL 参数值归一成可哈希形式（缓存键用）。

    断言里大量出现 ``= ANY(:syms)`` 这类 **list** 参数；直接塞进 dict key 会抛
    ``unhashable type: 'list'``。这不是理论问题：``L1-SESSION-GRID`` 因此整整一天
    报的是「查询失败 → 无法判定」，既不红也不绿，等于这条断言不存在。
    """
    if isinstance(v, (list, set, frozenset)):
        return tuple(sorted(_hkey(x) for x in v))
    if isinstance(v, dict):
        return tuple(sorted((k, _hkey(x)) for k, x in v.items()))
    return v


@dataclass
class Ctx:
    session: object
    whitelist: set[str] = field(default_factory=set)
    cfg_products: set[str] = field(default_factory=set)
    _cache: dict = field(default_factory=dict)

    def scalar(self, sql: str, **params):
        # 缓存键必须含参数：按 layer 循环查同一句 SQL 时，只按 SQL 文本做键
        # 会让三个 layer 全部命中第一次的结果（曾导致 index 断更被误判为 PASS）。
        # 参数里常见 ``ANY(:labs)`` 的 **list**，而 list 不可哈希 → 直接放进 key
        # 会抛 ``unhashable type: 'list'``（L1-SESSION-GRID 就这么「查询失败 →
        # 无法判定」了一整天，而不是红也不是绿）。统一归一成 tuple。
        key = (sql, tuple(sorted((k, _hkey(v)) for k, v in params.items())))
        if key not in self._cache:
            self._cache[key] = self.session.execute(text(sql), params).scalar()
        return self._cache[key]

    def rows(self, sql: str, **params):
        return self.session.execute(text(sql), params).fetchall()


# ---------------------------------------------------------------- 品种口径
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


# CL-20261111-11：2026-11-07 口径收窄后，**采集范围 ≠ 可交易范围**。
# cloud.yaml main_contracts（53）是有意大于 tradable_variety（38）的超集：
# 多采的这批只用于维持主连/指数连续性与持仓豁免，不进交易池。
# 原断言写的是「config ⊆ whitelist」，与它自己的标签「允许超集」相反，
# 于是每次运行都固定 FAIL 15 个品种（14 天 23 次，越界集合从未变化）——
# 把一条永久假红焊进守卫输出，等于训练运维忽略 FAIL，杀伤力比少一条断言更大。
# 真正该守的方向（白名单必须都被采集）已由 block 级 VAR-WHITELIST-IN-CONFIG 覆盖。
# 本条改为守「超集必须稳定」：只允许多采这批已登记品种，出现第一个未登记品种
# 立刻 FAIL——这才是原断言真正的安全意图（不许悄悄扩大采集范围）。
COLLECT_ONLY_VARIETIES = frozenset({
    "AG", "AL", "AU", "B", "CS", "CU", "J", "LC", "LH",
    "NI", "PB", "RU", "SC", "SN", "ZN",
})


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


# ---------------------------------------------------------------- 数据新鲜度
def _c_l0_layers_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """各 layer 是否与 L1 主连落在同一交易日（CL-20261109-03 改口径）。

    ★ 只用窗口查询 + 单列聚合：2026-11-07 21:58 一次
      `SELECT layer,max(ts),count(DISTINCT symbol) FROM l0_raw.minute_bar GROUP BY 1`
      （6145 万行全表聚合）曾把生产 PostgreSQL 打到 OOM 被内核 kill。

    原实现比较「落后小时数 > 36h」，会被休市期的零星桶骗到：2026-11-09 00:00
    `l1_mkt.bar_60m` 有 3 品种/125 手（正常时段 11 品种）的残留桶，把基准拽到
    周一凌晨，而 contract/index 正常停在周五夜盘 02:30 → 判 «落后 46h» 的假红。

    改为交易日口径：两侧时间戳先映射到所属交易日（夜盘 00:00-03:00 归前一交易日，
    周末/节假日归最近交易日），再看中间缺了几个交易日。同一交易日内不再按小时卡——
    36h 阈值本来就容忍盘中滞后，同一交易日最多跨 ~15h，不可能越线。
    盘中停采由 ops_monitor 的 market_age_h 负责，不在这里重复。
    """
    base = c.scalar("SELECT max(bucket) FROM l1_mkt.bar_60m WHERE symbol ~ '^[A-Za-z]+888$'")
    if base is None:
        return False, "L1 主连有数据", "max(bucket)=NULL", "L1 空表，无法建立新鲜度基准"

    days = [r[0] for r in c.rows(
        "SELECT DISTINCT trade_date FROM futures_rule "
        "WHERE trade_date <= CURRENT_DATE ORDER BY trade_date DESC LIMIT 120")]

    def _trade_day(ts):
        d = ts.date() if hasattr(ts, "date") else ts
        if hasattr(ts, "hour") and ts.hour < 3:      # 夜盘跨零点归前一自然日
            d = d - timedelta(days=1)
        prev = None
        for x in sorted(days):
            if x <= d:
                prev = x
            else:
                break
        return prev

    base_day = _trade_day(base) if days else None
    # CL-20261217-03：index 层按设计只在冷层窗口
    # （02:45-08:50 / 12:00-13:00 / 16:00-20:00）更新，白盘盘中停在昨夜 02:30，
    # 不能要求它与 L1 主连当日同步。用「最近一个已收盘交易日」作 index 的基准：
    # 白盘且基准就是今天时取上一交易日，其余取最新交易日。真断供（历史曾停 6 天）
    # 仍会因 own_day < 该基准被抓到；白盘 02:30（归前一自然日）落在基准上则放行。
    now_sh = c.scalar("SELECT now() AT TIME ZONE 'Asia/Shanghai'")
    today = now_sh.date() if now_sh is not None and hasattr(now_sh, "date") else date.today()
    intraday = hasattr(now_sh, "hour") and (now_sh.hour, now_sh.minute) < (15, 30)
    if days:
        if base_day == today and intraday and len(days) > 1:
            idx_target = days[1]
        else:
            idx_target = days[0]
    else:
        idx_target = None

    bad, seen = [], []
    for layer in ("continuous", "contract", "index"):
        mx = c.scalar(
            "SELECT max(ts) FROM l0_raw.minute_bar "
            "WHERE layer = :ly AND ts >= now() - interval '14 days'", ly=layer)
        if mx is None:
            bad.append(f"{layer}=窗口内无数据")
            seen.append(f"{layer}=none")
            continue
        if base_day is None:
            # 交易日真源不可用 → 退回旧的 36h 口径（宁可误报，不可漏报）
            lag = (base - mx).total_seconds() / 3600.0
            seen.append(f"{layer}={lag:.1f}h(降级)")
            if lag > 36.0:
                bad.append(f"{layer} 落后 {lag:.0f}h")
            continue
        own_day = _trade_day(mx)
        if own_day is None:
            bad.append(f"{layer} 最新 {mx} 早于交易日窗口")
            seen.append(f"{layer}=out-of-window")
            continue
        if layer == "index":
            # 冷层口径：只要 index 更新到「最近已收盘交易日」即算新鲜；
            # 白盘停在前一交易日夜盘（02:30 归前一日）属正常，不再按 L1 当日卡 gap。
            if idx_target is None:
                idx_ok = True  # 交易日真源不可用时不因 index 误报
            else:
                # days 为交易日降序（最新在前）：own 越新 index 越小。
                # own_day 不在 days（早于 120 日窗口）视为极旧 → 判 STALE。
                idx_idx = days.index(own_day) if own_day in days else 10**9
                tgt_idx = days.index(idx_target) if idx_target in days else -1
                idx_ok = tgt_idx >= 0 and idx_idx <= tgt_idx
            seen.append(f"index=own{own_day}/target{idx_target}("
                        f"{'ok' if idx_ok else 'STALE'})")
            if not idx_ok:
                bad.append(f"index 停在 {own_day}，未到最近已收盘交易日 {idx_target}（最新 {mx}）")
            continue
        gap = sum(1 for x in days if own_day < x <= base_day)
        seen.append(f"{layer}=gap{gap}d")
        if gap > 0:
            bad.append(f"{layer} 缺 {gap} 个交易日（最新 {mx} vs 基准 {base}）")
    return not bad, "continuous/contract 与 L1 同交易日；index 更新到最近已收盘交易日", "; ".join(seen), (
        "断层：" + "; ".join(bad) if bad else "")


def _c_l0_index_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """index 层「最近一个完整交易日」的活跃品种数不得腰斩（CL-20261110-01）。

    ``DATA-L0-LAYERS-FRESH`` 只看各 layer 的 ``max(ts)``：2026-11-09 有 8 个
    8888 品种跑到 23:00 就让整层 PASS，而同期另外 **45 个品种全天只有 1~2 根**
    （``extend_index_8888`` 接缝锚点死锁，见该脚本 ``_seam_anchor`` 文档）。
    这里补上「覆盖广度」维度：**口径内**（``l3_ref.v_tradable_scope`` 里的 38 个
    ``*8888``）品种在最近一个已收盘交易日必须各有 ≥ 30 根。

    为什么不用「全库活跃品种数 / 历史峰值」：峰值 78 里含 25 个早已停更在
    10-30 / 11-06 的口径外老品种（FB/WR/AD/BC…），它们不该被算进分母——
    修复后口径内 38/38 全齐，按全库比却只有 53/78=68%，会永远假红。
    只选「已收盘交易日」是为了不把盘中未走完的今天误判成断更。
    ⚠ 查询窗口化（14 天）+ 按 layer 与本地自然日过滤，禁止对
    ``l0_raw.minute_bar`` 全表 GROUP BY（2026-11-07 21:58 曾把生产 PG 打到 OOM）。
    """
    tdays = [r[0] for r in c.rows(
        "SELECT DISTINCT trade_date FROM futures_rule "
        "WHERE trade_date <= CURRENT_DATE ORDER BY trade_date DESC LIMIT 20")]
    now_sh = c.scalar("SELECT now() AT TIME ZONE 'Asia/Shanghai'")
    today = now_sh.date() if hasattr(now_sh, "date") else date.today()
    intraday = (now_sh.hour, now_sh.minute) < (15, 30)
    if tdays and tdays[0] == today and intraday and len(tdays) > 1:
        target = tdays[1]
    elif tdays:
        target = tdays[0]
    else:
        return False, "官方交易日历可用", "futures_rule 无交易日", "无法选定基准交易日"

    lo, hi = _sh_day_utc_bounds(target)
    row = c.rows("""
        WITH sc AS (
          SELECT symbol FROM l3_ref.v_tradable_scope WHERE symbol LIKE '%8888'
        ), per AS (
          SELECT b.symbol, count(*) AS n
          FROM l0_raw.minute_bar b JOIN sc USING (symbol)
          WHERE b.layer = 'index'
            AND b.ts >= :lo AND b.ts < :hi
          GROUP BY 1
        )
        SELECT (SELECT count(*) FROM sc),
               (SELECT count(*) FROM per WHERE n >= 30),
               (SELECT coalesce(array_agg(symbol ORDER BY symbol), ARRAY[]::text[])
                FROM sc WHERE symbol NOT IN (SELECT symbol FROM per WHERE n >= 30))
    """, lo=lo, hi=hi)
    scope_n, active_n, missing = (row[0] if row else (0, 0, []))
    missing = list(missing or [])
    ratio = active_n / scope_n if scope_n else 0.0
    ok = scope_n >= 20 and ratio >= 0.90
    # CL-20261209-05 静态接线：日合约数软门必须与权威活跃 universe 对齐，
    # 否则合约正常退市（SI 10~11→4）会被历史中位数误判成数据缺失 →
    # 指数层拒写 → 本断言覆盖塌陷。防未来重构把 active_n 兜底删掉。
    try:
        _src = (_REPO_ROOT / "scripts/ops/extend_index_8888.py").read_text(encoding="utf-8")
        _wired = ("l3_ref.contract_universe" in _src
                  and "not active_n or r.ncontract < active_n" in _src)
        if not _wired:
            ok = False
            missing = list(missing or []) + ["[接线]合约数门未对齐活跃universe"]
    except Exception as exc:  # noqa: BLE001
        ok = False
        missing = list(missing or []) + [f"[接线]静态核查异常 {type(exc).__name__}"]
    obs = (f"基准日 {target}: 口径内 8888 活跃 {active_n}/{scope_n}（{ratio:.0%}）"
           + (f"；缺席 {', '.join(missing[:12])}" if missing else ""))
    return ok, "口径内 8888 在最近完整交易日覆盖率 ≥ 90%", obs, (
        "" if ok else f"覆盖塌陷：{obs}；8888 是换月 ratio 门唯一输入，"
                      "断更会让换月检测静默停摆")


def _c_l0_index_hist_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """index 层近 6 个已收盘交易日不得留历史洞（CL-20261107-11）。

    ``DATA-L0-INDEX-COVERAGE`` 只盯「最近一个完整交易日」。2026-11-02 / 11-03
    因 contract 层残缺只合成出 25 / 65 个 8888 品种；洞一旦变成历史、基准日
    往后挪一天，就再没有任何断言看得见它 —— 换月 ratio 门在那两天静默关闭，
    实测漏检 7 个真实换月（EB/L/MA/PF/PP/PX/TA），直到本轮从 contract 层
    补数并窗口化重建指数后才重算出来。

    所以这里把窗口拉到最近 6 个**官方**已收盘交易日，逐日要求口径内覆盖率
    ≥ 90%。交易日真源 ``futures_rule``（禁止 weekday 猜测）；排除今天是为了
    不把盘中未走完的交易日误判成断更；查询固定 ``ts >= now() - 14 days``
    窗口化，不对 6000 万行基表做全表 GROUP BY。
    """
    days = [r[0] for r in c.rows(
        "SELECT DISTINCT trade_date FROM futures_rule "
        "WHERE trade_date < CURRENT_DATE ORDER BY trade_date DESC LIMIT 6")]
    if not days:
        return False, "官方交易日历可用", "futures_rule 无已收盘交易日", (
            "先跑 scripts/seed_futures_rule.py（禁止退回 weekday 猜测）")
    rows = c.rows("""
        WITH sc AS (
          SELECT symbol FROM l3_ref.v_tradable_scope WHERE symbol LIKE '%8888'
        ), per AS (
          SELECT (b.ts AT TIME ZONE 'Asia/Shanghai')::date AS d, b.symbol,
                 count(*) AS n
          FROM l0_raw.minute_bar b JOIN sc USING (symbol)
          WHERE b.layer = 'index' AND b.ts >= now() - interval '14 days'
          GROUP BY 1, 2
        )
        SELECT d, count(*) FILTER (WHERE n >= 30) AS active
        FROM per GROUP BY 1 ORDER BY 1
    """)
    have = {r[0]: int(r[1]) for r in rows}
    scope_n = int(c.scalar(
        "SELECT count(*) FROM l3_ref.v_tradable_scope "
        "WHERE symbol LIKE '%8888'") or 0)
    bad: list[str] = []
    seen: list[str] = []
    for d in days:
        a = have.get(d, 0)
        seen.append(f"{d:%m-%d} {a}/{scope_n}")
        if scope_n and a / scope_n < 0.90:
            bad.append(f"{d} {a}/{scope_n}")
    ok = scope_n >= 20 and not bad
    obs = f"近 {len(days)} 个已收盘交易日：" + " ".join(reversed(seen))
    return ok, "近 6 个已收盘交易日每日口径内 8888 覆盖率 ≥ 90%", obs, (
        "" if ok else f"历史指数洞：{', '.join(bad)}；8888 是换月 ratio 门唯一输入，"
                      "洞不会自愈，必须从 contract 层补数后窗口化重建")


def _c_index_8888_lag(c: Ctx) -> tuple[bool, str, str, str]:
    """口径内每个 8888 指数连不得落后其合约层超过 1 天（CL-20261216-11）。

    原阈值（CL-20261121-03）是 >2 交易日，实测太宽：冷层化后 8888 只在日盘
    窗口写，一旦接缝拒写/自锁，要落后满 2 天才红，期间换月 ratio 门已被污染。
    收紧到 >1 天（24h）：正常链路下白天最长落后 ~3.5h（12:00-13:00 冷层窗口
    不含午盘 13:00-15:00 段，下一窗口 16:00 补齐），隔夜由 02:45-08:50 窗口
    追平；24h 阈值留足余量，又能在停写次日日盘内报警。查询仍严格窗口化
    （30 天）+ 限定口径内符号，禁止对 l0_raw.minute_bar 全表 GROUP BY。
    """
    rows = c.rows("""
        WITH sc AS (
          SELECT symbol AS idx_sym, regexp_replace(symbol, '8888$', '') AS v
          FROM l3_ref.v_tradable_scope WHERE symbol LIKE '%8888'
        ), idx AS (
          SELECT b.symbol AS idx_sym2, max(b.ts) AS last_idx
          FROM l0_raw.minute_bar b
          WHERE b.layer = 'index' AND b.ts >= now() - interval '30 days'
            AND b.symbol IN (SELECT symbol FROM l3_ref.v_tradable_scope
                             WHERE symbol LIKE '%8888')
          GROUP BY 1
        ), ctr AS (
          SELECT c.variety_code AS v2, max(c.ts) AS last_ctr
          FROM l0_raw.minute_bar c
          WHERE c.layer = 'contract' AND c.ts >= now() - interval '30 days'
            AND c.variety_code IN (SELECT regexp_replace(symbol, '8888$', '')
                                   FROM l3_ref.v_tradable_scope
                                   WHERE symbol LIKE '%8888')
          GROUP BY 1
        )
        SELECT sc.idx_sym, i.last_idx, k.last_ctr,
               round((extract(epoch from (k.last_ctr - i.last_idx)) / 3600.0)::numeric, 2)
                   AS lag_hours
        FROM sc
        LEFT JOIN idx i ON i.idx_sym2 = sc.idx_sym
        LEFT JOIN ctr k ON k.v2 = sc.v
        WHERE i.last_idx IS NOT NULL AND k.last_ctr IS NOT NULL
          AND k.last_ctr - i.last_idx > interval '1 day'
        ORDER BY lag_hours DESC
    """)
    bad = list(rows or [])
    obs = (f"口径内 8888 落后合约层 >1 天(24h) 的 {len(bad)} 个"
           + (f"：{', '.join(f'{r[0]}({float(r[3]):.1f}h)' for r in bad[:12])}" if bad else ""))
    return not bad, "口径内 8888 指数连滞后合约层 ≤ 1 天（24h）", obs, (
        "" if not bad else f"8888 停写早期信号：{obs}；"
                           "换月日 seam_mismatch 拒写后自锁，须在污染 ratio 门前介入")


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


def _c_ba_orphan_guard_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261115-04：BA 孤儿清理必须真接在唯一的 BA 写入过程里。

    为什么查 DB 而不是查源码文件：``migrations/081`` 写了 ≠ 现网过程体已经
    换掉；065/066/063 三次「拿旧迁移当基线」事故都是**过程体被悄悄回退**，
    而仓库里的文件依然正确。``pg_get_functiondef`` 读的是此刻现网定义，
    是这类改动唯一可信的真源（skill 坑 #7「表建了没人读」的同型防护）。

    BAR-GRID-VALID 只在污染**已经发生之后**报警；本断言锁的是防复发能力
    是否真的在线，两者缺一不可。
    """
    label = "BA 孤儿清理真接在 sp_build_l2_back_adjusted（现网过程体）"
    try:
        ddl = c.scalar(
            "SELECT pg_get_functiondef("
            "'l2_adj.sp_build_l2_back_adjusted(text,text,boolean)'::regprocedure)"
        ) or ""
    except Exception as e:  # noqa: BLE001
        return False, label, f"过程定义读取失败 {type(e).__name__}", str(e)[:200]
    tokens = {
        "CL-20261115-04": "081 清理段标记",
        "NOT EXISTS (SELECT 1 FROM %s l": "精确匹配 L1 的 DELETE",
        "interval ''14 days''": "与 BAR-GRID-VALID 对齐的 14 天窗口",
        "v_purged": "清理计数（仅删到孤儿时才回落 meta）",
        "back_adjusted_meta m": "meta.max_bucket 自愈修正",
    }
    miss = [desc for tok, desc in tokens.items() if tok not in ddl]
    obs = (f"现网过程体 {len(ddl)} 字符，"
           f"{len(tokens) - len(miss)}/{len(tokens)} 接线标记命中")
    return (not miss), label, obs, (
        "" if not miss else
        "缺少：" + "、".join(miss)
        + " → migrations/081 未应用或过程体被旧基线覆盖（同 065/066/063 事故）；"
          "BA 孤儿会随每次 L1 purge 重新出现，BAR-GRID-VALID 只能事后报警")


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


def _c_data_anomaly_tickets_clean(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-05：数据质量工单积压受控、真异常不被历史噪音淹没。

    2026-12-16 实证：open/pending 21092 条（17105 条超 30 天），其中
    bar_* missing_bars 3987 条全为日检按自然日切分的夜盘假阳性（修复见
    data_selfcheck.check_missing）。判据（此刻判定）：
      · 超 30 天未处理 = 0（自动归档在跑）；
      · 近 7 天新增未处理 = 0（新异常必须有人看，不能埋在几千条里）；
      · 未处理总量 ≤ 500。
    """
    label = "数据质量工单积压受控（无超期未处理/近7天新增=0/在办≤500）"
    try:
        r = c.rows("""
            SELECT count(*) FILTER (WHERE status IN ('pending', 'open')),
                   count(*) FILTER (WHERE status IN ('pending', 'open')
                                      AND created_at < now() - interval '30 days'),
                   count(*) FILTER (WHERE status IN ('pending', 'open')
                                      AND created_at > now() - interval '7 days'),
                   count(*) FILTER (WHERE status IN ('pending', 'open')
                                      AND created_at > now() - interval '30 days')
            FROM public.anomaly_ticket
        """)
        active, stale30, fresh7, recent30 = (tuple(r[0]) if r else (0, 0, 0, 0))
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    bad: list[str] = []
    obs = (f"active={int(active)} stale30={int(stale30)} fresh7={int(fresh7)} "
           f"recent30={int(recent30)}")
    if int(stale30 or 0) > 0:
        bad.append(f"超30天未处理 {int(stale30)} 条（自动归档未运行）")
    if int(fresh7 or 0) > 0:
        bad.append(f"近7天新增未处理工单 {int(fresh7)} 条（需人工复核）")
    if int(active or 0) > 500:
        bad.append(f"未处理工单积压 {int(active)} > 500")
    return (not bad), label, obs, "；".join(bad)


def _c_equity_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """权益流必须够新、且**够长**——否则组合熔断是「开着但空转」。

    ★ 2026-11-09 加严（CL-20261107-07 / CL-20261107-20）
    ------------------------------------------------
    旧版只看「7 天内有没有更新」。但 `portfolio_brake.load_equity_curve` 要求
    至少 ``EQUITY_MIN_DAYS``（20）个交易日样本，否则返回 ``[]`` → 上层**恒等放行**：
    >15% 降半仓 / >25% 清仓两条规则形同不存在，而开关显示 `=t`。
    实测 2026-11-09：`portfolio_equity` 只有 **1 行，停在 2026-10-27**（13 天前），
    样本 1/20 → 熔断完全空转。这正是 position_sync 那次同型的「声明 vs 实际」背离。

    所以一条断言同时判两件事：新鲜度 + 样本量。细节里直接写明「熔断是否真的生效」，
    不让运维从「权益流不新鲜」自己推导出「风控没在跑」。
    """
    n = c.scalar("SELECT count(*) FROM portfolio_equity")
    if not n:
        return False, "portfolio_equity 有记录且 7 天内更新", "0 行", (
            "权益流为空 → 组合熔断恒放行（>15% 半仓 / >25% 清仓全部失效）。"
            "写入方：scripts/ops/upsert_equity.py")
    last = c.scalar("SELECT max(trade_date) FROM portfolio_equity")
    days = c.scalar("SELECT CURRENT_DATE - max(trade_date) FROM portfolio_equity")

    try:
        from app.risk.portfolio_brake import EQUITY_MIN_DAYS
        need = int(EQUITY_MIN_DAYS)
    except Exception:                                     # noqa: BLE001
        need = 20
    brake_on = bool(c.scalar(
        "SELECT enabled FROM cfg_feature_switch "
        "WHERE switch_key = 'portfolio_brake_enabled'"))

    fresh = days <= 7
    enough = int(n) >= need
    eff = ("生效" if (fresh and enough) else
           ("空转：样本 %d/%d" % (int(n), need) if not enough else "读过期曲线"))
    detail = []
    if not fresh:
        detail.append(f"权益流停更 {days} 天 → 熔断读的是过期曲线，回撤判断失真")
    if not enough:
        detail.append(
            f"样本 {int(n)}/{need} 个交易日 < 下限 → `load_equity_curve` 返回 [] → "
            f"熔断**恒等放行**（开关 {'=t 但不会触发任何降仓' if brake_on else '=f'}）")
    detail.append(f"熔断当前：{eff}；写入方 scripts/ops/upsert_equity.py")
    return fresh and enough, "portfolio_equity 新鲜且样本 ≥ 熔断下限", (
        f"{n} 行/{need} 天，最新 {last}（{days} 天前）"), "；".join(detail)


# ---------------------------------------------------------------- 交易日历
def _c_calendar_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """官方交易日历必须覆盖到「已有数据的最新日」。

    CL-20261107-18：``l3_ref.trade_calendar`` 是 R2 推断表，只有 ``exchange='INF'``
    且止于 2026-10-08；``extend_index_8888.py`` 却按六家真实交易所查它，导致
    「整天零合约行」的坏日门恒空、从上线起就是死代码。真源是 ``futures_rule``
    的 distinct trade_date（akshare futures_rule 播种）+
    ``cfg_calendar_seed_meta.seeded_through``，由 ``seed_futures_rule`` 每日 08:00 刷新。

    断言只看此刻：日历覆盖上界 vs **真实成交日**。基准取 ``daily_bar.max(trade_date)``
    而不是 ``l0_raw.minute_bar.max(ts)::date``——后者会被休市期的零星桶骗到：
    2026-11-09 00:00 有 3 品种/125 手的残留 tick，把「最新数据日」拽到周一凌晨，
    日历明明正确覆盖到 11-06，却被判「落后 3 天」（CL-20261109-03）。

    ★ 2026-11-12（CL-20261112-04 B-3）修正两个「看不见」的失效：
      ① **相对比较会一起瞎**：原判据只有 ``lag <= 0``。若 ``seed_futures_rule``
         与日线作业同时停摆，``futures_rule`` 和 ``daily_bar`` 会**同步落后**，
         lag 仍是 0，断言照样 PASS —— 日历断更恰恰发生在它最该报警的时候。
         现补绝对时间闸门：``cfg_calendar_seed_meta.updated_at`` 必须在近 30h 内
         （作业每日 08:00 跑，周末也跑，30h 留足余量）。实测 11-12 08:00:02 有值。
      ② **盘后时间耦合假红**：日线在当日收盘后即写入 T 日，而 akshare 有时
         08:00 只播种到 T-1；此时 lag=1，旧判据必 FAIL，次日 08:00 补播后
         又自动 PASS —— 同一天不同时刻结论不同，且 09:10 cron 永远落在「绿」的
         那一侧。现改为「播种新鲜」的前提下容忍落后 1 个数据日；播种一旦停跑，
         无论 lag 多少都 FAIL。既消假红，也不掩盖真断更。
    """
    seeded = c.scalar(
        "SELECT value FROM cfg_calendar_seed_meta WHERE key='seeded_through'")
    cal_max = c.scalar("SELECT max(trade_date) FROM futures_rule")
    data_day = c.scalar("SELECT max(trade_date) FROM daily_bar")
    degraded = False
    if data_day is None:
        # daily_bar 空表/迁移期 → 退回 L0，但只认窗口内、且映射回最近交易日
        degraded = True
        raw = c.scalar(
            "SELECT max(ts)::date FROM l0_raw.minute_bar "
            "WHERE layer='continuous' AND ts >= now() - interval '14 days'")
        if raw is not None and cal_max is not None:
            data_day = min(raw, cal_max)
        else:
            data_day = raw
    try:
        st = date.fromisoformat(str(seeded)[:10]) if seeded else None
    except ValueError:
        st = None
    # 播种新鲜度：用 DB 侧 now() 判，避开 Python/DB 时区不一致。
    # 旧表结构若无 updated_at 列则降级为「不校验」，但绝不静默放宽 lag 容差。
    try:
        seed_at = c.scalar(
            "SELECT updated_at FROM cfg_calendar_seed_meta WHERE key='seeded_through'")
        seed_fresh = bool(c.scalar(
            "SELECT updated_at >= now() - interval '30 hours' "
            "FROM cfg_calendar_seed_meta WHERE key='seeded_through'"))
    except Exception:  # noqa: BLE001 —— 表结构旧/不可读必须显式降级
        seed_at, seed_fresh = None, None
    if st is None or cal_max is None or data_day is None:
        return False, "官方日历覆盖到真实成交日且播种仍存活", (
            f"seeded={seeded} cal_max={cal_max} data_day={data_day}"), (
            "日历真源缺失 → extend_index_8888 的坏日门无法判定，"
            "先跑 scripts/seed_futures_rule.py")
    cover = max(st, cal_max)
    lag = (data_day - cover).days
    if seed_fresh is None:
        ok = lag <= 0          # 降级：保持旧严格判据
        gate = "seed_meta不可读(降级容差0)"
    else:
        ok = seed_fresh and lag <= 1
        gate = f"seed_fresh={seed_fresh} 容差1数据日"
    src = "l0(降级)" if degraded else "daily_bar"
    detail = ""
    if not ok:
        if seed_fresh is False:
            detail = ("日历播种已停跑（updated_at 超 30h）→ 相对比较会同步落后、"
                      "坏日门静默失效，先查 seed_futures_rule 作业")
        else:
            detail = (f"官方日历落后 {lag} 天且播种新鲜 → 上游 akshare 或日线作业异常，"
                      "指数扩展的坏日门可能失效（CL-20261107-18）")
    return ok, "官方日历覆盖到真实成交日且播种作业仍存活", (
        f"seeded={st} cal_max={cal_max} data_day={data_day}({src}) lag={lag}d "
        f"seed_at={seed_at} {gate}"), detail


# ---------------------------------------------------------------- 数据层缺陷修复 (CL-20261111-03)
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


def _c_index_8888_seam(c: Ctx) -> tuple[bool, str, str, str]:
    """8888 指数层(后复权)历史(local_csv)与增量(incr)接缝必须连续（CL-20261111-03 / P0-2）。

    8888 指数连是后复权连续合约：close = 主力价 − 累计换月偏移，老品种（JD 2013 上市、
    RU 1990s 等）累计偏移达数千点 → 当下价可为负（设计产物，非损坏）。唯一消费者是换月
    ratio 门（用价格变化量 idx_delta，不受绝对值符号影响）。真正的故障模式是
    extend_index_8888 的 seam delta 算错 → 增量段相对历史整体平移数千点 → 接缝处出现
    远超常态的单步跳变。本断言捕捉该跳变（阈值 2000 点，远高于这类品种的正常单步波动
    <500，不会误报）。

    ★ 2026-11-11 修正（CL-20261111-03）：原实现把「历史段末端 vs 增量段首端」的
      任意两点价差都当接缝跳变，会误伤「跨多日采集缺口后的真实行情变动」。实测 BC8888
      历史止于 2026-10-30、增量起于 2026-11-04（4.9 日缺口），价差 2630 点恰是 BC 主连
      同期真实跌幅（BC888 自 96690→94640，约 −2.1%；8888 含 carry 基线差约 580，远小于
      2000 阈值）。故改为**仅当两端时间相邻（缺口 ≤ 2 日）时**才判接缝跳变；多日缺口下
      的价差是真实行情，不是 seam delta 算错。BC8888 本身的真实缺陷是「增量段冻结于
      11-06 11:30（_extend_index_8888 因 contract 层缺 BC 主连参照而每 30 分钟 abort）」，
      属数据鲜度/断层类缺陷，由 CL-20261111-03 另立条目跟踪修复，不在本接缝断言口径内。
    """
    rows = c.rows("""
        WITH h AS (
          SELECT DISTINCT ON (symbol) symbol, close AS hc, ts AS hts
          FROM l0_raw.minute_bar
          WHERE layer='index' AND src='local_csv_synth_8888'
            AND ts >= now() - interval '400 days'
          ORDER BY symbol, ts DESC
        ), i AS (
          SELECT DISTINCT ON (symbol) symbol, close AS ic, ts AS its
          FROM l0_raw.minute_bar
          WHERE layer='index' AND src='incr_synth_8888'
            AND ts >= now() - interval '60 days'
          ORDER BY symbol, ts ASC
        )
        SELECT count(*) FROM h JOIN i USING (symbol)
        WHERE abs(h.hc - i.ic) > 2000
          -- 仅当历史段末端与增量段首端时间相邻时才判接缝跳变：
          -- 多日采集缺口下的价差是真实行情变动（如 BC8888 4.9 日缺口内跌 2630，
          -- 与主连 BC888 跌幅一致），不是 seam delta 算错。
          AND extract(epoch from (i.its - h.hts)) <= 2 * 86400
    """)
    n = int(rows[0][0]) if rows else 0
    ok = n == 0
    return (ok, "8888 指数层相邻接缝跳变 ≤ 2000 点",
            f"异常品种数 {n}",
            "" if ok else
            f"{n} 个 8888 品种相邻接缝跳变 >2000 点 → seam delta 疑似失效（P0-2）")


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


def _c_gap_backfill_ts_window(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261221-03：调度器内联主连缺口回补必须按 **bar 自身时间戳** 过交易时段门。

    事故形状：12-21（周一）00:00 akshare 在 contract 层写 48 根幽灵 bar；
    入口 `_continuous_gap_backfill_job` 的 `is_collection_window()` 只判「当前时刻」，
    内联 `_CONTINUOUS_GAP_SQL` 没有 bar 时间戳门，把幽灵 bar 传播到 888 continuous 层
    （2 根）与下游 7 张表。独立脚本 `backfill_continuous_gaps.py:115` 有门，内联没有。

    断言衡量「此刻」：①源码两处 SQL 必须共用同一个含 bar 时间戳判据的 clause；
    ②近 7 天 l0 全层不得有非交易时段 bar（含 contract 层，堵住源头）。
    """
    label = "主连缺口回补按 bar 时间戳过交易时段门（CL-20261221-03）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        sched = (root / "app" / "scheduler.py").read_text(
            encoding="utf-8", errors="ignore")
        tree = ast.parse(sched)

        # ① _GAP_TS_WINDOW_CLAUSE 必须存在且含 Asia/Shanghai 时段判据
        clause_src = ""
        for node in tree.body:
            tgt = None
            if isinstance(node, ast.Assign):
                tgt = next((t.id for t in node.targets if isinstance(t, ast.Name)), None)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                tgt = node.target.id
            if tgt == "_GAP_TS_WINDOW_CLAUSE" and isinstance(node.value, ast.Constant):
                clause_src = str(node.value.value)
        has_clause = ("Asia/Shanghai" in clause_src and "08:50" in clause_src
                      and "02:40" in clause_src and "15:20" in clause_src)
        obs.append(f"clause={'yes' if has_clause else 'NO'}")
        if not has_clause:
            bad.append("scheduler.py 缺 _GAP_TS_WINDOW_CLAUSE 或不含完整时段判据")

        # ② 两处 SQL 的赋值源码必须引用该 clause（f-string 的 JoinedStr）
        want_sql = ("_CONTINUOUS_GAP_DETECT_SQL", "_CONTINUOUS_GAP_SQL")
        found = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id in want_sql:
                        found.add(t.id)
                        seg = ast.get_source_segment(sched, node.value) or ""
                        if "_GAP_TS_WINDOW_CLAUSE" not in seg:
                            bad.append(f"{t.id} 未引用 _GAP_TS_WINDOW_CLAUSE（门被绕过）")
        for w in want_sql:
            if w not in found:
                bad.append(f"{w} 定义缺失或改名")
        obs.append("sql_gate=" + ",".join(
            f"{w}:{'yes' if w in found else 'NO'}" for w in want_sql))

        # ③ 数据侧：近 7 天 l0 全层（含 contract）无非交易时段 bar
        n = int(c.scalar("""
            SELECT count(*) FROM (
              SELECT ts AT TIME ZONE 'Asia/Shanghai' AS lts
              FROM l0_raw.minute_bar
              WHERE ts >= now() - interval '7 days'
            ) b
            WHERE extract(dow FROM lts) = 0
               OR (extract(dow FROM lts) = 1 AND lts::time < TIME '08:50')
               OR (lts::time > TIME '02:40' AND lts::time < TIME '08:50')
               OR (lts::time > TIME '15:20' AND lts::time < TIME '20:50')
        """) or 0)
        obs.append(f"offhours_all_layers={n}")
        if n:
            bad.append(f"近7天 l0 全层仍有 {n} 根非交易时段 bar（幽灵 bar 未清）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261221-03")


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


def _resolve_repo_path(root: Path, s: str) -> Path:
    """把字典里的 target 片段转成仓库内路径。

    字典里的历史写法混了三种前缀：容器内 ``/app/...``、宿主绝对
    ``/Docker/qhyc/...``、以及仓内相对路径。三者都映射到同一个仓根，
    否则守卫在容器里跑会把宿主路径判成"文件不存在"。
    """
    for prefix in ("/Docker/qhyc/", "/app/"):
        if s.startswith(prefix):
            return root / s[len(prefix):]
    p = Path(s)
    return p if p.is_absolute() else root / s


def _c_s2_manual_isolated(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-07：人工账本与SIM/券商物理隔离，不能借用人自动下单表。"""
    import ast as _ast
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    api = _5m_src("app", "api", "routers", "manual_signals.py")
    sql = ""
    try:
        tree = _ast.parse(src)
        sql = "\n".join(n.value for n in _ast.walk(tree)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str))
    except SyntaxError:
        pass
    checks = {
        "manual_schema_writes": "INSERT INTO manual_trading.signal" in sql
                                and "INSERT INTO manual_trading.position" in sql,
        "no_sim_order_write": "INSERT INTO execution_order" not in sql
                              and "INSERT INTO execution_position" not in sql
                              and "INSERT INTO five_min_exit_plan" not in sql,
        "no_sim_api_call": "submit_sim_order" not in src and "place_order(" not in src,
        "no_s2_preset_mutation": "S2_PRESET.update" not in src and "S2_PRESET[" not in src,
        "shared_evx_primitive": "update_evx_stop" in src and "decide_evx" in src,
        "records_isolated": "INSERT INTO manual_trading.execution_report" in sql,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2人工信号与SIM订单/券商物理隔离", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("隔离漂移：" + ",".join(bad) if bad else "")


def _c_s2_manual_push_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-07：扫描→账本→PushPlus→持仓提醒真实接线，默认关闭。"""
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    sched = _5m_src("app", "scheduler.py")
    jobs = _5m_src("app", "scheduler_jobs.py")
    checks = {
        # CL-20261214-04：末根bar宽限窗内 scan_cfg 由 MANUAL_CFG 派生（仅放宽
        # session 上界过 15:00 门）。守卫同时接受原始形态与派生形态，但必须
        # 钉住「MANUAL_CFG 是源头 + 派生处只放宽 session」，防止扫码被架空。
        "scan_real": "scan_once(session, S2_SYMBOLS" in src
                     and ("cfg=MANUAL_CFG" in src
                          or ("cfg=scan_cfg" in src
                              and "scan_cfg = MANUAL_CFG if" in src
                              and '"session": (9, 16)' in src)),
        "create_real": "create_from_intents(session, intents" in src,
        # CL-20261206-13：retries=0 避免锁内重试放大阻塞；失败由下轮扫描在有效期内重试。
        "pushplus_real": "send_pushplus(title, body, retries=0)" in src and "禁止进入通用spool" in src,
        "expiry_real": "expire_stale(session, now=n)" in src,
        "exit_real": "monitor_positions(session, now=n)" in src and "push_exit_alerts(session, alerts" in src,
        "enable_requires_url": "if enabled and not valid_base_url(base)" in src,
        "tick_fn": "def _s2_manual_tick_job(" in sched and "manual.scan_and_notify" in sched,
        "plan_review": "manual.build_plan" in sched and "manual.build_review" in sched,
        "registry": all(f'JobSpec("s2_manual_{x}"' in jobs for x in ("tick", "plan", "review")),
        "registered": all(f'id="s2_manual_{x}"' in sched for x in ("tick", "plan", "review")),
    }
    try:
        rows = c.rows("SELECT to_regclass('manual_trading.setting') IS NOT NULL")
        checks["schema_db"] = bool(rows and rows[0][0])
        st = c.rows("SELECT enabled, public_base_url FROM manual_trading.setting WHERE id=true")
        checks["setting_db"] = bool(st)
        if st:
            checks["default_off_without_url"] = bool(st[0][0]) == bool(st[0][1]) or not bool(st[0][0])
        tasks = c.rows("SELECT task_id, enabled FROM ops.scheduled_task "
                       "WHERE task_id IN ('s2_manual_tick','s2_manual_plan','s2_manual_review')")
        checks["task_dict"] = len(tasks) == 3
        # CL-20261206-09：关闭态允许预配置 HTTPS 回执地址（隧道自动同步），
        # 但任何非空地址必须是 HTTPS；启用态必须有 HTTPS 地址。
        url = str(st[0][1] or "") if st else ""
        enabled = bool(st[0][0]) if st else False
        checks["url_https_gate"] = bool(st) and (url == "" or url.startswith("https://")) \
            and (not enabled or url.startswith("https://"))
    except Exception as exc:  # noqa: BLE001
        checks["schema_db"] = checks["setting_db"] = checks["task_dict"] = False
        checks["default_off_without_url"] = checks["url_https_gate"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2人工扫描/PushPlus/离场提醒真实接线且默认关闭", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_s2_manual_reply_safe(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-07：一次性回执不可枚举/重放，设置与记录上传必须鉴权。"""
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    api = _5m_src("app", "api", "routers", "manual_signals.py")
    agg = _5m_src("app", "api", "__init__.py")
    checks = {
        "entropy": "secrets.token_urlsafe(32)" in src,
        "hash_only": "hashlib.sha256" in src and "reply_token_hash" in src,
        "expiry": "reply_expires_at" in src and "cst_now(out[\"reply_expires_at\"]) < n" in src,
        "consume_once": "reply_token_hash=NULL" in src and "WHERE id=:i AND status='PUSHED'" in src,
        "unknown_exposure_blocked": "'PENDING','PUSHED','PLACED'" in src,
        # CL-20261206-12：同bar多信号择一（不能靠唯一索引兜底）；
        # EXIT_PENDING持仓须能上传CLOSE记录修正真实成本。
        "multi_signal_pick_one": "_event(session, int(sid), \"CREATED\"" in src
                                  and "break" in src[src.find("def create_from_intents"):src.find("def _has_active")],
        "close_after_exit": "pos[\"status\"] not in (\"OPEN\", \"EXIT_PENDING\")" in src,
        "public_no_api_key": "include_router(manual_signals.public_router" in agg
                             and "manual_signals.public_router, prefix=\"\", tags=[\"manual-reply\"])" in agg,
        "protected_commands": "@router.post(\"/manual/commands\", dependencies=_auth)" in api,
        "protected_records": "@router.post(\"/manual/records\", dependencies=_auth)" in api,
        "protected_upload": "@router.post(\"/manual/records/upload\", dependencies=_auth)" in api,
        "protected_setting": "@router.patch(\"/manual/setting\", dependencies=_auth)" in api,
        "html_escaped": "html.escape(row['symbol'])" in src and "html.escape(token)" in src,
        "no_get_write": "@public_router.post(\"/manual/reply/{token}\"" in api,
        "upload_bounded": "5 * 1024 * 1024" in api and "uuid.uuid4().hex" in api,
        # CL-20261206-13：三项审查修复——费用手数、孤儿附件、锁内推送不重试。
        "close_fee_times_lots": 'float(sig["fee_open"]) * lots' in src,
        "orphan_upload_cleaned": 'recorded_path = result.get("attachment_path")' in api
                                 and "target.unlink(missing_ok=True)" in api,
        "push_no_lock_retry": "send_pushplus(title, body, retries=0)" in src,
    }
    try:
        cols = c.rows("SELECT column_name FROM information_schema.columns "
                      "WHERE table_schema='manual_trading' AND table_name='signal'")
        names = {r[0] for r in cols}
        checks["no_plaintext_token_column"] = "reply_token_hash" in names and "reply_token" not in names
    except Exception:  # noqa: BLE001
        checks["no_plaintext_token_column"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2人工回执一次性/限时/哈希存储且管理入口鉴权", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("回执安全漂移：" + ",".join(bad) if bad else "")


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


def _c_s2_manual_reply_reachable(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-04：S2人工回执域名可达性加固真实接线且当前可达。

    实证：enabled=t 以来 5 条信号全 EXPIRED/NOT_SEEN；trycloudflare 临时域名
    漂移 + 隧道重启窗口会推送点不开的回执链接。加固三件套：
      A. 同步脚本写库前 curl /health=200 探测 + 漂移 PushPlus 告警；
      B. push_pending 生产路径（send 未注入）锁外探测回执域名可达后才推送；
      C. 当前 setting 里的回执域名此刻真实可达（/health=200）。
    网络探测不可达一律 FAIL（fail-closed），确保推出去的链接能点开。
    """
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    sync = (_REPO_ROOT / "scripts" / "ops" / "manual_tunnel_url_sync.sh").read_text(
        encoding="utf-8", errors="replace")
    checks = {
        # A. 同步脚本：写库前 curl 探测 + 漂移告警
        "sync_health_probe": "curl -sS -o /dev/null -w '%{http_code}'" in sync
                             and '"${url}/health"' in sync,
        "sync_drift_alert": "S2回执域名已变更" in sync and "send_pushplus" in sync,
        # B. push_pending：探测函数存在 + 生产路径调用 + 探测在锁外
        "probe_fn": "def reply_url_reachable(" in src and '"/health"' in src,
        "push_probe_wired": "send=None, probe=None" in src
                            and "(probe or reply_url_reachable)(base)" in src,
        "probe_outside_lock": src.find("cfg_probe = _setting(session)") < src.find(
            "with serialized(session):", src.find("def push_pending")),
    }
    # C. 当前回执域名实测可达（仅在 enabled 且 URL 合法时要求；关闭态不强求）
    import urllib.request
    base = ""
    enabled = False
    try:
        rows = c.rows("SELECT enabled, public_base_url FROM manual_trading.setting WHERE id=true")
        if rows:
            enabled = bool(rows[0][0])
            base = str(rows[0][1] or "")
    except Exception:  # noqa: BLE001
        pass
    if enabled and base.startswith("https://"):
        try:
            # CL-20261213-06: CF 拦截 urllib 默认 UA（403），必须用浏览器 UA。
            req = urllib.request.Request(
                base.rstrip("/") + "/health",
                headers={"User-Agent": "Mozilla/5.0 (compatible; QHYC-HealthProbe/1.0)"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                checks["live_reachable"] = int(getattr(resp, "status", 0)) == 200
        except Exception:  # noqa: BLE001
            checks["live_reachable"] = False
        # 生产探测函数同样必须带 UA，否则信号被误判不可达而拒推（防回归）。
        checks["prod_probe_ua"] = "urllib.request.Request(" in src and "User-Agent" in src
    else:
        checks["live_reachable"] = True  # 关闭态不要求公网可达
        checks["prod_probe_ua"] = "urllib.request.Request(" in src and "User-Agent" in src
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "S2人工回执域名可达性加固接线且当前可达", obs, \
        ("回执可达性漂移：" + ",".join(bad) if bad else f"base={base}")


def _c_s2_manual_fixed_domain(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-06：S2回执固定域名钉住——防止被同步脚本回写临时域名。

    实证：2026-12-13 用户提供固定域名 qh6688.ccwu.cc + Named Tunnel Token，
    回执域名从 trycloudflare 临时域名切换为固定域名。旧同步脚本每分钟从隧道
    日志抓 trycloudflare 域名写库，会把固定域名覆盖掉，必须改造为只读探测。
    断言三件事：
      A. setting.public_base_url 是钉住的固定域名（非 trycloudflare）；
      B. 同步脚本不再从隧道日志抓取/覆盖 DB（无 docker logs grep / UPDATE）；
      C. 同步脚本保留 /health 可达探测（fail-closed 告警链仍在）。
    """
    EXPECTED = "https://qh6688.ccwu.cc"
    sync = (_REPO_ROOT / "scripts" / "ops" / "manual_tunnel_url_sync.sh").read_text(
        encoding="utf-8", errors="replace")
    checks = {
        # A. DB 钉住固定域名
        "base_pinned": False,
        "not_ephemeral": False,
        # B. 同步脚本不再抓日志、不再写库覆盖
        "no_log_scrape": "docker logs" not in sync and "grep -oE" not in sync,
        "no_db_overwrite": "UPDATE manual_trading.setting" not in sync,
        # C. 保留 /health 探测
        "health_probe": "curl -sS -o /dev/null -w '%{http_code}'" in sync
                        and '"${url}/health"' in sync,
        # D. CL-20261214-07: 探测须有瞬态容错（连续失败才告警），防误报回归。
        #    实证: 单次 502/000（API 重启/网络抖动）曾误报域名不可达。
        "transient_retry": "PROBE_MAX=" in sync and "for ((i=1; i<=PROBE_MAX" in sync
                           and "after ${PROBE_MAX} tries" in sync,
    }
    base = ""
    enabled = False
    try:
        rows = c.rows("SELECT enabled, public_base_url FROM manual_trading.setting WHERE id=true")
        if rows:
            enabled = bool(rows[0][0])
            base = str(rows[0][1] or "").rstrip("/")
            checks["base_pinned"] = base == EXPECTED
            checks["not_ephemeral"] = "trycloudflare.com" not in base
    except Exception:  # noqa: BLE001
        pass
    # 关闭态不强制钉域名（避免历史脏 setting 误伤）；当前生产 enabled=t。
    if not enabled:
        checks["base_pinned"] = True
        checks["not_ephemeral"] = True
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "S2回执固定域名钉住且同步脚本不覆盖", obs, \
        ("固定域名漂移：" + ",".join(bad) if bad else f"base={base}")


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


def _c_s2_report_price_guard(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-09：上报价偏离校验接线（0.5R 拒绝 + 1% 告警，用户拍板口径）。

    静态断言 manual.py record_execution 内含三件：
      A. reject_limit = 0.5 * r_unit（拒绝线按 0.5R，非 ATR/百分比）；
      B. warn_limit = 0.01 * entry_px（告警线 = 信号价 1%）；
      C. 拒绝抛 ValueError（硬失败）、告警写 PRICE_DEVIATION_WARN 事件（留痕）。
    口径理由：ATR≈价格0.17%，0.5ATR≈0.08% 会比 1% 更早拒绝，告警级失效；
    r_unit 是 8.75~175×ATR 的风险距离，0.5R 才能让 1%→0.5R 形成真分级。
    """
    label = "上报价偏离校验接线完整（0.5R拒绝+1%告警）"
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        # 只取 record_execution 段，防止别处同名字符串误判
        start = src.find("def record_execution(")
        seg = src[start:src.find("\ndef ", start + 10)] if start >= 0 else ""
        checks = {
            "reject_0p5r": "reject_limit = 0.5 * r_unit" in seg,
            "warn_1pct": "warn_limit = 0.01 * entry_px" in seg,
            "reject_raises": "if deviation > reject_limit:" in seg
                             and "raise ValueError(" in seg,
            "warn_logged": "PRICE_DEVIATION_WARN" in seg,
        }
        bad = [k for k, v in checks.items() if not v]
        obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
        return (not bad), label, obs, \
            ("上报价校验缺：" + ",".join(bad) if bad else "0.5R拒绝/1%告警已接线")
    except Exception as exc:  # noqa: BLE001
        return False, label, "读取失败", f"{type(exc).__name__}: {str(exc)[:150]}"


def _c_s2_flat_start(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-09：明早按空仓开始——历史 SIM 幽灵 plan 必须清场。

    实证 2026-12-13：9 个 S2 SIM plan 仍 OPEN（12-07~12-11，FG/OI/I/EB/SS/SM/RM/M/SF），
    对应 execution_order FILLED 但无真实成交（全 channel=SIM）。用户拍板历史信号不再推送、
    明早按空仓开始。断言此刻：five_min_exit_plan 无 OPEN/EXIT_PENDING 的 S2 计划，
    且 manual_trading.position 无在场人工持仓（本就为空）。窗口=当前态，不靠时间衰减。
    """
    label = "空仓重启：无在场SIM plan与人工持仓"
    try:
        plans = c.rows("""
            SELECT count(*) FROM five_min_exit_plan
            WHERE status IN ('OPEN','EXIT_PENDING')
        """)
        positions = c.rows("""
            SELECT count(*) FROM manual_trading.position
            WHERE status IN ('OPEN','EXIT_PENDING')
        """)
        n_plan = int(plans[0][0]) if plans else -1
        n_pos = int(positions[0][0]) if positions else -1
        ok = n_plan == 0 and n_pos == 0
        obs = f"open_plan={n_plan}/open_pos={n_pos}"
        detail = "空仓确认" if ok else (
            f"仍有 {n_plan} 个在场SIM plan、{n_pos} 个在场人工持仓（应清场）")
        return ok, label, obs, detail
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"


def _c_s2_boundary_bar_window(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-04：时段末根bar的信号不得被静默丢弃。

    实证 2026-12-14：修复前 signal_window(10:10,10:15)/(11:25,11:30)/(14:55,15:00)
    全为 False——active_session(now) 在时段上界已 false，末根bar永久丢弃且无事件留痕。
    l0_raw.minute_bar 这三根各 600+ 条证实为真实完整bar；13:25 仅 22 条属午休零星数据。
    运行时实测 + 静态接线双断言，防「函数改了但没接到扫描路径」或后续漂移。
    """
    label = "S2时段末根bar信号窗口（3末根放行+午休反例+三道门接线）"
    checks: dict[str, bool] = {}
    try:
        from app.strategies.five_min.manual import (
            CST as _CST, session_scan_ok as _gate, signal_window as _win)

        def _d(h: int, m: int):
            return datetime(2026, 12, 14, h, m, tzinfo=_CST)

        for name, bar, now, expect in (
            ("bar1010", _d(10, 10), _d(10, 15), True),
            ("bar1125", _d(11, 25), _d(11, 30), True),
            ("bar1455", _d(14, 55), _d(15, 0), True),
            ("noon1325", _d(13, 25), _d(13, 30), False),
            ("late1010", _d(10, 10), _d(10, 20), False),
        ):
            try:
                checks[name] = (_win(bar, now) == expect)
            except Exception:  # noqa: BLE001
                checks[name] = False
        for hm, expect in (("1015", True), ("1130", True), ("1500", True), ("1325", False)):
            try:
                checks["gate" + hm] = (_gate(_d(int(hm[:2]), int(hm[2:]))) == expect)
            except Exception:  # noqa: BLE001
                checks["gate" + hm] = False
    except Exception:  # noqa: BLE001
        checks["import"] = False
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        sw = src.find("def signal_window(")
        sw_seg = src[sw:src.find("\ndef ", sw + 10)] if sw >= 0 else ""
        sn = src.find("def scan_and_notify(")
        sn_seg = src[sn:src.find("\ndef ", sn + 10)] if sn >= 0 else ""
        checks["bar_session"] = "active_session(b)" in sw_seg
        checks["scan_gate"] = "if not session_scan_ok(n):" in sn_seg
        checks["scan_cfg"] = '"session": (9, 16)' in sn_seg
    except Exception:  # noqa: BLE001
        checks["src"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return (not bad), label, obs, (
        "末根窗口缺：" + ",".join(bad) if bad
        else "3末根放行/午休与超时效拒绝/三道门接线完整")


def _c_s2_placed_no_deadlock(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-08：PLACED 回执状态不得永久占用唯一额度（死锁）。

    实证（第六轮盲区深扫）：用户回执 PLACED 后 reply() 清空 reply_token_hash，
    _proxy_position 对 PLACED 不建 position，expire_stale 不清理 PLACED，
    _has_active 把 PLACED 算在场 → 整轮跳过全部 38 品种且无告警。
    修复为 A+B：PLACED 按 reply_at 独立超时强制释放 + 保留 token 支持二次回执撤单。
    """
    label = "S2 PLACED回执无死锁（超时释放+二次回执接线）"
    checks: dict[str, bool] = {}
    try:
        # 数据断言：不存在「已超时但仍是 PLACED」的信号（死锁的直接证据）
        stuck = int(c.scalar("""
            SELECT count(*) FROM manual_trading.signal
             WHERE status='PLACED' AND reply_at IS NOT NULL
               AND reply_at < now() - interval '70 minutes'
        """) or 0)
        checks["no_stuck_placed"] = (stuck == 0)
        # 数据断言：PLACED 信号必须带 token 与有效回执窗口（否则二次回执不可达）
        no_token = int(c.scalar("""
            SELECT count(*) FROM manual_trading.signal
             WHERE status='PLACED' AND reply_token_hash IS NULL
               AND reply_at >= now() - interval '70 minutes'
        """) or 0)
        checks["placed_token_kept"] = (no_token == 0)
    except Exception:  # noqa: BLE001
        checks["data"] = False
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        ex = src.find("def expire_stale(")
        ex_seg = src[ex:src.find("\ndef ", ex + 10)] if ex >= 0 else ""
        rp = src.find("def reply(")
        rp_seg = src[rp:src.find("\ndef ", rp + 10)] if rp >= 0 else ""
        checks["hold_const"] = "PLACED_HOLD_MINUTES = 60" in src
        checks["expire_placed"] = "status='PLACED'" in ex_seg and "reply_at <= :cutoff" in ex_seg
        checks["expire_event"] = "PLACED_TIMEOUT" in ex_seg
        checks["reply_where"] = "status IN ('PUSHED','PLACED')" in rp_seg
        checks["reply_token_keep"] = "reply_expires_at=:e" in rp_seg and "was_placed" in rp_seg
    except Exception:  # noqa: BLE001
        checks["src"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return (not bad), label, obs, (
        "PLACED死锁防护缺：" + ",".join(bad) if bad
        else "无超时未清PLACED/token保留/超时释放与二次回执接线完整")


def _c_s2_manual_validity_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-10：validity_minutes 必须钉住「bar 起点起算」语义。

    第七轮盲区深扫实测：5 条历史信号全部 bar_ts+10min 过期、bar_ts+5min
    落库，用户实际回执窗口只有 5 分钟。系统行为正确，但配置名/文档会误导。
    方案①保持行为不变，仅补 DB 字段注释、代码注释/文案与机器守卫：
      · expires_at - bar_ts = validity_minutes × 1min（不是 now + validity）
      · created_at - bar_ts ≈ 5min（整桶收盘落库）
    任何一侧漂移都必须 block，防止「正名」被后续改回歧义口径。
    """
    label = "S2人工信号有效期口径（bar起点起算，用户窗口=配置-5min）"
    checks: dict[str, bool] = {}
    obs_sig = "无信号(静态已钉)"
    try:
        comment = str(c.scalar("""
            SELECT coalesce(col_description(
                'manual_trading.setting'::regclass,
                (SELECT attnum FROM pg_attribute
                  WHERE attrelid='manual_trading.setting'::regclass
                    AND attname='validity_minutes')), '')
        """) or "")
        checks["db_comment_bar_origin"] = "bar起点起算" in comment
        checks["db_comment_user_window"] = "用户实际回执窗口" in comment
    except Exception:  # noqa: BLE001
        checks["db"] = False
    try:
        rows = c.rows("""
            SELECT s.bar_ts, s.created_at, s.expires_at, t.validity_minutes
              FROM manual_trading.signal s
              CROSS JOIN manual_trading.setting t
             WHERE t.id = true
             ORDER BY s.created_at DESC
             LIMIT 1
        """)
        if rows:
            bar, created, expires, vm = rows[0]
            exp_min = (expires - bar).total_seconds() / 60.0
            lag_sec = (created - bar).total_seconds()
            checks["exp_bar_origin"] = abs(exp_min - float(vm)) < 0.01
            checks["create_bar_close"] = 299 <= lag_sec <= 310
            obs_sig = f"v={vm},exp-bar={exp_min:.2f}m,create-bar={lag_sec:.2f}s"
    except Exception:  # noqa: BLE001
        checks["runtime"] = False
        obs_sig = "query-error"
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        sw = src.find("def signal_window(")
        sw_seg = src[sw:src.find("\ndef ", sw + 10)] if sw >= 0 else ""
        checks["src_bar_origin"] = (
            "从 bar 起点起算" in src and "用户实际回执窗口 = validity_minutes - 5 分钟" in src)
        checks["src_expires"] = (
            'expires = bar + timedelta(minutes=int(cfg["validity_minutes"]))' in src)
        checks["src_window"] = "n < b + timedelta(minutes=validity_minutes)" in sw_seg
        checks["src_plan_text"] = (
            "信号自bar起点起10分钟有效（用户回执窗口约5分钟）" in src)
    except Exception:  # noqa: BLE001
        checks["src"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f"|{obs_sig}"
    return (not bad), label, obs, (
        "有效期口径缺：" + ",".join(bad) if bad
        else "字段注释/代码文案/bar起算过期/收盘落库四项口径一致")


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


# ---------------------------------------------------------------- 运行态一致性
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


def _fire_weekdays(trigger, n: int = 14) -> set[int]:
    """用真实 next_fire_time 反推触发星期集合（0=周一…6=周日）。

    不看 cron 字符串、不看日志里硬编码的 "sat" 字样 —— 那是
    CL-20261107 周度作业事故和 CL-20261109-21 inventory 停更的共同盲点。
    """
    from datetime import datetime, timedelta  # noqa: PLC0415
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    tz = ZoneInfo("Asia/Shanghai")
    cur = datetime.now(tz).replace(second=0, microsecond=0)
    out: set[int] = set()
    for _ in range(n):
        # now 必须随上次触发推进；若每次传 cur+20 天，20 天窗口内第一次触发
        # 恒落在同一个星期，集合只有 1 个元素 → 断言失去判别力（实测踩过）。
        nxt = trigger.get_next_fire_time(None, cur)
        if nxt is None:
            break
        out.add(nxt.weekday())
        cur = nxt + timedelta(minutes=1)
    return out


#: 每个带星期位的 apscheduler 作业，代码侧声明的**意图**（APScheduler 名称语义）。
#: 真源：cloud.yaml inventory.run_day="mon-fri"、app/pipeline/config.py check_day="mon"、
#: app/scheduler.py 三个 weekly 的 day_of_week="sat"。DB 的 5 段 cron 由
#: scheduler_resync 覆盖代码注册，故必须校验两者真实触发星期一致。
EXPECTED_CRON_DOW: dict[str, str] = {
    "inventory_weekly": "mon-fri",
    "pipeline_check": "mon",
    "lstm_weekly_retrain": "sat",
    "transmission_weekly_recalc": "sat",
    "backtest_weekly": "sat",
    # CL-20261129-16：S2 两段固定时点推送（工作日）。注意 DB 必须写 0-4：
    # CronTrigger.from_crontab 的 0=周一…6=周日，1-5 是**周二~周六**，
    # 写成 1-5 会让周一整天不推（2026-11-29 首次落地即踩，由本守卫拦下）。
    "five_min_s2_brief": "mon-fri",
    "five_min_s2_eod": "mon-fri",
    # CL-20261206-07：人工盘前计划与收盘复盘均为工作日；DB必须写0-4。
    "s2_manual_plan": "mon-fri",
    "s2_manual_review": "mon-fri",
}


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


def _load_script_module(name: str, relpath: str):
    """从仓库路径加载脚本模块（守卫运行时 scripts/ 未必在 sys.path）。"""
    import importlib.util  # noqa: PLC0415
    import sys  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    root = Path(__file__).resolve().parents[2]
    for p in (str(root), str(root / "scripts")):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location(name, root / relpath)
    mod = importlib.util.module_from_spec(spec)
    # 动态加载模块需注册进 sys.modules，否则 Python 3.13 的 dataclasses
    # 解析 string annotation 时查不到 cls.__module__，@dataclass 会抛异常。
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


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


def _is_mpr_delivery_exit(symbol: str, trade_date: date, sl: int,
                          prev_sl: int, future_max: int | None) -> bool:
    """判定逐合约持仓腰斩是否为「临近交割的自然退场」（CL-20261122-04）。

    必须同时满足三条，缺一不可：
      1. 只豁免腰斩（sl < prev_sl），暴涨方向绝不豁免；
      2. 合约代码末 4 位为合法 YYMM，交割月距交易日 <= 1 个自然月
         （LL2612 在 11 月腰斩 → 交割月 12 月，满足；P2705 距 6 个月，不满足）；
      3. 腰斩后不反弹：后续最大持仓 <= 腰斩值 × 1.5，无后续数据视为已退场。

    第 3 条是区分「真实退场」与「采集残缺」的关键：11-06 P2705 坏值
    220849→11955 会在次日弹回 20 万级，而 L2612/M2612 退场后一路递减
    或直接消失，永不反弹。
    """
    if sl >= prev_sl:
        return False
    m = re.search(r"(\d{2})(\d{2})$", symbol)
    if not m:
        return False
    yy, mm = int(m.group(1)), int(m.group(2))
    if not 1 <= mm <= 12:
        return False
    delivery_idx = (2000 + yy) * 12 + mm
    trade_idx = trade_date.year * 12 + trade_date.month
    if delivery_idx > trade_idx + 1:
        return False
    if future_max is not None and float(future_max) > float(sl) * 1.5:
        return False
    return True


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


# ---------------------------------------------------------------- 告警口径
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


# ------------------------------------------------------------ 回测批次完整性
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


#: CL-20261108-07 / P2-1：2026-11-08 14:26 生产实测的「实际生效」参数指纹。
#: 覆盖 29 个信号/离场/仓位/取数字段（推送与展示字段故意不计入，避免运维调参误报）。
#: 改代码默认值、给 cloud.yaml 加 fusion 段、注入 QH_FUSION_* env、或让策略注册表
#: 覆盖真正生效，都会改变它 → 必须走台账重新登记 / 拍板，不许静默漂移。
PINNED_FUSION_SIGNAL_HASH = (
    "32bbd9eed3596d5c12491898d303deb8e0c726ddd0203ac820e0c186bc5af48a"
)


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


def _c_bt_fill_mode_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-3 / CL-20261108-11：回测成交口径必须**真实**按 fill_mode 分叉。

    衡量的都是「此刻的行为」，不看历史流水、不靠时间衰减：
      · 默认 fill_mode = next_open（E1-C / CL-20261108-15 起），close 须可显式复现；
      · 合成对拍显式关闭跳空过滤，专测成交价分叉（过滤由
        BT-GAP-FILTER-WIRED 单独验）；
      · 合成 8 根 K 直接调 _simulate_trades，逐笔核对成交价与成交 bar 索引，
        多空两侧都验（防只改了一边）；
      · next_open 必须是「下一根开盘 ± 1tick」且成交 dt 落在下一根；
      · 未知 fill_mode 必须拒绝（防静默回退到 close）；
      · 源码里 next_open 分支必须把成本系数 slip_yuan 置 0（防滑点双计）。
        用 AST 找 Dict 节点，避免 docstring/注释里的字面量造成假阳性
        （OPS-LSTM-SNAPSHOT-WRITE 曾踩过字符串检查的坑）。
    """
    label = "回测成交口径 fill_mode 真实接线（默认 next_open +1tick / close 可复现）"
    try:
        import ast
        import pandas as pd
        from app.backtest import fusion_backtest as fb
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测模块不可导入 → 成交口径断言不可用（CL-20261108-11）")

    bad: list[str] = []
    observed: list[str] = []

    bp = fb.FusionBacktestParams()
    default_mode = getattr(bp, "fill_mode", None)
    default_gap = getattr(bp, "max_adverse_gap_atr", None)
    observed.append(f"default={default_mode!r} gap={default_gap!r}")
    if default_mode != "next_open":
        bad.append(f"默认 fill_mode={default_mode!r}，E1-C 起必须 'next_open'")
    if default_gap is None or abs(float(default_gap) - 0.5) > 1e-9:
        bad.append(f"默认 max_adverse_gap_atr={default_gap!r}，用户拍板 0.5 ATR")

    n = 8
    opens = [100.0 + 10.0 * i for i in range(n)]
    closes = [103.0 + 10.0 * i for i in range(n)]
    dts = pd.date_range("2026-01-01", periods=n, freq="h")

    def frame(side: int):
        return pd.DataFrame({
            "dt": dts,
            "open": opens,
            "close": closes,
            "state": [0, side, side, side, 0, 0, 0, 0],
            "lots": [0, 1, 1, 1, 0, 0, 0, 0],
            # 给有效 ATR：全 NaN 会让 _simulate_trades 的 np.nanmean 打
            # "Mean of empty slice" 到 stderr，污染每日 09:10 守卫日志。
            # 只影响 risk/R 字段，不影响成交价与成交 bar 的判据。
            "atr": [1.0] * n,
        })

    def run(mode: str, side: int, tick_size: float = 0.0):
        # 显式关闭跳空过滤：本断言只负责成交价分叉，过滤由
        # BT-GAP-FILTER-WIRED 单独验（否则合成网格的大跳空会拦掉多头开仓）。
        p = fb.FusionBacktestParams(fill_mode=mode, tick_size=tick_size,
                                    max_adverse_gap_atr=0.0)
        return fb._simulate_trades(frame(side), p, symbol=None)

    def hour(x) -> int:
        return int(pd.Timestamp(x).hour)

    try:
        # close：成交价 = 信号根收盘；成交 bar = 信号根
        for side in (1, 2):
            tr = run("close", side)
            if len(tr) != 1:
                bad.append(f"close side={side} 期望 1 笔，实得 {len(tr)}")
                continue
            t = tr[0]
            if abs(t["entry_px"] - 113.0) > 1e-9 or abs(t["exit_px"] - 143.0) > 1e-9:
                bad.append(f"close side={side} 成交价 "
                           f"{t['entry_px']}/{t['exit_px']} != 113/143")
            if (hour(t["entry_dt"]), hour(t["exit_dt"])) != (1, 4):
                bad.append(f"close side={side} 成交 bar "
                           f"{hour(t['entry_dt'])}/{hour(t['exit_dt'])} != 1/4")
        observed.append("close=113/143@bar1/4")

        # next_open：下一根开盘 ± 1tick；成交 bar = 下一根；多空分别验
        tick = 2.0
        for side, exp in ((1, (122.0, 148.0)), (2, (118.0, 152.0))):
            tr = run("next_open", side, tick_size=tick)
            if len(tr) != 1:
                bad.append(f"next_open side={side} 期望 1 笔，实得 {len(tr)}")
                continue
            t = tr[0]
            if (abs(t["entry_px"] - exp[0]) > 1e-9
                    or abs(t["exit_px"] - exp[1]) > 1e-9):
                bad.append(f"next_open side={side} 成交价 "
                           f"{t['entry_px']}/{t['exit_px']} != {exp[0]}/{exp[1]}")
            if (hour(t["entry_dt"]), hour(t["exit_dt"])) != (2, 5):
                bad.append(f"next_open side={side} 成交 bar "
                           f"{hour(t['entry_dt'])}/{hour(t['exit_dt'])} != 2/5")
        observed.append("next_open=L122/148,S118/152@bar2/5")

        # 未知 mode 必须拒绝，而不是静默回退
        try:
            run("bogus", 1)
            bad.append("未知 fill_mode 未拒绝（会静默回退 close）")
        except ValueError:
            observed.append("unknown_mode=rejected")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"行为级对拍异常 {type(exc).__name__}: {exc}", (
            "_simulate_trades 未按预期工作（CL-20261108-11）")

    # 源码：next_open 必须把成本系数 slip_yuan 置 0（AST 防 docstring 假阳性）
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        no_double = any(
            isinstance(node, ast.Dict)
            and any(isinstance(k, ast.Constant) and k.value == "slip_yuan"
                    for k in node.keys)
            and any(isinstance(v, ast.Constant)
                    and isinstance(v.value, (int, float)) and float(v.value) == 0.0
                    for v in node.values)
            for node in ast.walk(tree)
        )
        observed.append(f"slip_yuan_zero={no_double}")
        if not no_double:
            bad.append("next_open 未把成本系数 slip_yuan 置 0 → 滑点双计")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。成交口径接线被回退或改坏，回测结论不可信（CL-20261108-11）")


def _c_bt_v5x_fill_mode(c: Ctx) -> tuple[bool, str, str, str]:
    """C2b / CL-20261109-05：V5X 回测必须与 fusion 同口径（E1-C next_open）。

    为什么必须断言而不是只写文档

    改造前 ``v5x_backtest`` 的 docstring 明明写着「E1-C 未实现、偏乐观、
    不得并列引用」——文档是对的，但**没有任何东西阻止别人拿 +273,705 去和
    V3.4 比**。这正是本项目反覆出现的形状：口径只存在于文字里。

    所以这条断言同时量三件事（都是「此刻的行为」，零 DB、零时间衰减）：

      1. **默认声明**：``V5XBacktestParams().fill_mode == "next_open"``，
         跳空阈值 0.5 ATR —— 与 fusion 默认一致，两份回测才第一次可比；
      2. **真实接线**：AST 找到对 ``reprice_orders`` 的调用（防「字段加了没人读」），
         且 close 分支直接返回 ``eng.trades``（零回归锚点必须还在）；
      3. **行为级**：合成趋势序列跑真引擎 →
         · close 重定价 == 引擎自己的 trades（逐笔 P/X/net/R）；
         · next_open 首仓价 == ``open[i+1] + dir×tick``（不是信号根收盘）。
         两条同时成立，才算「同一份事件、两种成交口径」真的通了。
    """
    label = "V5X 回测成交口径接 E1-C（默认 next_open 且 close 零回归）"
    try:
        import ast

        import numpy as np
        import pandas as pd

        from app.backtest import v5x_backtest as vb
        from app.backtest.v5x_fill import reprice_orders
        from app.strategies.v5x.engine import CostCfg, DailyCtx, SymbolEngine, V5XConfig
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "V5X 回测或成交层不可导入 → C2b 断言不可用（CL-20261109-05）")

    bad: list[str] = []
    observed: list[str] = []

    p0 = vb.V5XBacktestParams()
    observed.append(f"default={p0.fill_mode!r} gap={p0.max_adverse_gap_atr!r}")
    if p0.fill_mode != "next_open":
        bad.append(f"默认 fill_mode={p0.fill_mode!r}，C2b 起必须 'next_open'")
    if abs(float(p0.max_adverse_gap_atr) - 0.5) > 1e-9:
        bad.append(f"默认 max_adverse_gap_atr={p0.max_adverse_gap_atr!r}，须与 E1-C 一致取 0.5")

    # ---------- 2) 源码接线（AST，防 docstring 假阳性）----------
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "v5x_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        calls_reprice = any(
            isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Name) and n.func.id == "reprice_orders")
                or (isinstance(n.func, ast.Attribute) and n.func.attr == "reprice_orders"))
            for n in ast.walk(tree))
        observed.append(f"calls_reprice={calls_reprice}")
        if not calls_reprice:
            bad.append("v5x_backtest 未调用 reprice_orders（成交口径只声明未接线）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    # ---------- 3) 行为级：同一份事件、两种口径 ----------
    n = 120
    closes = np.linspace(100.0, 130.0, 60).tolist() + np.linspace(130.0, 104.0, 60).tolist()
    closes = np.asarray(closes, dtype=float)
    opens = closes - 0.15
    bars = pd.DataFrame({
        "bucket": pd.date_range("2026-01-05 09:00", periods=n, freq="h"),
        "open": opens, "high": closes + 0.5, "low": closes - 0.5,
        "close": closes, "volume": 1000.0, "raw_c": closes,
    })
    cost = CostCfg(fee_row={"OPEN": (3.0, 0.0001), "CLOSE_TODAY": (3.0, 0.0001),
                            "CLOSE_YEST": (3.0, 0.0001)},
                   slip_price=1.0, mult=10.0, tick=1.0)

    def _run(mode: str, tick: float, gap: float):
        eng = SymbolEngine("RB888", V5XConfig(M5_ON=False, M1A_ON=False), cost)
        eng.set_daily_ctx(DailyCtx(td=None))
        orders: list[dict] = []
        atr: list[float] = []
        for k, row in enumerate(bars.itertuples(index=False)):
            evs = eng.on_bar(row.bucket, float(row.open), float(row.high),
                             float(row.low), float(row.close), float(row.volume),
                             float(row.raw_c), allow=True)
            for ev in evs:
                ev["bar_i"] = k
            orders.extend(evs)
            atr.append(float(eng.atr.v) if eng.atr.v is not None else float("nan"))
        tr, _ = reprice_orders(
            orders, opens=bars["open"].to_numpy(dtype=float),
            closes=closes, raw_closes=closes, tds=[0] * n,
            tss=bars["bucket"].tolist(), atr=atr, cost=cost,
            fill_mode=mode, tick=tick, gap_lim=gap, sl_atr=1.75)
        return tr, eng.trades

    try:
        tr_close, eng_tr = _run("close", 1.0, 0.0)
        if not eng_tr:
            bad.append("合成趋势序列未触发开仓（信号层被改坏）")
        elif len(tr_close) != len(eng_tr):
            bad.append(f"close 重定价 {len(tr_close)} 笔 != 引擎 {len(eng_tr)} 笔（零回归破了）")
        else:
            diffs = [abs(a["net"] - b["net"]) for a, b in zip(tr_close, eng_tr)]
            observed.append(f"close_parity_maxdiff={max(diffs):.2e}")
            if max(diffs) > 1e-6:
                bad.append(f"close 重定价与引擎 trades 不一致（maxdiff={max(diffs):.3g}）")

        tr_no, _ = _run("next_open", 1.0, 0.0)
        if not tr_no:
            bad.append("next_open 未产出成交（成交层未接线）")
        else:
            fill_ok = all(
                abs(t["P0"] - (opens[t["fill_i"]] + t["dir"] * 1.0)) < 1e-9
                and t["fill_i"] == t["signal_i"] + 1
                for t in tr_no)
            observed.append(f"next_open_fill={fill_ok} n={len(tr_no)}")
            if not fill_ok:
                bad.append("next_open 首仓价不是「下一根开盘 ± 1tick」（仍是同根收盘）")
            if len(tr_no) > 0 and abs(tr_no[0]["net"] - eng_tr[0]["net"]) < 1e-9:
                bad.append("next_open 净盈亏与 close 完全相同 → 口径没真的换")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"行为级对拍异常 {type(exc).__name__}: {exc}", (
            "V5X 成交层未按预期工作（CL-20261109-05）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。V5X 与 fusion 成交口径分叉，两份回测不可比（CL-20261109-05）")


def _c_bt_live_like_profile(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261117-02：live-like 回测入口的默认口径必须与生产 V5X 常量逐位一致。

    为什么值得单独一条 block
    ======================
    ``V5XBacktestParams()`` 类是**历史归档口径**（gate_lag=0 / regime_mode=frozen，
    含前视），生产 V5X 实盘却是 ``SRC=bar_60m_ba / GATE_LAG=1 / REGIME_MODE=strict``。
    全仓库唯一「live-like 回测入口」是 ``scripts/ops/ab_v5x_backtest.py``——它在
    argparse 默认值上显式钉住 1/strict、在 run() 里写死 src=bar_60m_ba +
    next_open + 1tick + 0.5ATR。任何人只要把某个默认值改回 0/frozen，或把 src
    换成复现口径，报告数字就悄悄回到「含前视、与实盘不可比」，而没有任何断言
    会拦——这正是 qhyc 反复出现的「口径只存在文字里」失效模式。

    本断言量三件事（零 DB、零时间衰减、纯当前磁盘代码）：
      1. **默认值对齐**：ab 脚本 argparse 的 --gate-lag / --regime-mode 默认值
         必须等于 live.py 的 GATE_LAG / REGIME_MODE；
      2. **构造写死**：run() 里 V5XBacktestParams(...) 的 src / fill_mode 必须是
         live.SRC 与 "next_open"（不是复现口径 bar_60m / close）；
      3. **真实接线**：run() 确实把 params 传给 run_v5x_backtest（防「常量写了没人读」）。
    """
    label = "live-like 回测入口默认口径钉死生产 V5X（lag/regime/src/fill）"
    try:
        import ast as _ast

        from app.strategies.v5x import live as _live
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "无法读取 live V5X 常量 → live-like 口径不可验证（CL-20261117-02）")

    path = Path(__file__).with_name("ab_v5x_backtest.py")
    try:
        src = path.read_text(encoding="utf-8")
        tree = _ast.parse(src)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"读取/解析 ab_v5x_backtest.py 失败 {type(exc).__name__}: {exc}", (
            "live-like 入口源码不可解析（CL-20261117-02）")

    cli: dict[str, object] = {}
    ctor: dict[str, object] = {}
    params_wired = False

    def _val(node):
        if isinstance(node, _ast.Constant):
            return node.value
        return _ast.get_source_segment(src, node)

    for node in _ast.walk(tree):
        if not isinstance(node, _ast.Call):
            continue
        f = node.func
        if (isinstance(f, _ast.Attribute) and f.attr == "add_argument" and node.args
                and isinstance(node.args[0], _ast.Constant)
                and node.args[0].value in ("--gate-lag", "--regime-mode")):
            for kw in node.keywords:
                if kw.arg == "default":
                    cli[node.args[0].value] = _val(kw.value)
        if isinstance(f, _ast.Name) and f.id == "V5XBacktestParams":
            for kw in node.keywords:
                ctor[kw.arg] = _val(kw.value)
        if isinstance(f, _ast.Name) and f.id == "run_v5x_backtest":
            if any(kw.arg == "params" for kw in node.keywords):
                params_wired = True

    bad: list[str] = []
    obs = [f"live={_live.SRC}/{_live.GATE_LAG}/{_live.REGIME_MODE}"]
    if cli.get("--gate-lag") != _live.GATE_LAG:
        bad.append(f"--gate-lag 默认 {cli.get('--gate-lag')!r} != 实盘 GATE_LAG={_live.GATE_LAG!r}")
    if cli.get("--regime-mode") != _live.REGIME_MODE:
        bad.append(f"--regime-mode 默认 {cli.get('--regime-mode')!r} != 实盘 REGIME_MODE={_live.REGIME_MODE!r}")
    if ctor.get("src") != _live.SRC:
        bad.append(f"回测 src={ctor.get('src')!r} != 实盘 SRC={_live.SRC!r}")
    if ctor.get("fill_mode") != "next_open":
        bad.append(f"回测 fill_mode={ctor.get('fill_mode')!r}，live-like 必须 next_open")
    if not params_wired:
        bad.append("run() 未把 params 传给 run_v5x_backtest（常量写了没人读）")
    obs.append(f"ab-cli={cli} ctor(src={ctor.get('src')!r},fill={ctor.get('fill_mode')!r}) wired={params_wired}")

    return not bad, label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。live-like 回测与实盘口径已分叉，报告数字不可与实盘对比（CL-20261117-02）")


def _c_bt_v5x_endpoint_live(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261117-03：Web 的 V5X live-like 端点口径必须取自 live 常量。

    ``/backtest/v5x/live-like`` 的 ``V5X_LIVE_LIKE_PROFILE`` 一旦有人改成
    复现口径（lag=0/frozen/src=bar_60m）或接受用户覆盖，网页就又变回
    「拿另一套策略的回测数字对比实盘」。本断言直接 import 路由模块，
    逐位比对其 profile 与 live.py 常量，并确认端点确实存在且 registered。
    """
    label = "Web V5X live-like 端点口径取自 live 常量（不可覆盖）"
    try:
        from app.api.routers import backtest as _bt
        from app.strategies.v5x import live as _live
        prof = _bt.V5X_LIVE_LIKE_PROFILE
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "无法读取 Web V5X 回测端点 profile（CL-20261117-03）")

    bad: list[str] = []
    checks = {
        "src": (_live.SRC, prof.get("src")),
        "gate_lag": (_live.GATE_LAG, prof.get("gate_lag")),
        "regime_mode": (_live.REGIME_MODE, prof.get("regime_mode")),
        "fill_mode": ("next_open", prof.get("fill_mode")),
    }
    for k, (want, got) in checks.items():
        if got != want:
            bad.append(f"{k}={got!r} != live {want!r}")
    # 端点函数必须存在且请求模型不含口径覆盖字段
    req_fields = set(getattr(_bt.V5XBacktestRequest, "model_fields", {}) or {})
    forbidden = {"src", "gate_lag", "regime_mode", "fill_mode"}
    leaked = req_fields & forbidden
    if leaked:
        bad.append(f"请求模型暴露口径覆盖字段 {sorted(leaked)}")
    if not hasattr(_bt, "run_v5x_live_like"):
        bad.append("run_v5x_live_like 端点不存在")

    obs = " ".join(f"{k}={g!r}" for k, (_, g) in checks.items()) + f" req_fields={sorted(req_fields)}"
    return not bad, label, obs, (
        "" if not bad else "；".join(bad)
        + "。Web V5X 回测口径与实盘分叉或可被覆盖（CL-20261117-03）")


def _c_fusion_lazy_import(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261117-06：V3.4 fusion 不得是 backtest 路由的模块级加载前置条件。

    ``app/api/routers/backtest.py`` 顶层的 ``from app.backtest.fusion_backtest import ...``
    会让 fusion 模块的任何加载问题连带打挂本文件全部端点（含 V5X 的
    /v5x/profile、/v5x/live-like）。解耦后 fusion import 只允许出现在函数体内。
    本断言用 AST 检查：模块顶层零 fusion_backtest import，且 V5X profile 端点
    函数体不引用 fusion。
    """
    label = "V3.4 fusion 从 backtest 路由解耦（惰性 import，V5X 端点不被拖垮）"
    import ast

    repo = Path(__file__).resolve().parents[2]
    src = (repo / "app" / "api" / "routers" / "backtest.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    bad: list[str] = []

    def _mentions_fusion(node: ast.AST) -> bool:
        for n in ast.walk(node):
            if isinstance(n, ast.ImportFrom) and n.module and "fusion_backtest" in n.module:
                return True
            if isinstance(n, ast.Import):
                if any("fusion_backtest" in a.name for a in n.names):
                    return True
        return False

    # 顶层（模块级）不得有 fusion_backtest import
    top_fusion = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom)) and _mentions_fusion(n)]
    if top_fusion:
        bad.append(f"backtest.py 模块顶层仍有 fusion_backtest import（{len(top_fusion)} 处）")

    # fusion import 必须确实存在于某些函数体内（解耦≠删功能）
    lazy_fns: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _mentions_fusion(node):
            lazy_fns.append(node.name)
    if not lazy_fns:
        bad.append("未找到任何函数内的 fusion_backtest 惰性 import（V3.4 回测功能可能被误删）")

    # V5X profile / live-like 端点函数体不得引用 fusion
    for fn_name in ("v5x_live_like_profile", "run_v5x_live_like"):
        fn = next((n for n in tree.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn_name), None)
        if fn is None:
            bad.append(f"{fn_name} 端点不存在")
        elif _mentions_fusion(fn):
            bad.append(f"{fn_name} 函数体引用了 fusion_backtest")

    # strategies/__init__.py 顶层不得 re-export fusion_signal（避免 import 任意
    # strategies 子模块都强制加载 V3.4 实盘引擎）
    init_src = (repo / "app" / "strategies" / "__init__.py").read_text(encoding="utf-8")
    init_tree = ast.parse(init_src)
    init_top_imports = [n for n in init_tree.body
                        if isinstance(n, (ast.Import, ast.ImportFrom))
                        and ("fusion_signal" in ast.unparse(n))]
    if init_top_imports:
        bad.append(f"strategies/__init__.py 顶层重新加载 fusion_signal（{len(init_top_imports)} 处）")

    obs = f"top_fusion={len(top_fusion)} lazy_fns={lazy_fns} init_top_fusion={len(init_top_imports)}"
    return not bad, label, obs, (
        "" if not bad else "；".join(bad)
        + "。V3.4 fusion 与 V5X 端点重新硬耦合（CL-20261117-06）")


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


def _c_bt_ba_price_space(c: Ctx) -> tuple[bool, str, str, str]:
    """A2 / CL-20261108-21：后复权维度的「信号空间 / 真实价空间」必须分离。

    为什么这条值一条 block 断言
    --------------------------
    `l2_adj.bar_60m_ba` 的价格是 `ba = raw + adj_offset`，**不是可成交价**：
    实测 JD888 2026-11-06 15:00 `ba.close = -462.0`（offset -3923，真实价 3461）。
    切到该维度后，若组合层直接用 ba 价算成交与 pnl，成本、保证金、涨跌停比例、
    R 单位全部失真，甚至出现负价 —— 而且**不会报错**，只是数字变好看/变难看。

    断言全是「此刻的行为」（合成 K 逐位对拍，零 DB）：
      · `_generate_states` 输出 `close == close_sig − adj_offset`；
      · adj_offset 缺失（NaN）必须 fail loud，不许静默退化成原始价；
      · 换月假跳空：raw 空间 O−C=20（>0.5 ATR）会被拦，adj 空间为 0 不拦；
      · 成交价取**真实价**（121），不得取信号空间价（100）。
    """
    label = "后复权维度价格空间分离（信号=adj / 成交=真实价）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import numpy as np
        import pandas as pd

        from app.backtest import fusion_backtest as fb
    except Exception as exc:                                 # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测不可导入 → 价格空间断言不可用（CL-20261108-21）")

    n = 60
    k = 50                       # 换月根：真实价 100 → 120，后复权价保持 100
    dts = pd.date_range("2026-01-01", periods=n, freq="h")
    raws = np.array([100.0] * k + [120.0] * (n - k))
    offs = np.array([0.0] * k + [-20.0] * (n - k))
    bas = raws + offs

    # ---------- ① _generate_states 的空间契约 ----------
    try:
        df = pd.DataFrame({"dt": dts, "open": bas, "high": bas, "low": bas,
                           "close": bas, "adj_offset": offs})
        p = fb.FusionBacktestParams()
        st = fb._generate_states(df, p)
        observed.append(f"cols_sig={'close_sig' in st.columns}/"
                        f"{'atr_sig' in st.columns}")
        if "close_sig" not in st.columns or "atr_sig" not in st.columns:
            bad.append("_generate_states 未产出 close_sig/atr_sig（无法区分两个空间）")
        else:
            drift = float(np.max(np.abs(
                st["close"].to_numpy(float)
                - (st["close_sig"].to_numpy(float) - offs))))
            observed.append(f"close_eq_sig_minus_off={drift:.2e}")
            if drift > 1e-9:
                bad.append(f"真实价 != 信号价-偏移（maxdiff {drift:.2e}）")
            if st.attrs.get("price_space") != "adj":
                bad.append(f"attrs.price_space={st.attrs.get('price_space')!r} != 'adj'")
        # 缺偏移必须 fail loud（静默按 0 = 假装后复权）
        df_bad = df.copy()
        df_bad.loc[3, "adj_offset"] = np.nan
        try:
            fb._generate_states(df_bad, p)
            bad.append("adj_offset 缺失未拒绝（会静默退化成原始价）")
        except ValueError:
            observed.append("nan_offset=rejected")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"_generate_states 空间对拍异常 {type(exc).__name__}: {exc}")

    # ---------- ② 跳空判定用 sig 空间 / 成交价用真实价 ----------
    def _states_frame(with_sig: bool) -> pd.DataFrame:
        # 信号必须落在换月**前一根**（i=k-1）：这样成交根 j=k 的开盘价与信号根
        # 收盘价之间才存在那 20 点「合约价差」，才谈得上「真跳空 vs 假跳空」。
        # 若信号落在 i=k，O[k] 与 C[k] 同属新合约，两边都是 0 跳空 → 对照组失效
        # （这正是本断言第一版写成 1 笔的 bug）。
        states = [0] * (k - 1) + [1] * 6 + [0] * (n - k - 5)
        d = {
            "dt": dts,
            "open": raws, "high": raws, "low": raws, "close": raws,
            "state": states,
            "lots": [1 if s == 1 else 0 for s in states],
            "atr": np.full(n, 1.0),
            "cur_stop": np.full(n, np.nan),
        }
        if with_sig:
            d["open_sig"] = bas
            d["close_sig"] = bas
            d["atr_sig"] = np.full(n, 1.0)
        return pd.DataFrame(d)

    try:
        p = fb.FusionBacktestParams(tick_size=1.0)
        tr = fb._simulate_trades(_states_frame(True), p, symbol=None)
        observed.append(f"adj_trades={len(tr)}"
                        + (f" entry={tr[0]['entry_px']}" if tr else ""))
        if len(tr) != 1:
            bad.append(f"后复权口径下换月不应拦信号（实得 {len(tr)} 笔，应 1 笔）")
        else:
            if abs(float(tr[0]["entry_px"]) - 121.0) > 1e-6:
                bad.append(f"成交价未用真实价（实得 {tr[0]['entry_px']}，应 121=120+1tick）")
            if abs(float(tr[0]["exit_px"]) - 119.0) > 1e-6:
                bad.append(f"平仓价未用真实价（实得 {tr[0]['exit_px']}，应 119=120-1tick）")
            if float(tr[0]["pnl"]) >= 0:
                bad.append(f"pnl 应为负（真实价 121→119），实得 {tr[0]['pnl']}")
        # control：不给 sig 列 = 旧行为，换月 20 点假跳空必须被拦
        tr0 = fb._simulate_trades(_states_frame(False), p, symbol=None)
        observed.append(f"raw_control_trades={len(tr0)}")
        if len(tr0) != 0:
            bad.append("raw 空间 20 点假跳空未被拦（0.5 ATR 过滤失效）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"_simulate_trades 对拍异常 {type(exc).__name__}: {exc}")

    # ---------- ③ AST：防「字段建了没人读」 ----------
    try:
        import inspect
        src_gap = inspect.getsource(fb._simulate_trades_ex)
        for token in ("opens_sig", "closes_sig", "atr_sig"):
            if token not in src_gap:
                bad.append(f"_simulate_trades_ex 未引用 {token}（跳空判定疑似回退到真实价）")
        src_gen = inspect.getsource(fb._generate_states)
        if "adj_offset" not in src_gen:
            bad.append("_generate_states 未读取 adj_offset（价格空间分离被移除）")
        observed.append("ast_tokens=ok")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"AST 检查失败 {type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。后复权维度价格空间混用，回测 pnl/成本/保证金会失真（CL-20261108-21）")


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


def _c_research_caliber_no_lookahead(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-05：M4 默认无前视、V5X ADD 拒单作废、历史逐腿成本入口在位。"""
    label = "研究口径：M4 冻结权重、V5X ADD 拒单作废、逐腿成本可重建"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import numpy as np
        from app.backtest.engine import BacktestParams, resolve_backtest_weights
        from app.backtest.v5x_backtest import V5XBacktestParams
        from app.backtest.v5x_fill import reprice_orders
        from app.strategies.five_min.engine import run_replay
        from app.strategies.v5x.engine import CostCfg

        if BacktestParams().weight_mode != "config":
            bad.append("M4 默认权重不是 config")
        if resolve_backtest_weights(object(), {"a": 0.3}) != {"a": 0.3}:
            bad.append("M4 config 模式改变了冻结权重")
        if V5XBacktestParams().cost_mode != "legacy_start":
            bad.append("V5X 旧基线默认口径被改变")
        import inspect
        if "cost_resolver" not in inspect.signature(run_replay).parameters:
            bad.append("S2 重放缺少逐腿成本解析入口")
        n = 8
        closes = np.full(n, 100.0)
        opens = closes.copy()
        opens[3] = 120.0
        orders = [dict(type="OPEN", dir=1, lots=1, bar_i=0),
                  dict(type="ADD", dir=1, lots=1, bar_i=2),
                  dict(type="CLOSE", dir=1, lots=2, bar_i=4)]
        trades, stats = reprice_orders(
            orders, opens=opens, closes=closes, raw_closes=closes,
            tds=[0] * n, tss=list(range(n)), atr=[1.0] * n,
            cost=CostCfg({"OPEN": (0.0, 0.0), "CLOSE_TODAY": (0.0, 0.0),
                          "CLOSE_YEST": (0.0, 0.0)}, 0.0, 10.0, 1.0),
            fill_mode="next_open", tick=0.0, gap_lim=0.5)
        if trades or stats["n_add_gap_rejected"] != 1 or stats["n_dropped_episode"] != 1:
            bad.append("V5X ADD 拒单后仍留下幽灵仓位")
        observed.append("m4=config add_reject=drop_episode cost=legs")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"研究口径行为检查异常 {type(exc).__name__}: {exc}")
    try:
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        weights = (root / "app" / "backtest" / "weights.py").read_text(encoding="utf-8")
        if 'get("weight_mode") != "config"' not in weights or "isinstance(bs, str)" not in weights:
            bad.append("权重月更未统一解析并拒绝前视/旧口径 run")
        if 'bs.get("weights_used") != expected' not in weights or "weights_used != config" not in weights:
            bad.append("权重月更未逐行校验实际权重等于 config")
        bt = (root / "app" / "backtest" / "v5x_backtest.py").read_text(encoding="utf-8")
        if "historical_legs" not in bt or "select_real_contract" not in bt:
            bad.append("V5X 历史成本未接真实合约真源")
        cost = (root / "app" / "data" / "cost.py").read_text(encoding="utf-8")
        if "fee_as_of=r[9]" not in cost or "requested_date=d" not in cost:
            bad.append("费率诊断未记录实际生效日与请求日")
        s2cost = (root / "scripts" / "ops" / "ab_s2_cost_rebuild.py").read_text(encoding="utf-8")
        if "fell_back_to_current" not in s2cost or "n_cost_fallback_legs" not in s2cost:
            bad.append("S2 成本重建未统计费率回退腿")
        observed.append("monthly_feedback_guarded=Y")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"研究口径源码检查失败 {type(exc).__name__}: {exc}")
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


def _c_bt_gap_filter_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """E1-C / CL-20261108-15：0.5 ATR 不利跳空过滤必须真实接线。

    全部是「此刻的行为」，不看历史流水、不靠时间衰减：
      · 默认口径 = next_open + 0.5 ATR；
      · 1.0 ATR 不利跳空 → 整段作废（0 笔）；关掉过滤 → 1 笔且成交价含 1tick；
      · 封锁期内即便跳空恢复也不重试（防退化成语义 A「延后一根」），
        归零解锁后新信号段才重新开仓；
      · 平仓腿不受过滤影响；close 老基线忽略过滤、成交价仍为收盘价；
      · 缺 open 列必须 fail loud；活跃品种 tick_size 必须 >0；
      · AST 确认 _gap_blocks 被真实调用 ≥2 处（防「定义了没人用」）。
    """
    label = "E1-C 跳空不利过滤（0.5 ATR / 语义 B）真实接线"
    try:
        import ast
        import pandas as pd
        from app.backtest import fusion_backtest as fb
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测模块不可导入 → 跳空过滤断言不可用（CL-20261108-15）")

    bad: list[str] = []
    observed: list[str] = []
    bp = fb.FusionBacktestParams()
    observed.append(f"defaults={bp.fill_mode!r}/{bp.max_adverse_gap_atr!r}")
    if bp.fill_mode != "next_open":
        bad.append(f"默认 fill_mode={bp.fill_mode!r} != next_open")
    if abs(float(getattr(bp, "max_adverse_gap_atr", 0.0)) - 0.5) > 1e-9:
        bad.append("默认 max_adverse_gap_atr != 0.5（用户拍板阈值）")

    n = 8

    def frame(states, opens, lots=None, with_open=True):
        d = {
            "dt": pd.date_range("2026-01-01", periods=n, freq="h"),
            "close": [100.0] * n,
            "state": states,
            "lots": lots if lots is not None else [0 if s == 0 else 1 for s in states],
            "atr": [1.0] * n,
        }
        if with_open:
            d["open"] = opens
        return pd.DataFrame(d)

    def run(states, overrides=None, lots=None, with_open=True, **kw):
        o = [100.0] * n
        for k, v in (overrides or {}).items():
            o[k] = v
        p = fb.FusionBacktestParams(tick_size=1.0, **kw)
        return fb._simulate_trades(
            frame(states, o, lots, with_open), p, symbol=None)

    seg = [0, 1, 1, 1, 0, 0, 0, 0]
    try:
        tr = run(seg, {2: 101.0})
        if tr:
            bad.append(f"1.0 ATR 不利跳空未拦截（实得 {len(tr)} 笔）")
        else:
            observed.append("gap_1atr=blocked")
        tr = run(seg, {2: 101.0}, max_adverse_gap_atr=0.0)
        if len(tr) != 1 or abs(tr[0]["entry_px"] - 102.0) > 1e-9:
            bad.append("关掉过滤后应 1 笔 @102（O[2]=101 +1tick）")
        else:
            observed.append("no_filter=1@102")
        tr = run([0, 1, 1, 1, 0, 1, 1, 0], {2: 101.0})
        if len(tr) != 1 or abs(tr[0]["entry_px"] - 101.0) > 1e-9:
            bad.append("整段作废/解锁语义不成立（疑似退化成『延后一根』）")
        else:
            observed.append("unlock_after_new_segment=1@101")
        tr = run(seg, {5: 101.0})
        if len(tr) != 1 or abs(tr[0]["exit_px"] - 100.0) > 1e-9:
            bad.append("平仓腿被误过滤（第 5 条口径要求直接成交）")
        else:
            observed.append("exit_not_filtered=100")
        tr = run(seg, {2: 101.0}, fill_mode="close")
        if (len(tr) != 1 or abs(tr[0]["entry_px"] - 100.0) > 1e-9
                or abs(tr[0]["exit_px"] - 100.0) > 1e-9):
            bad.append("close 老基线被跳空过滤污染（应逐位零回归）")
        else:
            observed.append("close_baseline=100/100")
        tr = run(seg, {3: 101.0, 4: 101.0}, lots=[0, 1, 2, 2, 0, 0, 0, 0])
        if len(tr) != 1 or any(t.get("addon") for t in tr):
            bad.append("加仓被拒后持仓状态异常（应只取消该次加仓）")
        else:
            observed.append("addon_rejected_keeps_pos")
        try:
            run(seg, {2: 101.0}, with_open=False)
            bad.append("next_open 缺 open 列未拒绝（会静默退回收盘价）")
        except ValueError:
            observed.append("missing_open=rejected")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"行为级对拍异常 {type(exc).__name__}: {exc}")

    try:
        row = c.rows(
            "SELECT count(*) FILTER (WHERE is_active), "
            "count(*) FILTER (WHERE is_active AND "
            "(tick_size IS NULL OR tick_size <= 0)) FROM public.dim_variety")[0]
        observed.append(f"active_varieties={row[0]} bad_tick={row[1]}")
        if row[1]:
            bad.append("活跃品种存在 tick_size<=0 → 1tick 滑点会静默消失")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"tick_size 覆盖检查失败：{type(exc).__name__}: {exc}")

    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        defined = any(isinstance(nd, ast.FunctionDef) and nd.name == "_gap_blocks"
                      for nd in ast.walk(tree))
        calls = sum(1 for nd in ast.walk(tree)
                    if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
                    and nd.func.id == "_gap_blocks")
        observed.append(f"gap_defined={defined} gap_calls={calls}")
        if not defined or calls < 2:
            bad.append("_gap_blocks 未定义或未被开仓/加仓两处真实引用")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。E1-C 跳空过滤被回退或改坏，融合回测口径不可信（CL-20261108-15）")


def _c_bt_pool_in_whitelist(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-12（用户 19:48 拍板）：回测池严格 38 白名单，其余不放行。

    三层都是「此刻的行为」，不看历史流水：
      · 行为级：白名单 symbol 放行，B888 / CU888 / J888 / 合约码一律拒绝；
      · AST 真实引用：run_fusion_backtest 必须调用 load_tradable_pool +
        _validate_backtest_symbols，且不得再读 settings.main_contracts
        （防「表建了没人读」——qhyc 最隐蔽的失效模式）；
      · 生产口径：有效白名单 30~45 个且不含持仓豁免品种；持仓豁免按
        fusion_position 当前「非白名单且非 FLAT」的持仓动态判定——此类仓
        必须在 v_tradable_scope 内（保住存量持仓的 bar 与止损价）；已清退的
        僵尸仓（CL-20261119-01 的 B/J/LH/NI）不再强制要求（CL-20261119-02）。
    """
    label = "回测品种池严格 38 白名单（持仓豁免只留数据链路）"
    try:
        import ast
        from pathlib import Path
        from app.backtest import fusion_backtest as fb
        from app.data.tradable_scope import load_tradable_pool
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "回测/口径模块不可导入 → 品种池断言不可用（CL-20261108-12）")

    bad: list[str] = []
    observed: list[str] = []
    pool = frozenset({"RB", "FG", "MA"})

    try:
        got = fb._validate_backtest_symbols(["RB888", "FG8888"], pool)
        observed.append(f"accepted={len(got)}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"白名单 symbol 被误拒：{type(exc).__name__}: {exc}")
    for sym in ("B888", "CU888", "J888", "RB2601"):
        try:
            fb._validate_backtest_symbols([sym], pool)
            bad.append(f"非白名单 {sym} 未被拒绝（会静默跑错品种池）")
        except ValueError:
            observed.append(f"rejected={sym}")

    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(nd for nd in tree.body
                  if isinstance(nd, ast.FunctionDef)
                  and nd.name == "run_fusion_backtest")
        called = {nd.func.id for nd in ast.walk(fn)
                  if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)}
        attrs = {nd.attr for nd in ast.walk(fn) if isinstance(nd, ast.Attribute)}
        observed.append(f"wired={'load_tradable_pool' in called}"
                        f"/{'_validate_backtest_symbols' in called}")
        if "load_tradable_pool" not in called or "_validate_backtest_symbols" not in called:
            bad.append("回测入口未真实引用白名单加载/校验函数（表建了没人读）")
        if "main_contracts" in attrs:
            bad.append("回测入口仍读 settings.main_contracts（50+ 含非白名单）")
        # OOS 与旧多品种引擎同样不得绕过：否则 B1 / V5X.3 的 OOS 会跑错池
        root = Path(__file__).resolve().parents[2]
        for rel in ("app/backtest/walkforward.py", "app/backtest/engine.py"):
            t2 = ast.parse((root / rel).read_text(encoding="utf-8"))
            a2 = {nd.attr for nd in ast.walk(t2) if isinstance(nd, ast.Attribute)}
            if "main_contracts" in a2:
                bad.append(f"{rel} 仍读 settings.main_contracts")
        observed.append("other_bt_entries=clean")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    try:
        live = load_tradable_pool(c.session)
        observed.append(f"live_pool={len(live)}")
        if not 30 <= len(live) <= 45:
            bad.append(f"有效白名单 {len(live)} 个，偏离 38 口径")
        leaked = sorted({"B", "CS", "J", "LH", "NI"} & set(live))
        if leaked:
            bad.append(f"封禁/持仓豁免品种混入白名单池：{leaked}")
        # CL-20261119-02：持仓豁免改为动态判定。原硬编码要求 scope 必含
        # B/J/LH/NI 四仓，是防「严格不放行把存量持仓 bar 与止损价停掉」；
        # 但 11-19 已按用户拍板清退这 4 个僵尸仓（CL-20261119-01），且实测
        # fusion_v34_live_enabled=f、execution_position 无其真实持仓。
        # 新语义：scope 必须覆盖「当前所有非白名单非 FLAT 持仓」——
        #   若仍有此类存量仓，一个都不能漏（保护语义不变）；
        #   若已全部清退，则不再强制任何豁免仓存在（本次场景 exempt_required=0）。
        held_rows = c.rows(
            "SELECT symbol FROM fusion_position "
            "WHERE COALESCE(position,'FLAT') <> 'FLAT'")
        held = {r[0] for r in held_rows}
        # 非白名单持仓：品种码（去 888 后缀）不在有效白名单内
        def _v(sym: str) -> str:
            return sym[:-3] if sym.endswith("888") else sym

        codes = {str(r[0]) for r in c.rows(
            "SELECT variety_code FROM l3_ref.tradable_variety "
            "WHERE effective_from <= CURRENT_DATE "
            "AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)")}
        nonwl_held = {s for s in held if _v(s) not in codes}
        scope_syms = {r[0] for r in c.rows(
            "SELECT symbol FROM l3_ref.v_tradable_scope")}
        missing = sorted(nonwl_held - scope_syms)
        observed.append(f"held_nonwl={len(nonwl_held)}/missing={len(missing)}")
        if missing:
            bad.append(
                f"非白名单存量持仓不在 scope（拿不到 bar 与止损价）：{missing}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"生产口径查询失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。回测品种池偏离 38 白名单或持仓豁免被误停，结论不可信（CL-20261108-12）")


def _c_bt_b1_penalty_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-5 / CL-20261108-19：B1 执行惩罚必须真实接线。

    路线图 §3.3 把回测的乐观写成 4 项，本断言覆盖其中 3 项（第 1 项同根收盘
    已由 E1-C 修，见 BT-GAP-FILTER-WIRED）。全部衡量「此刻的行为」：

      · 默认 ``exec_penalty_mode="off"``，且 off 下即使给了 high/low/cur_stop
        也必须与旧基线**逐位一致**（否则每次重跑都在偷偷改历史数字）；
      · 盘中击穿：``cur_stop[i-1]`` 被 bar i 的 low/high 击穿 → **当根**离场，
        并只用 i-1 的止损（用 cur_stop[i] 撞 bar i 是前视）；
      · 一字 K（O==H==L==C **且** 跳空 ≥ limit_move_pct）拒绝开仓但**不拒平仓**；
        低波动 O==H==L==C（无跳空）不得被误判为停板；
      · 资金不足拒开仓；充足则记录该手保证金（margin 字段 > 0）；
      · 缺 high/low/cur_stop 必须 fail loud（否则盘中击穿静默失效）；
      · AST：``_generate_states`` 真的输出 cur_stop、``_simulate_trades_ex``
        真的引用 exec_penalty_mode / _one_price / _margin_per_lot / flat_lock
        —— 专治「字段建了没人读」。

    ⚠ 已知不建模：流动性（回测取数层 ``_BASE_COLS`` 只含 OHLC，无 volume）
    与真实涨跌停板价（库内 high_limit/low_limit 近 30 天 0 行有效值）。
    报告口径不得写成「已建模」。
    """
    label = "B1 执行惩罚真实接线（盘中击穿 / 一字 K / 保证金 / 未收盘 K）"
    try:
        import inspect

        import pandas as pd

        from app.backtest import fusion_backtest as fb
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测模块不可导入 → B1 断言不可用（CL-20261108-19）")

    bad: list[str] = []
    observed: list[str] = []
    bp = fb.FusionBacktestParams()
    observed.append(f"default={bp.exec_penalty_mode!r}")
    if bp.exec_penalty_mode != "off":
        bad.append(f"默认 exec_penalty_mode={bp.exec_penalty_mode!r}，必须 'off'"
                   "（否则旧基线不可复现）")

    n = 8
    seg = [0, 1, 1, 1, 0, 0, 0, 0]
    nan = float("nan")

    def frame(states, opens=None, highs=None, lows=None, closes=None,
              stops=None, lots=None, with_hl=True):
        c_list = list(closes) if closes is not None else [100.0] * len(states)
        o_list = list(opens) if opens is not None else [100.0] * len(states)
        d = {
            "dt": pd.date_range("2026-01-01", periods=len(states), freq="h"),
            "open": o_list, "close": c_list,
            "state": states,
            "lots": lots if lots is not None else
            [0 if s == 0 else 1 for s in states],
            "atr": [1.0] * len(states),
        }
        if with_hl:
            d["high"] = list(highs) if highs is not None else list(c_list)
            d["low"] = list(lows) if lows is not None else list(c_list)
            d["cur_stop"] = stops if stops is not None else [nan] * len(states)
        return pd.DataFrame(d)

    def run(fr, **kw):
        p = fb.FusionBacktestParams(tick_size=1.0,
                                    max_adverse_gap_atr=0.0, **kw)
        return fb._simulate_trades(fr, p, symbol=None)

    try:
        stops_hit = [nan, 95.0, 95.0, 95.0] + [nan] * (n - 4)
        low_hit = [100.0] * n
        low_hit[2] = 94.0
        # 1) off 模式逐位一致（即便多了 high/low/cur_stop 列）
        a = run(frame(seg, lows=low_hit, stops=stops_hit))
        b = run(frame(seg, with_hl=False))
        ka = [(t["entry_px"], t["exit_px"], t["pnl"], str(t["exit_dt"])) for t in a]
        kb = [(t["entry_px"], t["exit_px"], t["pnl"], str(t["exit_dt"])) for t in b]
        if ka != kb:
            bad.append("off 模式下新增列改变了成交（旧基线不再逐位可复现）")
        else:
            observed.append(f"off_bitwise={len(ka)}")
        # 2) 盘中击穿当根离场，成交价含 1tick
        tr = run(frame(seg, lows=low_hit, stops=stops_hit),
                 exec_penalty_mode="b1")
        if (len(tr) != 1
                or pd.Timestamp(tr[0]["exit_dt"]) != pd.Timestamp("2026-01-01 02:00")
                or abs(tr[0]["exit_px"] - 94.0) > 1e-9):
            bad.append(f"盘中击穿未在当根离场（实得 {len(tr)} 笔 / "
                       f"exit={tr[0]['exit_dt'] if tr else None}）")
        else:
            observed.append("intrabar_exit=bar2@94")
        # 3) 时点纪律：不得用 cur_stop[i]
        stops_lag = [nan, 95.0, 90.0, 90.0] + [nan] * (n - 4)
        low_lag = [100.0] * n
        low_lag[2] = 92.0
        tr = run(frame(seg, lows=low_lag, stops=stops_lag),
                 exec_penalty_mode="b1")
        if not tr or abs(tr[0]["exit_px"] - 94.0) > 1e-9:
            bad.append("盘中击穿用了 cur_stop[i]（前视），应按 cur_stop[i-1]=95")
        else:
            observed.append("stop_lag_ok")
        # 4) 一字 K 拒开仓、但延后一根仍可成交
        o1 = [100.0] * n
        c1 = [100.0] * n
        h1 = [100.5] * n
        l1 = [99.5] * n
        for arr in (o1, c1, h1, l1):
            arr[2] = 104.0
        tr = run(frame(seg, opens=o1, closes=c1, highs=h1, lows=l1),
                 exec_penalty_mode="b1")
        if (len(tr) != 1
                or pd.Timestamp(tr[0]["entry_dt"]) != pd.Timestamp("2026-01-01 03:00")):
            bad.append("一字 K 未拒绝开仓（或未在下一根恢复）")
        else:
            observed.append("one_price_entry_deferred")
        # 5) 低波动 O==H==L==C 不得误判成停板
        tr = run(frame(seg), exec_penalty_mode="b1")
        if len(tr) != 1:
            bad.append("低波动 O==H==L==C 被误判成停板 → 该品种几乎无法开仓")
        else:
            observed.append("low_vol_not_limit")
        # 6) 一字不阻止平仓
        o2 = [100.0] * n
        c2 = [100.0] * n
        h2 = [100.5] * n
        l2 = [99.5] * n
        for arr in (o2, c2, h2, l2):
            arr[5] = 104.0
        tr = run(frame(seg, opens=o2, closes=c2, highs=h2, lows=l2),
                 exec_penalty_mode="b1")
        if not tr or abs(tr[0]["exit_px"] - 103.0) > 1e-9:
            bad.append("一字 K 误阻止平仓（会让持仓无限期推迟出场）")
        else:
            observed.append("exit_not_blocked")
        # 7) 保证金约束
        if run(frame(seg), exec_penalty_mode="b1", margin_rate=0.1,
               initial_capital=5.0):
            bad.append("资金不足时仍开仓（保证金约束未接线）")
        else:
            observed.append("margin_cap_blocks")
        tr = run(frame(seg), exec_penalty_mode="b1", margin_rate=0.1,
                 initial_capital=1000.0)
        if not tr or abs(float(tr[0].get("margin") or 0.0)
                         - 101.0 * 0.1 * 1.03) > 1e-6:
            bad.append("开仓未记录该手保证金（margin 字段缺失或口径错）")
        else:
            observed.append("margin_per_lot_ok")
        # 8) 缺列 fail loud
        try:
            run(frame(seg, with_hl=False), exec_penalty_mode="b1")
            bad.append("b1 缺 high/low/cur_stop 未拒绝（盘中击穿会静默失效）")
        except ValueError:
            observed.append("missing_cols=rejected")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"行为级对拍异常 {type(exc).__name__}: {exc}")

    # 9) AST / 源码引用：字段建了必须有人读
    try:
        src_gen = inspect.getsource(fb._generate_states)
        if "cur_stop" not in src_gen:
            bad.append("_generate_states 未输出 cur_stop（盘中击穿无数据可用）")
        src_sim = inspect.getsource(fb._simulate_trades_ex)
        for token in ("exec_penalty_mode", "_one_price", "_margin_per_lot",
                      "flat_lock"):
            if token not in src_sim:
                bad.append(f"_simulate_trades_ex 未引用 {token}（疑似死代码）")
        if "cur_stop" not in src_sim:
            bad.append("_simulate_trades_ex 未读取 cur_stop")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码引用检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。B1 执行惩罚未真实落地，G4 净利判据不可信（CL-20261108-19）")


def _c_bt_walkforward_same_source(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-3 E2 / CL-20261108-13：walk-forward 的日期范围必须来自唯一 K 线真源。

    行为级，不看历史流水、不靠时间衰减：
      · 调 _data_range(RB888/PF888/FG888, 'bar_60m')，必须与直接查
        l1_mkt.bar_60m 的 min/max bucket 日期**逐位相等**（同源对拍）；
      · 结果必须非空 —— 旧实现恒返回 (None,None)，令 run_walk_forward
        默认调用静默「无数据」，这正是本次修掉的失效；
      · 废弃维度 src='akshare' 必须被 normalize_src 拒绝（防绕过口径）；
      · AST 检查 walkforward 不再 import HourlyBar、确实引用 fusion_kline
        （防 docstring/注释里的字面量造成假阳性）。
    """
    label = "walk-forward 日期范围取自唯一 K 线真源（E2 残留已消除）"
    try:
        import ast
        from app.backtest.walkforward import _data_range
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "walkforward 不可导入 → E2 同源断言不可用（CL-20261108-13）")

    syms = ["RB888", "PF888", "FG888"]
    bad: list[str] = []
    observed: list[str] = []
    try:
        got = _data_range(c.session, syms, "bar_60m")
        ref = c.rows(
            "SELECT min(bucket), max(bucket) FROM l1_mkt.bar_60m "
            "WHERE symbol IN ('RB888','PF888','FG888')"
        )[0]
        expected = (ref[0].date(), ref[1].date())
        observed.append(f"range={got[0]}~{got[1]}")
        if not got or got[0] is None:
            bad.append("_data_range 返回空 → run_walk_forward 默认调用仍静默无数据")
        elif tuple(got) != expected:
            bad.append(f"_data_range={got} != 真源 {expected}（又出现第二条读取路径）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"同源对拍异常：{type(exc).__name__}: {exc}")

    try:
        _data_range(c.session, syms, "akshare")
        bad.append("废弃维度 src=akshare 未被拒绝（normalize_src 被绕过）")
    except ValueError:
        observed.append("akshare=rejected")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"废弃维度校验抛了非 ValueError：{type(exc).__name__}: {exc}")

    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "walkforward.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imports = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        legacy = any((n.module or "") == "app.models"
                     and any(a.name == "HourlyBar" for a in n.names)
                     for n in imports)
        wired = any("fusion_kline" in (n.module or "") for n in imports)
        observed.append(f"legacy_import={legacy} fusion_kline_wired={wired}")
        if legacy:
            bad.append("walkforward 仍 import HourlyBar（残留未清）")
        if not wired:
            bad.append("walkforward 未引用 fusion_kline（同源函数被绕过）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。walk-forward 会静默返回无数据或读到废弃链（CL-20261108-13）")


def _c_bt_exec_fork_declared(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-3 E1-A/E1-B / CL-20261108-14：执行分叉声明必须与当前行为一致。

    衡量的都是「此刻的行为」，防声明表沦为过期文档：
      · 声明表 6 条齐全、状态合法、每条有证据 / 处置 / 关联键（防空声明）；
      · 6 个默认值任一被改动都会让实测证据失效，必须逐项核实；
      · 直接对契约层纯函数 fill_price 做多空逐位对拍（close / next_open /
        末尾边界），并与 _simulate_trades 的合成 K 结果比对；
      · AST 确认 _simulate_trades 确实 import 并委托契约层（防「抽了没人用」）；
      · 白名单条目 is_allowed=True，延后条目归因到 CL-20261108-08。
    """
    label = "执行分叉声明契约与当前行为一致（E1-A/E1-B）"
    try:
        import ast
        import pandas as pd
        from app.backtest import fusion_backtest as fb
        from app.contracts import execution as ec
        from app.core.config import get_settings
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "契约层或回测模块不可导入 → 分叉声明断言不可用（CL-20261108-14）")

    bad: list[str] = []
    observed: list[str] = []

    # ① 声明表自身完整性
    ok, problems = ec.validate_fork_declaration()
    observed.append(f"declaration_ok={ok} forks={len(ec.EXECUTION_FORKS)}")
    bad.extend(problems)

    # ② 默认值：任一变化都会让声明表里的实测证据失效
    bp = fb.FusionBacktestParams()
    try:
        cfg = get_settings().fusion
    except Exception as exc:                              # noqa: BLE001
        cfg = None
        bad.append(f"FusionConfig 不可读：{type(exc).__name__}: {exc}")
    checks = (
        # E1-C / CL-20261108-15：默认成交口径已切 next_open + 0.5 ATR 过滤，
        # 任一漂移都会让 E1 的 6 条分叉实测证据失效。
        ("fill_mode", getattr(bp, "fill_mode", None), "next_open"),
        ("max_adverse_gap_atr", getattr(bp, "max_adverse_gap_atr", None), 0.5),
        ("max_hold_bars", getattr(bp, "max_hold_bars", None), 0),
        ("lookback_bars", getattr(bp, "lookback_bars", None), 0),
        ("max_bars", getattr(bp, "max_bars", None), 800),
        ("max_hold_days", getattr(cfg, "max_hold_days", None) if cfg else None, 365),
        ("entry_gate_profile",
         getattr(cfg, "entry_gate_profile", None) if cfg else None, "off"),
    )
    for name, got, want in checks:
        observed.append(f"{name}={got!r}")
        if got != want:
            bad.append(f"{name}={got!r} != 声明基线 {want!r} → 分叉证据需重新量化")

    # ③ 纯函数行为级对拍（合成 8 根 K，与 BT-FILL-MODE-WIRED 同网格）
    n = 8
    opens = [100.0 + 10.0 * i for i in range(n)]
    closes = [103.0 + 10.0 * i for i in range(n)]
    cases = (
        ("close", 0.0, 1.0, True, 1, (113.0, 1)),
        ("close", 0.0, 1.0, False, 4, (143.0, 4)),
        ("next_open", 2.0, 1.0, True, 1, (122.0, 2)),
        ("next_open", 2.0, 1.0, False, 4, (148.0, 5)),
        ("next_open", 2.0, -1.0, True, 1, (118.0, 2)),
        ("next_open", 2.0, -1.0, False, 4, (152.0, 5)),
        ("next_open", 2.0, 1.0, False, n - 1, (171.0, n - 1)),  # 末尾无 i+1
    )
    try:
        for mode, tick, dirn, is_open, i, want in cases:
            got = ec.fill_price(i, dirn, is_open, closes, opens, n, mode, tick)
            if abs(got[0] - want[0]) > 1e-9 or got[1] != want[1]:
                bad.append(f"fill_price({mode},dirn={dirn},open={is_open},i={i})"
                           f"={got} != {want}")
        observed.append(f"pure_fn_cases={len(cases)}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"纯函数对拍异常：{type(exc).__name__}: {exc}")

    # ④ 接线：_simulate_trades 的合成 K 结果必须与纯函数一致，且源码确实委托
    try:
        dts = pd.date_range("2026-01-01", periods=n, freq="h")

        def frame(side: int):
            return pd.DataFrame({
                "dt": dts, "open": opens, "close": closes,
                "state": [0, side, side, side, 0, 0, 0, 0],
                "lots": [0, 1, 1, 1, 0, 0, 0, 0],
                "atr": [1.0] * n,
            })

        tr = fb._simulate_trades(
            frame(1),
            fb.FusionBacktestParams(fill_mode="next_open", tick_size=2.0,
                                    max_adverse_gap_atr=0.0),
            symbol=None)
        if len(tr) != 1:
            bad.append(f"接线对拍期望 1 笔，实得 {len(tr)}")
        else:
            t = tr[0]
            if (abs(t["entry_px"] - 122.0) > 1e-9
                    or abs(t["exit_px"] - 148.0) > 1e-9):
                bad.append(f"_simulate_trades 成交价 {t['entry_px']}/{t['exit_px']} "
                           f"!= 契约纯函数 122/148")
            else:
                observed.append("wired=122/148")
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = any(
            isinstance(nd, ast.ImportFrom)
            and (nd.module or "") == "app.contracts.execution"
            for nd in ast.walk(tree))
        called = any(
            isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
            and nd.func.id == "_contract_fill_price"
            for nd in ast.walk(tree))
        observed.append(f"import_contract={imported} delegate={called}")
        if not imported:
            bad.append("fusion_backtest 未从契约层 import（纯函数被绕过）")
        if not called:
            bad.append("_fill_price 未委托契约层纯函数（抽了但没人用）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"接线检查异常：{type(exc).__name__}: {exc}")

    # ⑤ 白名单 / 延后条目归因
    for key in ("max_hold", "window", "entry_gates", "ops_risk"):
        if not ec.ExecutionContract.is_allowed(key):
            bad.append(f"白名单条目 {key} 缺理由或状态不对")
    unres = [f.key for f in ec.ExecutionContract.unresolved()]
    observed.append(f"unresolved={unres}")
    if unres != ["stop_loss"]:
        bad.append(f"延后条目应为 [stop_loss]，实得 {unres}（B1 归因丢失）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。执行分叉声明已与当前行为脱节，E1 结论不可信（CL-20261108-14）")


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


#: CL-20261109-13：关键存储过程 → {必须存在的 token: 引入它的迁移}。
#:
#: 治的是**「拿旧基线迁移覆盖新迁移」**这一类事故。plpgsql 的
#: `CREATE OR REPLACE PROCEDURE` 是全量替换：想改一行，就得把整段过程体重新写进去，
#: 于是「从哪个迁移拷基线」变成了一个静默的、没人检查的选择。
#:
#: 2026-11-09 **同一天犯两次**：
#:   ① `063` 基于 055 而非 056 重建 roll_segment → 056 的 positivity 短路消失
#:      （p_positivity=false 也会全表扫 bar_5m，恢复 min5 OOM 的触发条件）；
#:   ② `065` 基于 040 而非 053 重建 back_adjusted → 053 的 `tradable_scope_array`
#:      口径 + 042 的四维签名一起消失（非白名单品种重新被派生，VAR-SCOPE-WIRED 判红）。
#:
#: 共同点：每次只消失**一个** token，而原有断言各自只盯自己那一个——
#: ROLL-FINER-ANCHOR-WIRED 盯 063、VAR-SCOPE-WIRED 盯 053，恰好都不覆盖「被覆盖的那一方」。
#: 所以这条断言不按「结论」而是按「迁移来源」组织：一次读取过程体，逐 token 追责到迁移号，
#: 缺哪个就直接报「哪个迁移被覆盖」。口径是「当前生效的定义」，不依赖任何历史流水。
MIG_PROC_BASELINE: dict[str, dict[str, str]] = {
    "l2_adj.sp_build_l2_back_adjusted(text,text,boolean)": {
        "tradable_scope_array": "053-S3 品种口径（白名单∪持仓豁免）",
        "cum_offset_baseline": "042 四维触发签名 Σcum_offset",
        "nseg_baseline": "042 四维触发签名 段数",
        # 105 / CL-20261208-07：065 的 token `b.bucket >= %L::timestamptz`（只自愈最后一根）
        # 已被替换为「45 天变更集」判据。若有人拿 065/066/081 的旧过程体覆盖回来，
        # 下面两个 token 会一起消失 —— 报「105 增量自愈窗口被回退」。
        "least(%L::timestamptz, now() - interval": "105 增量下界推广到 45 天变更集",
        "[BA-REVISION-HEAL]": "105 修订跟随可观测（修复数留痕）",
    },
    "public.sp_build_l2_roll_segment(text,boolean,text)": {
        "least(t.bucket +": "055 跨休市上界 clamp",
        "SELECT t.next_bucket AS bar_ts": "055 空隙归 next_bucket 分支",
        "fs.n_bars": "055 补 n_bars 列",
        "AND %4$L::boolean": "056 positivity 常数短路",
        "LEFT JOIN full_segs s": "056 区间 JOIN 替代相关子查询",
    },
    "public.sp_build_l1_from_minute(text,timestamptz,timestamptz)": {
        # 2026-11-09 CL-20261109-14 / migrations/067：本过程已**弃用**（调用即 RAISE），
        # 库层不再有第二个 L1 生产者。原来的两个 token（tradable_scope_array /
        # amount=EXCLUDED.amount）随过程体一起作废，改为只认「弃用态标记」——
        # 若有人拿 053/009 的旧过程体覆盖回来，token 消失，本条立刻报「067 被回退」。
        "SESSION_GRID_RETIRED": "067 弃用旧 time_bucket 网格派生",
    },
}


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


def _c_cross_tf_session_grid(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261221-02：跨周期守卫映射表必须按会话网格生效日分新旧口径。

    2026-12-21 实证：cron_bar_consistency_check 连续 4 天 exit=1，每天报同一批
    12-18 的 75 处不一致。根因是 check_cross_tf_consistency.py 的 _MAP_15_TO_30
    （11-01 定版、早于 11-09 会话网格改造）写「13:45=11:30+13:45」，而权威口径
    （合成器 + rebuild_bars_session.DAY_BOUNDS + CL-20261217-01 钳回）规定
    11:30 归上午末桶 11:15。实测 38 白名单品种：12-14/15 全匹配旧口径、
    12-16 起全匹配新口径。修法必须：两套映射共存 + 按生效日分派，否则历史
    数据被反转误报。AST 判源码结构 + 库内按天验证两套口径各自成立。
    """
    import ast  # noqa: PLC0415

    label = "跨周期守卫按会话网格生效日分新旧口径（不误报历史）"
    p = (Path(__file__).resolve().parents[2] / "scripts" / "validate"
         / "check_cross_tf_consistency.py")
    bad, obs = [], []
    try:
        src = p.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    names = {t.id for n in tree.body if isinstance(n, ast.Assign)
             for t in n.targets if isinstance(t, ast.Name)}
    names |= {n.target.id for n in tree.body if isinstance(n, ast.AnnAssign)
              and isinstance(n.target, ast.Name)}
    for req in ("_MAP_15_TO_30_LEGACY", "_MAP_15_TO_30", "_SESSION_GRID_EFFECTIVE"):
        if req not in names:
            bad.append(f"缺 {req} 定义")
        else:
            obs.append(req)
    if "m.era = 'legacy'" not in src or "m.era = 'grid'" not in src:
        bad.append("未按桶日期分派 legacy/grid 映射")

    # 库内实证：生效日前后各取一天，确认新/旧口径分别成立（白名单全品种）
    try:
        eff = _SESSION_GRID_EFFECTIVE if "_SESSION_GRID_EFFECTIVE" in globals() else "2026-12-16"
        legacy_bad = int(c.scalar("""
            SELECT count(*) FROM l1_mkt.bar_30m b
            JOIN l3_ref.tradable_variety tv
              ON b.symbol = tv.variety_code || '888' AND tv.effective_to IS NULL
            JOIN LATERAL (
              SELECT sum(x.volume) v FROM l1_mkt.bar_15m x
              WHERE x.symbol=b.symbol AND x.bucket = ANY(ARRAY[
                (timezone('Asia/Shanghai',b.bucket)::date + time '11:30') AT TIME ZONE 'Asia/Shanghai',
                (timezone('Asia/Shanghai',b.bucket)::date + time '13:45') AT TIME ZONE 'Asia/Shanghai'])
            ) a ON true
            WHERE b.bucket::time='13:45' AND b.bucket::date = :d AND a.v <> b.volume
        """, d="2026-12-15") or 0)
        grid_bad = int(c.scalar("""
            SELECT count(*) FROM l1_mkt.bar_30m b
            JOIN l3_ref.tradable_variety tv
              ON b.symbol = tv.variety_code || '888' AND tv.effective_to IS NULL
            JOIN LATERAL (
              SELECT sum(x.volume) v FROM l1_mkt.bar_15m x
              WHERE x.symbol=b.symbol AND x.bucket = ANY(ARRAY[
                (timezone('Asia/Shanghai',b.bucket)::date + time '11:00') AT TIME ZONE 'Asia/Shanghai',
                (timezone('Asia/Shanghai',b.bucket)::date + time '11:15') AT TIME ZONE 'Asia/Shanghai',
                (timezone('Asia/Shanghai',b.bucket)::date + time '11:30') AT TIME ZONE 'Asia/Shanghai'])
            ) a ON true
            WHERE b.bucket::time='11:15' AND b.bucket::date = :d AND a.v <> b.volume
        """, d="2026-12-18") or 0)
        obs.append(f"旧口径12-15不符 {legacy_bad}/38；新口径12-18不符 {grid_bad}/38")
        if legacy_bad or grid_bad:
            bad.append("库内口径实证失败（映射表与实际数据不符）")
    except Exception as e:  # noqa: BLE001
        return False, label, " ".join(obs) or "—", f"库内核查失败 {type(e).__name__}: {str(e)[:120]}"
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261221-02")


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


def _c_cross_tf_chunk_prune(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261210-04：跨周期一致性校验必须显式产出 timestamptz 目标戳。

    2026-12-10 实证：旧写法 `b.bucket::date + p::time` 产出 timestamp(无时区)，
    与 timestamptz 的 bucket 比较时 TimescaleDB 运行时 chunk 剪枝失效
    （Chunks excluded=0，单品种单字段 3327ms）；显式 `AT TIME ZONE 'Asia/Shanghai'`
    后 Chunks excluded=90（82ms，约 40x）。5 天窗口白名单 A/B：96.21s -> 24.41s，
    输出逐字一致。本守卫静态钉死写法，防回退到慢查询形态。
    """
    label = "跨周期校验显式 timestamptz 目标戳（TimescaleDB chunk 剪枝生效）"
    p = (Path(__file__).resolve().parents[2] / "scripts" / "validate"
         / "check_cross_tf_consistency.py")
    src = p.read_text(encoding="utf-8", errors="ignore") if p.is_file() else ""
    bad: list[str] = []
    if "AT TIME ZONE 'Asia/Shanghai'" not in src:
        bad.append("缺少显式 AT TIME ZONE 'Asia/Shanghai'（chunk 剪枝会失效）")
    if "timezone('Asia/Shanghai', b.bucket)::date" not in src:
        bad.append("缺少显式时区取日期（依赖 session TimeZone 不可靠）")
    # 旧写法：ARRAY(SELECT b.bucket::date + p::time FROM unnest —— 必须被清除。
    if "ARRAY(SELECT b.bucket::date + p::time FROM unnest" in src:
        bad.append("仍存在旧 timestamp 写法（CL-20261210-04 已证伪，会退回 516s 慢查询）")
    obs = (f"explicit_tz={'AT TIME ZONE' in src} "
           f"tz_date={'timezone(' in src} "
           f"old_form={'ARRAY(SELECT b.bucket::date + p::time FROM unnest' in src}")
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


# ---------------------------------------------------------------- 因子表统计健康 (CL-20261216-15)
def _c_factor_stats_healthy(c: Ctx) -> tuple[bool, str, str, str]:
    """因子表 UPSERT 高频写，统计陈旧会让 autovacuum 阈值失效。

    2026-12-16 实证：l2_adj.factor_value 真实 282 万行，但
    pg_stat_user_tables.n_live_tup 漂到 3421、n_dead_tup 累到 12 万，
    autovacuum 按 50+0.2*3421 算阈值永远触不到，从未 VACUUM/ANALYZE。
    VACUUM ANALYZE 后 n_live 恢复 282 万、死元组归零、表仅读写 1 页（无真实臈胀）——
    根因是统计失真而非物理臈胀。此守卫监控死元组占比与
    统计时间，避免再次静默退化（warn 级：潜在风险非当前故障）。
    """
    label = '因子表统计健康（死元组占比与分析新鲜度）'
    bad: list[str] = []
    obs: list[str] = []
    try:
        row = c.rows(
            "SELECT n_live_tup, n_dead_tup, last_analyze, last_autoanalyze "
            "FROM pg_stat_user_tables "
            "WHERE schemaname='l2_adj' AND relname='factor_value'")
        if not row:
            return False, label, "统计缺失", "找不到 l2_adj.factor_value 统计行"
        live, dead, la, loaa = row[0]
        live, dead = int(live or 0), int(dead or 0)
        tot = live + dead
        ratio = dead / tot if tot else 0.0
        obs.append(f"死元组 {dead}/{tot}={ratio:.1%}")
        if ratio > 0.2 and dead > 50000:
            bad.append(f"死元组占比 {ratio:.1%} 超过 20%（{dead} 行），需 VACUUM ANALYZE")
        last = max((x for x in (la, loaa) if x is not None), default=None)
        obs.append(f"last_analyze={last}")
        if last is None:
            bad.append("从未 ANALYZE，统计行数会漂移导致 autovacuum 阈值失效")
        elif (c.scalar("SELECT now()") - last).days > 7:
            bad.append(f"统计超过 7 天未刷新（{last}）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"检查失败 {type(exc).__name__}: {str(exc)[:120]}")
    return not bad, label, " / ".join(obs), "；".join(bad)

# ---------------------------------------------------------------- 守卫盲区闭合 (CL-20261111-09)
def _c_l2_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """L2 后复权层对口径内 38 主连必须保持新鲜（CL-20261111-09）。

    V5X 直接读 l2_adj.bar_*m_ba。此前守卫只锁 BA 的「形状」——
    BAR-GRID-VALID（网格标签 + BA⊆L1）、VAR-L2-NO-INDEX（不含 8888）、
    BA-NONPOSITIVE-GUARDED（负价可反解）——**从不查 BA 的新鲜度**。
    一旦 sp_build_l2_back_adjusted / back_adjusted_rebuild 的 BA 段卡住，
    L2 会**静默滞后**：V5X 拿到过时复权价，而 L0/L1 全部断言仍 PASS。
    这正是用户点名的「L2 新鲜度盲区」。

    判据：口径内主连(*888) 在 l2_adj.bar_60m_ba 的最新**已收盘**桶，与同一组在
    l1_mkt.bar_60m 的最新**已收盘**桶，交易日口径缺口必须 = 0。BA 由 L1 同轮重建
    （back_adjusted_rebuild 每日 02:55/11:55/15:55 调 sp_build_l2_back_adjusted），
    正常应同桶；落后 ≥1 个交易日即 FAIL。窗口 14 天 + 口径视图集合，
    依赖 Timescale chunk 剪枝，不碰 l0 大表。

    ★ CL-20261125-03：两侧必须加 ``bucket <= now()`` 排除**未收盘在途桶**。
    L1 收盘链会提前预建未来标签桶（实测 10:00 / 11:15 / 14:15，14:15 仅 28 品种），
    这些桶此刻 V5X 根本不会消费——它有 ``cap=now`` + ``complete_max`` + 合法网格
    标签三重门，只吃已收盘且分钟到齐的 bar。原实现用 ``max(bucket)`` 把在途桶当
    基准，导致每日 09:10（L1 预建 10:00 桶、BA 停在昨夜 23:00）38 品种全判落后、
    定点 FAIL；逐品种核对 09:10 前已收盘桶其实 BA 全部覆盖（31 个有桶品种 matched，
    7 个农产品夜盘不交易两侧都无桶），是**哨兵口径误报**，不是 V5X 读到过时价。
    若去掉该过滤，误报立刻复发——这是本断言的关键前提，勿删。
    """
    # 逐品种取数（CL-20261111-11 修正粒度）：原实现用聚合 max(bucket) 比对，
    # 37 个品种新鲜、1 个滞后一周仍然 PASS——盲区并未真正闭合。改为逐 symbol。
    rows = c.rows("""
        WITH sc AS (
          SELECT symbol FROM l3_ref.v_tradable_scope
          WHERE symbol ~ '^[A-Za-z]+888$'
        ),
        -- CL-20261215-03：L1 基准截到「最近一次 BA 重建作业成功完成时刻」。
        -- BA 由 back_adjusted_rebuild（每日 02:55/11:55/15:55）从 L1 同轮重建，
        -- 两次重建之间 L1 盘中继续推进而 BA 原地不动是**设计内滞后**；旧口径拿
        -- 实时 L1 当基准，日盘 11:15 起 38 品种全部假红。截到重建完成时刻后：
        -- BA 落后于上次重建点 = 重建真的卡死（保留原判据语义），盘中推进不算。
        l1 AS (
          SELECT b.symbol, max(b.bucket) AS mx
          FROM l1_mkt.bar_60m b JOIN sc ON sc.symbol = b.symbol
          WHERE b.bucket >= now() - interval '14 days'
            AND b.bucket <= COALESCE(
                  (SELECT max(coalesce(finished_at, started_at))
                   FROM ops.scheduled_task_run
                   WHERE task_id = 'back_adjusted_rebuild'
                     AND status = 'success'
                     AND started_at > now() - interval '2 days'),
                  now())   -- 重建流水缺失时退化为实时口径
            AND b.bucket <= now()   -- CL-20261125-03: 排除未收盘在途桶
          GROUP BY 1
        ),
        ba AS (
          SELECT b.symbol, max(b.bucket) AS mx
          FROM l2_adj.bar_60m_ba b JOIN sc ON sc.symbol = b.symbol
          WHERE b.bucket >= now() - interval '14 days'
            AND b.bucket <= now()   -- CL-20261125-03: 同上，两侧口径对齐
          GROUP BY 1
        )
        SELECT sc.symbol, l1.mx, ba.mx
        FROM sc LEFT JOIN l1 ON l1.symbol = sc.symbol
                      LEFT JOIN ba ON ba.symbol = sc.symbol
        ORDER BY 1
    """)
    if not rows:
        return False, "口径内 888 主连集合可用", "l3_ref.v_tradable_scope 无 888 主连", (
            "口径视图为空 → 见 VAR-SCOPE-WIRED")
    l1_rows = [(s, m) for s, m, _ in rows if m is not None]
    ba_rows = [(s, m) for s, _, m in rows if m is not None]
    if not l1_rows:
        return False, "L1 主连基准可用", "口径内 888 近 14 天无 L1 数据", (
            "L1 本身断更（见 DATA-L0-LAYERS-FRESH），BA 无基准可比")
    if not ba_rows:
        return False, "L2 后复权层有口径内数据", "BA 近 14 天无口径内 888 数据", (
            "BA 完全空 → V5X 读不到任何复权价（CL-20261107 收口后不应发生）")
    base = max(m for _, m in l1_rows)
    days = [r[0] for r in c.rows(
        "SELECT DISTINCT trade_date FROM futures_rule "
        "WHERE trade_date <= CURRENT_DATE ORDER BY trade_date DESC LIMIT 120")]

    def _td(ts):
        d = ts.date()
        if ts.hour < 3:                      # 夜盘跨零点归前一自然日
            d = d - timedelta(days=1)
        prev = None
        for x in sorted(days):
            if x <= d:
                prev = x
            else:
                break
        return prev

    label = "口径内 888 主连 BA 与 L1 同交易日（缺口 0，逐品种）"
    base_d = _td(base)
    if base_d is None:
        # 交易日真源不可用 → 退回小时口径（容忍盘中滞后，但跨日必报）
        lagging = [(s, m1, m2) for s, m1, m2 in rows
                   if m1 is None or m2 is None
                   or (m1 - m2).total_seconds() > 48 * 3600]
        ok = not lagging
        obs = (f"L1 最新 {base:%m-%d %H:%M}，{len(rows)} 品种中 BA 滞后 "
               f"{len(lagging)} 个（降级到小时口径）")
        det = "" if ok else (
            "BA 落后 L1 >48h 或缺失：" + ",".join(s for s, _, _ in lagging[:12])
            + " → V5X 对这些品种读过时复权价")
        return ok, label, obs, det

    lagging = []
    for sym, m1, m2 in rows:
        if m1 is None or m2 is None:
            lagging.append((sym, m1, m2, None))
            continue
        d1, d2 = _td(m1), _td(m2)
        if d1 is None or d2 is None:
            continue
        gap = sum(1 for x in days if d2 < x <= d1)
        if gap:
            lagging.append((sym, m1, m2, gap))
    ok = not lagging

    def _fmt(v):
        return "无" if v is None else f"{v:%m-%d %H:%M}"

    obs = (f"L1 最新 {base:%m-%d %H:%M}；{len(rows)} 个口径品种中 BA 落后 "
           f"{len(lagging)} 个")
    det = "" if ok else (
        f"BA 落后 L1 的品种 {len(lagging)} 个："
        + ",".join(f"{s}(L2={_fmt(m2)}/L1={_fmt(m1)})"
                   for s, m1, m2, _ in lagging[:12])
        + " → V5X 对这些品种读过时复权价，而 L0/L1 全部断言仍全绿（静默失效）")
    return ok, label, obs, det


def _c_l0_realtime_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """实时 akshare_1min 主连采集须覆盖最近完整交易日全部 53 主连（CL-20261111-09）。

    调度器成功判据是「作业函数没抛异常」（apscheduler EVENT_JOB_EXECUTED），
    而采集/合成脚本会把子进程非 0 退出只记 logger.warning（与
    CL-20261110-14 / OPS-ROLL-YIELD-ZERO-LOUD 同源缺陷）。于是作业「成功」
    却没产出新数据 → 假绿。本断言**不从 job 状态判健康**，而是直接验证
    「数据真落地」：

      最近一个**已收盘**交易日的 continuous 层 src='akshare_1min'
      须覆盖 cloud.yaml 全部 53 主连，且每品种当日桶数 ≥ 100
      （实测 2026-11-10 分布 p0=219/中位345/最大555，留足容差；
      低于 100 即视为该主连采集静默失效）。任一主连零写入 = 该品种
      主连/指数/BA 全链路断更，而采集作业仍记 success（假绿）。

    窗口化（仅查 target 当日）+ 53 主连集合（string_to_array 传参），
    不碰 l0 全表。
    """
    days = [r[0] for r in c.rows(
        "SELECT DISTINCT trade_date FROM futures_rule "
        "WHERE trade_date < CURRENT_DATE ORDER BY trade_date DESC LIMIT 3")]
    if not days:
        return False, "官方交易日历可用", "futures_rule 无已收盘交易日", (
            "先跑 scripts/seed_futures_rule.py")
    target = days[0]
    mains = [v + "888" for v in c.cfg_products]
    if not mains:
        return False, "cloud.yaml 主连可读", "无主连配置", "main_contracts 为空"
    csv = ",".join(mains)
    lo, hi = _sh_day_utc_bounds(target)
    row = c.rows("""
        WITH mv AS (SELECT unnest(string_to_array(:csv, ',')::text[]) AS symbol),
        per AS (
          SELECT b.symbol, count(*) AS n
          FROM l0_raw.minute_bar b JOIN mv ON b.symbol = mv.symbol
          WHERE b.layer = 'continuous' AND b.src = 'akshare_1min'
            AND b.ts >= :lo AND b.ts < :hi
          GROUP BY 1
        )
        SELECT (SELECT count(*) FROM mv),
               (SELECT count(*) FROM per WHERE n >= 100),
               (SELECT coalesce(array_agg(mv.symbol ORDER BY mv.symbol),
                                ARRAY[]::text[])
                  FROM mv WHERE mv.symbol NOT IN
                        (SELECT symbol FROM per WHERE n >= 100))
    """, csv=csv, lo=lo, hi=hi)
    scope_n, active_n, missing = (row[0] if row else (0, 0, []))
    missing = list(missing or [])
    ok = scope_n >= 1 and not missing
    obs = (f"基准日 {target}: 实时主连覆盖 {active_n}/{scope_n}"
           + (f"；缺席 {', '.join(missing[:12])}" if missing else ""))
    det = "" if ok else (
        f"实时 akshare_1min 在 {target} 漏采 {len(missing)} 个主连 → 这些品种"
        "主连/指数/BA 全链路断更，而采集作业仍记 success（假绿）")
    return ok, "实时主连采集覆盖最近完整交易日全部 53 主连", obs, det


#: 必须纳入压缩体系的 bar hypertable（CL-20261111-14）。
#: 这 6 张长期 compression_enabled=f / 无策略 / 不在存量压缩 SQL 里，合计 5.4 GB。
_COMPRESS_TARGETS: tuple[tuple[str, str], ...] = (
    ("l1_mkt", "bar_15m"), ("l1_mkt", "bar_30m"), ("l1_mkt", "bar_60m"),
    ("l2_adj", "bar_15m_ba"), ("l2_adj", "bar_30m_ba"), ("l2_adj", "bar_60m_ba"),
)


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


# ---------------------------------------------------------------- 隐形问题四项 (CL-20261112-04)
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


def _c_l0_src_audit(c: Ctx) -> tuple[bool, str, str, str]:
    """L0 跨源冲突必须**真能**留痕（CL-20261112-06 P0-1）：验行为，不验挂载。

    ★ 旧版是假绿：只验「077 的 AFTER UPDATE 触发器挂在 282 处、函数体含
      OLD.src/NEW.src」，于是 PASS 了一整轮审计。但常态写入全是
      ON CONFLICT (symbol,ts) DO NOTHING / COPY，**从不产生 UPDATE**，
      审计表实测 0 行 —— 典型的「触发器挂了没人触发」。

    现在锁三层「此刻可判定」的事实：
      ① 行为探针：TEMP 表挂 ops.fn_log_l0_src_conflict，同键不同 src 冲突
         必须留痕、同 src 重跑不得重复；独立事务 ROLLBACK，零副作用；
      ② 真接线：BEFORE INSERT 触发器覆盖全部 chunk、函数按 TG_RELID 查旧行；
         CL-20261215-17 起两条采集链对**同源近期修订值**改 DO UPDATE，但仍必须
         保留跨源 keep-first 前提：入库前 filter_cross_src_occupied + UPDATE
         WHERE src 相同；跨源冲突仍不产生 UPDATE，探针前提成立；
      ③ 审计表当前行数（仅观测，不拿历史流水凑 PASS）。
    """
    label = "L0 跨源冲突真可审计（行为探针 + 写入路径真接线）"
    bad, obs = [], []

    # ① 行为探针：独立连接 + 独立事务，绝不污染守卫主 session
    try:
        from app.core.db import get_engine

        probe = {"s": "R3GUARD", "t": "2026-11-12 10:00+08"}
        with get_engine().connect() as conn:
            tx = conn.begin()
            try:
                conn.execute(text(
                    "CREATE TEMP TABLE _r3_probe ("
                    "symbol text NOT NULL, ts timestamptz NOT NULL, "
                    "src text, layer text, PRIMARY KEY (symbol, ts))"))
                conn.execute(text(
                    "CREATE TRIGGER _r3_probe_trg BEFORE INSERT ON _r3_probe "
                    "FOR EACH ROW EXECUTE FUNCTION ops.fn_log_l0_src_conflict()"))
                conn.execute(text(
                    "INSERT INTO _r3_probe VALUES (:s,:t,'src_a','continuous')"), probe)
                conn.execute(text(
                    "INSERT INTO _r3_probe VALUES (:s,:t,'src_b','continuous') "
                    "ON CONFLICT (symbol,ts) DO NOTHING"), probe)
                conn.execute(text(
                    "INSERT INTO _r3_probe VALUES (:s,:t,'src_a','continuous') "
                    "ON CONFLICT (symbol,ts) DO NOTHING"), probe)
                rows = conn.execute(text(
                    "SELECT attempted_src, kept_src FROM ops.l0_src_conflict "
                    "WHERE symbol=:s"), probe).fetchall()
                got = [(str(r[0]), str(r[1])) for r in rows]
                if got != [("src_b", "src_a")]:
                    bad.append(f"冲突留痕行为异常（得到 {got}）")
                else:
                    obs.append("行为探针 src_b→src_a 留痕 / 同src不重复")
            finally:
                tx.rollback()
    except Exception as exc:  # noqa: BLE001
        bad.append(f"行为探针失败 {type(exc).__name__}: {str(exc)[:140]}")

    # ② 挂载覆盖 + 函数体 + 常态写入路径
    try:
        n_chunk = int(c.scalar(
            "SELECT count(*) FROM timescaledb_information.chunks "
            "WHERE hypertable_schema='l0_raw' AND hypertable_name='minute_bar'") or 0)
        n_trg = int(c.scalar(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname='trg_l0_src_conflict' AND NOT tgisinternal") or 0)
        if n_trg < max(1, n_chunk):
            bad.append(f"BEFORE INSERT 触发器覆盖不足 {n_trg}/{n_chunk} chunk")
        else:
            obs.append(f"触发器覆盖 {n_trg}/{n_chunk} chunk")
        body = str(c.scalar("""
            SELECT pg_get_functiondef(p.oid) FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname='ops' AND p.proname='fn_log_l0_src_conflict'
        """) or "")
        if not body:
            bad.append("缺 ops.fn_log_l0_src_conflict（migration 078 未执行）")
        else:
            for token in ("TG_RELID", "NEW.src", "l0_src_conflict", "ON CONFLICT"):
                if token not in body:
                    bad.append(f"冲突函数缺关键判据 {token}")
            if all(t in body for t in ("TG_RELID", "NEW.src", "l0_src_conflict")):
                obs.append("函数按 TG_RELID 查旧 src")
        root = Path(__file__).resolve().parents[2]
        for rel, tokens in (
            ("app/ingest/minute_collector.py",
             ("on_conflict_do_update", "filter_cross_src_occupied",
              "_MINUTE_BAR.c.src == ex.src")),
            ("app/ingest/contract_minute_collector.py",
             ("DO UPDATE", "filter_cross_src_occupied",
              "mb.src = EXCLUDED.src")),
        ):
            src = (root / rel).read_text(encoding="utf-8", errors="ignore")
            if not all(t in src for t in tokens):
                bad.append(f"{rel} 同源修订更新丢了跨源 keep-first 前提"
                           "（src 匹配 / 跨源预过滤缺失）")
            else:
                obs.append(f"{rel.split('/')[-1]} 同源修订+跨源keep-first")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"接线查询失败 {type(exc).__name__}: {str(exc)[:140]}")

    # ③ 当前审计状态（观测）
    try:
        n = int(c.scalar("SELECT count(*) FROM ops.l0_src_conflict") or 0)
        obs.append(f"已留痕 {n} 个跨源冲突键")
    except Exception as exc:  # noqa: BLE001
        obs.append(f"审计表不可读({type(exc).__name__})")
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
        code = Path(__file__).read_text(encoding="utf-8", errors="ignore")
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




# ---------------------------------------------------------------- 主力合约反解口径（CL-20261112-11）
def _load_main_contract_infer():
    """加载每日推断脚本的实现，守卫与写入方共用同一段 MAD 口径（避免两处漂）。"""
    import importlib.util  # noqa: PLC0415

    path = Path(__file__).with_name("infer_main_contract.py")
    spec = importlib.util.spec_from_file_location("_qhyc_main_contract_infer", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _c_daily_derived_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261118-01：日频派生链必须**绝对**新鲜，且收敛链路真实存在。

    11-18 实证：``spot_basis``(17:10) 因 akshare 当日现货数据晚发布而只写了
    3 个交易日，``main_contract_map``(18:10) 与 ``dim_main_contract_inferred``
    (18:30) 由它派生，三表一起停在 11-17。既有 ``DATA-MAIN-CONTRACT-INFER-FRESH``
    只比较 inferred 相对 map 的日期，**两表同步落后时仍 PASS**（09:10 实测全绿）——
    与 ``_c_calendar_fresh`` 记录的「相对比较会一起瞎」是同一失效模式。

    本断言三条都衡量「此刻」，不靠历史流水衰减：
      1. 以 ``futures_rule`` 交易日真源 + ``settle_cutoff_hour`` 算出应就绪交易日，
         三张派生表各自的最新日与当日有效行数都必须达标（绝对基准，不互相比）；
      2. 日历播种 ``cfg_calendar_seed_meta`` 近 30h 内更新，防真源与数据同步落后；
      3. 收敛脚本 / ``require_today`` / 主作业留痕 / DB 作业字典全部真实接线
         （坑 #7：表建了没人读、字典改了宿主没改，都会让「已生效」只是一句话）。
    """
    label = "日频派生链绝对新鲜且收敛链路真实存在"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from app.ops.alerting import AlertConfig, _expected_trade_day, _trading_days

        cfg = AlertConfig()
        days = _trading_days(c.session)
        if not days:
            return False, label, "futures_rule 无交易日", (
                "交易日真源不可用，无法选定期望日；先跑 seed_futures_rule.py")
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        expected = _expected_trade_day(days, now, cfg.settle_cutoff_hour)
        obs.append(f"expected={expected} now={now:%H:%M} cutoff={cfg.settle_cutoff_hour}")

        # 绝对闸门：真源本身停更时，相对比较会与三表一起落后
        seed_fresh = bool(c.scalar(
            "SELECT updated_at >= now() - interval '30 hours' "
            "FROM cfg_calendar_seed_meta WHERE key='seeded_through'"))
        obs.append(f"seed_fresh={seed_fresh}")
        if not seed_fresh:
            bad.append("日历播种超 30h 未更新 → 绝对基准可能与数据同步落后"
                       "（CL-20261112-04 B-3）")

        tables = (
            ("spot_basis", "l0_raw.spot_basis", "report_date", None),
            ("main_contract_map", "l3_ref.main_contract_map", "trade_date", None),
            ("inferred", "l3_ref.dim_main_contract_inferred", "trade_date",
             "inferred_symbol IS NOT NULL"),
        )
        for name, tbl, col, extra in tables:
            where = f" WHERE {extra}" if extra else ""
            mx = c.scalar(f"SELECT max({col}) FROM {tbl}{where}")
            n = int(c.scalar(
                f"SELECT count(*) FROM {tbl} WHERE {col} = :d"
                + (f" AND {extra}" if extra else ""), d=expected) or 0)
            obs.append(f"{name}={mx}/{n}行")
            if mx is None or mx < expected:
                bad.append(f"{name} 最新 {mx} 落后于应就绪交易日 {expected}")
            elif n < 30:
                bad.append(f"{name} 在 {expected} 仅 {n} 行（应 >=30）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/真源失败 {type(exc).__name__}: {str(exc)[:160]}")

    # 真实引用：防「脚本没挂调度 / fail-loud 被移除 / 表建了没人读」
    srcs = {
        "scripts/ops/reconcile_daily_derived.py": (
            "require_today=True", "collect_spot_basis",
            "infer_main_contract.py", "--apply", "MIN_ROWS"),
        "app/ingest/spot_basis.py": ("require_today", "today_rows"),
        "app/scheduler.py": ("daily_derived_reconcile", "当日 0 行"),
    }
    for rel, needles in srcs.items():
        p = root / rel
        if not p.is_file():
            bad.append(f"缺 {rel}")
            continue
        src = p.read_text(encoding="utf-8", errors="ignore")
        miss = [n for n in needles if n not in src]
        if miss:
            bad.append(f"{rel} 缺关键接线 {miss}")
    rows = c.rows(
        "SELECT enabled, schedule FROM ops.scheduled_task "
        "WHERE task_id='daily_derived_reconcile'")
    if not rows:
        bad.append("ops.scheduled_task 缺 daily_derived_reconcile 字典行")
    else:
        enabled, sched = rows[0][0], str(rows[0][1] or "")
        obs.append(f"字典 enabled={enabled} cron={sched}")
        if enabled is not True:
            bad.append("收敛作业未 enabled")
        parts = sched.split()
        try:
            hhmm = int(parts[1]) * 60 + int(parts[0])
        except (ValueError, IndexError):
            hhmm = -1
            bad.append("收敛作业 schedule 不是 5 段 cron")
        # 必须晚于 18:30 反推、早于 21:00 告警阈值
        if hhmm >= 0 and not (18 * 60 + 30 < hhmm < 21 * 60):
            bad.append(f"收敛作业 {sched} 不在 (18:30, 21:00) 窗口内")
        inf = c.scalar(
            "SELECT schedule FROM ops.scheduled_task "
            "WHERE task_id='infer_main_contract_daily'")
        try:
            pi = str(inf or "").split()
            inf_hhmm = int(pi[1]) * 60 + int(pi[0])
            if hhmm >= 0 and hhmm <= inf_hhmm:
                bad.append("收敛作业未晚于 infer_main_contract_daily（依赖链倒挂）")
        except (ValueError, IndexError):
            bad.append("infer_main_contract_daily 的 schedule 无法解析")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_main_contract_infer_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-11：反推字典必须跟上交易日，且**写入链路真实存在**。

    根因不是「表没数据」，是「写入方从未进仓库 / 未挂调度」：表停在 2026-09-30，
    而 ``roll_policy._resolve_inferred`` 用 ``trade_date <= d ORDER BY DESC`` 静默
    回退，26/50 品种反解到陈旧合约且零告警。所以本断言同时验三件「此刻」的事：

    1. 最新反推日期 == main_contract_map 最新交易日，且当日行数足够（覆盖率）；
    2. 执行层 ``app/execution/roll_policy.py`` 仍**真实引用**这张表（表建了没人读）；
    3. 写入脚本 + 作业字典登记仍在（防「修完一次，写入方又消失」）。
    """
    label = "主力反推字典新鲜且写入链路真实存在"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    try:
        d_map = c.scalar("SELECT max(trade_date) FROM l3_ref.main_contract_map")
        d_inf = c.scalar("SELECT max(trade_date) FROM l3_ref.dim_main_contract_inferred")
        obs.append(f"map={d_map} inferred={d_inf}")
        if d_map is None:
            bad.append("main_contract_map 为空，无可判定基准")
        else:
            if d_inf is None or d_inf < d_map:
                bad.append(f"反推字典落后于最新交易日 {d_map}"
                           "（执行层会静默回退到陈旧合约）")
            n = c.scalar(
                "SELECT count(*) FROM l3_ref.dim_main_contract_inferred "
                "WHERE trade_date=:d AND inferred_symbol IS NOT NULL", d=d_map)
            obs.append(f"当日有效行={n}")
            if int(n or 0) < 30:
                bad.append(f"最新交易日仅 {n} 行，覆盖不足（应 >=30）")

        # 2) 真实引用（执行层反解真源不许被悄悄改成 underlying）
        rp = (root / "app" / "execution" / "roll_policy.py").read_text(
            encoding="utf-8", errors="ignore")
        if ("dim_main_contract_inferred" not in rp
                or "inferred_symbol" not in rp
                or (rp.count("_resolve_inferred(")
                    + rp.count("_resolve_inferred_with_date(")) < 2):
            bad.append("roll_policy.py 不再真实读取反推字典（表建了没人读）")
        else:
            obs.append("roll_policy 真实引用")

        # 3) 写入链路
        ip = root / "scripts" / "ops" / "infer_main_contract.py"
        if not ip.exists():
            bad.append("缺 scripts/ops/infer_main_contract.py（写入方再次消失）")
        else:
            isrc = ip.read_text(encoding="utf-8", errors="ignore")
            if ("INSERT INTO l3_ref.dim_main_contract_inferred" not in isrc
                    or "--apply" not in isrc):
                bad.append("推断脚本不再写入反推字典或丢失 --apply 开关")
            else:
                obs.append("写入脚本在库")
        job = c.scalar(
            "SELECT enabled FROM ops.scheduled_task "
            "WHERE task_id=:t", t="infer_main_contract_daily")
        if job is not True:
            bad.append("ops.scheduled_task 缺 infer_main_contract_daily 或未启用")
        else:
            obs.append("作业字典已登记")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/读源码失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_main_contract_follow(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-11：行为级对拍——重算「888 当日实际所跟合约」并与字典逐品种比。

    不查历史流水，只对 **main_contract_map 最新交易日** 重跑一次分钟序列 MAD 判定。
    单点收盘价相等不可用（akshare 主连与具体合约是两条独立序列，14:15 snapshot
    可差 4~13 点），必须按整日序列算平均绝对差。这样「888 换月滞后」「映射表写错」
    「推断表被改成 underlying 硬填」三种漂移都会被抓到。
    """
    label = "888 主连实际跟随合约与反推字典逐品种一致"
    bad: list[str] = []
    obs: list[str] = []
    try:
        d = c.scalar("SELECT max(trade_date) FROM l3_ref.main_contract_map")
        if d is None:
            return False, label, "无交易日", "main_contract_map 为空"
        mod = _load_main_contract_infer()
        recomputed = mod.infer_for_date(c.session, d)
        obs.append(f"{d} 可判定 {len(recomputed)} 品种")
        if len(recomputed) < 30:
            bad.append(f"可判定品种仅 {len(recomputed)}（分钟数据未到齐或窗口口径被改）")
        # 无 888 主连分钟数据的品种走 underlying 兜底。CL-20261216-14：
        # 旧判据 n_fb>5 是 11-12 按当时实测 3 个品种定的硬编码阈值，2026-09-13
        # 配置已剔除 15 个小流动性品种（含 CJ/EC/LU/PG/PR/PS），它们本就不采
        # 888 主连；EC 于 12-15 新进 map 使兜底 5→6 触发误报。改为口径判据：
        # 兜底品种必须全部是「未纳采」品种（不在 cloud.yaml main_contracts）；
        # 任何配置内品种走兜底，才是真的 888 主连分钟采集链断了。
        fb = [it for it in recomputed if it["method"] == "fallback_underlying"]
        cfg_fb = sorted({it["variety_code"] for it in fb} & c.cfg_products)
        obs.append(f"兜底 {len(fb)} 品种(其中应采集 {len(cfg_fb)})")
        if cfg_fb:
            bad.append(f"应采集品种走兜底 {len(cfg_fb)} 个: {','.join(cfg_fb[:8])}：888 主连分钟采集链断")
        bad_fb = [it["variety_code"] for it in recomputed
                  if it["method"] == "fallback_underlying"
                  and it["inferred_symbol"] != it["mapped_symbol"]]
        if bad_fb:
            bad.append(f"兜底行未采用当日 underlying: {','.join(bad_fb[:8])}")
        stored = {r[0]: r[1] for r in c.rows(
            "SELECT variety_code, inferred_symbol "
            "FROM l3_ref.dim_main_contract_inferred WHERE trade_date=:d", d=d)}
        obs.append(f"字典当日 {len(stored)} 行")
        missing = [it["variety_code"] for it in recomputed
                   if it["variety_code"] not in stored]
        mismatch = [f"{it['variety_code']}:字典={stored[it['variety_code']]}"
                    f"/实际={it['inferred_symbol']}"
                    for it in recomputed
                    if it["variety_code"] in stored
                    and stored[it["variety_code"]] != it["inferred_symbol"]]
        if missing:
            bad.append(f"缺 {len(missing)} 行: {','.join(missing[:8])}")
        if mismatch:
            bad.append(f"跟随判定不符 {len(mismatch)} 个: {'; '.join(mismatch[:8])}")
        if not (missing or mismatch):
            obs.append("逐品种一致")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"行为对拍失败 {type(exc).__name__}: {str(exc)[:160]}")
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


_L0_SESSION_DAY_SQL = (
    "CASE WHEN extract(hour FROM (run_at AT TIME ZONE 'Asia/Shanghai')) < 3 "
    "THEN ((run_at AT TIME ZONE 'Asia/Shanghai') - interval '1 day')::date "
    "ELSE (run_at AT TIME ZONE 'Asia/Shanghai')::date END"
)


def _l0_session_day(c: Ctx) -> tuple[date | None, str]:
    """返回「最近一个应有 continuous 采集的交易日」及日历诊断。

    CL-20261115-01：两条 L0 断言原用 ``run_at > now() - interval '24 hours'``
    的硬窗 —— 周末/长假必然零轮次，把「今天休市」误判成「采集停摆」。
    本函数改以 ``futures_rule`` 交易日历（含节假日排除）定目标交易日；
    夜盘跨零点由调用方用 :data:`_L0_SESSION_DAY_SQL` 归属到前一交易日。

    ★ 防「守卫骗人」：日历若长期未播种，d 会永远停在旧日期，窗口里的历史
    审计仍存在 → 断言永远 PASS、检测能力归零。故 lag > 10 天返回诊断串，
    由调用方计入 bad（催办补播种），绝不静默退化成永远绿。
    """
    from zoneinfo import ZoneInfo

    now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now_sh.date()
    # CL-20261216-03：_L0_SESSION_DAY_SQL 将 00:00-02:59 的审计行归属前一日历日
    # （夜盘跨零点口径），旧实现凌晨仍取 futures_rule max(trade_date<=today)=当日
    # → 凌晨手跑守卫必然「零审计」假 FAIL（OPS-L0-CROSS-SRC-QUIET / OPS-L0-REPLAY-BOUNDED）。
    # 与 SQL 同口径：凌晨 3 点前锚定前一日。
    anchor = today - timedelta(days=1) if now_sh.hour < 3 else today
    rows = c.rows(
        "SELECT max(trade_date) FROM futures_rule "
        "WHERE trade_date <= :d", d=anchor
    )
    d = rows[0][0] if rows else None
    if d is None:
        return None, "futures_rule 交易日历为空：无法判定应有采集的交易日"
    lag = (today - d).days
    if lag > 10:
        return d, (
            f"交易日历最后播种 {d}，距今 {lag} 天，需补播种"
            f"（否则断言窗口永远停在旧日期，检测能力归零）")
    return d, ""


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


def _c_l0_eod_reconcile(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-09：15:20 日终作业必须真跑过、缺口为零、无校验异常。

    判据来自结果表 ``ops.l0_eod_check``（主表聚合），**不依赖作业流水 success**
    —— 本项目已多次出现「脚本挂了仍记 success」。目标交易日按上海时间计算：
    工作日 15:20 之后取当天，否则回退到上一个工作日。
    """
    from datetime import time as _time
    from zoneinfo import ZoneInfo

    label = "日终全天校验按期产出且缺口为零（CL-20261112-09）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        d = now.date()
        if d.weekday() >= 5 or now.time() < _time(15, 20):
            d -= timedelta(days=1)
            while d.weekday() >= 5:
                d -= timedelta(days=1)
        obs.append(f"目标交易日={d}")
        r = c.rows(
            "SELECT count(*), coalesce(sum(n_missing), 0), "
            "       coalesce(sum(n_inserted), 0), "
            "       count(*) FILTER (WHERE status='error'), "
            "       count(*) FILTER (WHERE status='no_source') "
            "FROM ops.l0_eod_check WHERE trade_date=:d",
            d=d,
        )
        n_rows, n_missing, n_inserted, n_error, n_no_source = (
            tuple(r[0]) if r else (0, 0, 0, 0, 0)
        )
        obs.append(
            f"结果行={n_rows} 缺失={n_missing} 已补={n_inserted} "
            f"error={n_error} no_source={n_no_source}"
        )
        if int(n_rows or 0) == 0:
            bad.append(f"{d} 无日终校验结果：作业从未跑过或整体失败")
        if int(n_error or 0) > 0:
            bad.append(f"{n_error} 个品种校验抛异常（status=error）")
        # n_missing 是 reconcile 复查后的**残留**缺口，不是补前缺口。
        if int(n_missing or 0) > 0:
            bad.append(f"补缺后仍有 {int(n_missing)} 个缺失键未落地")
        job = c.scalar(
            "SELECT enabled FROM ops.scheduled_task "
            "WHERE task_id='l0_eod_reconcile'"
        )
        if job is not True:
            bad.append("ops.scheduled_task 缺 l0_eod_reconcile 或未启用")
        else:
            obs.append("作业字典已登记启用")
        root = Path(__file__).resolve().parents[2]
        sched = (root / "app" / "scheduler.py").read_text(
            encoding="utf-8", errors="ignore"
        )
        if 'id="l0_eod_reconcile"' not in sched or "_l0_eod_reconcile_job" not in sched:
            bad.append("scheduler.py 不再注册日终作业（字典有、代码没了）")
        else:
            obs.append("调度器真实注册")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/读源码失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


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


# ------------------------------------------------ 5m 策略九条守卫（CL-20261121-04/05/06）
#: 研究收敛后的 10 品种池（证据加固报告：FG/SR 主仓、EB 次仓、7 卫星）。
#: 新增/删除品种必须同步改这里、CL 台账与本列表，避免"守卫盯的池≠策略跑的池"。
FIVE_MIN_POOL = (
    "EB888", "SR888", "FG888", "JD888", "MA888",
    "M888", "UR888", "PP888", "A888", "BU888",
)
try:
    _FIVE_MIN_ROOT = Path(__file__).resolve().parents[2]
except (NameError, IndexError):  # 支持通过 stdin 在生产容器内跑单次只读校验
    _FIVE_MIN_ROOT = Path.cwd()


def _5m_switch(c: Ctx, key: str) -> bool:
    try:
        rows = c.rows("SELECT enabled FROM cfg_feature_switch WHERE switch_key = :k", k=key)
        return bool(rows[0][0]) if rows else False
    except Exception:  # noqa: BLE001  表不存在 = 开关未落地 = 按关闭处理
        return False


def _repo_src(*parts: str) -> str:
    """读仓库内源码文本（相对项目根），供「真实引用」类断言使用。"""
    p = _REPO_ROOT.joinpath(*parts)
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def _5m_fn(src: str, name: str) -> str:
    """从源码文本截取顶层函数体（到下一个顶层 def 为止），供定点接线断言。"""
    i = src.find(f"def {name}(")
    if i < 0:
        return ""
    j = src.find("\ndef ", i + 1)
    return src[i:j if j > 0 else len(src)]


def _5m_calls(src: str, func_name: str, callee: str) -> bool | None:
    """AST 判定：顶层函数 ``func_name`` 内是否有对 ``callee`` 的真实调用（忽略注释）。

    找不到函数返回 None（调用方按失败处理）；无调用返回 False。
    """
    try:
        tree = ast.parse(src)
    except Exception:  # noqa: BLE001
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == func_name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    fn = getattr(sub.func, "id", None) or getattr(sub.func, "attr", None)
                    if fn == callee:
                        return True
            return False
    return None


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


def _5m_src(*parts: str) -> str:
    p = _FIVE_MIN_ROOT.joinpath(*parts)
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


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


def _c_review_duplicates_controlled(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-09：5m 落单、EVX 状态机与研究指标各自单一真源。"""
    sched = _5m_src("app", "scheduler.py")
    engine = _5m_src("app", "strategies", "five_min", "engine.py")
    metrics = _5m_src("app", "research", "trade_metrics.py")
    ab = _5m_src("app", "research", "ab_framework.py")
    fusion = _5m_src("app", "backtest", "fusion_backtest.py")
    v5x = _5m_src("app", "backtest", "v5x_backtest.py")
    checks = {
        "shared_order_helper": "def _submit_five_min_sim_order(" in sched,
        "single_submit_endpoint": sched[:sched.find("def _five_min_exit_job(")].count("submit_sim_order(req)") == 1,
        "white_uses_helper": '_submit_five_min_sim_order(\n                it, pool_id="5m-sim"' in sched,
        "s2_uses_helper": '_submit_five_min_sim_order(\n                it, pool_id="5m-s2-sim"' in sched,
        "evx_single_state_machine": "update_evx_stop(evx_plan" in engine
                                     and "decide_evx(" in engine
                                     and "bars_held=k - fill_i)" in engine
                                     and "fav = (px - fill_px)" not in engine,
        "metrics_module": all(f"def {name}" in metrics for name in
                              ("profit_factor", "win_rate", "max_drawdown", "max_drawdown_pct")),
        "ab_uses_metrics": "from app.research.trade_metrics import" in ab,
        "fusion_uses_metrics": "from app.research.trade_metrics import" in fusion,
        "v5x_uses_metrics": "from app.research.trade_metrics import" in v5x,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m落单/EVX状态机/研究指标单一真源", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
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


def _c_s2_manual_backtest_repro(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-14：人工组合回测必须在发布分支可复现且成交价口径可切换。

    曾经只有研究分支 b2ce65a 有这三个文件，已部署分支无法重跑小样本验证的依据；
    且回测 next_open 与实盘 signal_close 代理口径未声明就混用。二者都固化为断言。
    """
    repo = _FIVE_MIN_ROOT
    m = repo / "app" / "research" / "s2_manual_portfolio.py"
    cli = repo / "scripts" / "ops" / "ab_s2_manual.py"
    t = repo / "tests" / "test_s2_manual_portfolio.py"
    checks = {
        "module_present": m.exists(),
        "cli_present": cli.exists(),
        "test_present": t.exists(),
    }
    if all(checks.values()):
        src = m.read_text(encoding="utf-8", errors="ignore")
        cs = cli.read_text(encoding="utf-8", errors="ignore")
        checks.update({
            "dual_mode": 'entry_price_mode: str = "next_open"' in src
                         and '"signal_close"' in src and '"next_open"' in src,
            "default_conservative": 'entry_price_mode: str = "next_open"' in src
                                    and 'item.open[fill_idx]' in src
                                    and 'item.close[i] if entry_price_mode == "signal_close"' in src,
            "mode_validated": "entry_price_mode 仅 next_open/signal_close" in src,
            "cli_switch": '"--entry-price-mode"' in cs and "choices=(\"next_open\", \"signal_close\")" in cs,
            "disclosure": "两种口径不可混用" in cs and "真实对账以用户上传成交记录为准" in cs,
        })
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "s2 manual backtest reproducible with declared fill-price mode",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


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


# ------------------------------------------------ CL-20261126-02 合约清单新鲜度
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


def _intraday_gap_ok(cont, contract, now, max_gap_min: float = 90.0,
                     cont_age_max_min: float = 30.0) -> tuple[bool, str]:
    """采集活跃度内的 contract/continuous 落后判据（纯函数，供行为对拍）。"""
    if cont is None:
        return False, "continuous 窗口内无数据"
    age_min = (now - cont).total_seconds() / 60.0
    if age_min > cont_age_max_min:
        return True, f"continuous 已停 {age_min:.0f}min，非活跃窗口"
    if contract is None:
        return False, "contract 窗口内无数据"
    gap_min = (cont - contract).total_seconds() / 60.0
    if gap_min > max_gap_min:
        return False, f"contract 落后 continuous {gap_min:.0f}min"
    return True, f"lag={gap_min:.0f}min"


def _c_contract_intraday_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """采集时段内 contract 层必须跟平 continuous（CL-20261126-02）。

    ``DATA-L0-LAYERS-FRESH`` 按交易日判 gap=0d，抓不到「同一交易日内 contract
    停更 11 小时」——11-25 22:03 到 11-26 09:37 实证。本条只在采集时段内
    判定；连续层自身停超时交由其他守卫，避免重复报红。
    """
    try:
        from app.ingest.trading_window import is_collection_window  # noqa: PLC0415
        in_window = bool(is_collection_window())
    except Exception:  # noqa: BLE001  取不到时段判据时不跳过，按 DB 实况判
        in_window = True
    if not in_window:
        return True, "采集时段内 contract 落后 continuous <=90min", \
            "非采集时段，跳过", ""

    try:
        now_db = c.scalar("SELECT now()")
        row = c.rows(
            "SELECT max(ts) FILTER (WHERE layer='continuous'), "
            "       max(ts) FILTER (WHERE layer='contract') "
            "FROM l0_raw.minute_bar WHERE ts >= now() - interval '2 days'")[0]
        cont, contract = row[0], row[1]
        task_on = c.scalar(
            "SELECT enabled FROM ops.scheduled_task WHERE task_id='cron_fetch_1min'")
    except Exception as exc:  # noqa: BLE001
        return False, "采集时段内 contract 落后 continuous <=90min", \
            "查询失败", f"{type(exc).__name__}: {exc}"

    ok, why = _intraday_gap_ok(cont, contract, now_db)
    problems = [] if ok else [why]
    base = now_db.replace(minute=0, second=0, microsecond=0)
    stale_ok, _ = _intraday_gap_ok(base, base - timedelta(minutes=200), base)
    fresh_ok, _ = _intraday_gap_ok(base, base - timedelta(minutes=30), base)
    behavior = (not stale_ok) and fresh_ok
    if not behavior:
        problems.append("行为对拍失败（陈旧/正常未分开）")
    if not task_on:
        problems.append("cron_fetch_1min 字典未启用")
    observed = (f"continuous={cont} contract={contract} {why}; "
                f"behavior={behavior}; task_enabled={task_on}")
    return not problems, "采集时段内 contract 落后 continuous <=90min", observed, \
        ("；".join(problems) if problems else "")


# ------------------------------------------------ 模型权重口径（CL-20261129-06/07/08）
def _weights_src(*parts: str) -> str:
    """读仓库内文件源码（缺失返回空串，由调用方判 FAIL）。"""
    try:
        f = Path(__file__).resolve().parents[2].joinpath(*parts)
        return f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
    except Exception:  # noqa: BLE001
        return ""


def _vetoed_weight_models() -> set[str]:
    """config 中显式 <=0 权重的模型（语义：仅注册、不投票）。"""
    try:
        from app.core.config import get_settings  # noqa: PLC0415

        w = get_settings().yaml.predict.weights or {}
        return {str(k) for k, v in w.items() if v is not None and float(v) <= 0.0}
    except Exception:  # noqa: BLE001
        return set()


def _c_ml_weight_db_no_override_zero(c: Ctx) -> tuple[bool, str, str, str]:
    """DB 月更不得把 config 明示 <=0 的模型提权（实证 xgb_pool 曾被写成 0.2333）。

    两层断言：
      1) 源码：engine/backtest 走 ``merge_model_weights``（config 否决），月更跳过 veto 模型；
      2) 状态：``public.model_weights`` 不得存在 veto 模型的行（历史脏值）。
    """
    svc = _weights_src("app", "engine", "service.py")
    bte = _weights_src("app", "backtest", "engine.py")
    wts = _weights_src("app", "backtest", "weights.py")
    if not svc or not wts:
        return False, "DB 权重不得提权 config 否决模型", "源码缺失", "service.py 或 weights.py 不存在"

    checks = {
        "merge_fn": "def merge_model_weights(" in svc,
        "svc_uses_merge": "weights = merge_model_weights(weights, db_w)" in svc,
        "bt_uses_merge": "merge_model_weights(weights, db_w)" in bte,
        "veto_fn": "def vetoed_models(" in wts,
        "monthly_skips": "if model in vetoed:" in wts,
        "monthly_purges": "delete(ModelWeight).where(ModelWeight.model.in_" in wts,
    }
    bad = [k for k, v in checks.items() if not v]

    vetoed = sorted(_vetoed_weight_models())
    state = "config 不可读（跳过状态断言）"
    try:
        rows = c.rows(
            "SELECT model, weight FROM public.model_weights WHERE model = ANY(:ms)",
            ms=vetoed,
        )
        if vetoed:
            dirty = [f"{m}={w}" for m, w in rows]
            state = f"veto={vetoed} 表内行={len(rows)}"
            if dirty:
                bad.append("db_rows:" + ",".join(dirty))
        else:
            state = "无 veto 模型"
    except Exception as e:  # noqa: BLE001
        state = f"状态查询失败({type(e).__name__})"

    ok = not bad
    return ok, "DB 权重不得提权 config 否决模型（xgb_pool 保持 0）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + " | " + state, \
        ("" if ok else "违规：" + ";".join(bad))


def _c_ml_zero_weight_inert(c: Ctx) -> tuple[bool, str, str, str]:
    """权重 <=0 的模型不得参与任何融合（幅度/波动中位数、participated_models）。

    实证：``active`` 曾只按 ``signaled`` 过滤，权重 0 仅在方向投票里乘 0，
    但 still 以中位数污染 ``ret_point/ret_low/ret_high``（pooled 分类器恒返回 0.0）。
    """
    svc = _weights_src("app", "engine", "service.py")
    if not svc:
        return False, "零权重模型不参与融合", "service.py 缺失", "无法判定"
    checks = {
        "voting_set": "voting = [o for o in active if float(weights.get(o.name, 1.0)) > 0.0]" in svc,
        "median_uses_voting": "points = sorted(o.ret_point for o in voting)" in svc,
        "vol_uses_voting": "vols = [o for o in voting if o.vol_forecast is not None]" in svc,
        "participated_voting": '"participated_models": [o.name for o in voting]' in svc,
        "empty_raises": "无正权重模型可融合" in svc,
        "diag_field": "zero_weight_signaled" in svc,
    }
    bad = [k for k, v in checks.items() if not v]
    ok = not bad
    return ok, "零权重模型不参与融合（幅度/波动/参与名单一致）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("" if ok else "缺失：" + ",".join(bad))


def _c_ml_gate_monitor_params(c: Ctx) -> tuple[bool, str, str, str]:
    """门控漂移监控参数与接线（只告警、不干预交易；CL-20261129-08）。"""
    src = _weights_src("app", "ops", "alerting.py")
    if not src:
        return False, "门控漂移监控已接线且参数合规", "alerting.py 缺失", "无法判定"
    try:
        from app.ops import alerting  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        return False, "门控漂移监控已接线且参数合规", "导入失败", f"{type(e).__name__}: {e}"

    want = {
        "GATE_DRIFT_MODEL": "xgb_pool",
        "GATE_DRIFT_MIN_ACC": 0.50,
        "GATE_DRIFT_MIN_SAMPLES": 200,
        "GATE_DRIFT_MAX_RUNS": 4,
        "GATE_DRIFT_STALE_DAYS": 21,
    }
    got = {}
    bad = []
    for k, v in want.items():
        val = getattr(alerting, k, None)
        got[k] = val
        if val != v:
            bad.append(f"{k}={val}!={v}")
    wired = "_check_gate_model_drift(session, cfg)" in src
    if not wired:
        bad.append("未注册进 check_all")
    ok = not bad
    return ok, "门控漂移监控已接线且参数合规", \
        " ".join(f"{k}={v}" for k, v in got.items()) + f" wired={wired}", \
        ("" if ok else "异常：" + ";".join(bad))


def _c_ml_shadow_logged(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-10：零权重模型的每日预测必须真的落到 ops.model_shadow_pred。

    为什么值得一条 block 守卫：``xgb_pool`` 权重为 0、被排除出 ``voting``，
    它的 p_up 只在内存里出现过一次。若哪天有人"顺手"把 ``_log_shadow_predictions``
    的调用删掉（或忘了传 ``data_as_of``），日频监控会**静默退回周更源**——
    告警仍然能报，但滞后一周，而且没人知道源换了。这正是本项目头号缺陷类型：
    代码看起来在，实际没接线。

    冷启动豁免：表刚建、还没有成交日样本时只观察不阻断（predict 是否在跑由
    ``OPS-TASK-STATUS-SOURCE`` / 心跳守卫负责，不在这里重复判定）。
    但表非空却停更超过 ``GATE_DRIFT_STALE_DAYS`` → 说明接线后断了，必须报。
    """
    label = "零权重模型每日预测已落 ops.model_shadow_pred（日频真 OOS 源）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]

    # ★ 报告列宽只有 26 字符（主表 r.observed[:26]），关键数字必须排在前面，
    #   否则"样本=57"会被切成"样本=5"，运维读起来像只覆盖了 5 个品种。
    try:
        if not c.scalar("SELECT to_regclass('ops.model_shadow_pred')::text"):
            bad.append("缺 ops.model_shadow_pred（migration 093 未执行）")
            return False, label, "表缺失", "；".join(bad)
        n, latest = c.rows(
            "SELECT count(*)::int, max(as_of_date) FROM ops.model_shadow_pred"
        )[0]
        if int(n or 0) == 0:
            obs.append("样本=0(冷启动)")
        else:
            age = c.scalar(
                "SELECT (current_date - max(as_of_date))::int "
                "FROM ops.model_shadow_pred")
            obs.append(f"样本={int(n)} 最新={latest} 滞{age}d")
            if age is not None and int(age) > 21:
                bad.append(f"影子预测已停更 {age} 天（接线后中断，日频源失效）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"影子表数据检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    try:
        svc = (root / "app" / "engine" / "service.py").read_text(
            encoding="utf-8", errors="ignore")
        if "ops.model_shadow_pred" not in svc:
            bad.append("service.py 未写入 ops.model_shadow_pred（影子源不存在）")
        elif "_log_shadow_predictions" not in svc:
            bad.append("缺 _log_shadow_predictions 函数体")
        elif "data_as_of" not in svc:
            bad.append("未传 data_as_of（会按墙钟日结算，周末/盘后错位）")
        else:
            obs.append("_ensemble 接线")
        if "p_up" not in svc:
            bad.append("影子写入未用原始 p_up（反推会丢精度）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"service.py 检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_ml_gate_drift_daily_source(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-10：门控漂移告警必须真读日频源，且保留周更兜底。

    只锁"接线的形状"：日频判定函数存在、周更判定函数存在、调度器真的先日频再
    周更。判据阈值本身由 ``ML-XGB-GATE-MONITOR-PARAMS``（info）覆盖，避免两处
    重复维护同一组常量。
    """
    label = "门控漂移告警真读日频影子源且保留周更兜底"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    try:
        al = (root / "app" / "ops" / "alerting.py").read_text(
            encoding="utf-8", errors="ignore")
        if "ops.model_shadow_pred" not in al:
            bad.append("alerting 未读 ops.model_shadow_pred（仍是纯周更口径）")
        else:
            obs.append("日频源已接线")
        for fn in ("_gate_drift_daily_series", "_judge_gate_drift_daily",
                   "_judge_gate_drift_weekly", "_check_gate_model_drift"):
            if f"def {fn}(" not in al:
                bad.append(f"缺 {fn}")
        if "_judge_gate_drift_daily(model, daily)" not in al:
            bad.append("调度器未调用日频判定")
        if "_judge_gate_drift_weekly(session, cfg)" not in al:
            bad.append("周更兜底未接线（冷启动期会无判定）")
        if "源=日频影子OOS" not in al or "源=周更回测" not in al:
            bad.append("告警文案未标注数据源（两口径会被混读）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"alerting.py 检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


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


def _c_res_ab_gates_enforced(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261130-01：A/B 四关框架真接线，且研究保持手工触发。

    为什么用 AST 而不是 grep 字符串：注释里写 ``evaluate(...)`` 也能骗过文本
    匹配。这里要求适配器**真的 import + 真的调用**框架函数，并要求文档列出
    四关与复核命令；同时禁止把 A/B 脚本注册进调度器（研究脚本挂 cron 会
    静默变成「生产口径」，CL-20261129-12 的 spool 事故就是这么来的）。
    """
    label = "A/B 研究四关框架已接线且保持手工触发"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    fw = root / "app" / "research" / "ab_framework.py"
    required = ("full_pool", "concentration", "parameter_sensitivity", "yearly")
    if not fw.exists():
        bad.append("缺 app/research/ab_framework.py")
    else:
        src = fw.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(src)
            funcs = {n.name for n in ast.walk(tree)
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for fn in ("evaluate", "verify_bundle", "write_bundle", "summarize_trades"):
                if fn not in funcs:
                    bad.append(f"框架缺函数 {fn}")
            assigns = {t.id for n in ast.walk(tree)
                       if isinstance(n, ast.Assign)
                       for t in n.targets if isinstance(t, ast.Name)}
            assigns |= {n.target.id for n in ast.walk(tree)
                        if isinstance(n, ast.AnnAssign)
                        and isinstance(n.target, ast.Name)}
            if "REQUIRED_GATES" not in assigns:
                bad.append("REQUIRED_GATES 未定义（四关可被悄悄少做一关）")
        except SyntaxError as exc:
            bad.append(f"框架语法错误 {exc}")
        missing = [k for k in required if f'"{k}"' not in src]
        if missing:
            bad.append(f"框架缺关卡 token {missing}")
        obs.append(f"四关{len(required)}/4·token在位")

    adapter = root / "scripts" / "ops" / "ab_v5x_stop_struct.py"
    if not adapter.exists():
        bad.append("缺 V5X A/B 适配器脚本")
    else:
        try:
            tree = ast.parse(adapter.read_text(encoding="utf-8", errors="ignore"))
            imports = {a.name for n in ast.walk(tree)
                       if isinstance(n, ast.ImportFrom)
                       and n.module == "app.research.ab_framework"
                       for a in n.names}
            calls = {n.func.id for n in ast.walk(tree)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            for name in ("evaluate", "write_bundle", "VariantRun"):
                if name not in imports:
                    bad.append(f"适配器未 import {name}（只是嘴上说复用）")
            for name in ("evaluate", "write_bundle"):
                if name not in calls:
                    bad.append(f"适配器未调用 {name}")
            obs.append("V5X适配器已接线")
        except SyntaxError as exc:
            bad.append(f"适配器语法错误 {exc}")

    # 协议放 app/research 而不是 docs/：容器只 bind mount app/scripts/tests，
    # 文档放 docs/ 时守卫在容器内看不到（本轮真实踩过）。
    doc = root / "app" / "research" / "AB_PROTOCOL.md"
    if not doc.exists():
        bad.append("缺 app/research/AB_PROTOCOL.md（研究纪律没有落文档）")
    else:
        txt = doc.read_text(encoding="utf-8", errors="ignore")
        miss = [k for k in required if k not in txt]
        if miss:
            bad.append(f"研究协议缺关卡说明 {miss}")
        if "app.research.ab_framework verify" not in txt:
            bad.append("研究协议缺 verify 复核命令")

    sched = (root / "app" / "scheduler.py").read_text(
        encoding="utf-8", errors="ignore")
    if "ab_v5x" in sched:
        bad.append("A/B 脚本被注册进调度器：研究必须手工触发")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _frontend_bundles_api_key(src: str) -> bool:
    """CL-20261216-18：仅在非注释代码中识别 VITE_API_KEY 的真实读取。

    误报背景：api.jsx 顶部整改说明注释含 ``VITE_API_KEY``，旧守卫的朴素
    子串匹配把「说明注释」当成「打包密钥」，使 block 守卫常驻 FAIL。
    这里先剥离 ``//`` 行注释与 ``/* */`` 块注释，再匹配构建期注入入口：
      import.meta.env.VITE_API_KEY / import.meta.env["VITE_API_KEY"]
      process.env.VITE_API_KEY    / process.env["VITE_API_KEY"]
    纯文案字符串不算打包；Dockerfile 的 ARG/ENV 注入仍由调用方原样拦截。
    """
    import re

    text = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return bool(re.search(
        r"(?:import\.meta\.env|process\.env)\s*"
        r"(?:\.\s*VITE_API_KEY|\[\s*['\"]VITE_API_KEY['\"]\s*\])",
        text,
    ))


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


def _c_data_smooth_ext_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-20/22：平滑主连延伸必须真产出、够新鲜、且被特征链路引用。

    三缺一都算失败：
      ① 配置主连品种全部有 ``src='csv_smooth_ext'`` 延伸行（防「作业空转」——
         2026-12-16 实证 85 品种全 skipped、DB 里 0 行）；
      ② 延伸段最新日期距今天 ≤ 5 天（与 load_canonical_series 的 3 天回退门同量级，
         留 2 天周末余量），防「写了一次就不再延伸」；
      ③ ``load_canonical_series`` 仍读 ``MainContinuous``（真引用，防口径回退到
         akshare_daily 后延伸行成了孤儿表）。
    """
    label = "平滑主连延伸真产出 + 新鲜 + 特征链路真引用"
    bad: list[str] = []
    expected = "配置品种全有 csv_smooth_ext 行且≤5天"

    # ① + ②：DB 直查（窗口化，只查延伸源，避免全表扫）
    try:
        rows = c.rows(f"""
            SELECT product, max(trade_date) AS latest
            FROM public.main_continuous
            WHERE src = 'csv_smooth_ext'
            GROUP BY product
        """)
        ext = {str(r[0]): r[1] for r in rows}
        products = sorted(c.cfg_products)
        if not products:
            bad.append("配置主连品种为空（无法判定覆盖）")
        missing = [p for p in products if p not in ext]
        if missing:
            bad.append(f"{len(missing)}/{len(products)} 配置品种无延伸行: "
                       f"{','.join(missing[:8])}")
        now_sh = c.scalar("SELECT now() AT TIME ZONE 'Asia/Shanghai'")
        today = now_sh.date() if hasattr(now_sh, "date") else date.today()
        stale = []
        for p in products:
            d = ext.get(p)
            if d is None:
                continue
            dd = d.date() if hasattr(d, "date") else d
            if (today - dd).days > 5:
                stale.append(f"{p}={dd}")
        if stale:
            bad.append(f"{len(stale)} 品种延伸滞后>5天: {','.join(stale[:8])}")
        obs = (f"ext={len(ext)}/cfg={len(products)} "
               f"latest={max((str(v) for v in ext.values()), default='none')}")
    except Exception as e:  # noqa: BLE001
        bad.append(f"DB 校验失败 {type(e).__name__}: {e}")
        obs = "DB 校验异常"

    # ③：真引用 —— 特征链路仍从 MainContinuous 读 csv 平滑段
    root = Path(__file__).resolve().parents[2]
    pp = root / "app" / "features" / "pipeline.py"
    if not pp.exists():
        bad.append("缺 pipeline.py")
    else:
        src = pp.read_text(encoding="utf-8", errors="ignore")
        if "MainContinuous" not in src or "df_csv" not in src:
            bad.append("load_canonical_series 不再读 MainContinuous（延伸行成孤儿）")

    return (not bad), label, obs, ("" if not bad else "；".join(bad))


def _c_l1_no_future_bucket(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261217-01：L1/BA 不得有「无分钟数据支撑」的未来时间戳桶。

    60m/30m 网格没有 11:30 边界，上午尾段 11:15~11:30 曾被 day_case 吞到
    下午首边界，打上 14:15/13:45 的未来标签（实测 2026-12-17 38 品种）。
    这类桶 OHLCV 来自上午尾段、标签却在下午，会把 DATA-L0-LAYERS-FRESH 的
    base 拽到未来，也是错数据。

    判据必须区分「合法在途半截桶」（下午分钟正在推进、bucket 是终点标签，
    允许 bucket 略晚于 now）与「无源未来桶」（分钟数据还停在上午，桶却标下午）：
    对每个 bucket > now 的桶，取其品种在 L0 continuous 分钟的最新 ts，
    若 bucket - max(ts) > 90 分钟则认为无源（60m 桶允许在途领先最多 60min，
    留 30min 余量）。窗口化查询，不扫全表。
    """
    label = "L1/BA 无无源未来时间戳桶"
    # 每个品种 L0 分钟最新 ts（只看近 2 天，窗口化）
    mx = {}
    try:
        for sym, t in c.rows(
            "SELECT symbol, max(ts) FROM l0_raw.minute_bar "
            "WHERE layer='continuous' AND ts >= now() - interval '2 days' "
            "GROUP BY symbol"
        ):
            mx[sym] = t
    except Exception as exc:  # noqa: BLE001
        return False, label, f"L0 分钟查询失败 {type(exc).__name__}", "无法判定，不当成通过"

    bad = []
    obs = []
    for tbl, sch in (("bar_60m", "l1_mkt"), ("bar_30m", "l1_mkt"),
                     ("bar_60m_ba", "l2_adj"), ("bar_30m_ba", "l2_adj")):
        try:
            rows = c.rows(
                f"SELECT symbol, bucket FROM {sch}.{tbl} "
                "WHERE bucket > now() AND bucket >= now() - interval '1 day'"
            )
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{sch}.{tbl} 查询失败 {type(exc).__name__}")
            continue
        n_future = len(rows)
        n_nosource = 0
        for sym, bucket in rows:
            m = mx.get(sym)
            if m is not None and (bucket - m).total_seconds() > 90 * 60:
                n_nosource += 1
        obs.append(f"{sch}.{tbl}: future={n_future} nosource={n_nosource}")
        if n_nosource:
            bad.append(f"{sch}.{tbl} 有 {n_nosource} 根无源未来桶")
    detail = ("；".join(bad) + " → 检查 synthesizer/rebuild_bars_session 的 day_case "
              "上午尾段夹缝(CL-20261217-01) 是否回退") if bad else ""
    return (not bad), label, "; ".join(obs), detail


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
    guard_src = Path(__file__).read_text(encoding="utf-8")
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


def _c_s2_manual_tunnel_single(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-14：S2 回执只允许一个固定域名入口，遗留 quick tunnel 不得复活。

    实测（2026-12-14）：旧容器 qhyc-manual-tunnel（12-06 创建，unless-stopped）
    仍在公网服务 https://much-paradise-syntax-garbage.trycloudflare.com，
    / 与 /health 均 200（受保护接口 403）。固定域名 qh6688.ccwu.cc 本身正常。
    固定域名之外多一个未纳入守卫的公网入口，重启会自动复活 → 攻击面 + 排障混淆。

    三条判据：① setting.public_base_url 是固定域名且不含 trycloudflare；
    ② 仓库代码不得把 trycloudflare 当默认/兜底地址；③ 外部探测旧 quick URL
    必须不可达或非 200（可达 200 即视为遗留入口复活，block）。
    """
    bad: list[str] = []
    base = None
    try:
        base = c.scalar("SELECT public_base_url FROM manual_trading.setting LIMIT 1")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"读取 public_base_url 失败 {type(exc).__name__}")
    base = (base or "").strip()
    if not base.startswith("https://"):
        bad.append(f"public_base_url 非 https 固定域名：{base!r}")
    if "trycloudflare.com" in base:
        bad.append("public_base_url 指向临时 quick tunnel（重启即失效）")
    try:
        import subprocess as _sp

        src = _sp.run(
            ["grep", "-rlE",
             r"https?://[A-Za-z0-9._-]*trycloudflare\.com",
             "/app/app", "/app/scripts",
             "--exclude-dir=__pycache__", "--exclude-dir=.git"],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip().splitlines()
        # 允许出现在本守卫自身（负向探测串）；注释里提到 trycloudflare 不算违规，
        # 只有真实 URL 字面量才算「还在用临时隧道」。
        offenders = [p for p in src if "guard_invariants.py" not in p]
        if offenders:
            bad.append("仓库仍引用 trycloudflare：" + ", ".join(offenders[:4]))
    except Exception as exc:  # noqa: BLE001
        bad.append(f"静态 trycloudflare 扫描失败 {type(exc).__name__}")

    probe = "https://much-paradise-syntax-garbage.trycloudflare.com/health"
    code = None
    try:
        import urllib.request

        req = urllib.request.Request(
            probe, headers={"User-Agent": "Mozilla/5.0 (compatible; qhyc-guard)"})
        with urllib.request.urlopen(req, timeout=6) as resp:  # noqa: S310
            code = int(getattr(resp, "status", 200))
    except Exception as exc:  # noqa: BLE001 —— 不可达即预期（已下线）
        code = type(exc).__name__
    if code == 200:
        bad.append(f"遗留 quick tunnel 仍可达 200（{probe}）——公网入口复活")
    return (not bad), "S2回执仅固定域名入口且遗留quick tunnel不可达", (
        f"base={base[:48]} legacy_probe={code}"), (
        "" if not bad else "；".join(bad))


def _plf_clean_state(c: Ctx) -> tuple[bool | None, str]:
    """CL-20261224-01：判定 plf 派生数据处于「已清理」「在用」还是「半清半留」。

    返回 (state, detail)：
      True  → 6 张表全空，应切到清理态断言；
      False → 半清半留（异常，必须 fail）；
      None  → 6 张表均有数据，走原口径断言（后续如需恢复须另立 CL）。
    """
    counts = [int(x) for x in c.rows("""
        SELECT (SELECT count(*) FROM l3_ref.plf_mi_map),
               (SELECT count(*) FROM l3_ref.flow_margin_snapshot),
               (SELECT count(*) FROM l3_ref.flow_roll_gap_profile),
               (SELECT count(*) FROM l3_ref.flow_params),
               (SELECT count(*) FROM l3_ref.flow_plf_baseline),
               (SELECT count(*) FROM l3_ref.flow_plf_baseline_pervar)
    """)[0]]
    n_zero = sum(1 for x in counts if x == 0)
    if n_zero == 6:
        return True, "6 表全空"
    if n_zero == 0:
        return None, "6 表均有数据"
    return False, f"半清半留: {counts}"


def _c_plf_data_clean(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261224-01：plf 新入库/派生数据已清空，自动刷新停用，表结构与代码保留。

    若后续决定恢复 plf 数据，须另立 CL 修改本断言并恢复 6 条原口径守卫。
    """
    try:
        tbls = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref' AND table_name IN (
                'plf_mi_map','flow_margin_snapshot','flow_roll_gap_profile',
                'flow_params','flow_plf_baseline','flow_plf_baseline_pervar')
        """)
        en = c.scalar("""
            SELECT enabled::text FROM ops.scheduled_task WHERE task_id='cron_plf_mi_map_daily'
        """)
        state, detail = _plf_clean_state(c)
        ok = (tbls == 6 and en in ("f", "false", "0") and state is True)
        return ok, "plf 派生表全空、自动刷新已停用、表结构保留", \
            f"tables={tbls}/6, cron_enabled={en}, {detail}", (
                "" if ok else "plf 数据未清干净或自动刷新仍在；检查 CL-20261224-01 备份与 crontab")
    except Exception as exc:  # noqa: BLE001
        return False, "plf 派生数据已清理", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_data_caliber_single_side_2020(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261224-02：L0 同合约跨 2020-01-01 量仓无 2 倍单双边断层。

    窗口化查询 4 个代表合约（DCE/SHFE/CZCE 旧双边 + CFFEX 自始单边），
    禁止对 l0_raw.minute_bar 做全表 GROUP BY（历史上曾把生产库打到 OOM）。
    """
    rows = c.rows("""
        WITH b AS (
          SELECT symbol,
            avg(open_interest) FILTER (WHERE ts < '2019-12-31 16:00:00+00') AS oi_pre,
            avg(open_interest) FILTER (WHERE ts >= '2019-12-31 16:00:00+00') AS oi_post,
            sum(volume) FILTER (WHERE ts < '2019-12-31 16:00:00+00') AS vol_pre,
            sum(volume) FILTER (WHERE ts >= '2019-12-31 16:00:00+00') AS vol_post
          FROM l0_raw.minute_bar
          WHERE symbol IN ('M2005','RB2005','MA2005','IF2001')
            AND ts >= '2019-12-30 00:00:00+00' AND ts < '2020-01-04 00:00:00+00'
          GROUP BY symbol
        )
        SELECT symbol, round(oi_pre/NULLIF(oi_post,0),3), round(vol_pre/NULLIF(vol_post,0),3)
        FROM b ORDER BY symbol
    """)
    if len(rows) < 4:
        return False, "L0 代表合约跨 2020 量仓比 OI[0.85,1.15]/VOL[0.35,2.8]", \
            f"仅取到 {len(rows)} 个", "代表合约在跨年窗口缺失"
    # OI 是存量、跨年应近似连续；VOL 是流量、受元旦夜盘与真实放量影响，
    # 只设宽区间拦截 2 倍量纲断层，不做严格相等要求。
    bad = [(s, ro, rv) for s, ro, rv in rows
           if ro is None or rv is None
           or not (0.85 <= ro <= 1.15) or not (0.35 <= rv <= 2.8)]
    obs = ", ".join(f"{s}:OI={ro}/VOL={rv}" for s, ro, rv in rows)
    return (not bad), "L0 代表合约跨 2020 量仓比 OI[0.85,1.15]/VOL[0.35,2.8]", obs, (
        "" if not bad else f"跨年断层: {bad}；检查 CL-20261224-02 单边归一是否覆盖")


def _c_data_caliber_cross_year_oi(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261224-02：L1/L2 物化层与主连跨 2020 OI 连续（无 2 倍断层）。"""
    out, bad = [], []
    for tbl in ("l1_mkt.bar_60m", "l2_adj.bar_60m_ba"):
        pre, post = c.rows(f"""
            SELECT avg(open_interest) FILTER (WHERE bucket < '2019-12-31 16:00:00+00'),
                   avg(open_interest) FILTER (WHERE bucket >= '2019-12-31 16:00:00+00')
            FROM {tbl}
            WHERE symbol = 'M888'
              AND bucket >= '2019-12-30 00:00:00+00'
              AND bucket < '2020-01-04 00:00:00+00'
        """)[0]
        r = round(float(pre) / float(post), 3) if pre and post else None
        out.append(f"{tbl}={r}")
        if r is None or not (0.8 <= r <= 1.25):
            bad.append(f"{tbl}:{r}")
    return (not bad), "L1/L2 M888 跨 2020 OI 比 ∈ [0.8,1.25]", ", ".join(out), (
        "" if not bad else f"L1/L2 未按 CL-20261224-02 归一: {bad}")


def _c_data_caliber_loader_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261224-02：loader 按 (exchange, ts) 分段归一且 volume/OI 双列齐平，caliber_oi 列在位。"""
    try:
        src = (_REPO_ROOT / "scripts" / "load_local_csv_1min.py").read_text(
            encoding="utf-8", errors="ignore")
        has_factor = ("PRE2020_DOUBLE_EXCH" in src
                      and "SINGLE_SIDE_CUTOFF" in src
                      and "def _single_side_factor" in src
                      and src.count("fac = _single_side_factor(exchange, df[\"ts\"])") == 2)
        no_static_dce = ('vol = vol / 2.0' not in src
                         and 'if exchange == "DCE":' not in src)
        has_meta = ('"caliber_oi": "single_side"' in src
                    and '"caliber_oi",' in src)
        col = c.scalar("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema='l0_raw' AND table_name='minute_bar'
              AND column_name='caliber_oi'
        """)
        ok = has_factor and no_static_dce and has_meta and col == 1
        return ok, "loader 按 (exchange,ts) 分段归一 volume+OI，caliber_oi 列存在", \
            f"factor={has_factor}, no_static_dce={no_static_dce}, meta={has_meta}, col={col}", (
                "" if ok else "检查 CL-20261224-02 代码与 migration 122 是否已发布到生产")
    except Exception as exc:  # noqa: BLE001
        return False, "loader 单边口径接线", "检查失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_plf_mi_shadow_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-01（方案A）：盘立方影子映射表已建且被换月事件视图真实引用，规则口径钉死。

    防「表建了没人读」与「规则被悄悄改参数」：
      1. l3_ref.plf_mi_map / l3_ref.v_plf_mi_roll_events 存在；
      2. 视图定义真引用 plf_mi_map；
      3. 近 30 日 rule_k=2 且 rule_version='plf_vol_max_k2_v2'（CL-20261223-04 阈值 +2→+3）；
      4. 近 30 日白名单品种覆盖率 >= 95%（窗口化查询，禁止全表 GROUP BY）。
    """
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        wired = c.scalar("""
            SELECT count(*) FROM pg_views
            WHERE schemaname='l3_ref' AND viewname='v_plf_mi_roll_events'
              AND replace(lower(definition), ' ', '') LIKE '%l3_ref.plf_mi_map%'
        """)
        tbl = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref' AND table_name='plf_mi_map'
        """)
        if not tbl or not wired:
            return False, "影子表存在且被换月事件视图真实引用", \
                f"table={tbl} view_ref={wired}", "缺表或视图未引用 plf_mi_map"
        wl = sorted(c.whitelist)
        stat = c.rows("""
            SELECT                    count(*) FILTER (WHERE rule_k = 2
                                     AND rule_version = 'plf_vol_max_k2_v2') AS n_ok,
                   count(*) AS n_all,
                   count(DISTINCT product) AS n_prod
            FROM l3_ref.plf_mi_map
            WHERE trade_date >= CURRENT_DATE - 30
              AND product = ANY(:wl)
        """, wl=wl)
        n_ok, n_all, n_prod = stat[0]
        ok = (n_all > 0 and n_ok == n_all and n_prod >= max(1, int(len(wl) * 0.95)))
        return ok, "影子表被换月视图真实引用且近30日规则口径=vol_max K=2、覆盖>=95%白名单", \
            f"口径合规 {n_ok}/{n_all} 行, 品种 {n_prod}/{len(wl)}", (
                "" if ok else "规则口径漂移或近30日覆盖不足；执行 scripts/ops/build_plf_mi_map.py --apply")
    except Exception as exc:  # noqa: BLE001
        return False, "影子表被换月视图真实引用且规则口径钉死", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_plf_mi_shadow_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-01（方案A）：影子映射表最新交易日追平 contract_daily，且覆盖全部白名单。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        wl = sorted(c.whitelist)
        src_d = c.scalar("""
            SELECT max(trade_date) FROM l0_raw.contract_daily
            WHERE product = ANY(:wl) AND trade_date <= CURRENT_DATE
        """, wl=wl)
        m = c.rows("""
            SELECT max(trade_date), count(DISTINCT product) FILTER (WHERE trade_date = (SELECT max(trade_date) FROM l3_ref.plf_mi_map))
            FROM l3_ref.plf_mi_map WHERE product = ANY(:wl)
        """, wl=wl)
        map_d, n_prod = m[0]
        ok = (src_d is not None and map_d == src_d and n_prod >= len(wl))
        return ok, "影子映射最新日 == contract_daily 最新日且覆盖全部白名单", \
            f"map={map_d}({n_prod}/{len(wl)}) vs src={src_d}", (
                "" if ok else "影子层未追平；收盘后执行 scripts/ops/build_plf_mi_map.py --apply")
    except Exception as exc:  # noqa: BLE001
        return False, "影子映射最新日追平 contract_daily", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_contract_daily_clean(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-02：contract_daily 年份错标与别名重复行已单列工单并清理源表。

    1. 隔离表 l0_raw.contract_daily_dq_quarantine 存在（可回滚）；
    2. l0_raw.data_quality_flag 已单列 contract_year_mismatch / contract_alias_duplicate
       两类工单（suspect 保留复核单独记录）；
    3. 近 30 日窗口内无强证据年份错标、无 5 位短码别名重复（窗口化，禁全表 GROUP BY）。
    """
    try:
        q = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l0_raw' AND table_name='contract_daily_dq_quarantine'
        """)
        reasons = {r[0] for r in c.rows("""
            SELECT reason FROM l0_raw.data_quality_flag
            WHERE table_name='l0_raw.contract_daily'
              AND reason IN ('contract_year_mismatch','contract_year_suspect','contract_alias_duplicate')
            GROUP BY 1
        """)}
        bad = c.scalar("""
            WITH d AS (
                SELECT symbol, product, trade_date, open, high, low, close, volume, oi,
                    CASE
                        WHEN symbol ~ '[0-9]{4}$' THEN substring(symbol from '([0-9]{4})$')
                        WHEN symbol ~ '[0-9]{3}$' THEN
                            (floor(extract(year from trade_date)/10)::int % 10)::text
                            || substring(symbol from '([0-9]{3})$')
                        ELSE NULL END AS n4
                FROM l0_raw.contract_daily
                WHERE trade_date >= CURRENT_DATE - 30
            ), e AS (
                SELECT *, (n4::int/100 + 2000) AS yy, (n4::int % 100) AS mm
                FROM d WHERE n4 IS NOT NULL AND symbol !~ '(888|9998|9999)$'
            ), mirror AS (
                SELECT product, trade_date, open, high, low, close, volume, oi,
                       bool_or(yy BETWEEN extract(year from trade_date)::int - 3
                                      AND extract(year from trade_date)::int + 2
                               AND mm BETWEEN 1 AND 12) AS has_good
                FROM e GROUP BY 1,2,3,4,5,6,7,8
            )
            SELECT count(*) FROM e x
            LEFT JOIN mirror m USING (product, trade_date, open, high, low, close, volume, oi)
            WHERE (x.mm NOT BETWEEN 1 AND 12
                   OR x.yy < extract(year from trade_date)::int - 3
                   OR x.yy > extract(year from trade_date)::int + 3
                   OR (x.yy = extract(year from trade_date)::int + 3
                       AND coalesce(m.has_good, false)))
               OR (x.yy BETWEEN extract(year from trade_date)::int - 3
                            AND extract(year from trade_date)::int + 2
                   AND x.mm BETWEEN 1 AND 12
                   AND length(x.symbol) = 5
                   AND EXISTS (SELECT 1 FROM e y
                               WHERE y.product = x.product AND y.trade_date = x.trade_date
                                 AND y.n4 = x.n4 AND length(y.symbol) = 6))
        """)
        need = {"contract_year_mismatch", "contract_alias_duplicate"}
        ok = q >= 1 and need <= reasons and bad == 0
        return ok, "contract_daily 年份错标/别名重复已单列工单且近 30 日无脏行", \
            f"quarantine={q} reasons={sorted(reasons)} bad_30d={bad}", \
            ("" if ok else "运行 scripts/ops/fix_contract_daily_dq.py --apply 修复源表")
    except Exception as exc:  # noqa: BLE001
        return False, "contract_daily 无年份错标与别名重复", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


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


def _c_no_volume_sentinel(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-02：L0/L1/L2 不得存在负成交量（源 CSV 2^63 溢出成 INT64_MIN 的防复发）。"""
    label = "L0/L1/L2 无负成交量哨兵（INT64_MIN 溢出防复发）"
    tables = [
        "l0_raw.minute_bar",
        "l1_mkt.bar_5m", "l1_mkt.bar_15m", "l1_mkt.bar_30m", "l1_mkt.bar_60m",
        "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba", "l2_adj.bar_30m_ba", "l2_adj.bar_60m_ba",
    ]
    bad = []
    for t in tables:
        try:
            r = c.scalar(f"SELECT 1 FROM {t} WHERE volume < 0 LIMIT 1")
            if r is not None:
                bad.append(t)
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{t}:{type(exc).__name__}")
    return (not bad), label, ("9 张表无负成交量" if not bad else "存在负量"), (
        "；".join(bad) if bad else "CL-20261225-02 已清洗 AU888 2013-07-09 哨兵")


def _c_ohlc_self_consistent(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-03：L1/L2 存量 OHLC 自洽（high/low 覆盖 open/close）。"""
    label = "L1/L2 OHLC 自洽（high/low 覆盖 open/close）"
    tables = ["l1_mkt.bar_5m", "l1_mkt.bar_15m",
              "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba"]
    bad = []
    for t in tables:
        try:
            r = c.scalar(
                f"SELECT 1 FROM {t} WHERE high < greatest(open, close) "
                f"OR low > least(open, close) OR high < low LIMIT 1")
            if r is not None:
                bad.append(t)
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{t}:{type(exc).__name__}")
    return (not bad), label, ("4 张表自洽" if not bad else "存在违例"), (
        "；".join(bad) if bad else "CL-20261225-03 已清洗存量并备份")


def _c_amount_caliber_consistent(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-04：akshare 1min 新源无成交额，采集器须显式标 unavailable。

    2026-10-30 换源后 akshare 1min 不提供成交额，库默认 caliber_amt='true'
    导致 amount 全 NULL 却标「真实单边额」。根因修复在采集器写入
    ``caliber_amt='unavailable'``；存量标记沿用语义降级（不重写 870 万行压缩块），
    本断言同时防「amount 非 NULL 却标 unavailable」的倒挂。
    """
    label = "新源成交额口径显式降级（采集器 unavailable + 无倒挂）"
    root = _REPO_ROOT
    wired = []
    for rel in ("app/ingest/minute_collector.py",
                "app/ingest/contract_minute_collector.py"):
        p = root / rel
        txt = p.read_text(encoding="utf-8", errors="ignore") if p.exists() else ""
        if '"caliber_amt": "unavailable"' in txt:
            wired.append(rel)
    try:
        bad_n = c.scalar(
            "SELECT count(*) FROM l0_raw.minute_bar "
            "WHERE ts >= now() - interval '7 days' "
            "AND amount IS NOT NULL AND caliber_amt = 'unavailable'")
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    ok = len(wired) == 2 and int(bad_n or 0) == 0
    return ok, label, f"采集器接线 {len(wired)}/2 / 倒挂 {int(bad_n or 0)}", (
        "缺 caliber_amt='unavailable' 接线" if len(wired) != 2 else
        "存在 amount 非 NULL 却标 unavailable 的倒挂" if int(bad_n or 0) else
        "CL-20261225-04 已显式降级，存量语义同步降级")


def _c_guard_utc_semi_open(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-14：守卫按日过滤 l0_raw.minute_bar 必须走 UTC 半开区间。

    静态钉死写法 + 数据侧边界语义验证（防回退到 112 s/次的全表扫）。
    """
    label = "守卫分钟表按日过滤走 UTC 半开区间（CL-20261225-14）"
    src = Path(__file__).resolve().read_text(encoding="utf-8", errors="ignore")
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

def _c_s2_dual_track_recon_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-01：S2 三口径对账旁路表/脚本/作业/披露真实接线。

    防「表建了没人读」「口径声明了却没对账」：以已收盘且有真实订单的 plan
    为分母断言旁路覆盖率 100%，并静态钉死脚本不反写 public 交易表。
    """
    label = "S2 双轨口径对账接线与口径披露（CL-20261226-01）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "scripts/ops/s2_dual_track_recon.py").read_text(encoding="utf-8")
    bad: list[str] = []
    for token in ("live_fill", "signal_close", "next_open", "caliber_disclosed", "ops.s2_dual_track_recon"):
        if token not in src:
            bad.append(f"对账脚本缺少 {token}")
    for forbidden in ("INSERT INTO public.", "UPDATE public.", "DELETE FROM public."):
        if forbidden in src:
            bad.append(f"对账脚本越权写交易表：{forbidden}")
    cols = {r[0] for r in c.rows(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='ops' AND table_name='s2_dual_track_recon'")}
    need = {"live_pnl", "signal_close_pnl", "next_open_pnl", "caliber_disclosed",
            "is_baseline", "max_dev_r", "recon_status"}
    miss = sorted(need - cols)
    if miss:
        bad.append("旁路表缺列 " + ",".join(miss))
    job = c.scalar("SELECT enabled FROM ops.scheduled_task WHERE task_id='cron_s2_dual_track_recon'")
    if not job:
        bad.append("T+1 对账作业 cron_s2_dual_track_recon 未注册")
    row = c.rows("""
        SELECT count(*) FILTER (WHERE p.open_order_id IS NOT NULL AND p.close_order_id IS NOT NULL),
               count(*) FILTER (WHERE p.open_order_id IS NOT NULL AND p.close_order_id IS NOT NULL
                                  AND r.plan_id IS NOT NULL),
               count(*) FILTER (WHERE r.caliber_disclosed IS NOT TRUE)
        FROM public.five_min_exit_plan p
        LEFT JOIN ops.s2_dual_track_recon r ON r.plan_id = p.id
        WHERE p.status = 'CLOSED'
    """)
    denom, covered, undisclosed = (row[0] if row else (0, 0, 0))
    if denom and covered < denom:
        bad.append(f"已成交已收盘计划对账覆盖 {covered}/{denom}")
    if undisclosed:
        bad.append(f"口径未披露 {undisclosed} 行")
    return (not bad), label, f"covered={covered}/{denom} undisclosed={undisclosed} job={bool(job)}", (
        "" if not bad else "；".join(bad))

# ---------------------------------------------------------------------------
# CL-20261226-02 · 盘立方 10 类可迁移机制 → qhyc 工程协议守卫
# 合法来源：Skill 内置公开文档描述的机制与纪律，不含安装目录源码。
# ---------------------------------------------------------------------------
def _plf_src(c: Ctx, rel: str) -> str:
    return (Path(__file__).resolve().parents[2] / rel).read_text(encoding="utf-8", errors="ignore")


def _c_plf_mech01_capability(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#1 双端能力协商门禁：V5X 回测 API 强制附 git_sha/data_asof/profile。"""
    from app.api.routers.backtest import v5x_live_like_profile
    from app.ops.plf_protocol import get_git_sha
    src = _plf_src(c, "app/api/routers/backtest.py")
    bad = []
    if "capability_envelope" not in src or "require_capabilities" not in src:
        bad.append("回测端点未接线 capability_envelope / require_capabilities")
    env = v5x_live_like_profile()
    sha = get_git_sha()
    if sha in ("unknown", "unavailable") or not env.get("capability_ready"):
        bad.append(f"git_sha 不可用（{sha}），禁止以 unknown 通过版本关")
    if not {"git_sha", "data_asof", "profile", "capability_schema"} <= set(env):
        bad.append("v5x/profile 证据信封缺字段")
    return (not bad), "机制#1 能力协商门禁与回测证据信封", f"git_sha={sha} schema={env.get('capability_schema')}", "; ".join(bad)


def _c_plf_mech02_quota(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#2 原子配额与受理口径：DB 原子计次 + 不可重试错误不计次。"""
    from app.ops.plf_protocol import acquire_quota
    src = _plf_src(c, "app/ops/plf_protocol.py")
    bad = []
    if "ON CONFLICT (namespace, quota_key, day) DO UPDATE" not in src:
        bad.append("acquire_quota 非原子 UPSERT")
    if "charge=False" not in src or "non_chargeable" not in src:
        bad.append("缺少不可重试错误不扣额度分支")
    has_tbl = bool(c.scalar("SELECT to_regclass('ops.plf_protocol_quota')"))
    if not has_tbl:
        bad.append("ops.plf_protocol_quota 未落库")
    r = acquire_quota(c.session, "guard_selftest", "non_chargeable", daily_limit=1, charge=False)
    if r.get("count_changed") is not False:
        bad.append("charge=False 仍计数")
    return (not bad), "机制#2 原子配额与受理口径", f"table={has_tbl} non_chargeable={r.get('count_changed')}", "; ".join(bad)


def _c_plf_mech03_error_codes(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#3 错误码分级与不可重试边界（四类）。"""
    from app.ops.plf_protocol import ERROR_CATALOG, classify_error
    cats = {v[0] for v in ERROR_CATALOG.values()}
    want = {"retryable", "boundary_skip", "manual", "never_retry"}
    bad = [f"缺分类 {x}" for x in sorted(want - cats)]
    for code, cat in (("DATA_RATE_LIMIT_EXCEEDED", "retryable"),
                      ("SESSION_CLOSE_BOUNDARY", "boundary_skip"),
                      ("INVALID_IPC_RESPONSE", "manual"),
                      ("PERMISSION_DENIED", "never_retry")):
        if classify_error(code)["category"] != cat:
            bad.append(f"{code} 分类错误")
    if 'classify_error("SESSION_CLOSE_BOUNDARY")' not in _plf_src(c, "app/data/bar5m_gate.py"):
        bad.append("bar5m_gate 未真实引用错误码分级")
    return (not bad), "机制#3 错误码分级与不可重试边界", f"categories={len(cats)}", "; ".join(bad)


def _c_plf_mech04_receipt(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#4 写操作回执与结果未知对账（operation_id）。"""
    src = _plf_src(c, "app/ops/plf_protocol.py")
    bt = _plf_src(c, "app/api/routers/backtest.py")
    has_tbl = bool(c.scalar("SELECT to_regclass('ops.plf_protocol_operation')"))
    bad = []
    if not has_tbl:
        bad.append("ops.plf_protocol_operation 未落库")
    for fn in ("begin_operation", "reconcile_operation", "finish_operation"):
        if f"def {fn}(" not in src:
            bad.append(f"缺 {fn}")
    if "begin_operation(" not in bt or "finish_operation(" not in bt:
        bad.append("回测异步入口未接线 operation_id")
    return (not bad), "机制#4 写操作回执与结果未知对账", f"table={has_tbl} wired={'begin_operation(' in bt}", "; ".join(bad)


def _c_plf_mech05_cleanup(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#5 清理失败显式标记（报告成功≠任务已清理）。"""
    from app.ops.plf_protocol import cleanup_report
    bt = _plf_src(c, "app/api/routers/backtest.py")
    bad = []
    if "cleanup_report(" not in bt:
        bad.append("回测端点未返回 cleanup_ok 契约")
    r = cleanup_report({"n_trades": 1}, cleanup_ok=False)
    if r.get("cleanup_ok") is not False or "cleanup_warning" not in r:
        bad.append("cleanup_report 未显式标记失败")
    return (not bad), "机制#5 清理失败显式标记", f"cleanup_ok={r.get('cleanup_ok')}", "; ".join(bad)


def _c_plf_mech06_default_params(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#6 单组参数 / 默认参数不因回测结果回写（基线哈希）。"""
    from app.ops.plf_protocol import assert_default_params_immutable
    try:
        got = assert_default_params_immutable()
        ok, det = True, ""
    except Exception as e:  # noqa: BLE001
        ok, got, det = False, {}, str(e)[:150]
    return ok, "机制#6 源码默认参数不可回写", f"sha256={list(got.values())[0][:12] if got else 'DRIFT'}", det


def _c_plf_mech07_actual_bars(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#7 实际 K 线取数，不强制交易日历。"""
    from app.ops.plf_protocol import ProtocolError, actual_bars_only
    bad = []
    if "actual_bars_only(" not in _plf_src(c, "app/research/s2_manual_portfolio.py"):
        bad.append("S2 研究取数未接线实际 K 线口径")
    try:
        actual_bars_only([], min_bars=1)
        bad.append("空窗口未返回 NO_HISTORY_DATA")
    except ProtocolError as e:
        if e.code != "NO_HISTORY_DATA":
            bad.append("空窗口错误码非 NO_HISTORY_DATA")
    return (not bad), "机制#7 实际 K 线取数不强制日历", "wired=1 empty=NO_HISTORY_DATA", "; ".join(bad)


def _c_plf_mech08_unique_resolve(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#8 标的目录唯一解析、绝不猜测。"""
    from app.ops.plf_protocol import ProtocolError, unique_resolve
    bad = []
    trials = [([], "CONTRACT_NOT_FOUND"), ([{"key": "A"}, {"key": "B"}], "CONTRACT_AMBIGUOUS")]
    for cands, want in trials:
        try:
            unique_resolve("Q", cands)
            bad.append(f"{want} 未阻断")
        except ProtocolError as e:
            if e.code != want:
                bad.append(f"期望 {want} 实得 {e.code}")
    try:
        got = unique_resolve("Q", [{"key": "SHFE RB 2601"}])
        if got["key"] != "SHFE RB 2601":
            bad.append("唯一命中解析错误")
    except ProtocolError as e:
        bad.append(str(e))
    return (not bad), "机制#8 标的目录唯一解析不猜测", "unique=1 ambiguous/blocked=2", "; ".join(bad)


def _c_plf_mech09_no_workaround(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#9 禁止用规避动作掩盖协议/数据完整性故障。"""
    from app.ops.plf_protocol import PROHIBITED_WORKAROUNDS, ProtocolError, assert_no_workaround
    bad = []
    if len(PROHIBITED_WORKAROUNDS) < 5:
        bad.append("禁止规避清单不完整")
    try:
        assert_no_workaround("INVALID_IPC_RESPONSE", "调参规避")
        bad.append("调参规避未被阻断")
    except ProtocolError as e:
        if e.code != "INVALID_IPC_RESPONSE":
            bad.append("阻断错误码不符")
    return (not bad), "机制#9 禁止规避掩盖协议故障", f"prohibited={len(PROHIBITED_WORKAROUNDS)}", "; ".join(bad)


def _c_plf_mech10_equity_curve(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#10 资金曲线口径纪律（static_equity / dynamic_equity 分列）。"""
    from app.ops.plf_protocol import EQUITY_CURVE_CALIBER, equity_curve_caliber
    r = equity_curve_caliber([100.0, 110.0], [100.0, 120.0])
    bad = []
    if set(EQUITY_CURVE_CALIBER) != {"static_equity", "dynamic_equity"}:
        bad.append("曲线口径定义不全")
    if r.get("primary") != "static_equity" or r.get("static_equity") == r.get("dynamic_equity"):
        bad.append("已实现/浮动曲线被混写")
    return (not bad), "机制#10 资金曲线口径纪律", "primary=static_equity separated=True", "; ".join(bad)

def _c_evid_waiver_decision_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-03：每条 WAIVED 必须有 CL + decision_note + 明确解除门槛。"""
    rows = c.rows("""
        SELECT DISTINCT ON (check_key) check_key, waiver_ref
        FROM ops.invariant_check
        WHERE status = 'WAIVED' AND waiver_ref IS NOT NULL
          AND checked_at >= now() - interval '2 days'
        ORDER BY check_key, checked_at DESC
    """)
    bad: list[str] = []
    for key, ref in rows:
        cl = c.rows(
            "SELECT status, decision_note FROM ops.change_log WHERE change_id = :ref",
            ref=ref)
        if not cl:
            bad.append(f"{key} 豁免 {ref} 无台账")
            continue
        note = str(cl[0][1] or "")
        if len(note) < 20:
            bad.append(f"{key} {ref} 缺 decision_note")
        elif not any(w in note for w in ("窗口", "恢复", "滚出", "门槛", "决策", "实证", "禁止")):
            bad.append(f"{key} {ref} 缺明确解除门槛")
    return (not bad), "WAIVED 决策门槛证据链（CL-20261226-03）", (
        f"waived_with_cl={len(rows)}"), ("；".join(bad) if bad else "")


def _c_evid_brake_declaration_honesty(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-03：开关声明=t 但样本/新鲜度不足时，强制暴露「空转」而非已开启。"""
    sw = bool(c.scalar(
        "SELECT enabled FROM cfg_feature_switch WHERE switch_key='portfolio_brake_enabled'"))
    row = c.rows("SELECT count(*), max(trade_date) FROM public.portfolio_equity")
    n = int(row[0][0] or 0) if row else 0
    latest = row[0][1] if row else None
    age = (date.today() - latest).days if latest else None
    effective = sw and n >= 20 and age is not None and age <= 7
    inert = sw and not effective
    note = str(c.scalar(
        "SELECT decision_note FROM ops.change_log WHERE change_id='CL-20261225-10'") or "")
    bad: list[str] = []
    if inert and not any(w in note for w in ("空转", "影子")):
        bad.append("熔断声明开启但实际空转，CL-20261225-10 未诚实披露")
    obs = (f"declared={'ON' if sw else 'OFF'} actual={'ACTIVE' if effective else 'INERT'}"
           f" sample={n}/20 age={age}d")
    return (not bad), "组合熔断声明 vs 实际生效诚实暴露（CL-20261226-03）", obs, (
        "；".join(bad) if bad else "" if not inert else
        "开关=t 但权益样本/新鲜度不足 → 熔断空转；按 CL-20261225-10 维持影子跟踪")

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

def _c_data_collect_range_metadata(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-06：采集侧取数元数据旁路落库与真实引用（宽松，不误伤动态写法）。

    只钉「元数据字段/记录器/采集侧真实调用 + 已有记录的枚举合法性」，
    不要求必须有记录，也不约束 policy 的具体取值，避免规则过严误伤
    合法动态采集（临时补数、手工回放、非常规周期）。
    """
    label = "采集侧取数元数据披露与接线（CL-20261226-06）"
    root = Path(__file__).resolve().parents[2]
    mod = root / "app/ops/collect_range_meta.py"
    src = (root / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    bad: list[str] = []
    if not mod.exists():
        bad.append("缺少 app/ops/collect_range_meta.py")
    else:
        mtxt = mod.read_text(encoding="utf-8")
        for token in ("history_exhaustion", "correction_count",
                      "data_range_policy", "def record_range_meta"):
            if token not in mtxt:
                bad.append(f"collect_range_meta.py 缺少 {token}")
    for token in ("record_range_meta(", "infer_exhaustion("):
        if token not in src:
            bad.append(f"minute_collector.py 未真实引用 {token}")
    cols = {r[0] for r in c.rows(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='ops' AND table_name='collect_range_metadata'")}
    need = {"history_exhaustion", "correction_count", "data_range_policy"}
    miss = sorted(need - cols)
    if miss:
        bad.append("ops.collect_range_metadata 缺列 " + ",".join(miss))
    rows = c.rows("""
        SELECT count(*),
               count(*) FILTER (WHERE data_range_policy NOT IN
                   ('actual_bars','calendar_forced','unknown')),
               count(*) FILTER (WHERE history_exhaustion < 0 OR correction_count < 0),
               max(history_exhaustion), max(correction_count)
        FROM ops.collect_range_metadata
        WHERE recorded_at >= now() - interval '30 days'
    """)
    n, bad_policy, bad_cnt, max_exh, max_corr = (rows[0] if rows else (0, 0, 0, None, None))
    if bad_policy:
        bad.append(f"近30天非法 data_range_policy {bad_policy} 条")
    if bad_cnt:
        bad.append(f"近30天负计数 {bad_cnt} 条")
    obs = (f"records_30d={n} bad_policy={bad_policy} max_exhaustion={max_exh} "
           f"max_correction={max_corr}")
    return (not bad), label, obs, "; ".join(bad)


def _c_s2_dual_attribution_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-07：双轨归因 T+1 全覆盖与 MISSING_FILL 语义拆分。

    宽松断言：钉「归因模块/作业真实引用 + 不反写交易主表 + 每条对账记录都有归因」，
    不约束归因码取值集合，允许合法的动态归因扩展。
    """
    label = "S2 双轨归因全覆盖与语义拆分（CL-20261226-07）"
    root = Path(__file__).resolve().parents[2]
    mod = root / "app/ops/s2_dual_attribution.py"
    src = (root / "scripts/ops/s2_dual_track_recon.py").read_text(encoding="utf-8")
    bad: list[str] = []
    if not mod.exists():
        bad.append("缺少 app/ops/s2_dual_attribution.py")
    else:
        mtxt = mod.read_text(encoding="utf-8")
        for forbidden in ("INSERT INTO public.", "UPDATE public.", "DELETE FROM public."):
            if forbidden in mtxt:
                bad.append(f"归因模块越权写交易表：{forbidden}")
    for token in ("from app.ops.s2_dual_attribution import attribute_plans",
                  "attribute_plans(session"):
        if token not in src:
            bad.append(f"对账作业未真实引用 {token}")
    cols = {r[0] for r in c.rows(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='ops' AND table_name='s2_dual_attribution'")}
    miss = sorted({"missing_reason", "attribution_code", "evidence"} - cols)
    if miss:
        bad.append("ops.s2_dual_attribution 缺列 " + ",".join(miss))
    row = c.rows("""
        SELECT count(*),
               count(*) FILTER (WHERE a.plan_id IS NULL),
               count(*) FILTER (WHERE r.recon_status='MISSING_FILL'
                                  AND r.missing_reason IS NOT NULL)
        FROM ops.s2_dual_track_recon r
        LEFT JOIN ops.s2_dual_attribution a ON a.plan_id = r.plan_id
    """)
    total, unattr, split = (row[0] if row else (0, 0, 0))
    if unattr:
        bad.append(f"未归因对账记录 {unattr}/{total}")
    if total and split == 0 and c.scalar(
        "SELECT count(*) FROM ops.s2_dual_track_recon WHERE recon_status='MISSING_FILL'"
    ):
        bad.append("MISSING_FILL 语义未拆分（missing_reason 全空）")
    obs = (f"recon_rows={total} attributed={total - unattr} "
           f"missing_reason_filled={split}")
    return (not bad), label, obs, "; ".join(bad)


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


def _c_data_l0_upsert_schema_pinned(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-09：实时分钟 upsert 显式钉 l0_raw 主表与 caliber_amt 列对齐。

    根因复盘：CL-20261225-04 在 l0_raw.minute_bar 与 update_cols 加了
    caliber_amt，但 _MINUTE_BAR 未限定 schema（经 public.minute_bar 兼容视图
    写，缺列）且 table() 定义缺列，导致 continuous 采集 ok=0/53。
    此处只做静态与列存在性钉死，不约束运行时采集成功，避免非交易时段误报。
    """
    label = "实时分钟 upsert schema 与 caliber_amt 对齐（CL-20261226-09）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    start = src.find("_MINUTE_BAR = table(")
    end = src.find("\n)", start)
    blk = src[start:end] if start >= 0 and end > start else ""
    bad: list[str] = []
    if 'schema="l0_raw"' not in blk:
        bad.append("_MINUTE_BAR 未显式 schema=l0_raw")
    if 'column("caliber_amt")' not in blk:
        bad.append("_MINUTE_BAR 缺 column(caliber_amt)")
    if '"caliber_amt"' not in src.split("update_cols = (", 1)[-1].split(")", 1)[0]:
        bad.append("update_cols 缺 caliber_amt")
    for sch in ("l0_raw", "public"):
        has = c.scalar(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema=:s AND table_name='minute_bar' "
            "AND column_name='caliber_amt'", s=sch)
        if sch == "l0_raw" and not has:
            bad.append("l0_raw.minute_bar 缺 caliber_amt 列")
        if sch == "public" and has:
            bad.append("public.minute_bar 视图列定义已变化，需复核 schema 钉死")
    return (not bad), label, "schema=l0_raw caliber_amt_aligned=" + str(not bad), "; ".join(bad)


INVARIANTS: list[tuple[str, str, str, Callable[[Ctx], tuple]]] = [
    # CL-20261207-03：futures_rule 当日未发布时，V5X 日历必须由 bar 证据补齐。
    ("CAL-RULE-COVERAGE", "V5X 日历不被规则表发布节奏掐死（bar 证据兜底）", "warn", _c_cal_rule_coverage),
    ("NOTIFY-CATEGORY-ROUTED", "推送三级分级（交易时段仅信号 / 状态盘前盘后汇总）", "block", _c_notify_category_routed),
    ("CALENDAR-FORWARD-COVERAGE", "交易日历前向覆盖夜盘下一交易日（CL-20261207-04）", "block", _c_calendar_forward_coverage),
    ("PUSH-SPOOL-WRITABLE", "spool 降级目录宿主/容器双写权限（CL-20261207-04）", "block", _c_push_spool_writable),
    # CL-20261129-06/07/08：模型权重口径与门控监控（生产缺陷修复，block）。
    ("ML-WEIGHT-DB-NO-OVERRIDE-ZERO", "DB 权重不得提权 config 否决模型（xgb_pool 保持 0）", "block", _c_ml_weight_db_no_override_zero),
    ("ML-ZERO-WEIGHT-INERT", "零权重模型不参与融合（幅度/波动/参与名单一致）", "block", _c_ml_zero_weight_inert),
    ("ML-XGB-GATE-MONITOR-PARAMS", "门控漂移监控已接线且参数合规（只告警不干预交易）", "info", _c_ml_gate_monitor_params),
    # CL-20261129-10：门控漂移监控数据源从周更回测升级为日频真 OOS。
    # 只锁"影子预测有没有真的在记"与"告警有没有真的读它"，判据参数仍由上面 info 守卫覆盖。
    ("ML-XGB-SHADOW-LOGGED", "零权重模型每日预测已落 ops.model_shadow_pred（日频真 OOS 源）", "block", _c_ml_shadow_logged),
    ("ML-GATE-DRIFT-DAILY-SOURCE", "门控漂移告警真读日频影子源且保留周更兜底", "block", _c_ml_gate_drift_daily_source),
    # CL-20261121-04/05/06：5m 策略九条守卫。开关未开时只钉"接线存在+默认兼容"，
    # 真正的行为断言在开关打开后生效；避免研究代码提前污染现网。
    ("5M-BAR-FRESH", "策略池逐品种 bar_5m 追平已收完桶", "block", _c_5m_bar_fresh),
    ("5M-BAR-GRID", "策略池 bar_5m 标签全在合法网格", "block", _c_5m_bar_grid),
    ("5M-COMPLETE-GATE", "完备性门存在且被扫描器真实调用", "block", _c_5m_complete_gate),
    ("5M-FRESHNESS-ISOLATED", "扫描新鲜度异常逐品种隔离且严格门保留", "block", _c_5m_freshness_isolated),
    ("5M-EXIT-CALIBER", "离场口径 fixed(1R=3ATR/TP1.5R) + evx(吊灯+保本) 双路互斥（CL-20261129-02）", "block", _c_5m_exit_caliber),
    # CL-20261129-02：S2 口径改成最终策略（W_TREND+EVX+38品种），默认白盘两族不受污染。
    ("5M-S2-CALIBER", "S2口径（W_TREND+EVX+38品种）真接线且默认两族未污染", "block", _c_5m_s2_caliber),
    # CL-20261205-04/05：EVX 计划可落库；S2 手数、MARKET 滑点、实际成交与回测同源。
    ("5M-S2-EXEC-PARITY", "S2 手数/成交/离场计划与回测同源且 EVX 可落库", "block", _c_5m_s2_exec_parity),
    ("5M-S2-VARIETY-EXPOSURE", "S2 同品种敞口门在扫描与落单两层生效", "block", _c_5m_s2_variety_exposure),
    ("5M-S2-TIME-EXIT", "S2 240根TIME在回测与生产同源", "block", _c_5m_s2_time_exit),
    ("5M-EXIT-FILL-CLOSED", "离场计划仅累计成交覆盖余量后关闭", "block", _c_5m_exit_fill_closed),
    ("5M-BUCKET-MINUTE-SET", "5m完整桶按分钟集合校验且入场离场均接线", "block", _c_5m_bucket_minute_set),
    ("5M-EXIT-REAL-CONTRACT-PRICE", "CLOSE使用真实合约完整桶价格与显式成本", "block", _c_5m_exit_real_contract_price),
    # CL-20261130-02：生产 dt 是 UTC-aware，研究是北京墙钟；不归一就会把
    # 「白盘 9-15」扫成北京 17-23，且夜盘可能消费补写的白盘 bar。
    ("5M-DT-BEIJING-CALIBER", "5m dt 按北京墙钟判时段且夜盘扫描不出订单意图", "block", _c_5m_dt_beijing_caliber),
    # CL-20261128-02：S2 独立扫描入口真接线，白盘扫描链路逐位不动。
    ("5M-S2-SCAN-WIRED", "5m S2 独立扫描作业真接线且白盘未污染", "block", _c_5m_s2_scan_wired),
    # CL-20261129-09：离场作业 5 分钟轮询（原 :05/:35 恒早于采集，延迟≈30min）。
    ("5M-EXIT-POLL-CADENCE", "5m 离场作业每 5 分钟轮询且代码/字典一致", "block", _c_5m_exit_poll_cadence),
    # CL-20261129-17：清理旧白盘池孤儿持仓 + 信号时效门（防「建了没人管」复发）。
    ("5M-ORPHAN-PLAN-FREE", "无无人托管的离场计划残留（旧白盘池清空/无僵尸计划）", "block", _c_5m_orphan_plan_free),
    ("5M-PUSH-WIRED", "5m S2 四段推送真接线（08:45/接近/成交/14:45）且开关注册", "block", _c_5m_push_wired),
    ("5M-DATA-CADENCE", "bar_5m 刷新与 5m 决策作业同为 5 分钟，指数层转冷层窗口", "block", _c_5m_data_cadence),
    # CL-20261215-10：热/冷分层（热路径闭合桶定时+合约 5m 采集+不阻塞扫描）
    ("5M-CLOSED-BAR-LAG", "策略池闭合桶 90s 内合成追平（热路径不阻塞）", "block", _c_5m_closed_bar_lag),
    ("5M-HOT-CONTRACT-FRESH", "热路径合约分钟 5m 新鲜（主力+离场计划）", "block", _c_5m_hot_contract_fresh),
    ("5M-SCAN-TIMING-WIRED", "5m 热路径闭合桶定时/采集/等待/离场接线完整", "block", _c_5m_scan_timing_wired),
    # CL-20261215-17：源分钟非落定（在途行/首写残值）导致合成与信号失真
    ("5M-MINUTE-VALUE-SETTLED", "5m 分钟值落定（在途丢弃/同源修订/热路径两轮一致）", "block", _c_5m_minute_value_settled),
    # CL-20261216-02：指数层 8888 查公共视图恒无分钟 + 非跨零点时段恒在盘中 → 刷屏修复。
    ("5M-GATE-INDEX-LAYER", "5m新鲜度门指数层分层取值且跨零点时段判据正确", "block",
     _c_5m_gate_index_layer),
    ("5M-LIMIT-ORDER", "限价单 price_type 全链路（API/DB/payload）", "block", _c_5m_limit_order),
    ("5M-EXEC-GATE", "启用时 EXECUTION_ENABLED=1 且 broker 非 sim", "block", _c_5m_exec_gate),
    ("5M-SCHEDULE-PARITY", "5m 扫描作业 DB/代码/函数三处一致", "block", _c_5m_schedule_parity),
    ("5M-SINGLE-POS", "同一 5m 池最多一笔在场单", "block", _c_5m_single_pos),
    ("5M-RISK-R", "单笔 R=500 / 整数手 / 成本含 mult", "block", _c_5m_risk_r),
    ("5M-SIM-SCAN-WIRED", "5m 模拟盘 sim 端点/作业同源且实盘隔离", "block", _c_5m_sim_scan_wired),
    # CL-20261125-01：凡调用 logger.xxx 的模块必须绑定 logger（AST 真实调用扫描）。
    ("OPS-LOGGER-BOUND-WIRED", "logger 调用模块均已绑定 logger", "block", _c_logger_bound),
    # CL-20261124-06：5m 离场执行两环（开仓写计划 + 盘中下 CLOSE）+ 口径/实盘隔离。
    ("5M-EXIT-WIRED", "5m 离场执行两环接线且口径/实盘隔离", "block", _c_5m_exit_wired),
    # CL-20261205-06：启动恢复必须接在真实启动链，SIM 订单簿归 scheduler 所有。
    ("EXEC-STARTUP-RECOVERY-WIRED", "启动恢复真实接线且 SIM 按进程归属隔离",
     "block", _c_exec_startup_recovery_wired),
    ("EXEC-COST-AUDIT-WIRED", "费用来源可区分且订单汇总跟随最新成交",
     "block", _c_exec_cost_audit_wired),
    # CL-20261123-03：成交回报写库——ACK/查单双入口 + 幂等 + 无孤儿成交单。
    ("EXEC-FILL-WRITEBACK-WIRED", "成交回报 ACK/查单双入口写库且幂等",
     "block", _c_exec_fill_writeback_wired),
    ("EXEC-FILL-NO-ORPHAN", "近30天成交订单均有成交明细",
     "block", _c_exec_fill_no_orphan),
    ("EXEC-BRIDGE-SCOPE", "桥接四端点绑定channel+account且禁止直接写订单",
     "block", _c_exec_bridge_scope),
    ("EXEC-FILL-ATOMIC", "桥报订单锁/累计fill/状态/持仓增量同事务且幂等",
     "block", _c_exec_fill_atomic),
    ("EXEC-FILL-IDEMPOTENT", "成交快照幂等键不含价格且重复回报沿用落库均价",
     "block", _c_exec_fill_idempotent),
    # CL-20261207-01：桥接 filled_lots 口径未对齐，守卫钉住停运现状，启用即告警。
    ("EXEC-BRIDGE-FILL-UNITS", "桥接停运期 filled_lots 口径未对齐不得静默启用",
     "warn", _c_exec_bridge_fill_units),
    # CL-20261112-09：实时重放 1024 根历史窗口造成 337 行跨源冲突留痕。
    # 三条分别锁「不再新增冲突」「窗口真被裁切」「日终补缺真跑」，全部 block。
    ("OPS-L0-CROSS-SRC-QUIET", "实时采集不再反复重写跨源占位键",
     "block", _c_l0_cross_src_quiet),
    ("OPS-L0-REPLAY-BOUNDED", "实时重放窗口受控且两条采集链真接护栏",
     "block", _c_l0_replay_bounded),
    ("DATA-L0-EOD-RECONCILE", "日终全天校验按期产出且缺口为零",
     "block", _c_l0_eod_reconcile),
    # CL-20261112-11：dim_main_contract_inferred 是执行层反解真实合约的首选真源，
    # 写入方从未进仓库/未挂调度 → 停在 2026-09-30，26/50 品种静默反解到陈旧合约。
    # 两条分别锁「写入链路 + 新鲜度」与「888 实际跟随行为」，均为 block。
    ("DATA-MAIN-CONTRACT-INFER-FRESH", "主力反推字典新鲜且写入链路真实存在",
     "block", _c_main_contract_infer_fresh),
    ("DATA-MAIN-CONTRACT-FOLLOW", "888 主连实际跟随合约与反推字典一致",
     "block", _c_main_contract_follow),
    # CL-20261118-01：上面两条都是「相对比较」，spot_basis / map / inferred 三表
    # 同步落后时全绿（11-18 09:10 实证）。这条以 futures_rule 真源做绝对基准，
    # 并锁住 20:30 收敛脚本的真实接线（fail-loud + 字典 + 依赖链时序）。
    ("DATA-DAILY-DERIVED-FRESH", "日频派生链绝对新鲜且收敛链路真实存在",
     "block", _c_daily_derived_fresh),
    # CL-20261113-03：上面两条在 11-13 回归。根因不是写入方坏了，是推断作业
    # (17:25) 排在上游 main_contract_map 刷新 (18:10) 之前 45 分钟，每天只能
    # 推断到 T-1。这条锁死「下游必须晚于上游」的依赖，防再次被挪回去。
    ("OPS-INFER-AFTER-MAP-REFRESH", "主连反推推断排在上游 map 刷新之后",
     "block", _c_infer_after_map_refresh),
    # CL-20261108-23：2026-11-06 单日 206 条运维告警击穿 pushplus 额度，
    # 把共用 token 的交易信号一起打成 60 小时静默。防「恢复逐条发送」与「休市误报」复发。
    ("OPS-PUSH-QUOTA", "告警日配额与单轮 digest（不挤爆信号通道）",
     "block", _c_ops_push_quota),
    # CL-20261109-18：fusion_push_log 于 2026-11-09 DROP（推送源唯一化为 V5X 后它只剩
    # 「监控误报源」这一个作用）。删表本身很容易，难的是「不许有人再查它」和
    # 「不许顺手把推送活性判据一起删掉」——两条后果都是沉默。
    ("PUSH-LOG-RETIRED", "已退役的 fusion_push_log 无残留（库/代码/监控判据）",
     "block", _c_push_log_retired),
    # CL-20261113-05：只查「有没有对象」抓不到复活机制。研究影子引擎复用退役前
    # 旧 ORM，ensure_fusion_table 会把 069 DROP 的表 create_all 回来（11-13 15:10 实证）。
    ("PUSH-LOG-REVIVAL-GUARD", "退役表无复活路径（DB 门禁 + 引擎副本无旧 ORM）",
     "block", _c_push_log_revival_guard),
    # CL-20261109-01：11-09 00:00 那条「日线滞后 3 天」是自然日差在周末被顶到阈值，
    # 数据实际零滞后。防「判据回退成自然日差」与「真源退回已死的 l3_ref.trade_calendar」。
    ("OPS-DATA-LAG-TRADE-DAY", "日线滞后按交易日计且真源为 futures_rule",
     "block", _c_ops_data_lag_trade_day),
    # CL-20261109-02：15 张表共用自然日判据时，国庆/春节长假会让它们同时越线。
    # 防「每张表都显式分类」被漏掉（漏分类会静默落 natural，长假立刻误报）。
    ("OPS-FRESH-TRADE-DAY", "新鲜度按交易日/时间戳分类且阈值真接进判定",
     "block", _c_ops_fresh_trade_day),
    # CL-20261112-10：BA 5/15/30m 由 11:55 批量重建产出，10:00 统一判据每个交易日
    # 必报 1h55m 假告警。防「配置没人读」与「为消噪把真断更一起消掉」。
    ("OPS-FRESH-READY-HOUR", "新鲜度按表就绪时刻真接线且真生效",
     "block", _c_ops_fresh_ready_hour),
    # CL-20261108-18：恢复推送盈亏金额后，防止功能再下线 / 契约测试再僵尸化。
    ("OPS-PUSH-PNL-WIRED", "推送盈亏金额已接线且契约测试真实通过（CL-20261108-18）",
     "block", _c_ops_push_pnl_wired),
    # P2-4 E3：CI 门禁复活 + data_same_source / signal_parity 真实接线并执行。
    ("CI-SAME-SOURCE-WIRED", "CI 同源断言已接线且真实通过（E3 / P2-4）",
     "block", _c_ci_same_source_wired),
    # P2-3 E1-A/E1-B：6 处分叉用声明式白名单钉住，且断言逐项核实「声明仍成立」。
    # 特别防「参数默认值被改了但声明表没更新」——E1 结论全部建立在实测数值上。
    ("BT-EXEC-FORK-DECLARED", "执行分叉声明契约与当前行为一致（E1-A/E1-B）",
     "block", _c_bt_exec_fork_declared),
    ("VAR-WHITELIST-NONEMPTY", "白名单表非空且有效", "block", _c_whitelist_nonempty),
    ("VAR-SIGNAL-IN-WHITELIST", "融合信号品种 ⊆ 白名单", "block", _c_signal_in_whitelist),
    # info 级：cloud.yaml 是**采集口径**（归档定案：L0/日线对所有品种生效，
    # 不因不交易而停采），所以允许是超集。信号池收口由 VAR-SIGNAL-IN-WHITELIST 保证。
    ("VAR-CONFIG-IN-WHITELIST", "cloud.yaml 主连（采集口径，允许超集）", "info", _c_config_in_whitelist),
    ("VAR-WHITELIST-IN-CONFIG", "白名单 ⊆ cloud.yaml 主连", "block", _c_whitelist_in_config),
    ("VAR-L1-IN-WHITELIST", "L1 主连新数据 ⊆ 白名单 ∪ 持仓豁免", "warn", _c_l1_in_whitelist),
    # CL-20261110-03：上面那条只匹配 '888$'，15 个口径外 8888 指数连
    # 在口径生效后持续派生却完全看不见。指数层收窄后单列 block 断言锁住。
    ("VAR-INDEX-IN-SCOPE", "L1 指数层新数据 ⊆ 口径", "block", _c_index_in_scope),
    # 直接针对 2026-11-07 事故根因：白名单落库 38 行，但 L1/L2/视图**零引用**。
    # 「建了表却没人读」= 口径永远不生效，且不报错，所以必须 block。
    ("VAR-SCOPE-WIRED", "口径被 L1/L2/视图真实引用", "block", _c_scope_wired),
    ("VAR-SCOPE-VIEW-OK", "口径视图存在、非空、覆盖白名单", "block", _c_scope_view_healthy),
    ("DATA-L0-LAYERS-FRESH", "L0 各 layer 未断层", "block", _c_l0_layers_fresh),
    # CL-20261110-01：上面那条只看 max(ts)，45 个 8888 品种全天 1 根也会被 8 个
    # 跑到 23:00 的品种「代表」成 PASS。补上覆盖广度维度，专治「只看有数据的 symbol」。
    ("DATA-L0-INDEX-COVERAGE", "index 层覆盖广度未塌陷", "block", _c_l0_index_coverage),
    # CL-20261107-11：11-02/11-03 的历史指数洞（25/65 品种）在基准日滚动后
    # 逃出上面那条断言的视野，换月 ratio 门静默关闭、漏检 7 个真实换月。
    # 洞不会自愈，必须逐交易日盯住最近 6 个已收盘日。
    ("DATA-L0-INDEX-HIST-COVERAGE", "近 6 个已收盘交易日指数层无历史洞",
     "block", _c_l0_index_hist_coverage),
    # CL-20261121-03 设定、CL-20261216-11 收紧：上面两条要 5/38 缺席才报警（实测
    # 晚 3 天）。本条盯单品种 index 落后 contract，原阈值 >2 交易日太宽（冷层化后
    # 8888 只在日盘窗口写，停写次日日盘仍不红），收紧到 >1 天(24h)；配合合成脚本的
    # 动态锚点判据 + 口径内 dormant 例外形成「自愈 + 早报」双保险。
    ("DATA-INDEX-8888-LAG", "口径内 8888 指数连滞后合约层 ≤ 1 天（24h）",
     "warn", _c_index_8888_lag),
    # CL-20261110-02：跨周期对拍只查 L1，而 V5X 读 BA；非网格在途桶与
    # BA 孤儿桶两层都没人看。必须同时断言标签合法性与 BA ⊆ L1。
    ("BAR-GRID-VALID", "L1/L2 桶标签合法且 BA ⊆ L1", "block", _c_bar_grid_valid),
    # CL-20261115-04：上一条只能事后报警；防复发能力必须锁在现网过程体上，
    # 防「081 迁移写了没应用」或「过程体被旧基线覆盖」这两类静默失效。
    ("DATA-BA-ORPHAN-GUARD-WIRED",
     "BA 孤儿清理真接在唯一写入过程（现网过程体）", "block",
     _c_ba_orphan_guard_wired),
    # CL-20261110-04：负价是加法后复权的数学必然，不该「修数据」；
    # 要锁的是 V5X 真实价反解别被改回去，以及负价不渗进主连原始层。
    ("BA-NONPOSITIVE-GUARDED", "非正价仅在复权层且 V5X 已反解", "block",
     _c_ba_nonpositive_guarded),
    ("DATA-CALENDAR-FRESH", "官方交易日历覆盖到最新数据日", "block", _c_calendar_fresh),
    # CL-20261111-03 / P0-1：遗留 l3_ref.trade_calendar(INF) 止于 2026-10-08，但生产逻辑
    # 早已改读 futures_rule 真源。锁住真源新鲜度（若 seed_futures_rule 停跑会静默失能）。
    ("CAL-FUTURES-RULE-FRESH", "官方日历真源 futures_rule 覆盖到近 3 日",
     "block", _c_futures_rule_fresh),
    # CL-20261111-03 / P1：L2 后复权只处理主连 888，8888 指数连本就不进 BA（设计）。
    # 钉死「L2 不得含 8888」，防未来有人把指数误塞进后复权层。
    ("VAR-L2-NO-INDEX", "L2 后复权层不含任何 8888 指数符号", "block", _c_l2_no_index),
    # CL-20261111-09：V5X 直接读 l2_adj.bar_*m_ba，但守卫只锁 BA 形状（网格/
    # 子集/负价反解），从不查 BA 新鲜度。BA 重建环节卡住会静默滞后、V5X 读数过时，
    # 而 L0/L1 全绿。锁「口径内主连 BA 与 L1 同交易日（缺口 0）」。
    ("DATA-L2-FRESH", "口径内 38 主连 BA 与 L1 同交易日（缺口 0）",
     "block", _c_l2_fresh),
    # CL-20261216-15：因子表 UPSERT 写入会让统计失真，
    # autovacuum 阈值骨失会静默退化（实测 12 万死元组、统计行数漂到 3421）。
    ("DATA-FACTOR-STATS-HEALTHY", "因子表统计健康", "warn",
     _c_factor_stats_healthy),
    # CL-20261125-04：L1 合成真增量水位。两条都是「此刻可判」，不靠时间衰减：
    # WIRED 防「水位表建了没人读/只在单侧接线」，SAFE 防「水位前移导致静默漏桶」
    # （后者是水位方案最致命的失效模式，一旦发生，中间桶再也不重算）。
    ("SYNTH-WATERMARK-WIRED", "L1 合成水位表被主调度+收盘链真实读写", "block",
     _c_synth_watermark_wired),
    ("SYNTH-WATERMARK-SAFE", "合成水位不越过 L0 最新分钟（防前移漏桶）", "block",
     _c_synth_watermark_safe),
    # CL-20261111-09：调度器成功=作业没抛异常、采集脚本吞子进程非0退出 → 假绿。
    # 不从 job 状态判健康，直接验证「数据真落地」：最近完整交易日实时
    # akshare_1min 须覆盖全部 53 主连（每品种≥100桶）。漏采=该品种全链路断更却记 success。
    ("DATA-L0-REALTIME-FRESH", "实时主连采集覆盖最近完整交易日全部 53 主连",
     "block", _c_l0_realtime_fresh),
    # CL-20261111-03 / P0-2：8888 指数负价是后复权设计产物（接缝连续、仅 delta 消费），
    # 不可重算为正。真正故障模式是 seam delta 算错导致接缝跳变数千点。钉死接缝连续性。
    ("DATA-INDEX-8888-SEAM", "8888 指数层相邻接缝连续（缺口≤2日且跳变≤2000点）",
     "block", _c_index_8888_seam),
    # CL-20261109-04：休市期 akshare 会给「时间戳=当前时刻」的合成 bar，
    # 采集作业无时段门 → 周一凌晨写入 11 根幽灵 bar，一路进 V5X 信号源且不报错。
    ("L0-NO-OFFHOURS-BAR", "l0 无时间戳落在非交易时段的 bar", "block",
     _c_l0_no_offhours_bar),
    ("MINUTE-COLLECT-WINDOW-GATED", "采集作业与采集器都走交易时段门", "block",
     _c_minute_collect_window_gated),
    # CL-20261221-03：内联缺口回补的 bar 时间戳门（源码）+ 全层无幽灵 bar（数据）
    ("DATA-GAP-BACKFILL-TS-WINDOW", "主连缺口回补按bar时间戳过时段门且全层无幽灵bar",
     "block", _c_gap_backfill_ts_window),
    # warn 而非 block：录权益是运营动作，且调度器已有每日一条 pushplus 提醒，
    # 守卫再报 block 只会重复轰炸。挂账后变 WAIVED，录满 20 天自动转 PASS。
    ("DATA-EQUITY-FRESH", "组合权益流新鲜", "warn", _c_equity_fresh),
    # CL-20261216-05：异常工单不积压、近 7 天真异常不被历史噪音淹没。
    ("DATA-ANOMALY-TICKETS-CLEAN", "数据质量工单积压受控（无超期/近7天新增=0/在办≤500）",
     "block", _c_data_anomaly_tickets_clean),
    ("OPS-SWITCH-JOB-CONSIST", "开关表与任务字典同向", "block", _c_switch_job_consistency),
    # CL-20261206-07：人工信号不是SIM自动交易；三条断言分别钉物理隔离、
    # 扫描推送真接线、一次性回执安全。未配置公网地址时总开关必须关闭。
    ("S2-MANUAL-ISOLATED", "S2人工账本与SIM订单/券商物理隔离", "block", _c_s2_manual_isolated),
    ("S2-MANUAL-PUSH-WIRED", "S2人工扫描/PushPlus/离场提醒真实接线且默认关闭", "block", _c_s2_manual_push_wired),
    ("S2-MANUAL-REPLY-SAFE", "S2人工回执一次性限时且管理入口鉴权", "block", _c_s2_manual_reply_safe),
    # CL-20261213-01：离场作业 success 却零评估（ts/dt 列名不一致）防回归。
    ("EXIT-ENGINE-NONZERO-EVAL", "S2离场作业评估真实推进（success非零评估）", "block", _c_exit_engine_nonzero_eval),
    # CL-20261213-02：费率同条件多条 active 歧义（白名单内阻断，非白名单展示）。
    ("FEE-WHITELIST-UNIQUE", "白名单品种同条件 active 费率唯一", "block", _c_fee_whitelist_unique),
    # CL-20261213-04：trycloudflare 临时域名漂移会推出点不开的回执链接。
    ("S2-MANUAL-REPLY-REACHABLE", "S2人工回执域名可达性加固接线且当前可达", "block",
     _c_s2_manual_reply_reachable),
    # CL-20261213-06：固定域名钉住，防同步脚本回写 trycloudflare 临时域名。
    ("S2-MANUAL-FIXED-DOMAIN", "S2回执固定域名钉住且同步脚本不覆盖", "block",
     _c_s2_manual_fixed_domain),
    ("S2-MANUAL-BACKTEST-REPRO", "人工回测在发布分支可复现且成交价口径显式声明", "block",
     _c_s2_manual_backtest_repro),
    ("OPS-SIGNAL-WRITER-UNIQUE", "融合信号单一写入方", "warn", _c_signal_writer_unique),
    # CL-20261213-07：OOM kill（exit=137）独立可见，不再当排除项忽略（warn 级进日报）。
    ("OPS-OOM-KILL-WATCH", "近7天无作业被OOM kill", "warn", _c_ops_oom_kill_watch),
    # CL-20261216-01：DB 后端被内核 cgroup OOM kill 独立观测（宿主 journalctl 采集）。
    ("OPS-DB-OOM-KILL-WATCH", "近24h无postgres被cgroup OOM kill且采集心跳新鲜", "block",
     _c_db_oom_kill_watch),
    # CL-20261216-07：TimescaleDB 压缩策略失败可见（job 1009 曾连续 13 次启动失败）
    # + 逾期未压缩 chunk 必须为 0（防压缩静默停滞）。
    ("OPS-TSDB-COMPRESSION-HEALTHY", "TimescaleDB压缩策略健康(无近期错误/作业成功/无逾期未压)",
     "block", _c_tsdb_compression_healthy),
    # CL-20261213-09：明早空仓重启三件套——v5x_scan 停用 + 上报价校验接线 + 幽灵plan清场。
    ("V5X-SCAN-OFF", "v5x_scan 作业字典已禁用", "block", _c_v5x_scan_off),
    # CL-20261216-02：多空策略简报管线已下线（CL-20261215-04），字典必须同步 disabled。
    ("OPS-QHYC-PIPELINE-OFF", "已下线简报管线(pipeline_* + 服务行)字典保持disabled", "block",
     _c_ops_qhyc_pipeline_off),
    ("S2-REPORT-PRICE-GUARD", "上报价偏离校验接线（0.5R拒绝+1%告警）", "block",
     _c_s2_report_price_guard),
    ("S2-FLAT-START", "空仓重启：无在场SIM plan与人工持仓", "block", _c_s2_flat_start),
    # CL-20261214-04：末根bar信号静默丢失防回归（运行时行为 + 源码接线）。
    ("S2-BOUNDARY-BAR-WINDOW", "S2时段末根bar信号窗口覆盖（防静默丢失）", "block",
     _c_s2_boundary_bar_window),
    # CL-20261214-08：PLACED 回执永久死锁防回归（超时释放 + 二次回执接线）。
    ("S2-PLACED-NO-DEADLOCK", "S2 PLACED回执无死锁（超时释放+二次回执）", "block",
     _c_s2_placed_no_deadlock),
    # CL-20261214-10：方案①正名后必须钉住「bar 起点起算 / 用户窗口=配置-5min」。
    ("S2-MANUAL-VALIDITY-CALIBER", "S2有效期口径bar起点起算且盘前文案不误导", "block",
     _c_s2_manual_validity_caliber),
    # CL-20261214-11：跨年日历覆盖。futures_rule 对未来日期恒无表（No tables found），
    # 旧三分判定对任何未来日期都退化为「周一~周五」→ 2027-01-01 元旦被判交易日。
    # 锁三件事：覆盖 horizon ≥30 天、节假与交易日不重叠、11 个 2027 锚点真跑正确。
    ("CALENDAR-COVERAGE-HORIZON", "交易日历确认边界≥30天且2027节假日判定正确", "block",
     _c_calendar_coverage_horizon),
    # CL-20261214-12：运行流水配对错位。实测 0.9s 的作业全记 300.0s（=调度间隔），
    # 台账因此无法判断卡死、真实失败会被下一轮 success 掩盖。block 级钉死。
    ("OPS-TASK-RUN-DURATION-SANITY", "运行流水时长不混淆且无超45分钟running", "block",
     _c_task_run_duration_sanity),
    # CL-20261214-14：固定域名之外不得再有遗留 quick tunnel 公网入口（unless-stopped 会复活）。
    ("S2-MANUAL-TUNNEL-SINGLE", "S2回执仅固定域名入口且遗留quick tunnel不可达", "warn",
     _c_s2_manual_tunnel_single),
    # CL-20261214-15：DB schedule 是元数据，cron_* 真实触发在宿主 crontab。
    # task_runner 把宿主行镜像到流水 payload.host_cron，比对两处防「只改 DB 假修复」。
    ("OPS-SCHEDULE-SOURCE-ALIGNED", "DB调度字典与宿主crontab实际触发行一致", "block",
     _c_ops_schedule_source_aligned),
    # CL-20261109-21：从「三个周度作业 != 6」扩展到全部带星期位的 apscheduler
    # 作业真实触发星期比对；`1-5` 这类范围错位此前完全没被覆盖，直接让 inventory
    # 每个周一停跑。升级 block：这类错误必然静默断供，不能只当告警。
    ("OPS-WEEKLY-DOW", "DB cron 真实触发星期与代码意图一致", "block", _c_weekly_dow),
    # CL-20261110-10 A：周频改期造成 13 天合法空档被固定 9 天阈值误报成「链路停摆」。
    # 判据换成 cron 感知后，必须用行为对拍锁住「改期不误报 + 连续漏跑仍告警 + 真实接线」。
    ("OPS-JOBHB-CRON-AWARE", "周/月频心跳按 cron 推算应触发且判据真实接线", "block",
     _c_jobhb_cron_aware),
    # CL-20261110-14 C：/var/log 硬编码靠 sudo 维持，且 psql 无 ON_ERROR_STOP 会假绿。
    ("OPS-COMPRESS-LOG-PATH", "压缩脚本日志落在项目可写目录且失败可冒泡", "block",
     _c_compress_log_path),
    # CL-20261111-14：只验「接线」不够——6 张 bar hypertable 合计 5.4 GB 长期
    # compression_enabled=f / 无策略 / 不在存量 SQL 里，作业却天天记 success。
    ("OPS-COMPRESS-EFFECTIVE", "6 张 bar hypertable 压缩真生效", "block",
     _c_compress_effective),
    # CL-20261111-13 / A 接线 S1：熔断模块齐备 + 开关开着，但唯一消费点在
    # fusion_v34 关闭时的 early return 之后（永不可达）→ 投产链路从无保护。
    ("OPS-V5X-BRAKE-WIRED", "V5X 组合熔断真接线", "block",
     _c_v5x_brake_wired),
    # CL-20261110-15：11-09 roll_yield 0 行假绿 + f_atr_pctile 逐日 0 行巡检盲区。
    ("OPS-ROLL-YIELD-ZERO-LOUD", "roll_yield 整交易日零写入必须非零退出且调度已接线",
     "block", _c_roll_yield_zero_loud),
    ("OPS-FACTOR-FRESHNESS-COVERAGE", "因子巡检按交易日出覆盖判据且补算链路真实接线",
     "block", _c_factor_freshness_coverage),
    # CL-20261110-12：11-06 DCE 11 个合约数值腰斩，品种数型监控全 PASS。
    ("OPS-MPR-DCE-CONTRACT-CONTINUITY", "DCE 会员持仓逐合约规模连续（无腰斩/暴涨）",
     "block", _c_mpr_dce_contract_continuity),
    # ★ 2026-12-15（CL-20261215-08）：灾备可恢复性——备份"成功"≠"可恢复"。
    # 恢复演练失败/覆盖率不足 = block；演练记录缺席 = warn（显性化"未验证"）。
    ("OPS-DR-RESTORE-DRILL", "灾备恢复演练通过（可恢复性可验证）",
     "block", _c_dr_restore_drill),
    ("OPS-DR-RESTORE-DRILL-PRESENT", "灾备演练记录存在且不过期",
     "warn", _c_dr_restore_drill_present),
    # ★ 2026-12-15（CL-20261215-09）：离场失败不得静默降级。
    ("OPS-EXIT-SCAN-FAIL", "离场扫描失败可被守卫看见",
     "block", _c_exit_scan_fail),
    # CL-20261122-04：退场豁免是放宽判据，必须有真实引用断言锁住——
    # 既防「定义了没接线」，也防条件被悄悄放宽到放过采集坏值。
    ("OPS-MPR-EXIT-EXEMPTION-WIRED", "DCE 退场豁免真接线且坏值不放行",
     "block", _c_mpr_exit_exemption_wired),
    ("OPS-DAILY-REFRESH-WIRED", "日频刷新链接通且失败冒泡", "block",
     _c_daily_refresh_wired),
    ("OPS-MEM-CALIBER", "内存告警读 cgroup 限额（非宿主全局口径）", "block", _c_mem_caliber),
    ("OPS-LSTM-SNAPSHOT-WRITE", "LSTM 快照共享卷可写且原子写已启用", "warn", _c_lstm_snapshot_write),
    # warn 而非 block：重跑期间最新 run 天然是半成品，靠「活跃写入 <2h」放行；
    # 只有停滞超过 2h 才报，正好抓住 CL-20261108-02 的容器重启误杀。
    ("OPS-BT-RUN-COMPLETE", "最新回测 run 完整或仍在活跃写入", "warn", _c_bt_run_complete),
    # CL-15 之前挂 high 却零断言覆盖：算法一旦回退或重跑错归，没有任何告警。
    # 一条防 SP 回退、一条盯当前主表状态，都是「此刻可判」，不靠时间衰减。
    ("L2-ROLL-GAP-AWARE", "L2 换月映射跨休市感知（055 未回退）", "block", _c_roll_gap_aware),
    ("L2-ROLL-GAP-DATA", "PF888 夜盘换月段位置与后复权偏移", "block", _c_roll_gap_data),
    ("L2-POSITIVITY-SHORTCIRCUIT", "min5 shift 默认路径短路（056 未回退）", "block",
     _c_roll_positivity_shortcircuit),
    # P2-1：审计报告 §4④「三套参数口径并存」的防漂移断言。此前无任何断言在盯
    # 「回测的参数是不是生产在跑的参数」，静默调参 / 静默覆盖都无人察觉。
    ("OPS-FUSION-PROFILE-PINNED", "实际生效 fusion 参数与已登记 V3.4 基线一致",
     "block", _c_fusion_profile_pinned),
    # P2-2：把「哪次启动 / 哪条信号用的是哪套参数」变成机器可判。
    # 特别防「加了列没人填」——qhyc 历史上最隐蔽的失效模式。
    ("OPS-CONFIG-SNAPSHOT-FRESH", "启动快照与信号流水绑定当前生效 params_hash",
     "block", _c_config_snapshot_fresh),
    # P2-3 前置：成交口径是回测结论的地基。此前 close 模式硬编码、无任何断言盯它，
    # 「改成下一根开盘」或「默认被悄悄改掉」都不会有人发现。行为级对拍而非只查源码。
    ("BT-FILL-MODE-WIRED", "回测成交口径 fill_mode 真实接线（默认 next_open +1tick）",
     "block", _c_bt_fill_mode_wired),
    # E1-C / CL-20261108-15：0.5 ATR 不利跳空过滤（语义 B 整段作废）。
    # 行为级合成 K 对拍 + AST 真实引用 + 活跃品种 tick_size 覆盖，
    # 防「定义了没人用」「静默丢滑点」「退化成延后一根」三种假绿。
    ("BT-GAP-FILTER-WIRED", "E1-C 跳空不利过滤（0.5 ATR / 语义 B）真实接线",
     "block", _c_bt_gap_filter_wired),
    # C2b / CL-20261109-05：V5X 回测原为「同根收盘」，与 fusion 的 E1-C 差一整个
    # 成交假设，却没有任何东西阻止别人拿 +273,705 去和 V3.4 比。断言同时钉
    # 「默认口径」「真实接线」「close 零回归」「next_open 确实落在下一根开盘」。
    ("BT-V5X-FILL-MODE-WIRED", "V5X 回测成交口径接 E1-C（默认 next_open / close 零回归）",
     "block", _c_bt_v5x_fill_mode),
    # CL-20261117-02：类默认 gate_lag=0/frozen 是历史归档口径（含前视），
    # 只有 ab_v5x_backtest.py 是 live-like 入口。钉死它的默认值=实盘常量，
    # 防「改一个默认值就悄悄回到含前视、与实盘不可比」。
    ("BT-LIVE-LIKE-PINNED", "live-like 回测默认口径钉死生产 V5X（lag/regime/src/fill）",
     "block", _c_bt_live_like_profile),
    # CL-20261117-03：Web 的 /backtest/v5x/live-like 端点口径取自 live 常量，
    # 且请求模型不接受口径覆盖——防网页又变回「拿另一套策略对比实盘」。
    ("BT-V5X-ENDPOINT-LIVE", "Web V5X live-like 端点口径取自 live 常量（不可覆盖）",
     "block", _c_bt_v5x_endpoint_live),
    # CL-20261117-06：V3.4 fusion 改为端点内惰性 import，不得再是 backtest 路由
    # 模块级加载前置条件（否则 fusion 一坏，V5X 端点跟着挂）。
    ("BT-FUSION-LAZY-IMPORT", "V3.4 fusion 从 backtest 路由解耦（惰性 import）",
     "block", _c_fusion_lazy_import),
    # CL-20261109-10：P6 会话末根集合被历史并集污染，9:00/13:00 被当成末根，
    # SF/SM 十年零成交，且实盘/回测随载入窗口长度分叉。
    ("V5X-P6-SESSIONS", "P6 会话末根取常态末根（非历史并集）", "block",
     _c_v5x_p6_sessions),
    # CL-20261109-08：V5X 只推事件不推持仓，用户漏看一条 CLOSE 就彻底失联；
    # 首份人工清单 5 个仓抄反了 4 个方向，所以「方向标签」也进断言。
    ("V5X-SNAPSHOT-WIRED", "理论持仓快照真实接线且方向标签正确", "block",
     _c_v5x_snapshot_wired),
    # CL-20261124-01：现价改取分钟真实价；必须挡住「换价顺手改了止损/回放口径」。
    ("V5X-SNAPSHOT-LIVE-PRICE", "V5X 快照现价分钟价接线且止损/回放口径隔离", "block",
     _c_v5x_snapshot_live_price),
    # CL-20261128-03：交易消息只含持仓/计划/累计盈亏，系统状态另发一条；
    # 挡住「状态词回流交易消息」「累计口径漂移到别的起点/字段」两类静默漂移。
    ("V5X-PUSH-TRADE-ONLY", "V5X 推送分流（交易信息单一消息 / 系统状态独立）", "block",
     _c_v5x_push_trade_only),
    # CL-20261124-05：离场原因细分。挡住「改 reason 顶替 stop / net 反推吊灯 /
    # 列没加静默丢字段」三种失效——都表现为「照常推送但机制标错」。
    ("V5X-STOP-KIND", "V5X 离场原因细分（吊灯/初始/保本）真实接线", "block",
     _c_v5x_stop_kind),
    # CL-20261211-03：漏扫补扫 / 分口径盈亏 / 中性文案三件套。
    # 12-11 实证：应出 142 条仅落库 101（漏 65 条净 -7,325）；-8,797 混入
    # 3 条从未推送的 replay；13 笔 trail 中 11 笔实亏却被标「锁盈」。
    ("V5X-SIGNAL-COMPLETENESS", "V5X 漏扫补扫接入调度 + 日线判据时刻对齐入库",
     "block", _c_v5x_signal_backfill_wired),
    ("V5X-PNL-SCOPE-LABEL", "V5X 累计盈亏分 live/replay 两口径展示",
     "block", _c_v5x_pnl_scope_label),
    ("V5X-STOP-KIND-LABEL", "V5X 离场文案中性（无「锁盈」误导后缀）",
     "block", _c_v5x_stop_kind_label_honest),
    # CL-20261212-01：系统理论持仓被当成实盘持仓展示 → 用户照单核对处处无仓。
    # 12-12 实证两者在 5 个共有品种方向/手数全不符；必须双口径如实展示差异。
    ("V5X-POSITION-RECONCILE", "V5X 持仓双口径对账（系统理论 vs 已推送跟随）",
     "block", _c_v5x_position_reconcile),
    # CL-20261212-03：孤儿信号（无仓加仓/无仓却平/手数不足/方向相反）持续发生，
    # 最近 12-10 HC888 仍在推。必须标注「勿照此下单」，不拦截、不改策略。
    ("V5X-SIGNAL-PAIRING", "V5X 推送信号账本配对标注（孤儿信号勿照单操作）",
     "block", _c_v5x_signal_pairing),
    # CL-20261109-17：用户要求「60m 收盘 +10s 扫描推送」。四个接缝都可静默断掉
    # （标签不同源 / 没注册 / 字典被写成 5 段 cron / 半截桶门失效），且表现都是
    # 「照常运行就是不推」。这条把它们钉在一处。
    ("V5X-CLOSE-SCAN-WIRED", "V5X 收盘即时扫描链接线（标签同源/注册/字典惰性/窗口语义）",
     "block", _c_v5x_close_scan_wired),
    # CL-20261109-07：ops.scheduled_task.schedule 会覆盖代码 CronTrigger（字典赢）。
    # fusion_scan 字典 1,31 vs 代码 5,35；v5x_scan 靠 executor='manual'+'unknown'
    # 两条巧合才保住节奏 —— 纯属幸存，必须变成断言。
    ("OPS-SCHEDULE-PARITY", "调度频率单一真相（字典 == 代码）", "block",
     _c_schedule_parity),
    # CL-20261108-09：YamlConfig 一度没有 strategies 字段，params_for 恒返回 {}，
    # 而 scheduler 的注释写着「写了就会覆盖」——又一次「口径只存在注释里」。
    ("CFG-STRATEGY-OVERRIDE-WIRED", "策略 config 覆盖层真实生效（strategies.<key>.params）",
     "block", _c_cfg_strategy_override),
    # CL-20261108-06：换月映射有 SQL / Python 两份实现，历史上三次「改一边忘另一边」。
    # 063 首次实施还从 055 文本重建、把 056 的 shift 短路一起覆盖掉（166s/品种、
    # 重新踩 OOM 路径）。两条断言：双真源一致 + 数据层无假跳空。
    ("ROLL-FINER-ANCHOR-WIRED", "min5 锚点取桶内第一根（SQL+056 短路 / Python 双真源）",
     "block", _c_roll_finer_anchor_wired),
    # 2026-11-09 起判据换成精确恒等式：段首那根的 (Δba − Δraw) 必须正好等于 −roll_delta。
    # 原阈值法（|Δba|>50 且 raw 未跳）会把「缺口落在段首 bar 的 open 里」的
    # 正确形态误判成假跳空（OI888@2012-11-02、SF888@2016-09-28 两根即此类）。
    ("ROLL-MIN5-NO-FAKE-JUMP", "5m 换月 delta 精确落在段首（无假跳空）",
     "block", _c_roll_min5_no_fake_jump),
    # CL-20261108-05：四个频率各自建段，历史上不同频率是在不同版本的检测代码下
    # 生成的，"min5 比 min15 少几段"到底是合法的分辨率合并还是丢事件，肉眼分不出。
    # 用 Σroll_delta 守恒 + 段数单调两条恒等式把"同源"钉住（廉价的聚合，不是重算）。
    # CL-20261109-14：旧网格（time_bucket 左沿）内部自洽，跨周期对拍抓不到，
    # 只能直接检 bucket 墙钟。这是「口径已统一」唯一可验证的判据。
    ("L1-SESSION-GRID", "白名单 2015+ L1 bucket 全落在会话网格（旧网格残留=0）",
     "block", _c_l1_session_grid),
    ("ROLL-FREQ-PARITY", "四频换月段同源（Σroll_delta 跨频相等 + 段数单调）",
     "block", _c_roll_freq_parity),
    # CL-20261216-11：P0-2 的回归守卫。修复前 roll_segment 全表停在 11-04 也无人
    # 报警；本条用与调度器同式的双门预检看「现在还有没有检出但没落段的新换月
    # 事件」，并校验字典+代码双侧在位，堵住作业停摆/被禁/注册被删的静默失效。
    ("ROLL-SEG-PENDING", "换月事件全部落段且 roll_segment_build 作业在位",
     "block", _c_roll_segment_pending),
    # CL-20261216-12：主连分钟缺口自愈的回归守卫。上轮误把小节休市当缺口，
    # 真实缺陷是交易时段边界少量品种连续几分钟缺失且无重试；本条用与自愈作业
    # 同式的对拍 + gaps-and-islands，只判 ≥10min 连续缺口（≥2 个自愈周期），
    # 并校验字典行在位，堵住作业停摆/被禁的静默失效。
    ("MINUTE-CONTINUOUS-CONTINUITY", "主连分钟无 ≥10min 连续缺口且自愈作业在位",
     "block", _c_minute_continuous_continuity),
    # CL-20261109-12：增量重建只补新桶，l1 历史被修订后 ba 会静默保留错的 close
    # （adj_offset 却仍正确）。2026-11-09 252/252 对拍才发现 37/38 品种在
    # 2026-10-21~10-28 违约、60m 最大 215 点。这条断言把"静默错位"变成红灯。
    ("BA-PRICE-IDENTITY", "后复权行与原始价自洽（ba.close - adj_offset == raw.close）",
     "block", _c_ba_price_identity),
    # CL-20261111-10：V5X 两批次推送。防「机制写了没人读」——
    #   收盘链必须真按「已定稿/未定稿」拆两批，未定稿品种的信号不许被
    #   dedupe_key 永久固化（残缺 bar 算出的错信号不可逆）。
    #   三面验：AST 真实引用 + 行为级对拍（安全阀真的压得住）+ 窗口口径与合成器同源。
    ("OPS-V5X-TWO-BATCH", "V5X 两批次推送真接线且安全阀真生效",
     "block", _c_v5x_two_batch),
    # CL-20261109-13：2026-11-09 一天之内两次「拿旧迁移作基线 CREATE OR REPLACE」——
    # 063 覆盖 056、065 覆盖 053。每次只丢一个 token，而既有断言各自只盯自己那一个，
    # 正好漏掉被覆盖的那一方。这条按「迁移来源」逐 token 追责，缺了直接报哪个迁移被回退。
    ("MIG-PROC-BASELINE", "关键过程未被旧基线覆盖（迁移 token 集合完整）",
     "block", _c_mig_proc_baseline),
    # P2-3 E2：walkforward 此前用 HourlyBar 查范围，src='bar_60m' 时 0 行 →
    # run_walk_forward 默认调用静默「无数据」。行为级同源对拍，防第二条读取路径复活。
    ("BT-WALKFORWARD-SAME-SOURCE", "walk-forward 日期范围取自唯一 K 线真源",
     "block", _c_bt_walkforward_same_source),
    # CL-20261108-12 / 用户 19:48 拍板：38 白名单是回测与交易池唯一口径。
    # 行为级拒绝非白名单 + AST 真实引用 + 持仓豁免仍在数据链路，三面防漂移。
    ("BT-POOL-IN-WHITELIST", "回测品种池严格 38 白名单（持仓豁免只留数据链路）",
     "block", _c_bt_pool_in_whitelist),
    # P2-5 / CL-20261108-19：B1 执行惩罚（路线图 §3.3 第 2/3/4 项）。
    # 行为级对拍（盘中击穿/一字K/保证金/未收盘K）+ off 逐位零回归 + AST 引用，
    # 防「字段建了没人读」「盘中击穿静默失效」「低波动被误判成停板」三种假绿。
    ("BT-B1-PENALTY-WIRED", "B1 执行惩罚真实接线（盘中击穿/一字K/保证金/未收盘K）",
     "block", _c_bt_b1_penalty_wired),
    # A1 / CL-20261108-20：`member_net_z` 是**横截面** z（品种间排序），却被当
    # 单品种择时门用，实测 19/38 品种 |z|>=1 占比为 0%（静默 100% 误杀）。
    # 断言同时验「两种 z 真不是一回事」（含无前视）与「时序 z 已注册并有数据」。
    ("FACTOR-Z-TS-DISTINCT", "横截面 z 与时序 z 语义可辨且时序 z 已落库",
     "block", _c_factor_z_ts_distinct),
    # A2 / CL-20261108-21：后复权价不是可成交价（JD888 实测 ba.close=-462）。
    # 断言用合成 K 对拍「换月假跳空被消除 + 成交价取真实价」，防静默失真。
    ("BT-BA-PRICE-SPACE", "后复权维度的信号空间与真实价空间已分离",
     "block", _c_bt_ba_price_space),
    # C1 / CL-20261108-22：V5X.3 引擎移植。价值全在「逐位复现冻结版」，
    # 参数或门控一次静默改动就让历史数字不可比，故用行为级门控对拍钉住。
    ("V5X-ENGINE-PARITY", "V5X.3 引擎默认值=冻结参数且五道门控仍生效",
     "block", _c_v5x_engine_parity),
    ("V5X-DATA-SAFETY", "V5X 官方日历真源、会员 z 有效、定稿异常 fail-closed",
     "block", _c_v5x_data_safety),
    ("RES-CALIBER-NO-LOOKAHEAD", "M4 冻结权重、V5X ADD 拒单作废、逐腿成本可重建",
     "block", _c_research_caliber_no_lookahead),
    # C3 / CL-20261108-08：小时级推送链路。两条断言分别钉「口径」与「接线+反解」：
    # t-1 偷看当日会让回测好看但实盘做不到；接线断了或忘反解则推的是负价。
    ("V5X-T1-GATE-NO-LEAK", "V5X t-1 门控不得使用当日日线",
     "block", _c_v5x_t1_gate_no_leak),
    ("V5X-LIVE-WIRED", "V5X 小时扫描已接线且出口价已反解",
     "block", _c_v5x_live_wired),
    # CL-20261108-25：BA 是等差后复权，只对差值平移不变。日频派生（振幅率、
    # 对数收益）若留在 BA 空间，负价处会符号翻转 / 除零，且全程不报错。
    ("BA-REAL-PRICE-DERIVED", "BA 空间的日频派生已回真实价",
     "block", _c_ba_real_price_derived),
    # CL-20261108-24：loguru 只认 {}。写成 %s 会原样打印占位符并丢参数，
    # 事故排查时最需要的信息恰好丢失。只查 loguru 调用方（标准库 %s 是对的）。
    ("LOGURU-FMT-BRACES", "loguru 调用不得使用 % 占位符",
     "block", _c_loguru_fmt_braces),
    # CL-20261108-26：持仓同步此前是「断链 + 一句谎话」——apply_fill 零调用方，
    # bridge_report 的注释却声称持仓已被维护。收口成唯一入口并用开关关掉；
    # 这里钉住「只能有一个入口」与「开关行真的在表里」。
    ("POSITION-SYNC-SINGLE-ENTRY", "写实盘持仓只有 position_sync 一个业务入口",
     "block", _c_position_sync_single_entry),
    ("POSITION-SYNC-SWITCH-DECLARED", "持仓同步/策略单源开关已登记（区分『故意关』与『行不存在』）",
     "block", _c_position_sync_switch_declared),
    # CL-20261108-27：V3.4 停用、V5X.3 接唯一推送源。两个开关同时开是最危险状态：
    # 微信里会同时出现「开多」和「平空」，而两边都自认为对。
    ("STRATEGY-SINGLE-PUSH-SOURCE", "V3.4 与 V5X.3 不得同时作为生产推送源",
     "block", _c_strategy_single_push_source),
    # CL-20261212-07：用户授权 S2 接管唯一推送源、V5X 下线。旧守卫只管
    # V3.4/V5X 互斥、且只查代码接线不查开关值，证明不了「推送源真的切了」，
    # 故新增 block 断言钉死「S2 推 / V5X 停」的此刻状态 + S2 四段真接线。
    ("STRATEGY-PRIMARY-PUSH-S2", "S2 为唯一生产推送源（V5X 已停 + S2 四段真接线）",
     "block", _c_strategy_primary_push_s2),
    # CL-20261108-28：V5 统计起点（2026-11-05 夜盘）必须落在库里。
    # warn 而非 block：回放是一次性数据动作，清库重来不该把守卫打成永久红。
    ("V5X-REPLAY-SEEDED", "V5X 回放补录已落库（source 列 + replay 行）",
     "warn", _c_v5x_replay_seeded),
    # CL-20261109-06：V5X 是唯一推送源，通道退化 = 策略不可用。
    ("V5X-PUSH-FALLBACK-WIRED", "V5X 推送带备用通道且失败可补发",
     "block", _c_v5x_push_channel),
    ("V5X-PUSH-FAILURE-LOUD", "V5X 推送失败必须升级为任务失败",
     "block", _c_v5x_push_failure_loud),
    # 配置态：空值不阻断发布，但要让「单通道」在每轮报告里持续可见。
    ("V5X-PUSH-SINGLE-CHANNEL", "推送存在有效降级路径（webhook 或 spool 信箱）",
     "warn", _c_v5x_push_single_channel),
    # CL-20261129-12：降级通道自己崩了，反而变成告警风暴源头（真实发生过）。
    ("PUSH-SPOOL-REPLAY-HEALTHY", "spool 重放作业可正常执行且近 24h 有成功",
     "block", _c_push_spool_replay_healthy),
    # CL-20261216-04：投递当前健康（连续失败/2h丢失/失败风暴/spool 超限）。
    ("OPS-PUSH-DELIVERY-HEALTHY", "推送投递健康（无连续失败/2h无丢失/spool不超限）",
     "block", _c_push_delivery_healthy),
    # CL-20261129-13：字典必须如实描述运行态（TSDB 覆盖/target 可解析/真节奏）。
    ("OPS-TASK-DICT-ALIGNED", "任务字典如实描述运行态",
     "warn", _c_task_dict_aligned),
    # CL-20261129-18：结构止损（Q7「结构防守位」假设）为研究开关，默认必须 atr。
    ("V5X-STOP-MODE-DEFAULT-ATR", "V5X 默认止损仍为纯 ATR（结构止损仅研究开关）",
     "block", _c_v5x_stop_mode_default_atr),
    # CL-20261130-01：所有策略研究必须复用同一套四关框架，且只手工触发。
    ("RES-AB-GATES-ENFORCED", "A/B 四关框架已接线且保持手工触发",
     "block", _c_res_ab_gates_enforced),
    ("RES-DUPLICATE-CALIBER-CONTROLLED", "5m落单/EVX状态机/研究指标单一真源",
     "block", _c_review_duplicates_controlled),
    # CL-20261110-05：11-09 总行数 -26% 只有 DCE 一个所塌陷，旧新鲜度断言
    # 被「其它三所有数据」掩盖。按交易所各自中位数比，才看得见单所静默断档。
    ("OPS-MPR-EXCHANGE-COVERAGE", "各交易所持仓排名覆盖未塌陷",
     "warn", _c_mpr_exchange_coverage),
    # CL-20261110-07：节后首日（10-08）被星期几众数误判成缺口 → 补进合成脏 bar。
    ("BACKFILL-GAP-CALENDAR-WIRED", "5m 缺口探测接交易日历（防节后首日假阳性）",
     "block", _c_backfill_gap_calendar_wired),
    # CL-20261110-11 / 用户 18:16 拍板①：DCE 官网瑞数 412 时改用新浪单合约补齐。
    # 源码级锁「按名次对齐 + 禁批量清单 + 三道质量门 + 真实接线」，
    # 数据级锁「近 30 天逐日品种覆盖」，防止再出现 11-09 那种单所静默断档。
    ("OPS-DCE-SINA-WIRED", "DCE 新浪单合约通道真实接线且对齐口径正确",
     "block", _c_dce_sina_wired),
    ("OPS-MPR-DCE-COVERAGE", "DCE 会员持仓排名逐日品种覆盖未塌陷",
     "block", _c_mpr_dce_coverage),
    # CL-20261110-08：明细补数 → summary 55 品种，但 18:00 B 组作业已跑完，
    # 因子层停在 41 品种；因子巡检只看整表 max(trade_date)，永远等不到重算。
    # 逐日比对 summary 与 5 个会员类因子的品种数，把「补数后忘记重算」变成可判定的当前状态。
    ("OPS-FACTOR-MPR-COVERAGE", "会员类因子逐日品种覆盖与 summary 一致",
     "block", _c_factor_mpr_coverage),
    # CL-20261110-16：f_amt_conc 因 X888 主力连续 amount 全 NULL 而结构性不可算，
    # 正式退役。锁「代码真接线 + registry 标记 + 历史不删」，防只改注释或删数据蒙混。
    ("OPS-FACTOR-RETIRED-CONSIST", "退役因子在巡检中真接线且历史数据保留",
     "block", _c_factor_retired_consist),
    # CL-20261110-17：f_vwap_dev 有值但语义失真（amount=0 退化成 cl/atr*100），
    # 逐日覆盖类巡检看不见 → 必须锁源码口径 + 数值量级。
    ("OPS-VWAP-CALIBER-WIRED", "f_vwap_dev 成交量加权典型价口径真接线且数值未退化",
     "block", _c_vwap_caliber_wired),
    # CL-20261110-13：作业在跑、流水没写 ≠ 停摆。置 NULL 必须声明真实状态源，
    # 且该来源（job_stats / backtest_result）当前真的健康。
    ("OPS-TASK-STATUS-SOURCE", "非流水监控作业声明真实状态源且来源健康",
     "block", _c_task_status_source),
    ("OPS-REAPED-ABORT-ONLY", "aborted 仅为重启自愈遗留且无僵尸 running",
     "block", _c_reaped_abort_only),
    # CL-20261111-02：_reap_stale_running 原仅启动跑一次，上一进程崩溃残留的 running
    # 僵尸若逃过启动自愈只能等下次重启才清。周期 reaper 每 30 分钟补扫「启动前遗留」僵尸，
    # 且必须零误伤活作业（started_at<启动时刻判定）。断言锁住真接线，防缺陷静默复发。
    ("OPS-REAPER-PERIODIC-WIRED", "周期 reaper 真接线（函数+注册+启动前判定）",
     "block", _c_reaper_periodic_wired),
    # CL-20261110-20：告警刷屏（20 条/日重复 digest）与 jobhb 周频误报，
    # 两条都让交易信号被埋；git 一致性检查在容器内误跑还会推假告警。
    ("OPS-ALERT-DIGEST-DEDUP", "告警汇总按状态指纹去重，不是每 30 分钟重推",
     "block", _c_alert_digest_dedup),
    # CL-20261218-01：作业失败窗口 ≤4h，防止已恢复的陈旧失败持续刷 CRIT。
    ("OPS-ALERT-JOBFAIL-WINDOW", "作业失败告警窗口 ≤4h（已恢复失败不刷屏）",
     "block", _c_alert_jobfail_window),
    # CL-20261221-01：部署窗口失败计数必须套 win 窗口且按条去重（不虚报近4h）。
    ("OPS-ALERT-DEPLOY-WINDOW", "部署窗口失败计数套 win 窗口且按条去重",
     "block", _c_alert_deploy_window),
    # CL-20261221-02：跨周期守卫映射表按会话网格生效日分新旧口径。
    ("DATA-CROSS-TF-SESSION-GRID", "跨周期守卫按会话网格生效日分口径（不误报历史）",
     "block", _c_cross_tf_session_grid),
    ("OPS-JOBHB-STATUS-SOURCE", "心跳阈值/状态源以 ops.scheduled_task 为单一真相",
     "block", _c_jobhb_status_source),
    ("OPS-GIT-SYNC-ENV-GUARD", "一致性检查有宿主环境自检，容器内误跑不推假告警",
     "block", _c_git_sync_env_guard),
    # CL-20261209-11：部署标记满额时丢新首行 → C5 永远漂移。
    ("OPS-DEPLOY-MARK-HEAD", "部署标记满额时仍写新首行（head -n 40 prepend）",
     "block", _c_deploy_mark_head),
    # CL-20261110-21：无信号的收盘根原本完全静默，用户看不到任何推送。
    ("OPS-V5X-BRIEF-WIRED", "收盘链真接线 V5X 状态简报且去重/静默齐全",
     "block", _c_v5x_brief_wired),
    # CL-20261111-01：每小时状态简报须真接线（函数/scheduler 注册/DB 字典行齐全）。
    ("OPS-V5X-HOURLYBRIEF-WIRED", "每小时状态简报真接线（函数/scheduler/DB 行齐全）",
     "block", _c_v5x_hourlybrief_wired),
    # CL-20261112-04：全系统「看不见的问题」四项收口。
    ("OPS-JOB-FAILURE-LOUD", "cron 作业失败被集中汇总进告警 digest", "block",
     _c_job_failure_loud),
    ("OPS-GUARD-SELF-LIVENESS", "不变量守卫自身存活性被独立触发链检查", "block",
     _c_guard_self_liveness),
    ("DATA-L0-SRC-AUDIT", "L0 跨源冲突真可审计（行为探针 + 真接线）", "block",
     _c_l0_src_audit),
    # CL-20261112-06：第三轮「看不见」修复的行为级护栏。
    ("OPS-V5X-BRAKE-CLOSE-SAFE", "组合熔断不误伤 CLOSE 平仓手数", "block",
     _c_v5x_brake_close_safe),
    ("OPS-GUARD-RUN-COMPLETE", "守卫轮次完成标记与期望 09:10 轮次", "block",
     _c_guard_run_complete),
    ("OPS-BACKUP-CAPACITY-SAFE", "周全量备份容量受控且状态可见", "block",
     _c_backup_capacity_safe),
    ("OPS-PGDATA-BIND-MOUNT", "PGDATA 宿主 bind mount 生效且已持久化", "block",
     _c_pgdata_bind_mount),
    ("OPS-DATA-DISK-SAFE", "/data 卷水位受控且宿主监控新鲜", "block",
     _c_data_disk_safe),
    ("OPS-PUSH-GUARD-R3", "推送额度 DB 持久化 + 备用通道真接线", "block",
     _c_push_guard_r3),
    # CL-20261116-01：少数面发现独立分区。两条 block 级防漂移——
    # 一条防「表建了没人读」（真实引用），一条防「研究数据渗进交易链路」（硬隔离）。
    ("BS-SCHEMA-WIRED", "少数面分区真实接线（表+数据+API+视图）", "block",
     _c_bs_schema_wired),
    ("BS-ISOLATED-FROM-TRADING", "少数面分区与交易链路硬隔离", "block",
     _c_bs_isolated_from_trading),
    # CL-20261126-02：上游陈旧合约批次污染清单 → 水位归零 → 采集超时 → flock 假失败。
    ("L0-UNIVERSE-NOT-STALE", "active 合约清单非陈旧且 refresh 拒绝污染", "block",
     _c_universe_not_stale),
    ("DATA-CONTRACT-INTRADAY-FRESH", "采集时段内 contract 跟平 continuous", "block",
     _c_contract_intraday_fresh),
    # CL-20261127-02：akshare chinese_list 缺「氢氧化锂」→ 现货接口 0 行 →
    # 三表派生链停更。兜底补丁必须真实接线、只影响未知品种、退出后复原。
    ("SPOT-BASIS-AKSHARE-UNKNOWN-VARIETY", "现货接口未知品种兜底真实接线且可复原",
     "block", _c_spot_basis_unknown_variety),
    # CL-20261201-01：安全审查 H1+H2——鉴权必须 fail-closed，前端不得打包共享密钥。
    ("OPS-AUTH-FAIL-CLOSED", "鉴权 fail-closed + 会话 Cookie 双通道 + 前端不打包 key",
     "block", _c_auth_fail_closed),
    # CL-20261216-20/22：平滑主连延伸真产出 + 新鲜 + 真引用（防作业空转复发）。
    ("DATA-SMOOTH-EXT-FRESH", "平滑主连延伸真产出 + 新鲜 + 特征链路真引用",
     "block", _c_data_smooth_ext_fresh),
    # CL-20261216-21：补数作业锁外预检 + 语句超时 + 持锁告警（防慢查询堵分钟管线）。
    ("OPS-GAP-BACKFILL-LOCK-GUARD", "补数作业锁外预检 + 语句超时 + 持锁告警",
     "block", _c_gap_backfill_lock_guard),
    # CL-20261217-01：L1/BA 不得有上午尾段错打成下午标签的无源未来桶。
    ("DATA-L1-NO-FUTURE-BUCKET", "L1/BA 无无源未来时间戳桶",
     "block", _c_l1_no_future_bucket),
    # CL-20261206-10：/health 就绪率分子分母同集，恢复 [0,1] 语义与门控能力。
    ("OPS-HEALTH-READY-RATIO", "/health ready_ratio 分子分母同为目标品种集（[0,1]）",
     "block", _c_health_ready_ratio),
    # CL-20261209-06：六维优化 KPI 每日快照三件套 —— 新鲜、真接线、阈值钉死。
    # 三缺一都会让「长期优化可量化可跟踪」退化成一句口号：
    # 表建了没人写 = 无基线；写了没人读 = 无对照；阈值能改 = 无护栏。
    ("OPS-KPI-SNAPSHOT-FRESH", "六维 KPI 每日快照新鲜且六层齐全",
     "block", _c_kpi_snapshot_fresh),
    ("OPS-KPI-SNAPSHOT-WIRED", "六维 KPI 快照真接线（脚本/调度/字典/表）",
     "block", _c_kpi_snapshot_wired),
    ("OPS-KPI-GUARDRAIL-PINNED", "MDD<=20% / TOP5<=50% 护栏已钉死并写入快照",
     "block", _c_kpi_guardrail_pinned),
    # CL-20261209-07 第1件：归档基线入快照后，护栏有裁判对象且归档不冒充实盘。
    ("OPS-KPI-ARCHIVE-CALIBER", "归档基线入快照且未冒充实盘（caliber 钉死+实盘仍缺）",
     "block", _c_kpi_archive_caliber),
    # CL-20261209-09 第3件：护栏超限有显式处置动作，非静默/非自动交易。
    ("OPS-KPI-SNAPSHOT-TIMEOUT", "KPI快照脚本带DB超时保护（防PG恢复期挂起误记success）",
     "block", _c_ops_kpi_snapshot_timeout),
    ("OPS-KPI-BREACH-ACTION", "护栏超限有显式处置动作（非静默/非自动交易/口径不混）",
     "block", _c_kpi_breach_action),
    # CL-20261210-04：跨周期校验 timestamptz 显式写法防回退（516s 慢查询）。
    ("DATA-CROSS-TF-CHUNK-PRUNE", "跨周期校验显式 timestamptz 目标戳（chunk 剪枝生效）",
     "block", _c_cross_tf_chunk_prune),
    # CL-20261223-01：盘立方主连换月影子对齐层（方案A）——真实引用+口径钉死+新鲜度。
    ("PLF-MI-SHADOW-WIRED", "盘立方影子映射被换月视图真实引用且规则口径 vol_max K=2",
     "block", _c_plf_mi_shadow_wired),
    ("PLF-MI-SHADOW-FRESH", "盘立方影子映射最新日追平 contract_daily 且覆盖白名单",
     "warn", _c_plf_mi_shadow_fresh),
    # CL-20261223-02：源表年份错标与别名重复行单列工单并修复（窗口化断言）。
    ("DATA-CONTRACT-DAILY-CLEAN", "contract_daily 年份错标/别名重复已单列工单且近30日无脏行",
     "block", _c_contract_daily_clean),
    # CL-20261223-03：影子层每日自动刷新调度 + 异常不吞 returncode。
    ("OPS-PLF-MI-AUTO-WIRED", "影子层自动刷新已挂 crontab 且异常不吞 returncode",
     "block", _c_ops_plf_mi_auto_wired),
    # CL-20261223-05：流畅趋势 + 路径 A/B 叠加策略模块（真实引用 + 口径钉死 + 实盘隔离）
    ("FLOW-OVERLAY-WIRED", "路径A/B叠加视图与取数层真实引用影子换月视图、分档画像与保证金快照",
     "block", _c_flow_overlay_wired),
    ("FLOW-MARGIN-CALIBER", "用户保证金率快照口径钉死（38品种均值14.61%、AO=12%、FU=29%）",
     "block", _c_flow_margin_caliber),
    ("FLOW-EXEC-GATE", "流畅策略默认隔离：execution_enabled全false、无生产调度、门禁代码在位",
     "block", _c_flow_exec_gate),
    ("FLOW-PLF-BASELINE", "plf基准统计已注入且与锁定口径一致、无逐根K线落库、内存管道代码在位",
     "block", _c_flow_plf_baseline),
    # CL-20261224-01：用户裁决清理新入库/派生的 plf 数据；恢复须另立 CL 并改本断言。
    ("PLF-DATA-CLEAN", "plf派生表全空、自动刷新停用、表结构与代码保留",
     "block", _c_plf_data_clean),
    # CL-20261224-02：2020-01-01 单双边口径切换全链路归一（L0/L1/L2 + loader 接线）。
    ("DATA-CALIBER-SINGLE-SIDE-2020", "L0 同合约跨 2020 量仓无 2 倍断层",
     "block", _c_data_caliber_single_side_2020),
    ("DATA-CALIBER-CROSS-YEAR-OI", "L1/L2 物化层跨 2020 持仓量连续",
     "block", _c_data_caliber_cross_year_oi),
    ("DATA-CALIBER-LOADER-WIRED", "loader 按 (exchange,ts) 分段归一 volume+OI 且 caliber_oi 在位",
     "block", _c_data_caliber_loader_wired),
    # CL-20261225-02/03/04：哨兵、OHLC 自洽、新源成交额口径降级防复发。
    ("DATA-NO-VOLUME-SENTINEL", "L0/L1/L2 无负成交量哨兵",
     "block", _c_no_volume_sentinel),
    ("DATA-OHLC-SELF-CONSISTENT", "L1/L2 OHLC 自洽",
     "block", _c_ohlc_self_consistent),
    ("DATA-AMOUNT-CALIBER-CONSISTENT", "新源成交额口径显式降级",
     "warn", _c_amount_caliber_consistent),
    ("OPS-GUARD-UTC-SEMI-OPEN", "守卫分钟表按日过滤走 UTC 半开区间（CL-20261225-14）",
     "block", _c_guard_utc_semi_open),
    ("OPS-S2-SESSION-BOUNDARY-SKIP", "S2 收盘边界快退与非边界 fail-loud 保留（CL-20261225-15）",
     "block", _c_s2_session_boundary_skip),
    ("S2-DUAL-TRACK-RECON-WIRED", "S2 双轨口径对账接线与口径披露（CL-20261226-01）",
     "block", _c_s2_dual_track_recon_wired),
    # CL-20261226-02 · 盘立方 10 类可迁移机制
    ("PLF-MECH-01-CAPABILITY", "机制#1 能力协商门禁与回测证据信封", "block", _c_plf_mech01_capability),
    ("PLF-MECH-02-QUOTA", "机制#2 原子配额与受理口径", "block", _c_plf_mech02_quota),
    ("PLF-MECH-03-ERROR-CODES", "机制#3 错误码分级与不可重试边界", "block", _c_plf_mech03_error_codes),
    ("PLF-MECH-04-RECEIPT", "机制#4 写操作回执与结果未知对账", "block", _c_plf_mech04_receipt),
    ("PLF-MECH-05-CLEANUP", "机制#5 清理失败显式标记", "block", _c_plf_mech05_cleanup),
    ("PLF-MECH-06-DEFAULT-IMMUTABLE", "机制#6 源码默认参数不可回写", "block", _c_plf_mech06_default_params),
    ("PLF-MECH-07-ACTUAL-BARS", "机制#7 实际 K 线取数不强制日历", "block", _c_plf_mech07_actual_bars),
    ("PLF-MECH-08-UNIQUE-RESOLVE", "机制#8 标的目录唯一解析不猜测", "block", _c_plf_mech08_unique_resolve),
    ("PLF-MECH-09-NO-WORKAROUND", "机制#9 禁止规避掩盖协议故障", "block", _c_plf_mech09_no_workaround),
    ("PLF-MECH-10-EQUITY-CURVE", "机制#10 资金曲线口径纪律", "block", _c_plf_mech10_equity_curve),
    # CL-20261226-03 · 证据链自动化（声明 vs 实际）
    ("EVID-WAIVER-DECISION-GATE", "WAIVED 决策门槛证据链（CL-20261226-03）", "block", _c_evid_waiver_decision_gate),
    ("EVID-BRAKE-DECLARATION-HONESTY", "组合熔断声明 vs 实际生效诚实暴露（CL-20261226-03）", "block", _c_evid_brake_declaration_honesty),
    ("OPS-OVERLAY-COLD-RECLAIM", "冷 overlay 单块串行回收机制（CL-20261226-04）", "block", _c_ops_overlay_cold_reclaim),
    ("OPS-REPO-HYGIENE-AUDIT", "代码库卫生 C6 接线与台账（CL-20261226-05）", "block", _c_ops_repo_hygiene_audit),
    # CL-20261226-06/07 · 采集取数元数据 + 双轨归因全覆盖
    ("DATA-COLLECT-RANGE-METADATA", "采集侧取数元数据披露与接线（CL-20261226-06）", "info", _c_data_collect_range_metadata),
    ("S2-DUAL-ATTRIBUTION-WIRED", "S2 双轨归因全覆盖与语义拆分（CL-20261226-07）", "block", _c_s2_dual_attribution_wired),
    ("DATA-L0-UPSERT-SCHEMA-PINNED", "实时分钟 upsert schema 与 caliber_amt 对齐（CL-20261226-09）", "block", _c_data_l0_upsert_schema_pinned),
    ("OPS-SYNTH-L1-STALE-WINDOW", "指数层 stale 检查 l1 时间窗下界（CL-20261226-10）", "block", _c_ops_synth_l1_stale_window),
]


def _load_waivers(session) -> dict[str, str]:
    """key -> change_id（同一 key 多条时取最新）。"""
    rows = session.execute(text(f"""
        SELECT change_id, invariant_keys FROM ops.change_log
        WHERE status IN ({','.join("'%s'" % s for s in OPEN_STATUS)})
          AND invariant_keys IS NOT NULL AND invariant_keys <> ''
        ORDER BY created_at
    """)).fetchall()
    out: dict[str, str] = {}
    for cid, keys in rows:
        for k in re.split(r"[,\s]+", keys.strip()):
            if k:
                out[k] = cid
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="qhyc 不变量守卫")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    ap.add_argument("--record", action="store_true", help="结果写入 ops.invariant_check")
    ap.add_argument("--alert", action="store_true", help="block 级 FAIL 时推送")
    ap.add_argument("--only", default="", help="只跑 key 前缀匹配")
    ap.add_argument("--no-waiver", action="store_true", help="验收模式：忽略台账豁免")
    args = ap.parse_args()

    run_id = f"{datetime.now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
    results: list[Result] = []
    try:
        with session_scope() as s:
            ctx = Ctx(session=s)
            ctx.whitelist = {r[0] for r in ctx.rows(WHITELIST_SQL)}
            try:
                from app.core.config import get_settings
                ctx.cfg_products = {
                    re.sub(r"888$", "", m.symbol)
                    for m in get_settings().main_contracts
                }
            except Exception as e:  # noqa: BLE001
                results.append(Result(
                    "VAR-CONFIG-LOAD", "读取 cloud.yaml 主连", "block", False,
                    "配置可读", f"异常 {type(e).__name__}", str(e)[:200]))
            waivers = {} if args.no_waiver else _load_waivers(s)

            for key, title, severity, fn in INVARIANTS:
                if args.only and not key.startswith(args.only):
                    continue
                try:
                    ok, exp, obs, detail = fn(ctx)
                except Exception as e:  # noqa: BLE001
                    s.rollback()
                    ok, exp, obs, detail = False, "执行不报错", f"{type(e).__name__}: {e}"[:200], ""
                    severity = "block"
                r = Result(key, title, severity, ok, exp, obs, detail)
                if not ok and key in waivers:
                    r.status = "WAIVED"
                    r.waiver_ref = waivers[key]
                elif ok:
                    r.status = "PASS"
                else:
                    r.status = "FAIL"
                results.append(r)

            if args.record:
                for r in results:
                    s.execute(text("""
                        INSERT INTO ops.invariant_check
                            (run_id, check_key, title, severity, status,
                             expected, observed, detail, waiver_ref)
                        VALUES (:rid, :k, :t, :sev, :st, :exp, :obs, :det, :wr)
                    """), {"rid": run_id, "k": r.key, "t": r.title, "sev": r.severity,
                           "st": r.status, "exp": r.expected, "obs": r.observed,
                           "det": r.detail[:1000], "wr": r.waiver_ref or None})
                # CL-20261112-06 P1：只有整轮跑完才写完成标记；半途崩溃时
                # 本行不会落库，_check_guard_liveness 与 OPS-GUARD-RUN-COMPLETE
                # 会据此判定「守卫没跑完」，而不是被逐条流水骗成 PASS。
                s.execute(text("""
                    INSERT INTO ops.invariant_run
                        (run_id, finished_at, n_total, n_fail, n_waived, n_warn)
                    VALUES (:rid, now(), :n, :nf, :nw, :nwarn)
                    ON CONFLICT (run_id) DO UPDATE SET
                        finished_at = EXCLUDED.finished_at,
                        n_total = EXCLUDED.n_total, n_fail = EXCLUDED.n_fail,
                        n_waived = EXCLUDED.n_waived, n_warn = EXCLUDED.n_warn
                """), {
                    "rid": run_id, "n": len(results),
                    "nf": sum(1 for x in results if x.status == "FAIL"),
                    "nw": sum(1 for x in results if x.status == "WAIVED"),
                    "nwarn": sum(1 for x in results
                                 if x.severity == "warn" and x.status == "FAIL"),
                })
                s.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[guard] 运行失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    real_fail = [r for r in results if r.status == "FAIL"]
    blocked = [r for r in real_fail if r.severity == "block"]
    waived = [r for r in results if r.status == "WAIVED"]

    if args.json:
        print(json.dumps({
            "run_id": run_id,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "total": len(results),
            "pass": sum(1 for r in results if r.status == "PASS"),
            "fail": len(real_fail), "waived": len(waived),
            "exit_code": 1 if blocked else 0,
            "results": [r.__dict__ for r in results],
        }, ensure_ascii=False, indent=2))
    else:
        icon = {"PASS": "✅", "FAIL": "❌", "WAIVED": "🟡", "SKIP": "⏭"}
        print(f"\nqhyc 不变量守卫  run={run_id}")
        print("=" * 96)
        print(f"{'状态':<4} {'断言':<34} {'实测':<28} 依据/说明")
        print("-" * 96)
        for r in results:
            # 分级显示（2026-11-09）：
            #   block 级 FAIL → ❌（拦发布）
            #   warn  级 FAIL → ⚠️（要处理但不拦）
            #   info  级 FAIL → ℹ️（设计如此，例如「配置允许是白名单超集」）
            # 三者混成一个 ❌ 会让人以为守卫坏了，也会让「FAIL 数」永远降不到 0。
            if r.status == "FAIL":
                ic = {"block": "❌", "info": "ℹ️"}.get(r.severity, "⚠️")
            else:
                ic = icon.get(r.status, "?")
            print(f"{ic} {r.key:<32} {r.observed[:26]:<28} "
                  f"{r.waiver_ref or ''}")
            if r.detail and r.status != "PASS":
                print(f"     └ {r.detail[:150]}")
        print("-" * 96)
        n_info = sum(1 for r in real_fail if r.severity == "info")
        n_warn_fail = sum(1 for r in real_fail
                          if r.severity not in ("block", "info"))
        # ★ FAIL 只数 block（2026-11-09）：原先用 len(real_fail)，把 warn/info 也算进
        #   FAIL，于是「58 PASS · FAIL 3 · 仅告警 2 · INFO 1」——3 就是那 2+1 重复计数，
        #   三项相加还等于 61，看起来自洽但含义是错的：全绿的一轮会显示 FAIL 3，读到的人
        #   只会记住「有 3 个失败」。这正是要防的「监控骗人」的镜像版本（狼来了）。
        n_block_fail = sum(1 for r in real_fail if r.severity == "block")
        tail = ""
        if n_warn_fail:
            tail += f" · 仅告警 {n_warn_fail}"
        if n_info:
            tail += f" · INFO {n_info}"
        print(f"合计 {len(results)}：PASS {sum(1 for r in results if r.status == 'PASS')}"
              f" · FAIL {n_block_fail}{tail} · WAIVED {len(waived)}")
        if waived:
            print("\n已挂账缺口（不算违约，但必须有人推进）：")
            for r in waived:
                print(f"  {r.waiver_ref} ← {r.key}：{r.detail[:110] or r.observed}")
        if blocked:
            print("\n❌ 验收模式下未豁免的阻断项（豁免已禁用）：" + ", ".join(r.key for r in blocked))

    if args.alert and (blocked or waived):
        try:
            from app.ops.alerting import send_alert
            lines = [f"❌ {r.key}: {r.detail or r.observed}" for r in blocked]
            lines += [f"🟡 {r.waiver_ref} {r.key}: {r.detail[:90]}" for r in waived]
            send_alert(
                f"[qhyc守卫] {'FAIL' if blocked else '欠账'} {len(blocked)}块/{len(waived)}挂账",
                "\n".join(lines)[:1500],
                key="invariant_guard",
            )
        except Exception as e:  # noqa: BLE001
            print(f"[guard] 告警失败：{e}", file=sys.stderr)

    return 1 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())

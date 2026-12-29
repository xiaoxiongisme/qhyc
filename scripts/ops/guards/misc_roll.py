# -*- coding: utf-8 -*-
"""misc 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

import ast
from bisect import bisect_left
from decimal import Decimal
from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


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
            SQL_COMMON['K11']) or ""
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
            SQL_COMMON['K11']) or ""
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


_ROLL_MIN5_EPS = Decimal("1e-6")
_ROLL_MIN5_BIG = Decimal("50")


def _roll_min5_calc_symbol(symbol: str, segs: list, ba_rows: list, raw_rows: list):
    """单品种纯计算：精确复现旧 SQL 的内连接存在性与 numeric NULL 三值语义。

    ``segs`` 为 ``(seg_start, roll_delta, win_lo)``，其中 ``win_lo`` 由 SQL 端计算
    ``seg_start - interval '3 days'`` 传入，避免客户端时区/精度换算偏差。
    返回 ``(symbol, n, bad, mx_float_or_None, big)``；``n == 0`` 返回 ``None``
    （与旧 SQL ``GROUP BY symbol`` 在无存活行时不产出分组行一致）。
    """
    m_ba = {r[0]: r[1] for r in ba_rows}
    m_raw = {r[0]: r[1] for r in raw_rows}
    keys_ba = sorted(m_ba)
    keys_raw = sorted(m_raw)
    n = bad = big = 0
    mx = None
    for st, rd, wlo in sorted(segs, key=lambda r: r[0]):
        # INNER JOIN ba_at / raw_at：段首 T 行必须在两表同时存在（哪怕 close 为 NULL）
        if st not in m_ba or st not in m_raw:
            continue
        # INNER JOIN LATERAL p/q：两表都必须有 [wlo, st) 内的最近一根前收 bar
        ib = bisect_left(keys_ba, st) - 1
        ir = bisect_left(keys_raw, st) - 1
        if ib < 0 or ir < 0 or keys_ba[ib] < wlo or keys_raw[ir] < wlo:
            continue
        cba = m_ba[st]
        craw = m_raw[st]
        p = m_ba[keys_ba[ib]]
        q = m_raw[keys_raw[ir]]
        n += 1
        # SQL NULL 参与算术得到 NULL：FILTER 不计数、max() 跳过，但 count(*) 仍计入 n
        if None not in (cba, p, craw, q, rd):
            d = abs((cba - p) - (craw - q) + rd)
            if d > _ROLL_MIN5_EPS:
                bad += 1
            if mx is None or d > mx:
                mx = d
        if cba is not None and p is not None and abs(cba - p) > _ROLL_MIN5_BIG:
            big += 1
    if n == 0:
        return None
    return symbol, n, bad, (float(mx) if mx is not None else None), big


def _roll_min5_residuals_by_symbol(c: Ctx, syms: list[str]) -> list:
    """逐品种按 ``symbol + [lo, hi]`` 有界索引取数后纯 Python 计算，消除压缩表解压驻留。

    CL-20261229-10：旧 SQL 的前收 3 天 LATERAL 不等式范围在 TimescaleDB 压缩分块上
    展开约 270 个 chunk，``Limit`` 下无 Sort，解压器状态在语句级内存上下文跨外层
    迭代累积（``enable_memoize=off`` 无效），后端峰值 RSS 实测 3.44GB（JD888 单品种
    参考查询达 5.75~5.99GB），是 2026-12-29 09:21 定时守卫 OOM kill 的直接根因。
    改为单品种一次区间索引扫描（解压器随该品种查询结束释放）+ bisect 定位前收，
    计算口径、窗口（近 1 年段首、前收 3 天）、阈值（1e-6 / 50）完全不变。
    """
    seg_rows = c.rows("""
        SELECT symbol, seg_start, roll_delta,
               seg_start - interval '3 days' AS win_lo
          FROM l2_adj.roll_segment
         WHERE freq = 'min5' AND symbol = ANY(:syms)
           AND seg_start >= now() - interval '1 year'
         ORDER BY symbol, seg_start
    """, syms=syms)
    by_sym: dict = {}
    for sym, st, rd, wlo in seg_rows:
        by_sym.setdefault(sym, []).append((st, rd, wlo))
    out = []
    for sym in sorted(by_sym):
        segs = by_sym[sym]
        lo = min(r[2] for r in segs)
        hi = max(r[0] for r in segs)
        # 不加 SQL ORDER BY（由下方 Python sorted(m_ba) 排序）：避免压缩分块触发
        # ChunkAppend 有序归并 / 顶层 Sort 的跨分块执行开销。
        ba_rows = c.rows("""
            SELECT bucket, close FROM l2_adj.bar_5m_ba
             WHERE symbol = :sym AND bucket >= :lo AND bucket <= :hi
        """, sym=sym, lo=lo, hi=hi)
        raw_rows = c.rows("""
            SELECT bucket, close FROM l1_mkt.bar_5m
             WHERE symbol = :sym AND bucket >= :lo AND bucket <= :hi
        """, sym=sym, lo=lo, hi=hi)
        item = _roll_min5_calc_symbol(sym, segs, ba_rows, raw_rows)
        if item is not None:
            out.append(item)
    return out


def _roll_min5_static_regress(self_src: str) -> tuple[list[str], int]:
    """用 AST 提取目标函数内的非 docstring 字符串常量做防 OOM 回退断言。"""
    tree = ast.parse(self_src)
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    g_fn = fns.get("_c_roll_min5_no_fake_jump")
    f_fn = fns.get("_roll_min5_residuals_by_symbol")
    if g_fn is None or f_fn is None:
        return ["缺 _c_roll_min5_no_fake_jump 或 _roll_min5_residuals_by_symbol 定义"], 0

    def _consts(node: ast.FunctionDef) -> list[str]:
        doc_ids = set()
        for x in ast.walk(node):
            if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
                if (x.body and isinstance(x.body[0], ast.Expr)
                        and isinstance(x.body[0].value, ast.Constant)
                        and isinstance(x.body[0].value.value, str)):
                    doc_ids.add(id(x.body[0].value))
        return [n.value for n in ast.walk(node)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
                and id(n) not in doc_ids]

    regress = []
    body_sql = "\n".join(_consts(g_fn) + _consts(f_fn))
    for bad_pat in ("LATERAL", "ARRAY(SELECT seg_start"):
        if bad_pat in body_sql:
            regress.append(f"仍含高危 SQL 模式 {bad_pat}（压缩表范围解压 OOM 源）")
    lo_cnt = sum(s.count("bucket >= :lo") for s in _consts(f_fn))
    hi_cnt = sum(s.count("bucket <= :hi") for s in _consts(f_fn))
    if lo_cnt < 2 or hi_cnt < 2:
        regress.append("bar_5m_ba/bar_5m 缺单品种 :lo/:hi 双边界索引裁剪")
    if "interval '3 days'" not in body_sql:
        regress.append("缺前收 3 天窗口（开放区间会扫全历史）")
    if "seg_start >= now() - interval '1 year'" not in body_sql:
        regress.append("缺段表近 1 年下界（窗口口径漂移）")
    c_fn = fns.get("_roll_min5_calc_symbol")
    has_bisect = (c_fn is not None and any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "bisect_left"
        for n in ast.walk(c_fn)))
    if not has_bisect:
        regress.append("缺基于 bisect_left 的纯计算函数 _roll_min5_calc_symbol")
    return regress, lo_cnt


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
    # CL-20261229-10：静态防回退改为 AST 节点定位 + 字符串常量检查，
    # 不再依赖字符串切割，并禁止重新引入 LATERAL 范围解压 / ARRAY(seg_start) 写法。
    _regress, _lo_cnt = _roll_min5_static_regress(guard_source())
    if _regress:
        return False, label, f"静态防回退失败(:lo边界={_lo_cnt})", "；".join(_regress)
    syms = sorted({w if w.endswith("888") else w + "888" for w in c.whitelist})
    try:
        # 64MB /dev/shm 装不下并行 worker 段（实测 DiskFull），关并行再跑
        c.session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
        rows = _roll_min5_residuals_by_symbol(c, syms)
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
        from app.jobs.source_tree import find_function_def, get_function_source, has_registered_job
        _r = Path(__file__).resolve().parents[2]
        src_ok = (has_registered_job(_r, "roll_segment_build")
                  and find_function_def(_r, "_roll_segment_build_job") is not None
                  and "sp_build_l2_roll_segment" in get_function_source(_r, "_roll_segment_build_job"))
    except Exception:                                     # noqa: BLE001
        src_ok = False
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
    from .data import _chunk_lifecycle_check
    pred = ("symbol = ANY(:syms) "
            "AND bucket >= timestamptz '2015-01-01 00:00+08' "
            "AND to_char(bucket, 'HH24:MI') = ANY(:labs)")
    bad: list[str] = []
    n_comp = n_base = n_uncomp = 0
    for tbl, labs in bad_labels.items():
        b, (nc, nb, nu) = _chunk_lifecycle_check(
            c, (f"l1_mkt.{tbl}",), pred, "l1_session_grid",
            {"syms": syms, "labs": labs})
        bad += [f"{tbl}:{x}" for x in b]
        n_comp += nc
        n_base += nb
        n_uncomp += nu
    return (not bad), label, (
        f"{len(syms)} 个 symbol / 2015-01-01 起 / "
        f"压缩块基线 {n_base}/{n_comp} / 活跃块实时扫 {n_uncomp}"), (
        "；".join(bad[:12]) if bad else
        "CL-20261109-14 已重建 2015+ 会话网格；CL-20261226-13 分层审计")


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
    必须 block 级钉死。G-2（CL-20261226-43）起冷启动无水位行 / L0 为空改
    fail-closed（不再真空 PASS），水位是否接线仍由 WIRED 断言覆盖。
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
        return False, "水位不超过 L0 实际最新分钟", "无水位行（fail-closed）", \
            "ops.bar_synth_watermark 无 l1_bar_synth 行，拒绝空集放行"
    cov, mx = row[0]
    if cov is None or mx is None:
        return False, "水位不超过 L0 实际最新分钟", "水位或 L0 为空（fail-closed）", \
            "covered_until 或 L0 max(ts) 为空，拒绝空集放行"
    # 允许水位比 L0 最新分钟领先不超过 1 小时（追平时的并发写入边界）；
    # 超过 36h = 水位跑到未来一个交易日以上 = 判定前移漏桶。
    lead_h = (cov - mx).total_seconds() / 3600
    ok = lead_h <= 36
    return ok, "水位不超过 L0 实际最新分钟（防前移漏桶）", (
        f"covered={cov:%Y-%m-%d %H:%M} L0max={mx:%Y-%m-%d %H:%M} lead={lead_h:.1f}h"), (
        "" if ok else "水位领先 L0 超过 36h，疑似前移漏桶——检查 advance_watermark 是否只在追平后调用")

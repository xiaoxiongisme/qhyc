# -*- coding: utf-8 -*-
"""data 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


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
        SQL_COMMON['K04'])]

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
    now_sh = c.scalar(SQL_COMMON['K07'])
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
    now_sh = c.scalar(SQL_COMMON['K07'])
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
        SQL_COMMON['K13']) or 0)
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
            SQL_COMMON['K10']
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
    if fresh and enough:
        return True, "portfolio_equity 新鲜且样本 ≥ 熔断下限（或已拍板诚实挂账且无伪造净值）", (
            f"{n} 行/{need} 天，最新 {last}（{days} 天前） mode=active"), "；".join(detail)

    # CL-20261226-20（铁律#6 + 诚实披露）：用户已拍板挂账（CL-20261225-10 不补真实净值、
    # 维持影子跟踪）时，空转不是当前违约，而是已声明状态；本断言转去硬判两件此刻事实：
    #   ① 挂账仍 open 且诚实披露（note 含 影子/空转）；
    #   ② 防伪造净值：portfolio_equity 最新 trade_date 不得晚于 account_equity 真源最大日期
    #      （绕过账户真源往熔断表直插假净值立即 FAIL），也不得晚于 CURRENT_DATE。
    cl = c.rows("""
        SELECT status, decision_note FROM ops.change_log
        WHERE change_id = 'CL-20261225-10'
    """)
    open_st = ("proposed", "approved", "in_progress", "deferred")
    note = str(cl[0][1] or "") if cl else ""
    declared_shadow = bool(cl and cl[0][0] in open_st and ("影子" in note or "空转" in note))
    acc_has = bool(c.scalar("SELECT to_regclass('public.account_equity') IS NOT NULL"))
    acc_max = c.scalar("SELECT max(trade_date) FROM account_equity") if acc_has else None
    cur_d = c.scalar("SELECT CURRENT_DATE")
    fake_future = (last is not None and cur_d is not None and last > cur_d)
    beyond_src = (last is not None and acc_max is not None and last > acc_max)
    anti_fake_ok = not (fake_future or beyond_src)
    ok = declared_shadow and anti_fake_ok
    obs = (f"{n} 行/{need} 天，最新 {last}（{days} 天前） mode=declared_shadow_inert "
           f"declared={declared_shadow} anti_fake={anti_fake_ok}")
    detail.append(f"声明挂账={declared_shadow}（CL-20261225-10 影子跟踪），"
                  f"防伪造核验：超真源account_equity({acc_max})={beyond_src} 超今日={fake_future}")
    return ok, "portfolio_equity 新鲜且样本 ≥ 熔断下限（或已拍板诚实挂账且无伪造净值）", obs, "；".join(detail)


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
        SQL_COMMON['K08'])
    cal_max = c.scalar(SQL_COMMON['K14'])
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
            SQL_COMMON['K06']))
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
    # CL-20261226-23：先取增量侧非空 symbol 集合（syms），再用 LATERAL ORDER BY ts LIMIT 1
    # 逐 symbol 点取首尾点，替代两个 CTE 全量解压 400 天 minute_bar 后 DISTINCT ON 排序
    # （旧 SQL 实测单次 13142.2ms、磁盘溢写 23.8MB；本写法 2922.8ms，80 对非空分母逐行相等）。
    # ★ CL-20261228-04 窗口等价收紧：syms/i 的增量段限定 ts >= now()-60d，
    #   而最终接缝判据要求 extract(epoch from i.its - h.hts) <= 2*86400，
    #   故任何可能通过判据的 h.hts 必 >= now()-62d；原 h 分支扫描 400 天属严格冗余，
    #   实测在盘中并发下该查询 14.3-15.3s、单后端 anon-rss 2.4-3.0GB，直接触发
    #   2026-12-28 09:21:11 与 10:35:51 两次 postgres cgroup OOM kill。
    #   收紧到 62 天后实测 1.474s、异常品种数 0，与 400 天口径逐位等价（数学可证）。
    rows = c.rows("""
        WITH syms AS (
          SELECT DISTINCT symbol
          FROM l0_raw.minute_bar
          WHERE layer='index' AND src='incr_synth_8888'
            AND ts >= now() - interval '60 days'
            AND symbol LIKE '%8888'
        ), h AS (
          SELECT s.symbol, b.close AS hc, b.ts AS hts
          FROM syms s
          CROSS JOIN LATERAL (
            SELECT symbol, close, ts
            FROM l0_raw.minute_bar
            WHERE layer='index' AND src='local_csv_synth_8888'
              AND ts >= now() - interval '62 days'
              AND symbol = s.symbol
            ORDER BY ts DESC LIMIT 1
          ) b
        ), i AS (
          SELECT s.symbol, b.close AS ic, b.ts AS its
          FROM syms s
          CROSS JOIN LATERAL (
            SELECT symbol, close, ts
            FROM l0_raw.minute_bar
            WHERE layer='index' AND src='incr_synth_8888'
              AND ts >= now() - interval '60 days'
              AND symbol = s.symbol
            ORDER BY ts ASC LIMIT 1
          ) b
        )
        SELECT count(*) FROM h JOIN i USING (symbol)
        WHERE abs(h.hc - i.ic) > 2000
          -- 仅当历史段末端与增量段首端时间相邻时才判接缝跳变：
          -- 多日采集缺口下的价差是真实行情变动（如 BC8888 4.9 日缺口内跌 2630，
          -- 与主连 BC888 跌幅一致），不是 seam delta 算错。
          AND extract(epoch from (i.its - h.hts)) <= 2 * 86400
    """)
    n = int(rows[0][0]) if rows else 0
    # CL-20261228-04 自钉：防 400 天冗余窗口回退并再次把 PG 打到 OOM
    import inspect  # noqa: PLC0415
    src = inspect.getsource(_c_index_8888_seam)
    forbidden = "interval '" + "400" + " days'"  # 防自引用误判
    window_ok = ("interval '62 days'" in src
                 and forbidden not in src.replace("400 天", ""))
    ok = n == 0 and window_ok
    return (ok, "8888 指数层相邻接缝跳变 ≤ 2000 点且窗口无冗余扫描",
            f"异常品种数 {n} / 8888 域收敛（CL-20261226-16/CL-20261228-04）",
            "" if ok else
            (f"{n} 个 8888 品种相邻接缝跳变 >2000 点 → seam delta 疑似失效（P0-2）"
             if n else "接缝窗口回退到 400 天冗余扫描（OOM 复发风险）"))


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
        from app.jobs.source_tree import read_scheduler_sources
        sched = read_scheduler_sources(root)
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

        # ④ CL-20261228-12：写入侧防线必须按 bar 自身时间戳过门，防 12-21/12-28
        # 同形态复发（入口 is_collection_window() 只判当前时刻，拦不住历史窗口）。
        # 用 AST 识别实际函数调用，而非脆弱字符串匹配。
        writer_gate = []
        for rel in ("app/ingest/contract_minute_collector.py",
                    "scripts/ops/extend_index_8888.py"):
            p = root / rel
            try:
                wt = ast.parse(p.read_text(encoding="utf-8"))
                wired = any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "is_collection_window"
                    for node in ast.walk(wt)
                )
            except Exception:                                   # noqa: BLE001
                wired = False
            writer_gate.append(f"{p.name}:{'yes' if wired else 'NO'}")
            if not wired:
                bad.append(f"{rel} 缺按 bar 时间戳的 is_collection_window 写入侧防线")
        obs.append("writer_gate=" + ",".join(writer_gate))
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261221-03")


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


def _c_factor_stats_healthy(c: Ctx) -> tuple[bool, str, str, str]:
    """因子表统计健康（死元组占比 / 分析新鲜度 / 表级 autovacuum 参数）。

    ★ CL-20261216-15（2026-12-16）：l2_adj.factor_value 真实 282 万行，但
      pg_stat_user_tables.n_live_tup 漂到 3421、n_dead_tup 累到 12 万，
      autovacuum 按 50+0.2*3421 算阈值永远触不到，从未 VACUUM/ANALYZE。
      VACUUM ANALYZE 后 n_live 恢复 282 万、死元组归零 —— 那次只治了标。
    ★ CL-20261228-15（2026-12-28）复发根因在**阈值本身**：
      autovacuum 的 vacuum 阈值 = threshold + scale_factor * pg_class.reltuples
      （2.83M 行 → 默认 0.2 = 56.6 万死元组；该表日更 ~1 万行要 56 天才清一次，
      实测 autovacuum_count=0 / last_autovacuum 空）；且 pg_stat 的 n_live_tup 被
      统计重置清成 424 时，6448/(424+6448)=93.8% 是**假读数**（真实
      dead/(reltuples+dead)=6448/2.84M=0.23%）。现分母用 reltuples 兜底，
      并断言表级 autovacuum 参数仍在（migrations/146，防回退默认 0.2）。
    """
    label = '因子表统计健康（死元组占比与分析新鲜度）'
    bad: list[str] = []
    obs: list[str] = []
    try:
        row = c.rows(
            "SELECT s.n_live_tup, s.n_dead_tup, s.last_analyze, s.last_autoanalyze, "
            "       coalesce(c.reltuples, 0)::bigint, "
            "       coalesce(array_to_string(c.reloptions, ','), '') "
            "FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid "
            "WHERE s.schemaname='l2_adj' AND s.relname='factor_value'")
        if not row:
            return False, label, "统计缺失", "找不到 l2_adj.factor_value 统计行"
        live, dead, la, loaa, reltuples, opts = row[0]
        live, dead, reltuples = int(live or 0), int(dead or 0), int(reltuples or 0)
        # 分母取 reltuples 兜底：pg_stat 的 n_live_tup 被统计重置清零后极小，
        # 单用它会把 0.23% 的真实死元组占比夸大成 93.8%（2026-12-28 实证）。
        base = max(live, reltuples)
        tot = base + dead
        ratio = dead / tot if tot else 0.0
        obs.append(f"死元组 {dead}/{tot}={ratio:.1%} (reltuples={reltuples})")
        # 表级阈值必须存在（migrations/146）：0.002*2.83M+1000≈6.7k，默认 0.2=56.6 万。
        if ("autovacuum_vacuum_scale_factor=" not in opts
                or "autovacuum_analyze_scale_factor=" not in opts):
            bad.append("表级 autovacuum 参数缺失（migrations/146 未应用或回退默认 0.2）")
        if ratio > 0.05 or dead > 50000:
            bad.append(f"死元组 {dead} 超过健康线（占比 {ratio:.1%} 或 dead>50000）")
        last = max((x for x in (la, loaa) if x is not None), default=None)
        obs.append(f"last_analyze={last}")
        if last is None:
            bad.append("从未 ANALYZE，统计行数会漂移导致 autovacuum 阈值失效")
        elif (c.scalar("SELECT now()") - last).days > 7:
            bad.append(f"统计超过 7 天未刷新（{last}）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"检查失败 {type(exc).__name__}: {str(exc)[:120]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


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
        SQL_COMMON['K04'])]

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
            SQL_COMMON['K06']))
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
        if rel == "app/scheduler.py":
            from app.jobs.source_tree import read_scheduler_sources
            src = read_scheduler_sources(root)
        else:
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
        d_map = c.scalar(SQL_COMMON['K15'])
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
        d = c.scalar(SQL_COMMON['K15'])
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
        from app.jobs.source_tree import find_function_def, has_registered_job
        if not has_registered_job(root, "l0_eod_reconcile") or find_function_def(root, "_l0_eod_reconcile_job") is None:
            bad.append("scheduler.py 不再注册日终作业（字典有、代码没了）")
        else:
            obs.append("调度器真实注册")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/读源码失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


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
        # test_cl20261216_22_smooth_guard 钉死本函数体内含该 SQL 字面量，故此处不抽常量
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
        n_text = src.count("fac = _single_side_factor(exchange, df[\"ts\"])")
        n_ast = ast_assign_call_count(src, "_single_side_factor")
        has_factor = ("PRE2020_DOUBLE_EXCH" in src
                      and "SINGLE_SIDE_CUTOFF" in src
                      and ast_def_count(src, "_single_side_factor") >= 1
                      and n_ast == 2)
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
            f"factor={has_factor}(ast={n_ast}/text={n_text}), no_static_dce={no_static_dce}, meta={has_meta}, col={col}", (
                "" if ok else "检查 CL-20261224-02 代码与 migration 122 是否已发布到生产")
    except Exception as exc:  # noqa: BLE001
        return False, "loader 单边口径接线", "检查失败", \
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


_CL13_VOLUME_TABLES = (
    "l0_raw.minute_bar",
    "l1_mkt.bar_5m", "l1_mkt.bar_15m", "l1_mkt.bar_30m", "l1_mkt.bar_60m",
    "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba",
    "l2_adj.bar_30m_ba", "l2_adj.bar_60m_ba",
)
_CL13_OHLC_TABLES = (
    "l1_mkt.bar_5m", "l1_mkt.bar_15m",
    "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba",
)
_CL13_BASELINE_TABLE = "ops.dq_chunk_baseline"
_CL13_OHLC_PRED = ("high < greatest(open, close) "
                   "OR low > least(open, close) OR high < low")


def _chunk_lifecycle_check(c: Ctx, tables, pred: str, check_type: str,
                           params: dict | None = None):
    """CL-20261226-13：chunk 生命周期分层不变量检查。

    已压缩 chunk 不可变 → 一次性全量审计留证在 ops.dq_chunk_baseline，
    守卫只断言「无漏审压缩块」；未压缩 chunk 为活跃写入窗口 → 实时逐块扫谓词。
    返回 (bad 列表, (压缩块数, 已基线数, 活跃块数))。
    """
    bad: list[str] = []
    n_comp = n_base = n_uncomp = 0
    for t in tables:
        hs, ht = t.split(".", 1)
        try:
            chunks = c.rows(
                "SELECT chunk_schema, chunk_name, is_compressed "
                "FROM timescaledb_information.chunks "
                "WHERE hypertable_schema = :hs AND hypertable_name = :ht",
                hs=hs, ht=ht)
            baseline = {r[0] for r in c.rows(
                f"SELECT chunk_name FROM {_CL13_BASELINE_TABLE} "
                "WHERE hypertable_schema = :hs AND hypertable_name = :ht "
                "AND check_type = :ct", hs=hs, ht=ht, ct=check_type)}
            for cs, cn, comp in chunks:
                if comp:
                    n_comp += 1
                    if cn in baseline:
                        n_base += 1
                    else:
                        bad.append(f"{t}:{cn}:未审计压缩块")
                else:
                    n_uncomp += 1
                    r = c.scalar(f"SELECT 1 FROM {cs}.{cn} WHERE {pred} LIMIT 1",
                                 **(params or {}))
                    if r is not None:
                        bad.append(f"{t}:{cn}:活跃块脏行")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{t}:{type(exc).__name__}")
    return bad, (n_comp, n_base, n_uncomp)


def _c_no_volume_sentinel(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-02 / CL-20261226-13：L0/L1/L2 不得存在负成交量哨兵。"""
    label = "L0/L1/L2 无负成交量哨兵（INT64_MIN 溢出防复发）"
    bad, (n_comp, n_base, n_uncomp) = _chunk_lifecycle_check(
        c, _CL13_VOLUME_TABLES, "volume < 0", "volume_nonneg")
    return (not bad), label, (
        f"压缩块基线 {n_base}/{n_comp} / 活跃块实时扫 {n_uncomp}"), (
        "；".join(bad) if bad else
        "CL-20261225-02 已清洗 AU888 2013-07-09 哨兵；CL-20261226-13 分层审计")


def _c_ohlc_self_consistent(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261225-03 / CL-20261226-13：L1/L2 存量 OHLC 自洽。"""
    label = "L1/L2 OHLC 自洽（high/low 覆盖 open/close）"
    bad, (n_comp, n_base, n_uncomp) = _chunk_lifecycle_check(
        c, _CL13_OHLC_TABLES, _CL13_OHLC_PRED, "ohlc_self_consistent")
    return (not bad), label, (
        f"压缩块基线 {n_base}/{n_comp} / 活跃块实时扫 {n_uncomp}"), (
        "；".join(bad) if bad else
        "CL-20261225-03 已清洗存量并备份；CL-20261226-13 分层审计")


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


def _c_data_chunk_baseline_pinned(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-13：chunk 生命周期分层审计接线与防全表扫回退。

    钉住四件事：① 所有相关已压缩 chunk 均有一次性全量审计留证；
    ② 两个存量守卫真实走 _chunk_lifecycle_check 且旧全表扫写法不回流；
    ③ 采集侧入口对负量/INT64 溢出有防线（根因层防复发）；
    ④ CL-20270102-02：压缩→增量基线审计 cron 接线且近期成功，
       避免新压缩块永久「未审计」致 4 条守卫反复 fail-loud。
    """
    label = "守卫 chunk 生命周期分层与压缩块基线钉住（CL-20261226-13/CL-20270102-02）"
    from .common import guard_source
    bad: list[str] = []
    has_tbl = c.scalar(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema='ops' AND table_name='dq_chunk_baseline'")
    if not has_tbl:
        return False, label, "缺 ops.dq_chunk_baseline", "缺 ops.dq_chunk_baseline 基线表"
    for ct, tables in (("volume_nonneg", _CL13_VOLUME_TABLES),
                       ("ohlc_self_consistent", _CL13_OHLC_TABLES),
                       ("l1_session_grid",
                        tuple(f"l1_mkt.{t}" for t in
                              ("bar_5m", "bar_15m", "bar_30m", "bar_60m")))):
        rows = c.rows("""
            SELECT ch.chunk_schema, ch.chunk_name
            FROM timescaledb_information.chunks ch
            LEFT JOIN ops.dq_chunk_baseline b
              ON b.hypertable_schema = ch.hypertable_schema
             AND b.hypertable_name = ch.hypertable_name
             AND b.chunk_name = ch.chunk_name
             AND b.check_type = :ct
            WHERE ch.is_compressed
              AND (b.chunk_name IS NULL OR b.cl_ref IS NULL)
              AND (ch.hypertable_schema || '.' || ch.hypertable_name) = ANY(:tables)
        """, ct=ct, tables=list(tables))
        if rows:
            bad.append(f"{ct} 漏审压缩块 {len(rows)} 个")
    src = guard_source()
    n_call_text = src.count("_chunk_lifecycle_check(")
    n_call = ast_call_count(src, "_chunk_lifecycle_check")
    if n_call < 3:  # 3 处真实守卫调用（AST 不计 def 名）
        bad.append(f"_chunk_lifecycle_check AST 调用 {n_call} 处（应 >= 3）")
    _old_needle = "SELECT 1 FROM {t} WHERE volume < 0 LIMIT 1"
    n_old_text = src.count(_old_needle)
    n_old = ast_str_count(src, _old_needle)
    if n_old > 1:  # 1 次为本守卫自身的静态检查字面量
        bad.append(f"仍存在旧全表扫写法 {n_old} 处")
    mc = (Path(__file__).resolve().parents[2] / "app/ingest/minute_collector.py").read_text(
        encoding="utf-8")
    if "n_bad_vol" not in mc or "9_223_372_036_854_775_807" not in mc:
        bad.append("采集侧负量/INT64 溢出入口防线缺失")
    # CL-20270102-02：增量审计工具与 cron 接线（当下可判定，不靠历史窗口凑数）
    root = Path(__file__).resolve().parents[2]
    audit_src = (root / "scripts/ops/audit_chunk_baseline.py").read_text(encoding="utf-8")
    if '"--incremental"' not in audit_src or "_incremental(" not in audit_src:
        bad.append("audit_chunk_baseline.py 缺 --incremental 增量审计路径")
    if "FAIL-LOUD" not in audit_src or "def _assert_clean" not in audit_src:
        bad.append("增量审计缺脏行 fail-loud 前置校验（可能未经校验直接登记基线）")
    cron_row = c.rows(
        "SELECT enabled::text, executor FROM ops.scheduled_task "
        "WHERE task_id='cron_audit_chunk_baseline'")
    if not cron_row or str(cron_row[0][0]).lower() not in ("true", "t"):
        bad.append("cron_audit_chunk_baseline 字典未登记或已禁用")
    elif str(cron_row[0][1]) != "crontab":
        bad.append("cron_audit_chunk_baseline executor 非 crontab")
    last_run = c.rows("""
        SELECT started_at, exit_code, status
        FROM ops.scheduled_task_run
        WHERE task_id='cron_audit_chunk_baseline'
          AND status='success' AND exit_code=0
        ORDER BY started_at DESC LIMIT 1
    """)
    fresh = False
    if not last_run:
        bad.append("cron_audit_chunk_baseline 无成功执行流水（压缩后无人补审基线）")
    else:
        age_min = c.scalar("""
            SELECT extract(epoch FROM now() - CAST(:ts AS timestamptz))/60.0
        """, ts=last_run[0][0])
        fresh = age_min is not None and float(age_min) <= 120.0
        if not fresh:
            age_txt = f"{float(age_min):.1f}min" if age_min is not None else "未知"
            bad.append(f"cron_audit_chunk_baseline 最近成功距今 {age_txt} > 120min")
    return (not bad), label, (
        f"漏审=0 / 分层调用={n_call}(文本{n_call_text}) / 旧全表扫={n_old - 1}(文本{n_old_text - 1})"
        f" / 增量cron={'fresh' if fresh else 'STALE'}"
    ), "; ".join(bad)


# CL-20261231-04：首根累计量守卫 SQL 与采集侧 _mask_first_cumulative 口径逐位对齐。
# ① 窗口按上海自然日对齐：旧版 now()-interval '7 days' 从自然时刻截断，
#    12-31 17:xx 运行时把 12-24 00:00~17:xx 截掉，使 rn=1 错位为 21:01 夜盘首根
#    且 med/tot 分母缩小，制造 AO888/C888 2 行假阳；
# ② 首根锚定 09:01 日盘首根：与采集侧 fhm != "09:01" 限定一致，
#    不把窗口起点夜盘（CL-20261228-14 有意排除）当成休市后日盘首根。
FIRST_BAR_CUMULATIVE_SQL = """
        WITH b AS (
          SELECT symbol,
                 (ts AT TIME ZONE 'Asia/Shanghai')::date AS d,
                 (ts AT TIME ZONE 'Asia/Shanghai')::time AS t,
                 volume, caliber_vol
          FROM l0_raw.minute_bar
          WHERE src='akshare_1min' AND layer='continuous'
            AND ts >= ((date_trunc('day', now() AT TIME ZONE 'Asia/Shanghai')
                        - interval '7 days') AT TIME ZONE 'Asia/Shanghai')
            AND ts < now()
        ), f AS (
          SELECT symbol, d,
            max(volume) FILTER (WHERE t = '09:01:00') AS first,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY volume)
              FILTER (WHERE t <> '09:01:00') AS med,
            sum(volume) AS tot, count(*) AS n,
            max(caliber_vol) FILTER (WHERE t = '09:01:00') AS cvol
          FROM b GROUP BY 1,2
        )
        SELECT count(*) FROM f
        WHERE n>=30
          AND first > 10*greatest(med,1) AND first > 0.25*greatest(tot,1)
          AND (first > 0 OR cvol IS DISTINCT FROM 'first_cumulative_excluded')
"""


# CL-20270101-06：起点日 09:01 边界审计按模式分层取数。
# 旧版 ORDER BY run_at DESC LIMIT 10 会被每 5 分钟一次的 realtime 记录占满，
# 把当日 full_window 重采实证挤出采样窗口制造假阳；分层后判据强度不变，
# 任一模式缺失仍 FAIL（空集/缺路不得假等价）。
FIRST_CUM_BOUNDARY_AUDIT_SQL = """
        WITH ranked AS (
          SELECT extra->>'full_window' AS fw,
                 extra->'first_cum_boundary' AS boundary,
                 run_at,
                 row_number() OVER (
                     PARTITION BY extra->>'full_window' ORDER BY run_at DESC) AS rn
            FROM ops.l0_ingest_audit
           WHERE jsonb_typeof(extra->'first_cum_boundary') = 'object'
             AND run_at >= ((date_trunc('day', now() AT TIME ZONE 'Asia/Shanghai')
                             - interval '7 days') AT TIME ZONE 'Asia/Shanghai')
        )
        SELECT fw, boundary FROM ranked
         WHERE rn <= 10
         ORDER BY run_at DESC
"""


def _c_data_l0_first_bar_cumulative(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261228-11：新浪 1min 休市后首根跨休市累计量已剔除且源头防线接线。

    判据（盘立方 8 品种 70 格锚点 11/11 命中、0 误报）：
        first(09:01 日盘首根) > 10 * median(当日其余分钟量)
        且 first > 0.25 * 当日总量
    命中行须 volume=0 且 caliber_vol='first_cumulative_excluded'。
    CL-20261231-04：窗口按上海自然日对齐、首根锚定 09:01，与采集侧
    _mask_first_cumulative 逐位一致，消除自然时刻截断导致的夜盘首根假阳。
    窗口化近 7 个自然日，此刻可判定，不依赖历史流水凑数。
    """
    label = "新浪1min首根跨休市累计量防线与剔除（CL-20261228-11 / CL-20261231-04）"
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "app/ingest/minute_collector.py").read_text(
        encoding="utf-8")
    bad: list[str] = []
    for needle in ("_mask_first_cumulative(", "first_cumulative_excluded",
                   'column("caliber_vol")', '"caliber_vol"'):
        if needle not in src:
            bad.append(f"采集侧缺 {needle}")
    static_ok = not bad
    # CL-20261228-14：3 天窗口幂等重采的两道保护不得回退——
    # ① _mask_first_cumulative 只检日盘 09:01 首根，避免 full-window 起点夜盘误判；
    # ② _upsert 的 ON CONFLICT 不得覆盖已剔除首根标记；
    # ③ 收盘后重采任务必须在作业字典登记且未停。
    import ast as _ast
    tree = _ast.parse(src)
    has_0901 = any(
        isinstance(n, _ast.Compare)
        and any(isinstance(c, _ast.Constant) and c.value == "09:01" for c in n.comparators)
        for n in _ast.walk(tree)
    )
    has_excl_guard = any(
        isinstance(n, _ast.Call)
        and isinstance(n.func, _ast.Attribute)
        and n.func.attr == "is_distinct_from"
        and any(isinstance(a, _ast.Constant) and a.value == "first_cumulative_excluded"
                for a in n.args)
        for n in _ast.walk(tree)
    )
    reclaim = c.rows("""
        SELECT enabled, expected_gap_days FROM ops.scheduled_task
        WHERE task_id = 'cron_reclaim_3d_minute_revision'
    """) or []
    reclaim_ok = (bool(reclaim) and bool(reclaim[0][0])
                  and reclaim[0][1] is not None)
    # CL-20261231-05：--full-window 起点日 09:01 恰被截断的自动化断言必须真接线、
    # 真留痕，且近 7 天有「截断 + 相邻重采覆盖成立」的非空实证（禁空集假等价）。
    has_boundary_fn = "def assert_first_cumulative_start_boundary(" in src
    has_boundary_call = (
        src.count("self._check_first_cum_boundary(") >= 2
        and 'mode="full_window" if full_window else "realtime"' in src
    )
    import json as _json
    boundary_rows = c.rows(FIRST_CUM_BOUNDARY_AUDIT_SQL) or []
    b_objs = []
    b_modes: set[str] = set()
    for fw, raw in boundary_rows:
        if isinstance(raw, str):
            raw = _json.loads(raw)
        if isinstance(raw, dict):
            b_objs.append(raw)
            b_modes.add("full_window" if fw == "true" else "realtime")
    b_bad = [b for b in b_objs
             if b.get("missing_start_days") or b.get("leaked_days")]
    b_cov = [b for b in b_objs
             if b.get("truncated_start_days") and b.get("covered_days")]
    if not has_boundary_fn or not has_boundary_call:
        bad.append("采集侧起点日 09:01 截断断言未接线")
    if not b_objs:
        bad.append("近7天无起点日 09:01 边界审计（空集假等价）")
    if b_bad:
        bad.append(f"起点日 09:01 截断断言失败 {len(b_bad)} 次")
    if not b_cov:
        bad.append("近7天无「09:01 被截断且相邻覆盖成立」的实证")
    if not {"full_window", "realtime"}.issubset(b_modes):
        bad.append("近7天缺 full_window/realtime 双路径断言实证")
    if not has_0901:
        bad.append("缺 full-window 首根 09:01 限定")
    if not has_excl_guard:
        bad.append("缺 _upsert 首根剔除标记保护")
    if not reclaim_ok:
        bad.append("cron_reclaim_3d_minute_revision 未在字典启用")
    n_bad = c.scalar(FIRST_BAR_CUMULATIVE_SQL)
    if n_bad:
        bad.append(f"近7天仍有 {n_bad} 个未剔除的累计量首根")
    return (not bad), label, (
        f"未剔除首根={n_bad} / 源头防线={static_ok} / "
        f"重采保护={has_0901 and has_excl_guard} / 重采调度={reclaim_ok} / "
        f"起点截断断言={len(b_cov)}次覆盖成立,{len(b_bad)}次失败,"
        f"双路径={','.join(sorted(b_modes)) or 'none'}"
    ), "; ".join(bad)

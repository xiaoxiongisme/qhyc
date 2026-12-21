#!/usr/bin/env python3
"""跨周期自洽校验：低周期 bar 两两聚合后必须精确等于高周期 bar。

为什么需要它
------------
2026-10-31 用它抓到了一个纯看「网格时刻」发现不了的真 bug：每个交易小节
**最后一分钟**同时存在 ``tqsdk_1min``（起点约定，末根 14:59）与
``akshare_1min``（终点约定，末根 15:00）两个源，归一化后 ts_n 相同，但去重
若按原始 ts 做则两条都保留 → 该分钟被双倍计入：

* volume/amount 翻倍（实测 bar_30m 某根多出 856）；
* ``min(low)`` 吃到另一源的脏值（实测 2940 vs 真实 3545，呈 -17% 假暴跌）；
* ``array_agg(close ORDER BY ts_n DESC)[1]`` 在 ts_n 并列时顺序未定义，
  导致同一份数据在 30m 与 60m 上给出**自相矛盾的收盘价**。

当时「网格违规」计数是 0，只有把相邻周期对拍才暴露出来。所以这份校验与
``check_bar_grid_consistency.py``（只管网格定义）互补，二者都该定期跑。

校验规则（由同花顺固定网格推导，不可想当然）
--------------------------------------------
30m 的 13:45 那根**跨越午休**（上午 11:15-11:30 的 15 分钟并入下午首根），
因此对拍映射不能按「相邻两根」机械推断：

    30m 09:30 = 15m 09:15 + 15m 09:30        30m 15:00 = 15m 15:00（残段，单根）
    30m 10:00 = 15m 09:45 + 15m 10:00        60m 10:00 = 30m 09:30 + 30m 10:00
    30m 10:45 = 15m 10:15 + 15m 10:45        60m 11:15 = 30m 10:45 + 30m 11:15
    30m 11:15 = 15m 11:00 + 15m 11:15        60m 14:15 = 30m 13:45 + 30m 14:15
    30m 13:45 = 15m 11:30 + 15m 13:45  ←★跨午休   60m 15:00 = 30m 14:45 + 30m 15:00
    30m 14:15 = 15m 14:00 + 15m 14:15
    30m 14:45 = 15m 14:30 + 15m 14:45

夜盘不参与：夜盘 bar 归属「交易日」涉及跨日历日，且各品种收盘时间不同，
一概用 ``bucket::date`` 会串味；这里只校验日盘（09:00~15:00），足以覆盖
绝大多数污染场景。

用法::

    python scripts/validate/check_cross_tf_consistency.py               # 默认近 30 天
    python scripts/validate/check_cross_tf_consistency.py --days 365
    python scripts/validate/check_cross_tf_consistency.py --symbol RB888
    python scripts/validate/check_cross_tf_consistency.py --days 365 --whitelist-only

``--whitelist-only`` 的由来（CL-20261109-19）
-------------------------------------------
2026-11-09 只把 **38 个白名单主连**迁到会话网格（用户决策：中金所 8 个与其余非
白名单品种**不动**）。这些品种的历史仍是旧网格（左沿标签），而本脚本的映射表按
新网格推导 —— 全库扫会把「设计如此」的差异算成不一致，于是每天 09:30 巡检必然
报红并推送。68,000 行里 9 行真问题会被几千行噪音埋掉，正是要防的「告警疲劳」。
故巡检默认只看白名单；**当下**的标签合法性仍由 ``check_db_bar_grid.py``（近 3 天，
全品种）覆盖，历史侧的排除是显式的、会打印排除品种数、且进台账。

退出码：0 = 全部自洽；1 = 发现不一致（会打印前若干条明细）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import text  # noqa: E402

from app.core.db import get_engine  # noqa: E402

#: 会话网格口径生效日（CL-20261221-02）。此日**起**，30m/60m 上午尾段按
#: ``synthesizer._SESSION_DAY_BOUNDS`` / ``rebuild_bars_session.DAY_BOUNDS``
#: 生成：30m 边界含 135(11:15) 但**不含** 150(11:30)，且 CL-20261217-01 把
#: rel_end∈(135,150] 的上午尾段钳回 135 → 11:30 那根并入上午末桶 11:15。
#: 此日之前为旧口径（11:30 归下午首桶 13:45，跨午休合并）。实测 A888：
#: 12-15 30m 13:45 vol=22510=15m(11:30+13:45) 旧口径成立；12-16 起
#: 30m 11:15 vol=15m(11:00+11:15+11:30)、13:45 仅含 13:45，新口径成立。
#: 38 白名单品种按天统计：12-14/15 全匹配旧口径，12-16 起全匹配新口径。
#: 早于此日的 bar 由旧管线生成，必须用旧映射，否则会把历史数据反转误报。
_SESSION_GRID_EFFECTIVE = "2026-12-16"

#: 日盘 30m 桶 → 构成它的 15m 桶墙钟时刻（旧口径，生效日之前）
_MAP_15_TO_30_LEGACY: dict[str, list[str]] = {
    "09:30": ["09:15", "09:30"],
    "10:00": ["09:45", "10:00"],
    "10:45": ["10:15", "10:45"],
    "11:15": ["11:00", "11:15"],
    "13:45": ["11:30", "13:45"],  # ★ 旧口径：跨午休合并
    "14:15": ["14:00", "14:15"],
    "14:45": ["14:30", "14:45"],
    "15:00": ["15:00"],           # ★ 残段只有一根
}

#: 日盘 30m 桶 → 构成它的 15m 桶墙钟时刻（会话网格口径，生效日起）
#: 与旧口径唯一差异在午休边界：11:30 那根归上午末桶 11:15，13:45 只含自身。
_MAP_15_TO_30: dict[str, list[str]] = {
    "09:30": ["09:15", "09:30"],
    "10:00": ["09:45", "10:00"],
    "10:45": ["10:15", "10:45"],
    "11:15": ["11:00", "11:15", "11:30"],  # ★ 会话网格：含 11:30
    "13:45": ["13:45"],                      # ★ 会话网格：不含 11:30
    "14:15": ["14:00", "14:15"],
    "14:45": ["14:30", "14:45"],
    "15:00": ["15:00"],
}

#: 日盘 60m 桶 → 构成它的 30m 桶墙钟时刻。
#: 60m 边界 [60,135,315,360] 两种口径下 30m→60m 映射**相同**（11:15 桶=
#: 30m(10:45+11:15)，其中 11:15 桶自身已含 11:30；14:15 桶=30m(13:45+14:15)），
#: 故 60m 对拍无需分口径，全窗口用同一张映射。
_MAP_30_TO_60: dict[str, list[str]] = {
    "10:00": ["09:30", "10:00"],
    "11:15": ["10:45", "11:15"],
    "14:15": ["13:45", "14:15"],
    "15:00": ["14:45", "15:00"],
}


def _values_clause(mappings: dict[str, dict[str, list[str]]]) -> tuple[str, dict]:
    """把「era -> 映射」拼成 VALUES 列表 (hi_tm, parts, era)，返回 (SQL片段, 绑定参数)。

    CL-20261221-02：30m 的 15m→30m 映射在会话网格生效日前后不同，故 m 表带
    era 列，JOIN 时按桶日期选对应 era。60m 只有单一 era（两种口径映射相同）。
    """
    frag, params = [], {}
    i = 0
    for era, mapping in mappings.items():
        for hi, parts in mapping.items():
            frag.append(
                f"(:h{i}, ARRAY[{', '.join(f':p{i}_{j}' for j in range(len(parts)))}], :e{i})")
            params[f"h{i}"] = hi
            params[f"e{i}"] = era
            for j, p in enumerate(parts):
                params[f"p{i}_{j}"] = p
            i += 1
    return ", ".join(frag), params


#: 已登记、**无法重建**的数据源缺失（不是网格/聚合问题）。键 = (symbol, YYYY-MM-DD)。
#: 只 suppresses 该品种当日的明细；不加这个表，一条永久性源缺口会在 30 天窗口内
#: 每天 09:30 推一次告警，把真问题埋掉（2026-11-06 pushplus 额度被打爆就是这形态）。
#: 新增条目必须写清「为什么补不回来」，并同步进 ops.change_log。
KNOWN_DATA_GAPS: dict[tuple[str, str], str] = {
    # ★ 2026-11-09 CL-20261109-20：此前这三天被记成「整体不可重建」，是**错的**。
    #   实测 akshare 各周期上限都是 1023 根，但周期越长回溯越远：
    #     period=1 → 3 个交易日；period=5 → 约 15 个交易日；
    #     period=15 → 约 50 个；period=30 → 约 4 个月；period=60 → 约 8.5 个月。
    #   故 5m/15m/30m/60m 已用 period=5 原生 + 生产同源聚合 SQL 全部补齐，
    #   30m←15m、60m←30m 对拍已通过。**只有 1 分钟补不回来**（1023 根硬上限）。
    #   保留条目是为了抑制「1 分钟侧覆盖不足」类明细，而非 30m/60m 对拍。
    ("BR888", "2026-10-30"): "1 分钟仅缺 21:00~23:00 夜盘（period=1 上限 1023 根不可重建）；"
                              "5m 及以上已由 period=5 原生重建（CL-20261109-20）",
    ("PF888", "2026-10-30"): "同上",
    ("BR888", "2026-11-02"): "1 分钟全天缺失（period=1 上限 1023 根不可重建）；"
                              "5m 及以上已由 period=5 原生重建（CL-20261109-20）",
    ("PF888", "2026-11-02"): "同上",
    ("BR888", "2026-11-03"): "1 分钟仅缺 09:00~13:42（period=1 上限 1023 根不可重建）；"
                              "5m 及以上已由 period=5 原生重建（CL-20261109-20）",
    ("PF888", "2026-11-03"): "同上",
}


def _gap_key(problem: str) -> tuple[str, str] | None:
    """从明细行取 (symbol, date)，用于匹配 KNOWN_DATA_GAPS。"""
    import re

    m = re.match(r"^(\S+)\s+(\d{4}-\d{2}-\d{2})\s", problem)
    return (m.group(1), m.group(2)) if m else None


def _check_one(conn, *, hi_tbl: str, lo_tbl: str,
               mappings: dict[str, dict[str, list[str]]], days: int,
               symbol: str | None, limit: int,
               sym_set: list[str] | None = None) -> list[str]:
    frag, params = _values_clause(mappings)
    params["days"] = days
    params["lim"] = limit
    params["eff"] = _SESSION_GRID_EFFECTIVE
    sym_filter = "AND b.symbol = :sym" if symbol else ""
    if symbol:
        params["sym"] = symbol
    elif sym_set is not None:
        # 白名单范围。必须用 ANY(:list) 而不是拼 IN 字面量：这个参数会进
        # Ctx 式的缓存键 / 查询计划，拼字面量会让每次调用生成新 plan。
        sym_filter = "AND b.symbol = ANY(:sym_set)"
        params["sym_set"] = list(sym_set)

    sql = f"""
        WITH m(hi_tm, parts, era) AS (VALUES {frag})
        -- 每一段都必须 COALESCE：低周期缺桶时 LATERAL 里的聚合值为 NULL（count=0），
        -- 而 PG 的 || 遇 NULL 会让**整条字符串**变 NULL → Python 侧 r[0].replace() 直接
        -- AttributeError。这个崩溃恰好只发生在「真的缺 bar」的场景，等于「越该报错越崩」。
        SELECT b.symbol || ' ' || to_char(b.bucket, 'YYYY-MM-DD HH24:MI')
                 || '  ' || '{{k}}=' || COALESCE(b.{{k}}::text, 'NULL')
                 || '  agg=' || COALESCE(a.{{k}}::text, 'NULL')
                 || '  n=' || a.n
        FROM l1_mkt.{hi_tbl} b
        -- CL-20261221-02：按桶日期选 era。单一 era 的映射（60m）两个分支都给同一行；
        -- 双 era 的映射（30m←15m）按生效日切换，避免历史数据被新口径反转误报。
        JOIN m ON m.hi_tm = to_char(b.bucket, 'HH24:MI')
          AND (m.era = 'all'
               OR (m.era = 'legacy' AND (timezone('Asia/Shanghai', b.bucket))::date < CAST(:eff AS date))
               OR (m.era = 'grid'   AND (timezone('Asia/Shanghai', b.bucket))::date >= CAST(:eff AS date)))
        JOIN LATERAL (
            SELECT {{agg}} AS {{k}}, count(*) AS n
            FROM l1_mkt.{lo_tbl} x
            WHERE x.symbol = b.symbol
              -- CL-20261210-04：目标时刻戳必须显式产出 timestamptz，否则 TimescaleDB
              -- 运行时 chunk 剪枝失效。旧写法 date + time 产出 timestamp(无时区)，
              -- 与 timestamptz 的 bucket 比较时 Chunks excluded=0（单品种单字段 3327ms）；
              -- 显式 AT TIME ZONE 后 Chunks excluded=90（82ms，约 40x）。
              -- 不依赖 session TimeZone：映射表按北京时间墙钟定义，故显式取 Asia/Shanghai。
              -- 语义等价实证：近 30 天 177 根日盘 30m 行，旧/新目标戳 diff=0。
              AND x.bucket = ANY(
                    ARRAY(SELECT (timezone('Asia/Shanghai', b.bucket)::date + p::time)
                                       AT TIME ZONE 'Asia/Shanghai'
                          FROM unnest(m.parts) AS _(p))
                  )
        ) a ON true
        WHERE b.bucket::time BETWEEN '09:00' AND '15:00'
          AND b.bucket >= (now() - make_interval(days => :days))
          {sym_filter}
          AND (a.{{k}} IS NULL OR a.{{k}} <> b.{{k}} OR a.n = 0)
        LIMIT :lim
    """
    bad: list[str] = []
    # OHLC 用「首/最大/最小/末」逐项比对，volume 用 sum；任一项不等即视为不一致
    for kind, agg in (
        ("open", "(array_agg(x.open  ORDER BY x.bucket))[1]"),
        ("high", "max(x.high)"),
        ("low", "min(x.low)"),
        ("close", "(array_agg(x.close ORDER BY x.bucket DESC))[1]"),
        ("volume", "sum(x.volume)"),
    ):
        q = text(sql.format(k=kind, agg=agg))
        rows = conn.execute(q, params).fetchall()
        # SQL 侧已 COALESCE，这里再兜一层：校验脚本不该在「发现问题的行」上崩掉。
        bad.extend((r[0] or "<NULL row>").replace("{k}=", f"{kind}: ") for r in rows)
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=30, help="回溯天数，默认 30")
    ap.add_argument("--symbol", default=None, help="只校验某个品种")
    ap.add_argument("--limit", type=int, default=15, help="每种字段打印的明细上限")
    ap.add_argument("--whitelist-only", action="store_true",
                    help="只校验 l3_ref.tradable_variety 的 38 个白名单主连")
    args = ap.parse_args()

    # get_engine() 从 settings.db_url 取 DSN（容器内 / 已配置环境下可用），
    # 不再依赖 DATABASE_URL 环境变量（该变量 get_engine 本身并不读取）。
    try:
        eng = get_engine()
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 无法获取数据库引擎（settings.db_url 未配置或 DB 不可达）：{exc}")
        return 1
    problems: list[str] = []
    with eng.connect() as conn:
        sym_set = None
        if args.whitelist_only and not args.symbol:
            sym_set = [r[0] for r in conn.execute(text(
                "SELECT variety_code || '888' FROM l3_ref.tradable_variety "
                "WHERE effective_to IS NULL ORDER BY 1")).fetchall()]
            if not sym_set:
                print("[FAIL] --whitelist-only 拿到空白名单，拒绝在「零品种」上判绿")
                return 1
            total = conn.execute(text(
                "SELECT count(DISTINCT symbol) FROM l1_mkt.bar_30m "
                "WHERE bucket >= now() - make_interval(days => :d)"),
                {"d": args.days}).scalar() or 0
            print(f"[scope] 白名单 {len(sym_set)} 个品种；同窗口库内共 {total} 个品种，"
                  f"排除 {max(int(total) - len(sym_set), 0)} 个（非白名单历史仍为旧网格，"
                  f"见 CL-20261109-19）")
        # CL-20261221-02：30m←15m 在会话网格生效日前后口径不同，分 era 传两套；
        # 60m←30m 两种口径映射相同，用单一 'all' era。
        problems += _check_one(conn, hi_tbl="bar_30m", lo_tbl="bar_15m",
                               mappings={"legacy": _MAP_15_TO_30_LEGACY,
                                         "grid": _MAP_15_TO_30},
                               days=args.days, symbol=args.symbol,
                               limit=args.limit, sym_set=sym_set)
        problems += _check_one(conn, hi_tbl="bar_60m", lo_tbl="bar_30m",
                               mappings={"all": _MAP_30_TO_60},
                               days=args.days, symbol=args.symbol,
                               limit=args.limit, sym_set=sym_set)

    suppressed = [p for p in problems if _gap_key(p) in KNOWN_DATA_GAPS]
    if suppressed:
        syms = sorted({_gap_key(p)[0] for p in suppressed})  # type: ignore[index]
        print(f"[KNOWN-GAP] 已登记的数据源缺失 {len(suppressed)} 处，不计入不一致"
              f"（{', '.join(syms)}；理由见 KNOWN_DATA_GAPS）")
    problems = [p for p in problems if _gap_key(p) not in KNOWN_DATA_GAPS]

    if problems:
        print(f"[FAIL] 跨周期聚合不一致 {len(problems)} 处（前 {args.limit * 5} 条）：")
        for p in problems[: args.limit * 5]:
            print("  -", p)
        return 1

    scope = (f"symbol={args.symbol}" if args.symbol
             else f"白名单 {len(sym_set)} 个品种" if sym_set
             else "全部品种")
    print(f"[OK] 跨周期自洽：30m==15m 两两聚合、60m==30m 两两聚合均一致 "
          f"（近 {args.days} 天日盘，{scope}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

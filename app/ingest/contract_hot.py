# -*- coding: utf-8 -*-
"""热路径主力真实合约清单（CL-20261215-10：合约抓取热/冷分层）。

为什么需要这个模块
------------------
原 ``cron_fetch_1min`` 每 15 分钟抓全市场 629 个活跃合约，单轮 70~150s，且与
5m 决策无主次之分：
  * 热路径只关心「会落真实合约单」的合约：S2 38 品种 + 默认池 10 品种的当前主力
    真实合约，以及当前未平离场计划（``public.five_min_exit_plan`` OPEN/EXIT_PENDING）
    的 ``real_symbol``（离场取价用 contract 层分钟）；
  * 其余数百个远月/非白名单合约只服务换月推断、指数合成与回填，属冷活。

解析顺序（每一步都做了生产数据校验，不盲信可能停更的表）
------------------------------------------------------
1. ``l3_ref.dim_main_contract_inferred``：按品种取 ``trade_date <= today`` 最新一行，
   仅当 ①该 symbol 在 ``l3_ref.contract_universe.is_active`` 且属于该品种，
   ②该行 trade_date 不早于全表最新 trade_date - 7 天（容忍周末/长假）才采用。
   2026-12-15 实测 AO/AP/PK 的 inferred 行停在 2026-09-30（旧主力 AO2701/AP2701/
   PK2611），盲信会把热抓取打到已退市/非主力合约上。
2. ``l3_ref.main_contract_map.underlying``：同样要求 symbol 活跃且行不早于全表最新
   - 7 天；同样对 AO/AP/PK 已陈旧，自动跳过。
3. 活跃合约最新合约分钟 ``open_interest`` 最大者（最近 7 天窗口）：生产实测
   AO→AO2702 / AP→AP2705 / PK→PK2703（持仓量 22.4 万 / 21.3 万 / 24.6 万），
   与当日真实主力一致。只对前两步失效的少数品种执行，避免每次热抓取扫大表。
4. 开放离场计划 ``real_symbol`` 始终并入（离场取价必须读到其 contract 分钟）。

职责
----
* :func:`hot_varieties`：热路径品种集合（S2_SYMBOLS ∪ DEFAULT_SYMBOLS 去掉 888 后缀）。
* :func:`resolve_hot_contracts`：当前日期口径逐品种解析主力，返回可供
  ``ContractMinuteCollector.collect`` 直接消费的合约字典列表 + 诊断。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.logging import logger

_SH_TZ = ZoneInfo("Asia/Shanghai")
_STALE_DAYS = 7  # 推断/映射行允许比全表最新 trade_date 旧的最大自然日数


def hot_varieties(symbols: tuple[str, ...] | None = None) -> tuple[str, ...]:
    """热路径品种码（大写，去 888 后缀；缺省 = S2 ∪ 默认池）。"""
    if symbols is None:
        from app.strategies.five_min.indicators import S2_SYMBOLS
        from app.strategies.five_min.runner import DEFAULT_SYMBOLS

        symbols = tuple(S2_SYMBOLS) + tuple(DEFAULT_SYMBOLS)
    out: set[str] = set()
    for sym in symbols:
        s = str(sym).strip().upper()
        if s.endswith("888") and len(s) > 3:
            out.add(s[:-3])
    return tuple(sorted(out))


def resolve_hot_contracts(session, *, on_date: date | None = None,
                          varieties: tuple[str, ...] | None = None
                          ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """解析热路径需要实时采集 1 分钟的真实合约。

    返回 ``(contracts, diagnostics)``：
      * ``contracts``：[{symbol, exchange, variety_code, source}]，按 symbol 去重排序；
        ``source ∈ {inferred, underlying, active_oi, open_plan}``；
      * ``diagnostics``：{varieties, missing_varieties, plans, resolved, on_date,
        stale_inferred}，供日志与守卫判断「是否有热品种解析不到合约」或
        「旧推断已被活跃持仓量兜底」（不能静默，否则离场取价可能读不到合约分钟）。
    """
    vs = tuple(str(v).strip().upper() for v in
               (varieties if varieties is not None else hot_varieties()) if str(v).strip())
    d = on_date or datetime.now(_SH_TZ).date()
    out: dict[str, dict[str, Any]] = {}

    # 现役合约清单：只信 is_active 且属于该品种的合约
    active_rows = session.execute(text("""
        SELECT symbol, upper(variety_code) AS vc, max(exchange) AS ex
        FROM l3_ref.contract_universe
        WHERE is_active AND upper(variety_code) = ANY(:vs)
        GROUP BY symbol, upper(variety_code)
    """), {"vs": list(vs)}).all()
    active_meta: dict[str, tuple[str, str | None]] = {}
    active_by_v: dict[str, list[str]] = {}
    for sym, vc, ex in active_rows:
        s = str(sym).strip().upper()
        v = str(vc or "").strip().upper()
        if not s or not v:
            continue
        active_meta[s] = (v, ex)
        active_by_v.setdefault(v, []).append(s)

    # 1) 主力推断（按品种取 <= today 最新；旧行不采用）
    inferred = session.execute(text("""
        SELECT DISTINCT ON (upper(variety_code))
               upper(variety_code) AS v, inferred_symbol, trade_date
        FROM l3_ref.dim_main_contract_inferred
        WHERE upper(variety_code) = ANY(:vs) AND trade_date <= :d
        ORDER BY upper(variety_code), trade_date DESC
    """), {"vs": list(vs), "d": d}).all()
    inf_map: dict[str, tuple[str, date]] = {}
    for v, sym, td in inferred:
        if sym and td is not None:
            inf_map[str(v).strip().upper()] = (str(sym).strip().upper(), td)
    try:
        max_inf = session.execute(text(
            "SELECT max(trade_date) FROM l3_ref.dim_main_contract_inferred")).scalar()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[contract_hot] 读取 inferred 最新日期失败：{type(exc).__name__}: {exc}")
        max_inf = None

    chosen: dict[str, tuple[str, str]] = {}  # v -> (symbol, source)
    stale_inferred: list[str] = []
    need_fb: list[str] = []
    for v in vs:
        inf = inf_map.get(v)
        if inf is not None:
            sym, td = inf
            fresh = (max_inf is None) or (td >= max_inf - timedelta(days=_STALE_DAYS))
            if fresh and sym in set(active_by_v.get(v, ())):
                chosen[v] = (sym, "inferred")
                continue
            stale_inferred.append(f"{v}:{sym}@{td}")
        need_fb.append(v)

    # 2) 参考主力映射（同样校验活跃 + 新鲜度）
    if need_fb:
        try:
            fb_rows = session.execute(text("""
                SELECT DISTINCT ON (upper(product)) upper(product), underlying, trade_date
                FROM l3_ref.main_contract_map
                WHERE upper(product) = ANY(:vs) AND trade_date <= :d
                ORDER BY upper(product), trade_date DESC
            """), {"vs": need_fb, "d": d}).all()
            max_map = session.execute(text(
                "SELECT max(trade_date) FROM l3_ref.main_contract_map")).scalar()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[contract_hot] 读取 main_contract_map 失败：{type(exc).__name__}: {exc}")
            fb_rows, max_map = [], None
        fb_map = {}
        for p, u, td in fb_rows:
            if u and td is not None:
                fb_map[str(p).strip().upper()] = (str(u).strip().upper(), td)
        still: list[str] = []
        for v in need_fb:
            fb = fb_map.get(v)
            if fb is not None:
                sym, td = fb
                fresh = (max_map is None) or (td >= max_map - timedelta(days=_STALE_DAYS))
                if fresh and sym in set(active_by_v.get(v, ())):
                    chosen[v] = (sym, "underlying")
                    continue
                stale_inferred.append(f"{v}:map={sym}@{td}")
            still.append(v)
        need_fb = still

    # 3) 活跃合约最新合约分钟持仓量最大者（仅前两步失效的少数品种）
    if need_fb:
        fb_syms = sorted({s for v in need_fb for s in active_by_v.get(v, ())})
        if fb_syms:
            try:
                oi_rows = session.execute(text("""
                    SELECT DISTINCT ON (symbol) symbol, ts, open_interest
                    FROM l0_raw.minute_bar
                    WHERE layer = 'contract' AND symbol = ANY(:syms)
                      AND ts >= now() - interval '7 days'
                      AND open_interest IS NOT NULL
                    ORDER BY symbol, ts DESC
                """), {"syms": fb_syms}).all()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[contract_hot] 读取合约持仓量失败：{type(exc).__name__}: {exc}")
                oi_rows = []
            best: dict[str, tuple[float, datetime | None, str]] = {}
            for sym, ts, oi in oi_rows:
                s = str(sym).strip().upper()
                meta = active_meta.get(s)
                if not meta or meta[0] not in set(need_fb):
                    continue
                try:
                    oi_f = float(oi)
                except (TypeError, ValueError):
                    continue
                cur = best.get(meta[0])
                if cur is None or (oi_f, str(ts or "")) > (cur[0], str(cur[1] or "")):
                    best[meta[0]] = (oi_f, ts, s)
            for v, (_oi, _ts, sym) in best.items():
                chosen[v] = (sym, "active_oi")
                stale_inferred.append(f"{v}→{sym}(active_oi)")

    missing = [v for v in vs if v not in chosen]

    # 4) 开放离场计划真实合约：离场取价必须读到它们的 contract 分钟
    plan_rows = []
    try:
        plan_rows = session.execute(text("""
            SELECT DISTINCT real_symbol, max(exchange) AS exchange
            FROM public.five_min_exit_plan
            WHERE status IN ('OPEN', 'EXIT_PENDING') AND real_symbol IS NOT NULL
            GROUP BY real_symbol
        """)).all()
    except Exception as exc:  # noqa: BLE001 —— 表缺失不拖垮整个热清单，但必须留痕
        logger.warning(f"[contract_hot] 读取开放离场计划失败：{type(exc).__name__}: {exc}")

    # 组装合约列表
    for v, (sym, src) in chosen.items():
        vc, ex = active_meta.get(sym, (v, None))
        out[sym] = {
            "symbol": sym,
            "exchange": ex,
            "variety_code": vc or v,
            "source": src,
        }
    for real_symbol, ex in plan_rows:
        rs = str(real_symbol or "").strip().upper()
        if not rs:
            continue
        if rs in out:
            # 已由主力解析选中：保留主力来源，仅补 exchange
            if not out[rs].get("exchange") and ex:
                out[rs]["exchange"] = ex
            continue
        meta = active_meta.get(rs)
        if meta:
            out[rs] = {"symbol": rs, "exchange": meta[1] or ex,
                       "variety_code": meta[0], "source": "open_plan"}
        else:
            vc = ""
            for ch in rs:
                if ch.isalpha():
                    vc += ch
                else:
                    break
            out[rs] = {"symbol": rs, "exchange": ex, "variety_code": vc or None,
                       "source": "open_plan"}

    contracts = [out[k] for k in sorted(out)]
    diag = {
        "varieties": len(vs),
        "missing_varieties": missing,
        "plans": len(plan_rows),
        "resolved": len(contracts),
        "stale_inferred": stale_inferred,
        "on_date": str(d),
        "max_inferred_date": str(max_inf) if max_inf is not None else None,
    }
    if missing:
        logger.error(
            f"[contract_hot] {len(missing)} 个热品种解析不到主力合约（inferred/underlying/active_oi 均缺）："
            f"{missing}")
    if stale_inferred:
        logger.info(f"[contract_hot] 旧主力推断已按活跃合约修正：{stale_inferred}")
    return contracts, diag

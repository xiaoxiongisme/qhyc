# -*- coding: utf-8 -*-
"""5m S2 推送四段（CL-20261129-16）。

为什么要有这个模块
------------------
S2（W_TREND + EVX，38 品种）上线后，**所有产出只落库、不出声**：
``execution_order`` 有单、``five_min_exit_action`` 有动作，但用户不看库，
于是「今天有没有信号 / 现在持仓什么状态」只能靠翻表。而该策略的信号极稀疏
（2026 年 323 笔 / 220 个交易日 ≈ 1.5 笔/日，38 品种合计；11-25~11-27 三天仅 4 笔），
既不能每时点硬推（噪音），也不能只在成交后推（用户不知道今天有没有机会）。

四段推送（对应 2026-11-29 方案《到价即入可行性》的推送时点表）：

===============  ==========  ==================================================
时点              作业        内容
===============  ==========  ==================================================
08:45（盘前）      brief       日线门 + 曲线配合 + 距触发线多少 ATR + 预估止损/手数
每 5 分钟（盘中）  scan 尾部   距触发线 ≤0.5ATR 的**接近预警**（同品种每日至多 1 条）
成交瞬间           scan 尾部   开仓回执：成交价、初损、吊灯/保本参数
离场瞬间           exit 尾部   平仓回执：触发类型、出场价、R 倍数
14:45（收盘前）    eod         在场与浮动、今日成交、未成交挂单
===============  ==========  ==================================================

三条硬约束
----------
1. **盘前不给固定点位**：EMA21 日内漂移实测中位 3.20 ATR / 0.69% 价格
   （58,860 个品种日样本，P90 8.72 ATR），盘前写死的价位到十点就失效。
   故盘前只给「触发线 = 当时的 EMA21」并显式标注它会漂移，且条件句必须完整：
   5m **收盘**上穿 EMA21 且 hist/ATR>0.10 才算成立——盘中瞬时上穿不算。
2. **到价 ≠ 成交**：本策略的入场在回测里是 next_open，实盘由扫描作业按 5m bar
   收盘确认后下单。所以「接近预警」只是提醒盯盘，不是指令。
3. **去重跨重启有效**：用 ``ops.notify_dedup``（kind + dedup_key），**送达成功后
   才占位**；表不可用时按「已推」处理（宁可少一条，不可每 5 分钟刷屏）。
   这与 v5x brief 同一套纪律，不另造进程内字典（重启即失效）。

推送是旁路：调用方对 ``send_notify`` 的返回值只做日志，不让推送失败影响下单/平仓。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

import numpy as np
from sqlalchemy import text

from app.core.logging import logger

#: S2 池标识（与 scheduler 落单/离场计划同源）
POOL_ID = "5m-s2-sim"

#: 去重 kind（各自独立，互不吞并）
KIND_PRE = "five_min_s2_premarket"
KIND_NEAR = "five_min_s2_near"
KIND_ENTRY = "five_min_s2_entry"
KIND_EXIT = "five_min_s2_exit"
KIND_EOD = "five_min_s2_eod"

#: 接近预警阈值：距触发线 ≤0.5 ATR 视为「就在门口」。
#: 依据：盘前清单里触发线距现价中位 1.4 ATR 左右，0.5 ATR 只圈出最贴身的几个；
#: 阈值越大越吵（1.0 ATR 会把半个池子圈进来），越小则一天都等不到。
NEAR_ATR = 0.5
#: 单轮最多推 3 个品种（防同一根 bar 多品种同时贴线导致长消息）
NEAR_MAX_PER_RUN = 3
#: 单品种单日最多 1 条；全池单日最多 8 条（38 品种全贴线时不至于刷屏）
NEAR_MAX_PER_DAY = 8

_CST = timezone(timedelta(hours=8))


# ---------------------------------------------------------------- 去重留痕

def _engine():
    from app.core.db import get_engine
    return get_engine()


def _seen(kind: str, key: str) -> bool:
    """该 (kind, key) 是否已推过。**表不可用时返回 True（不推）**。"""
    try:
        with _engine().connect() as conn:
            return conn.execute(text(
                "SELECT 1 FROM ops.notify_dedup WHERE kind=:k AND dedup_key=:d"
            ), {"k": kind, "d": key}).first() is not None
    except Exception as exc:  # noqa: BLE001
        logger.warning("[5m.brief] 去重表不可读（本轮不推 {}）: {}: {}".format(
            kind, type(exc).__name__, str(exc)[:120]))
        return True


def _claim(kind: str, key: str, fingerprint: str = "") -> bool:
    """送达**之后**才占位；写失败只告警（本条已送达，不重复推）。"""
    try:
        with _engine().begin() as conn:
            conn.execute(text(
                "INSERT INTO ops.notify_dedup(kind, dedup_key, fingerprint, sent_at) "
                "VALUES (:k, :d, :f, now()) "
                "ON CONFLICT (kind, dedup_key) DO NOTHING"
            ), {"k": kind, "d": key, "f": fingerprint})
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[5m.brief] 去重留痕写入失败（不影响本条已送达）: {}: {}".format(
            type(exc).__name__, str(exc)[:120]))
        return False


def _day_claims(kind: str, day: date) -> int:
    """当日已推条数（用于日上限）。表不可用返回 0（不因读失败而阻断）。"""
    try:
        with _engine().connect() as conn:
            return int(conn.execute(text(
                "SELECT count(*) FROM ops.notify_dedup "
                "WHERE kind=:k AND dedup_key LIKE :p"
            ), {"k": kind, "p": f"{day:%Y-%m-%d}:%"}).scalar() or 0)
    except Exception:  # noqa: BLE001
        return 0


def _send(title: str, body: str) -> tuple[bool, str]:
    from app.notify.pushplus import CAT_SIGNAL, send_notify

    try:
        return send_notify(title, body, source="five_min_s2",
                           category=CAT_SIGNAL)
    except Exception as exc:  # noqa: BLE001 —— 推送永不影响主流程
        logger.warning(f"[5m.brief] send_notify 异常: {type(exc).__name__}: {exc}")
        return False, "error"


# ---------------------------------------------------------------- 盘前清单

def _fmt_px(x: float) -> str:
    """价格按量级保留小数：螺纹这类 4 位整数不带 .0，贵金属保留 1~2 位。"""
    ax = abs(float(x))
    if ax >= 1000:
        return f"{x:,.0f}"
    if ax >= 100:
        return f"{x:,.1f}"
    return f"{x:,.2f}"


def watch_row(sym: str, ctx, mult: float, cfg: dict[str, Any]) -> dict[str, Any] | None:
    """把「最后一根已收盘 bar」折算成条件态行（纯函数，盘前与盘中同源）。

    盘前（08:45）与盘中（每 5 分钟）必须用**同一个**判定，否则「清单里说 0.3 ATR、
    预警却说 0.7 ATR」这类自相矛盾会直接毁掉信任。故两处都调本函数。
    """
    from app.strategies.five_min.engine import lot_size

    if ctx is None or ctx.empty:
        return None
    last = ctx.iloc[-1]
    try:
        c = float(last["close"])
        ef = float(last["ema_f"])
        es = float(last["ema_s"])
        a = float(last["atr"])
        h = float(last["hist"])
        dd = int(last["daily_dir"])
    except Exception:  # noqa: BLE001
        return None
    if not (np.isfinite(c) and np.isfinite(ef) and np.isfinite(es)
            and np.isfinite(a) and np.isfinite(h)) or a <= 0:
        return None
    sl_atr = float(cfg.get("sl_atr") or 1.75)
    risk_r = float(cfg.get("risk_r") or 500.0)
    lots = int(lot_size(risk_r, a, mult, sl_atr))
    # 候选方向：日线门 + **均线排列**同向即可。**刻意不要求 hist 同号**：
    # hist>0.10 是"触发当根"的成立条件，而回踩过程中 hist 通常为负
    # （价格在 EMA21 下方、动能转弱），正是即将触发的那一类；把 hist>0 写进
    # 候选过滤，等于只留下"已经触发且已走远"的品种——实测 11-30 盘前 5 个候选
    # 全是「趋势中」，一个「回踩中」都没有，就是这个错误造成的。
    side = 0
    if dd != 0 and lots >= 1:
        if dd > 0 and ef > es:
            side = 1
        elif dd < 0 and ef < es:
            side = -1
    dist_atr = (c - ef) / a
    if side == 0:
        state = "门关闭" if dd == 0 else ("曲线未配合" if lots >= 1 else "手数不足")
    else:
        # 多头：价在 EMA21 下方 = 回踩中（还没上穿）；上方 = 已在趋势里
        pulled_back = (dist_atr < 0) if side > 0 else (dist_atr > 0)
        state = "回踩中" if pulled_back else "趋势中"
    return {
        "symbol": sym, "side": side, "state": state,
        "close": c, "ema_f": ef, "ema_s": es, "atr": a, "hist_atr": h / a,
        "daily_dir": dd, "dist_atr": float(dist_atr),
        "trigger_px": ef,
        "stop_px": (ef - side * sl_atr * a) if side else None,
        "lots": lots, "mult": float(mult),
        "bar_ts": str(last["dt"]),
    }


def build_watchlist(session, symbols: Sequence[str], cfg: dict[str, Any], *,
                    lookback_bars: int = 1200) -> list[dict[str, Any]]:
    """按最后一根已收盘 5m bar 计算每品种的「条件态」（只读，不下单不推送）。

    返回**全部**成功取数的品种（含 side=0 的），便于盘前消息给出「门开但曲线
    未配合」的计数。逐品种字段：

      side       候选方向（+1/-1）；0 = 日线门关闭或曲线未配合
      dist_atr   现价相对 EMA21 的有符号距离（ATR 计）。多头为负=回踩中（未上穿），
                 为正=已在均线上方；空头镜像
      trigger_px 触发线 = 当前 EMA21（**会随今日 bar 漂移**，故必须标注）
      stop_px    若触发，初损位（EVX 1.75 ATR）
      lots       若触发，按 R=500 的整数手数（<1 手的不进候选）
      state      '回踩中' / '趋势中' / '门关闭' / '曲线未配合'

    为什么用「最后一根 bar」而不是今日首根：08:45 时今日尚未开盘，最后一根是
    昨夜收盘那根（或昨日 15:00），这是盘前能拿到的最新事实；EMA 值会随今日
    bar 推进而漂移，这正是本模块只给条件句、不给固定点位的原因。
    """
    from app.data import barstore
    from app.strategies.five_min.indicators import attach_indicators
    from app.strategies.five_min.runner import load_contract_meta

    syms = [str(s) for s in symbols]
    meta = load_contract_meta(session, syms)
    rows: list[dict[str, Any]] = []
    for sym in syms:
        m = meta.get(sym)
        if not m or not m.get("mult") or not m.get("tick"):
            continue
        try:
            bars = barstore.load(sym, freq="5m", caliber="continuous", limit=lookback_bars)
            daily = barstore.load(sym, freq="daily", caliber="continuous", limit=400)
        except Exception as exc:  # noqa: BLE001 —— 单品种取数失败不拖垮整张清单
            logger.warning(f"[5m.brief] {sym} 取数失败: {type(exc).__name__}: {exc}")
            continue
        if bars is None or bars.empty or "ts" not in bars:
            continue
        bars = bars.rename(columns={"ts": "dt"})
        if daily is not None and "ts" in daily:
            daily = daily.rename(columns={"ts": "dt"})
        ctx = attach_indicators(bars, daily, cfg)
        w = watch_row(sym, ctx, float(m["mult"]), cfg)
        if w is not None:
            rows.append(w)
    # 排序：候选优先 → 回踩中优先（今日真可能成交）→ 离触发线近的优先
    rows.sort(key=lambda r: (r["side"] == 0, r["state"] != "回踩中", abs(r["dist_atr"])))
    return rows


def render_premarket(rows: Sequence[dict[str, Any]], now: datetime) -> tuple[str, str]:
    """渲染盘前清单（纯函数，便于单测）。"""
    cand = [r for r in rows if r["side"] != 0]
    n_long = sum(1 for r in cand if r["side"] > 0)
    n_short = len(cand) - n_long
    n_gate = sum(1 for r in rows if r["daily_dir"] != 0)
    n_mis = sum(1 for r in rows if r["daily_dir"] != 0 and r["side"] == 0)
    n_pull = sum(1 for r in cand if r["state"] == "回踩中")
    title = f"5m S2 盘前清单 {now:%m-%d}｜候选 {len(cand)}（多{n_long}/空{n_short}）"
    lines = [
        f"## 5m S2 盘前清单 {now:%m-%d}",
        "",
        f"- 扫描 **{len(rows)}** 品种：日线门开 **{n_gate}**，"
        f"其中曲线配合 **{len(cand)}**（多 {n_long} / 空 {n_short}）、未配合 {n_mis}",
        f"- 其中**回踩中 {n_pull}** 个（价格在触发线外侧，今日真可能成交）；"
        f"趋势中 {len(cand) - n_pull} 个（已穿越，需先回踩才可能再触发）",
    ]
    if not rows:
        lines += ["", "> ⚠ 本轮未取到任何品种数据（采集/视图异常），请检查 bar_5m 新鲜度。"]
        return title, "\n".join(lines)
    if not cand:
        lines += ["", "今日无候选：日线门关闭或 5m 曲线未配合。**不交易也是一种仓位。**"]
    else:
        lines += [
            "",
            "| 品种 | 方向 | 现价 | 触发线(EMA21) | 距触发 | 形态 | 预估止损 | 手数 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for r in cand[:10]:
            d = r["dist_atr"]
            # 「回踩中」= 价格还在触发线**外侧**，距触发 = |d|，今天真有可能成交；
            # 「趋势中」= 价格已在触发线**内侧**（穿越事件已发生），此时 |d| 不是
            # 「距触发」而是「已走了多少」——写成 -0.14 ATR 会让人误以为马上要触发。
            dist_txt = f"{abs(d):.2f} ATR" if r["state"] == "回踩中" else f"已走 {abs(d):.2f} ATR"
            lines.append(
                f"| {r['symbol']} | {'多' if r['side'] > 0 else '空'} | {_fmt_px(r['close'])} "
                f"| {_fmt_px(r['trigger_px'])} | {dist_txt} "
                f"| {r['state']}（hist {r['hist_atr']:+.2f}） "
                f"| {_fmt_px(r['stop_px'])} | {r['lots']} |"
            )
        if len(cand) > 10:
            lines.append(f"| …另 {len(cand) - 10} 个 | | | | | | | |")
    lines += [
        "",
        f"> 触发线 = 当时的 EMA21，**日内会漂移**（实测中位 3.2 ATR）。"
        f"到价不等于成交：需 5m **收盘**上穿 EMA21 且 hist/ATR>0.10。",
        f"> 数据截至 {rows[0]['bar_ts'][:16]}（最后一根已收盘 5m bar）。",
    ]
    return title, "\n".join(lines)


def push_premarket(session, symbols: Sequence[str], cfg: dict[str, Any], *,
                   now: datetime | None = None, do_push: bool = True) -> dict[str, Any]:
    """08:45 盘前清单。同一交易日只推一次（送达后才占位）。"""
    now = now or datetime.now(_CST)
    key = f"{now:%Y-%m-%d}:brief"
    if _seen(KIND_PRE, key):
        return {"sent": False, "skip": "今日盘前清单已推"}
    rows = build_watchlist(session, symbols, cfg)
    title, body = render_premarket(rows, now)
    if not do_push:
        return {"sent": False, "dry": True, "title": title, "body": body, "n": len(rows),
                "candidates": sum(1 for r in rows if r["side"] != 0)}
    ok, via = _send(title, body)
    if ok:
        _claim(KIND_PRE, key, fingerprint=f"n={len(rows)}")
    return {"sent": ok, "via": via, "n": len(rows), "candidates":
            sum(1 for r in rows if r["side"] != 0)}


# ---------------------------------------------------------------- 盘中接近预警

def render_near(items: Sequence[dict[str, Any]], now: datetime) -> tuple[str, str]:
    title = f"5m S2 接近触发 {now:%m-%d %H:%M}｜{len(items)} 个"
    lines = [f"## 5m S2 接近触发 {now:%m-%d %H:%M}", ""]
    for r in items:
        d = r["dist_atr"]
        lines.append(
            f"- **{r['symbol']}** {'多' if r['side'] > 0 else '空'}：现价 {_fmt_px(r['close'])}，"
            f"EMA21 {_fmt_px(r['ema_f'])}，距触发 **{d:+.2f} ATR**"
            f"（hist/ATR {r['hist_atr']:+.2f}）"
        )
    lines += [
        "",
        "> 只是**预警**，不是指令。成立条件：5m 收盘上穿 EMA21 且 hist/ATR>0.10；"
        "成立后系统会另发开仓回执。",
    ]
    return title, "\n".join(lines)


def push_near(session, watches: Iterable[dict[str, Any]], *,
              now: datetime | None = None, pool_id: str = POOL_ID,
              do_push: bool = True) -> dict[str, Any]:
    """盘中接近预警：距触发线 ≤0.5ATR、无在场计划、当日未推过的品种。

    调用方是 5m 扫描作业（已在交易时段内、已通过开关），本函数不再判时段。
    """
    now = now or datetime.now(_CST)
    day = now.date()
    # 只对「回踩中」发预警：趋势中意味着穿越事件**已发生**，|dist| 是"已走多远"
    # 而不是"还有多远"，拿它当接近度会在该品种刚走出行情时误报（实测 11-30 盘前
    # 5 个候选全是空头「趋势中」，价格已在 EMA21 下方，若按 |dist| 判会全部误报）。
    cands = [r for r in watches
             if int(r.get("side") or 0) != 0
             and r.get("state") == "回踩中"
             and abs(float(r.get("dist_atr") or 0.0)) <= NEAR_ATR]
    if not cands:
        return {"sent": False, "skip": "无贴线品种"}
    # 已在场的品种不再预警（避免「刚开仓又提示接近」）
    try:
        open_syms = {str(r[0]) for r in session.execute(text(
            "SELECT DISTINCT symbol_continuous FROM five_min_exit_plan "
            "WHERE status='OPEN' AND pool_id=:p"), {"p": pool_id}).all()}
    except Exception:  # noqa: BLE001
        open_syms = set()
    cands = [r for r in cands if str(r["symbol"]) not in open_syms]
    if not cands:
        return {"sent": False, "skip": "贴线品种均已持仓"}
    budget = NEAR_MAX_PER_DAY - _day_claims(KIND_NEAR, day)
    if budget <= 0:
        return {"sent": False, "skip": f"当日预警已达上限 {NEAR_MAX_PER_DAY}"}
    picked: list[dict[str, Any]] = []
    for r in cands:                      # 已按 |dist| 升序（runner 保证）
        if len(picked) >= min(NEAR_MAX_PER_RUN, budget):
            break
        key = f"{day:%Y-%m-%d}:{r['symbol']}:{'+1' if r['side'] > 0 else '-1'}"
        if _seen(KIND_NEAR, key):
            continue
        picked.append({**r, "_key": key})
    if not picked:
        return {"sent": False, "skip": "贴线品种今日均已预警"}
    title, body = render_near(picked, now)
    if not do_push:
        return {"sent": False, "dry": True, "title": title, "body": body,
                "n": len(picked)}
    ok, via = _send(title, body)
    if ok:
        for r in picked:
            _claim(KIND_NEAR, r["_key"], fingerprint=f"dist={r['dist_atr']:+.2f}")
    return {"sent": ok, "via": via, "n": len(picked)}


# ---------------------------------------------------------------- 成交/离场回执

def push_entry(intent: dict[str, Any], order: dict[str, Any], *,
               now: datetime | None = None) -> bool:
    """开仓回执（下单返回 ACK/DUPLICATE_BLOCKED 后调用）。

    ``intent`` 是 ``runner.scan_once`` 的意图；``order`` 是反解+落单结果。
    幂等键用 ``signal_id``：同一根 bar 被重复扫描时不会重复推送。
    """
    now = now or datetime.now(_CST)
    sym = str(intent.get("symbol_continuous") or "?")
    sig = intent.get("signal") or {}
    side = int(sig.get("side") or 0)
    ep = intent.get("exit_plan") or {}
    atr = float(intent.get("atr") or 0.0)
    entry_px = float(order.get("price") or intent.get("entry_px") or 0.0)
    lots = int(order.get("lots") or intent.get("lots") or 0)
    key = f"{sym}:{sig.get('dt')}"
    if _seen(KIND_ENTRY, key):
        return False
    stop = ep.get("init_stop")
    title = f"5m S2 开仓 {now:%m-%d %H:%M}｜{sym} {'多' if side > 0 else '空'} {lots} 手"
    lines = [
        f"## 5m S2 开仓 {now:%m-%d %H:%M}",
        "",
        f"- **{sym}** → {order.get('real_symbol') or '?'} "
        f"{'BUY' if side > 0 else 'SELL'} **{lots}** 手 @ {_fmt_px(entry_px)}",
        f"- 初损 1.75 ATR → {_fmt_px(float(stop)) if stop else '?'}"
        f"（1R ≈ {float(intent.get('risk_r') or 500):.0f} 元）",
        f"- 吊灯 {ep.get('trail_atr')} ATR / 保本 {ep.get('be_atr')} ATR，**无止盈**",
        f"- ATR {atr:.2f}，hist/ATR {float(sig.get('hist_atr') or 0):+.2f}，"
        f"信号 bar {str(sig.get('dt'))[:16]}",
    ]
    ok, _via = _send(title, "\n".join(lines))
    if ok:
        _claim(KIND_ENTRY, key, fingerprint=f"lots={lots}")
    return ok


def _mult_of(sym: str) -> float:
    """查合约乘数（离场计划表不存 mult，推送里要算毛盈亏）。查不到返回 0。

    CL-20261203-04：改走 ``variety_spec``（唯一真源 = dim_variety）。历史直读
    ``public.futures_symbol``，与 dim_variety 已漂移（JD888 futures_symbol=5.0 vs
    dim_variety=10.0，真实 10），会把毛盈亏算成一半。
    """
    from app.data.barstore import variety_spec

    try:
        return float(variety_spec(sym, use_cache=False)["multiplier"])
    except Exception:  # noqa: BLE001
        return 0.0


def push_exit(plan: dict[str, Any], kind: str, price: float, *,
              now: datetime | None = None) -> bool:
    """离场回执（平仓单返回 ACK 后调用）。幂等键用计划 id + 触发类型。"""
    now = now or datetime.now(_CST)
    sym = str(plan.get("symbol_continuous") or "?")
    key = f"{plan.get('id')}:{kind}"
    if _seen(KIND_EXIT, key):
        return False
    entry = float(plan.get("entry_px") or 0.0)
    lots = int(plan.get("lots") or 0)
    mult = float(plan.get("mult") or 0.0) or _mult_of(sym)
    long_ = str(plan.get("direction")) == "LONG"
    r_unit = float(plan.get("r_unit") or 0.0)
    gross = (price - entry) * (1 if long_ else -1) * lots * mult if mult else 0.0
    r_mult = gross / r_unit if r_unit else 0.0
    zh = {"HARD_STOP": "硬止损", "TRAIL": "吊灯止盈", "TP": "止盈"}.get(kind, kind)
    title = f"5m S2 离场 {now:%m-%d %H:%M}｜{sym} {zh} {gross:+,.0f} 元"
    lines = [
        f"## 5m S2 离场 {now:%m-%d %H:%M}",
        "",
        f"- **{sym}** {zh}：{lots} 手 @ {_fmt_px(price)}"
        f"（入场 {_fmt_px(entry)}，{'多' if long_ else '空'}）",
        f"- 毛盈亏 **{gross:+,.0f} 元**（{r_mult:+.2f}R）",
    ]
    ok, _via = _send(title, "\n".join(lines))
    if ok:
        _claim(KIND_EXIT, key, fingerprint=f"gross={gross:.0f}")
    return ok


# ---------------------------------------------------------------- 收盘前小结

def push_eod(session, *, now: datetime | None = None, pool_id: str = POOL_ID,
             do_push: bool = True) -> dict[str, Any]:
    """14:45 收盘前小结：在场与浮动、今日成交、未成交挂单。

    刻意**不做**「自动撤单」：S2 的入场价是信号 bar 收盘价（next_open 近似），
    没有跨 bar 挂单，撤销逻辑无处可撤；这里只如实报告未成交单，避免用户以为
    系统会自动清理。
    """
    from app.data import barstore

    now = now or datetime.now(_CST)
    day = now.date()
    key = f"{day:%Y-%m-%d}:eod"
    if _seen(KIND_EOD, key):
        return {"sent": False, "skip": "今日收盘前小结已推"}

    plans = [dict(r) for r in session.execute(text(
        "SELECT * FROM five_min_exit_plan WHERE status='OPEN' AND pool_id=:p "
        "ORDER BY id"), {"p": pool_id}).mappings().all()]
    # CL-20261203-04：乘数唯一真源 = dim_variety（variety_spec），不再直读
    # futures_symbol（两表已漂移，JD888 会拿到 5.0 而非真实 10.0）。
    from app.data.barstore import variety_spec
    meta: dict[str, float] = {}
    for p in plans:
        sym = str(p["symbol_continuous"])
        try:
            meta[sym] = float(variety_spec(sym, use_cache=False)["multiplier"])
        except Exception:  # noqa: BLE001
            meta[sym] = 0.0
    float_pnl = 0.0
    lines_pos: list[str] = []
    for p in plans:
        sym = str(p["symbol_continuous"])
        try:
            bars = barstore.load(sym, freq="5m", caliber="continuous", limit=3)
            px = float(bars["close"].iloc[-1]) if not bars.empty else float(p["entry_px"])
        except Exception:  # noqa: BLE001
            px = float(p["entry_px"])
        mult = meta.get(sym, 0.0)
        d = 1 if p["direction"] == "LONG" else -1
        pnl = (px - float(p["entry_px"])) * d * int(p["lots"]) * mult if mult else 0.0
        float_pnl += pnl
        stop = p.get("cur_stop") or p.get("init_stop")
        lines_pos.append(
            f"- {sym} {'多' if d > 0 else '空'} {p['lots']} 手 @ {_fmt_px(float(p['entry_px']))}"
            f" → 现价 {_fmt_px(px)}，浮动 **{pnl:+,.0f} 元**，止损 {_fmt_px(float(stop)) if stop else '?'}"
        )
    today_orders = session.execute(text(
        "SELECT action, count(*) FROM execution_order "
        "WHERE pool_id=:p AND created_at::date = :d GROUP BY action"),
        {"p": pool_id, "d": day}).all()
    n_open = sum(int(n) for a, n in today_orders if a == "OPEN")
    n_close = sum(int(n) for a, n in today_orders if a != "OPEN")
    pending = int(session.execute(text(
        "SELECT count(*) FROM execution_order WHERE pool_id=:p AND status='NEW' "
        "AND created_at::date = :d"), {"p": pool_id, "d": day}).scalar() or 0)

    title = f"5m S2 收盘前 {now:%m-%d 14:45}｜在场 {len(plans)} 笔 {float_pnl:+,.0f} 元"
    lines = [f"## 5m S2 收盘前小结 {now:%m-%d %H:%M}", ""]
    if plans:
        lines.append(f"**在场 {len(plans)} 笔，浮动合计 {float_pnl:+,.0f} 元（毛）**")
        lines += lines_pos
    else:
        lines.append("**当前无在场持仓。**")
    lines += [
        "",
        f"- 今日成交：开 {n_open} / 平 {n_close}；未成交挂单 **{pending}**",
        "- 最后一根入场 bar 为 14:50（15:00 那根不入场），之后不再开新仓。",
        "> 持仓按 EVX 规则过夜：吊灯随峰值上移，止盈不存在，止损只收紧不放松。",
    ]
    body = "\n".join(lines)
    if not do_push:
        return {"sent": False, "dry": True, "title": title, "body": body}
    ok, via = _send(title, body)
    if ok:
        _claim(KIND_EOD, key, fingerprint=f"n={len(plans)}")
    return {"sent": ok, "via": via, "n_pos": len(plans), "float_pnl": round(float_pnl, 1)}


__all__ = [
    "POOL_ID", "NEAR_ATR", "build_watchlist", "render_premarket", "render_near",
    "push_premarket", "push_near", "push_entry", "push_exit", "push_eod",
]

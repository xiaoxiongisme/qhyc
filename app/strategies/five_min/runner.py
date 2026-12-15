# -*- coding: utf-8 -*-
"""5m 策略框架 · 扫描编排（P1，CL-20261121-04）。

只产出**意图**（intent），不直接下单：
  1. 先过 P0A 的 bar_5m 逐品种新鲜度/完备性门（不过直接拒绝）；
  2. barstore 读 raw continuous 5m + 日线（barstore 默认 back_adj，这里显式 raw）；
  3. 指标 + 两族事件信号 + 单持仓因果重放；
  4. 按 exit_guard 口径生成离场计划（1R≙3ATR / TP=2.5R / tp1 禁用）；
  5. 若声明 pool_id 且 P0C 开关打开，再过池级单持仓闸。

下单由调用方显式执行（走 `/execution/reverse` 反解真实合约 + `/execution/orders`
落单），本模块永远不绕过 EXECUTION_ENABLED 门禁。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import numpy as np
from sqlalchemy import text

from app.core.logging import logger  # CL-20261125-01：下方 no-fresh 分支调用 logger.warning

from app.data.bar5m_gate import require_fresh
from app.strategies.five_min.engine import ExitPlan, lot_size
from app.strategies.five_min.indicators import (
    DEFAULT_CFG, attach_indicators, beijing_naive,
)
from app.strategies.five_min.signals import scan_signals

DEFAULT_SYMBOLS = ("EB888", "SR888", "FG888", "JD888", "MA888",
                   "M888", "UR888", "PP888", "A888", "BU888")

_SH_TZ = timezone(timedelta(hours=8))


def session_now_ok(now: datetime | None, cfg: dict[str, Any] | None = None) -> bool:
    """CL-20261130-02 · 扫描**当下**必须落在白盘时段（北京墙钟 [lo, hi)）。

    这是信号时效门之外的第二道闸：即便某轮因数据补写拿到了旧白盘 bar，
    只要扫描发生在夜盘，就绝不产生新意图。``now`` 为 naive 时按北京时间
    解释，aware 时统一 astimezone 到北京时间；与 bar 的时区归一互不影响。
    """
    lo, hi = (cfg or DEFAULT_CFG).get("session", (9, 15))
    n = now or datetime.now(_SH_TZ)
    n = n.replace(tzinfo=_SH_TZ) if n.tzinfo is None else n.astimezone(_SH_TZ)
    return int(lo) <= n.hour < int(hi)


def load_contract_meta(session, symbols: list[str]) -> dict[str, dict[str, Any]]:
    """从 ``dim_variety``（唯一真源）读取 multiplier/tick。

    fee 不在本函数取（历史曾在此硬编码 3.0 且真正查 dim_trading_cost 的代码成死代码，
    见 CL-20261203-01 M2）；现由 :func:`_fee_per_side` 直接复用 ``cost.fee_yuan_per_lot``
    权威费率。

    CL-20261201-05：原实现读 ``public.futures_symbol`` 的 multiplier/price_tick，
    与 ``barstore.variety_spec`` 声明的唯一真源 ``dim_variety`` 不一致。实测两表已
    漂移：JD888 在 futures_symbol=5.0、dim_variety=10.0（真实乘数 10），5m 模拟盘
    手数/费用被错算一半。现统一走 ``variety_spec``，且 mult 缺失由
    ``variety_spec`` 抛 ``VarietySpecNotFoundError`` fail-loud（不再静默跳过）。
    """
    from app.data.barstore import variety_spec

    meta: dict[str, dict[str, Any]] = {}
    for s in symbols:
        sp = variety_spec(s)
        meta[str(s)] = {
            "mult": float(sp["multiplier"] or 0),
            "tick": float(sp["tick_size"] or 0),
            "variety": str(sp.get("variety_code") or s.rstrip("0123456789")),
            "exchange": sp.get("exchange"),
        }
    return meta


def _fee_per_side(sym: str, last_px: float) -> float:
    """每手每边费用（元），直接取 ``cost.fee_yuan_per_lot``（唯一真源 dim_trading_cost）。

    CL-20261203-01 M2：原实现硬编码 ``fee=3.0`` 兜底，且真正查 dim_trading_cost 的代码
    在提前 return 之后成了死代码——docstring 声称「fee 用 dim_trading_cost」实为写死 3 元。
    比例费率品种（RB/AG 等）被错算成固定 3 元。现直接复用权威 ``fee_yuan_per_lot``
    （含券商加收 + 万分比折算），消除硬编码与死代码。
    """
    from app.data.cost import fee_yuan_per_lot
    try:
        return float(fee_yuan_per_lot(sym, "OPEN", last_px))
    except Exception:  # noqa: BLE001 —— 费率查不到时不阻断扫描，回退 3 元并留痕
        from app.core.logging import logger
        logger.warning("[5m] {} 取费率失败，回退 3 元/边", sym)
        return 3.0


def apply_open_cap(intents: list[dict[str, Any]], used: int,
                   max_open: int | None) -> list[dict[str, Any]]:
    """CL-20261129-09 · 全池并发上限：剩余额度按信号强度（|hist_atr|）从高到低分配。

    ``used`` 是本轮之前池内已 OPEN 的计划数（:func:`count_open_plans`）。
    超额意图标 ``BLOCKED`` 并附原因，**不下单也不落离场计划**；返回顺序保持原样
    （调用方日志/幂等键顺序不变）。``max_open`` 为 None 时不限（白盘作业行为不变）。

    为什么按强度而不是按品种字典序：同一次扫描里各品种信号时间几乎相同，
    字典序等于随机；强度排序在额度稀缺时保留期望更高的一批。实测历史峰值并发 9，
    cap=10 从未绑定，故排序规则不影响任何历史回测结果。
    """
    if not max_open:
        return intents
    room = max(0, int(max_open) - int(used))
    ready = [it for it in intents if it.get("status") == "READY"]
    if len(ready) <= room:
        return intents
    order = sorted(range(len(ready)),
                   key=lambda i: -abs(float(ready[i]["signal"].get("hist_atr") or 0.0)))
    for rank, pos in enumerate(order):
        if rank >= room:
            ready[pos].update(
                status="BLOCKED",
                reason=f"全池并发上限 {max_open}（在场 {used} + 本轮额度 {room}）",
            )
    return intents


def signal_age_ok(n_bars: int, sig_index: int, cap: int | None) -> bool:
    """CL-20261129-17 · 信号时效判定：信号所在 bar 距末根 bar 不超过 ``cap`` 根。

    ``cap=None`` 视为关闭（兼容旧行为）；``n_bars`` 是指标表长度，末根下标为
    ``n_bars-1``，故 ``age = n_bars-1-sig_index``。

    为什么需要它：``scan_signals`` 返回的是**整段历史**里所有信号，调用方取
    ``sigs[-1]`` 得到的是「该品种最后一个信号」，而不是「本轮新信号」。没有
    这道门时，某品种自 11-05 起再没出信号，则每轮都会拿 11-05 那个信号去下单，
    只靠订单幂等与 ``plan.signal_id`` UNIQUE 兜住；一旦幂等失效即重复下单，
    且会用旧信号建出无人托管的裸仓（实测 6 笔、多亏约 3.08 万）。
    """
    if cap is None:
        return True
    return (int(n_bars) - 1 - int(sig_index)) <= int(cap)


def scan_once(
    session,
    symbols: Iterable[str] = DEFAULT_SYMBOLS,
    *,
    now: datetime | None = None,
    cfg: dict[str, Any] | None = None,
    pool_id: str | None = None,
    max_age_min: int | None = 90,
    max_signal_age_bars: int | None = None,
    lookback_bars: int = 1200,
    meta: dict[str, dict[str, Any]] | None = None,
    watch_out: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """产出意图列表；每个意图含离场计划与 R500 手数，status ∈ READY/BLOCKED。

    ``watch_out``（CL-20261129-16）：传入列表时，顺带把每个品种的「条件态」
    （方向候选 / 距触发线多少 ATR / 形态）追加进去，供盘中接近预警复用**同一份**
    已加载的指标，避免为推送再跑一遍 38 品种取数。传 None 时行为与本改动前逐字一致。

    ``max_signal_age_bars``（CL-20261129-17）：信号时效门。None 时取 ``cfg``
    里的 ``max_signal_age_bars``（默认 2 根 bar = 10 分钟）；显式传值可覆盖，
    传 0 表示「信号必须落在最后一根 bar 上」。设 ``-1`` 或极大值等价于关闭。

    CL-20261130-02 再叠加：扫描当下必须在 cfg['session'] 白盘时段（北京时间），
    且所有 dt 统一按北京墙钟解释（见 :func:`beijing_naive`）。
    """
    from app.data import barstore
    from app.strategies.five_min.pool_position import PoolPositionGuard

    p = dict(DEFAULT_CFG)
    if cfg:
        p.update(cfg)
    syms = list(symbols)
    mm: dict[str, datetime] = {}
    bm: dict[str, datetime] = {}
    # 新鲜度门用轻量 SQL，不先加载 1200 根 bar（fail-fast）。
    from app.data.bar5m_gate import (
        complete_bucket, load_bar5m_max, load_minute_max, require_fresh_safe,
    )

    mm = load_minute_max(session, syms)
    bm = load_bar5m_max(session, syms)
    # CL-20261201-04：now 为 None 时兜底北京当前时刻。此前 now=None 会让
    # bar5m_gate 的 STALE（分钟数据超 max_age_min 停更）恒不触发——因为
    # evaluate 里 anchor=None 时 age=0。调用方不传 now（scheduler 两处都是），
    # 导致「整体停更」时策略仍在过期数据上出信号。
    if now is None:
        now = datetime.now(_SH_TZ)
    # CL-20261205-08：新鲜度门逐品种隔离；在途桶与真异常都只跳过对应品种，
    # 异常写 warning 且由独立 5M-BAR-FRESH 守卫报告，不再拖垮整池。
    fresh_syms, gate_rows = require_fresh_safe(
        syms, mm, bm, now=now, max_age_min=max_age_min, session=session)
    if not fresh_syms:
        logger.warning(
            '[5m] no fresh symbol to scan (in-progress or halted): {}',
            [r.status for r in gate_rows])
        return []
    syms = [s for s in syms if s in set(fresh_syms)]

    if meta is None:
        meta = load_contract_meta(session, syms)
    guard = PoolPositionGuard() if pool_id else None
    out: list[dict[str, Any]] = []
    # CL-20261130-02 · 扫描时段硬门：夜盘/午休扫到补写的白盘 bar 时，
    # 即使 age_bars=0 也不得产生订单意图。watch_out 仍照常产出（盘前/预警
    # 作业可能在时段外调用 scan_once 复用指标）。
    trade_now = session_now_ok(now, p)
    if watch_out is not None:
        from app.strategies.five_min.brief import watch_row
    for sym in syms:
        m = meta.get(sym)
        if not m or not m.get("mult") or not m.get("tick"):
            # CL-20261201-05：variety_spec 已 fail-loud（mult 空即抛异常），
            # 走到这里只可能是外部传入的 meta 缺项——改静默为 warning 留痕。
            logger.warning('[5m] 品种 {} 缺少 mult/tick 元数据，跳过（原静默）', sym)
            continue
        bars = barstore.load(sym, freq="5m", caliber="continuous", limit=lookback_bars)
        daily = barstore.load(sym, freq="daily", caliber="continuous", limit=400)
        if bars.empty or "ts" not in bars:
            continue
        bars = bars.rename(columns={"ts": "dt"})
        # CL-20261215-10：只消费已闭合桶。合成器会在途桶也写入 bar_5m（IN_PROGRESS
        # 半截 bar），若喂给指标/信号会产幽灵信号；门已放行「期望闭合桶分钟齐全」
        # 的品种，这里把 > 闭合桶 的在途行截掉，后续指标与信号只看闭合桶。
        closed = complete_bucket(mm.get(sym))
        if closed is not None and not bars.empty:
            dt_bj = beijing_naive(bars["dt"])
            bars = bars.loc[dt_bj.notna() & (dt_bj <= closed)].reset_index(drop=True)
        if bars.empty:
            continue
        if "ts" in daily:
            daily = daily.rename(columns={"ts": "dt"})
        ctx = attach_indicators(bars, daily, p)
        if watch_out is not None:
            # CL-20261129-16：条件态与盘前清单同源（brief.watch_row），
            # 只复用已算好的 ctx，不额外取数。
            w = watch_row(sym, ctx, float(m["mult"]), p)
            if w is not None:
                watch_out.append(w)
        if not trade_now:
            continue
        sigs = scan_signals(ctx, p)
        if not sigs:
            continue
        s = sigs[-1]
        # CL-20261129-17 · 信号时效门。此前只有 bar 新鲜度门（require_fresh_safe，
        # 判"最新 bar 够不够新"），完全没有判"这个信号本身有多旧"：sigs[-1] 是
        # 该品种历史上最后一个信号，若某品种自 11-05 起再没出过信号，每轮扫描都会
        # 拿 11-05 那个信号去下单，靠 execution_order 的 DUPLICATE_BLOCKED 与
        # plan.signal_id UNIQUE 兜住才没重复建仓。
        # 实证：five_min_exit_plan 里 6 笔 pool_id=5m-sim 的计划，signal_id 是
        # 11-02~11-20 的旧信号、created_at 却是 11-25~11-27，且当时离场开关为 off
        # ⇒ 成了无人看管的裸仓，最终多亏约 3.08 万（见 CL-20261129-17）。
        # 阈值 2 根 bar（10 分钟）：容得下数据延迟一轮，挡得住跨日/跨周旧信号。
        age_cap = p.get("max_signal_age_bars", 2)
        if max_signal_age_bars is not None:
            age_cap = max_signal_age_bars
        if not signal_age_ok(len(ctx), s.index, age_cap):
            logger.debug(
                f"[5m] {sym} 最新信号（{s.dt}）已过期 "
                f"{len(ctx) - 1 - int(s.index)} 根 bar（上限 {age_cap}）→ 跳过，不下单")
            continue
        a = float(ctx["atr"].to_numpy(float)[s.index])
        if not np.isfinite(a) or a <= 0:
            continue
        lots = lot_size(float(p["risk_r"]), a, float(m["mult"]), float(p["sl_atr"]))
        if lots < 1:
            continue
        entry_px = float(ctx["close"].to_numpy(float)[s.index])
        # CL-20261128-01 · S2：限价偏移挂单价 L=close-dir*off*ATR，
        # 与 study calc_outcome 的成交价口径一致；默认 off=0 时逐字等于 close。
        limit_off = float(p.get("limit_off_atr", 0.0) or 0.0)
        if limit_off > 0:
            entry_px = round(entry_px - s.side * limit_off * a, 6)
        # CL-20261129-02 · EVX opt-in：exit_mode='evx' 时构造吊灯+保本计划，
        # tp_atr=None（无止盈），并把 trail/be/atr 写进 payload 供 scheduler 落库。
        exit_mode = str(p.get("exit_mode", "fixed") or "fixed")
        if exit_mode == "evx":
            plan = ExitPlan(entry_px, s.side, a, float(p["sl_atr"]), None, lots,
                            exit_mode="evx", trail_atr=float(p["trail_atr"]),
                            be_atr=float(p["be_atr"]),
                            max_bars=int(p["max_bars"]) if p.get("max_bars") is not None else None)
        else:
            plan = ExitPlan(entry_px, s.side, a, float(p["sl_atr"]), float(p["tp_atr"]), lots)
        payload = plan.to_exit_guard_payload()
        payload["atr"] = a
        intent = {
            "status": "READY", "symbol_continuous": sym, "signal": s.as_dict(),
            "price_type": "LIMIT", "lots": lots, "risk_r": float(p["risk_r"]),
            "atr": a, "entry_px": entry_px, "exit_plan": payload,
            "tick": float(m["tick"]),
            "fill_mode": str(p.get("fill_mode", "next_open")),
            "slip_ticks": float(p.get("slip_ticks", 1.0)),
            "fee_per_side": _fee_per_side(sym, entry_px),
            "price_space": "raw", "pool_id": pool_id,
        }
        if pool_id == "5m-s2-sim":
            from app.core.config import get_settings
            from app.strategies.five_min.exposure import check_open

            ok, reason = check_open(
                session, pool_id=pool_id,
                account=str(get_settings().execution.account or "SIM"), channel="SIM",
                variety=str(m.get("variety") or sym.rstrip("0123456789")),
                real_symbol=None)
            if not ok:
                intent.update(status="BLOCKED", reason=reason)
        elif guard is not None:
            ok, reason = guard.check_open(pool_id, sym, str(s.dt))
            if not ok:
                intent.update(status="BLOCKED", reason=reason)
        out.append(intent)
    # CL-20261129-09 · 全池并发上限（仅声明 pool_id 且 cfg.max_open 有值时生效）。
    max_open = p.get("max_open")
    if pool_id and max_open:
        from app.strategies.five_min.exit_executor import count_open_plans

        used = count_open_plans(session, pool_id)
        out = apply_open_cap(out, used, int(max_open))
        n_block = sum(1 for it in out if it.get("status") == "BLOCKED"
                      and "并发上限" in str(it.get("reason", "")))
        if n_block:
            logger.warning(f"[5m] 池 {pool_id} 并发上限 {max_open} 生效："
                           f"在场 {used}，本轮阻断 {n_block} 个意图")
    return out


def to_order_intent(intent: dict[str, Any], real_symbol: str, exchange: str) -> dict[str, Any]:
    """转成 `/execution/orders` 的请求体（调用方仍需经 reverse 校验真实合约）。"""
    if intent.get("status") != "READY":
        raise ValueError(f"[fail-loud] 非 READY 意图不可下单：{intent.get('status')}")
    side = intent["signal"]["side"]
    return {
        "real_symbol": real_symbol,
        "exchange": exchange,
        "action": "OPEN",
        "direction": "BUY" if side > 0 else "SELL",
        "price": float(intent["entry_px"]),
        "price_type": "LIMIT",
        "price_space": "raw",
        "lots": int(intent["lots"]),
        "symbol_continuous": intent["symbol_continuous"],
        "signal_id": f"5M:{intent['symbol_continuous']}:{intent['signal']['dt']}",
        "pool_id": intent.get("pool_id"),
    }

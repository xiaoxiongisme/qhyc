# -*- coding: utf-8 -*-
"""5m 模拟盘离场执行链路（CL-20261124-06，P3 闭环）。

补 two missing rings of P3 (CL-20261122-01):
  1. 开仓落单成功后，按 5M-EXIT-CALIBER 口径写一份离场计划到 ``five_min_exit_plan``；
  2. 盘中作业轮询 OPEN 计划 → exit_guard 决策 → 下 CLOSE 单（强制 SIM）→ 回写动作/关计划。

口径纪律（5M-EXIT-CALIBER 守卫钉死，勿引入 V3.4 账户级口径）
----------------------------------------------------------
* 1R = 3ATR（止损距离）；止盈 = 1.5R = 4.5ATR（CL-20261128-01 用户拍板，
  与全组合五道检验唯一幸存结构 S2 的 SL3/TP4.5 对齐）；tp1 禁用；
* 触发二选一：触 init_stop（HARD_STOP）或触 tp_px（TP），**全手数平仓**，不分批、
  不做时间止损/吊灯——那是 V3.4 exit_guard 的默认口径，与本策略研究口径不同，
  混用会污染单一真源。本模块只借 :func:`exit_guard.evaluate` 的三段判定代码，
  但喂给它的 plan dict 把 tp1/time_stop/trail 全部置空，只保留 HARD_STOP 与 TP2。

安全（与开仓链路对称）
--------------------
* 下平仓单强制走 ``/execution/sim/orders``（channel=SIM + broker=sim 双校验）；
* 作业受 ``five_min_exit_scan_enabled`` 开关 + 交易时段门 + broker==sim 门禁；
* 池级在场校验：只平本池当前持仓合约（PoolPositionGuard.check_close）；
* 一信号一计划（signal_id UNIQUE），一计划最多一成功 CLOSE（幂等 + status 状态机）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.logging import logger


def build_exit_plan(
    *,
    signal_id: str,
    open_order_id: int | None,
    symbol_continuous: str,
    real_symbol: str,
    exchange: str,
    direction: str,
    lots: int,
    entry_px: float,
    init_stop: float,
    r_unit: float,
    tp_r: float | None = 1.5,
    account: str = "SIM",
    channel: str = "SIM",
    pool_id: str | None = None,
    exit_mode: str = "fixed",
    trail_atr: float | None = None,
    be_atr: float | None = None,
    atr: float | None = None,
    max_bars: int | None = None,
    entry_bar_ts: datetime | None = None,
) -> dict[str, Any]:
    """按 5M-EXIT-CALIBER 构造一份离场计划（纯计算，不落库）。

    ``init_stop`` / ``r_unit`` 来自开仓意图的 exit_plan payload（1R=3ATR）；
    ``tp_r`` 固定 1.5（CL-20261128-01，tp1 禁用）。fail-loud：任何口径非法直接抛错。
    """
    d = str(direction or "").upper()
    if d not in ("LONG", "SHORT"):
        raise ValueError(f"[fail-loud] direction 必须 LONG/SHORT，收到 {direction!r}")
    if int(lots) <= 0:
        raise ValueError(f"[fail-loud] lots 必须为正，收到 {lots!r}")
    if max_bars is not None and int(max_bars) <= 0:
        raise ValueError(f"[fail-loud] max_bars 必须为正，收到 {max_bars!r}")
    if float(entry_px) <= 0 or float(init_stop) <= 0 or float(r_unit) <= 0:
        raise ValueError("[fail-loud] entry_px/init_stop/r_unit 必须为正")
    # 自洽校验：init_stop 必须与 entry 相距正好 1R（否则 R 口径被污染）
    if abs(abs(float(entry_px) - float(init_stop)) - float(r_unit)) > max(1e-4, r_unit * 1e-4):
        raise ValueError(
            f"[fail-loud] |entry-init_stop|={abs(float(entry_px)-float(init_stop)):.4f} "
            f"≠ r_unit={float(r_unit):.4f}，5m 1R 口径不一致")
    sign = 1.0 if d == "LONG" else -1.0
    if exit_mode == "evx":
        # CL-20261129-02 · EVX：无止盈，吊灯/保本由盘中动态维护。
        if trail_atr is None or trail_atr <= 0 or be_atr is None or be_atr < 0:
            raise ValueError(f"[fail-loud] EVX 需 trail_atr>0, be_atr>=0，收到 {trail_atr}/{be_atr}")
        if atr is None or float(atr) <= 0:
            raise ValueError("[fail-loud] EVX 需 atr>0 以计算吊灯距离")
        tp_px = None
    else:
        if abs(float(tp_r) - 1.5) > 1e-9:
            raise ValueError(f"[fail-loud] fixed 模式止盈口径固定 1.5R，收到 {tp_r!r}")
        tp_px = round(float(entry_px) + sign * 1.5 * float(r_unit), 6)
    return {
        "signal_id": str(signal_id),
        "open_order_id": open_order_id,
        "symbol_continuous": str(symbol_continuous),
        "real_symbol": str(real_symbol),
        "exchange": str(exchange),
        "direction": d,
        "lots": int(lots),
        "entry_px": float(entry_px),
        "init_stop": float(init_stop),
        "r_unit": float(r_unit),
        "tp_px": tp_px,
        "account": str(account),
        "channel": str(channel),
        "pool_id": pool_id,
        "status": "OPEN",
        "exit_mode": exit_mode,
        "trail_atr": float(trail_atr) if trail_atr is not None else None,
        "be_atr": float(be_atr) if be_atr is not None else None,
        "atr": float(atr) if atr is not None else None,
        "max_bars": int(max_bars) if max_bars is not None else None,
        "entry_bar_ts": entry_bar_ts,
        "bars_held": 0,
        "lots_open": int(lots),
        "exit_attempts": 0,
        "exit_filled_lots": 0,
        "close_order_filled_lots": 0,
        "exit_avg_px": None,
        "last_exit_state": None,
        # 动态字段（EVX 盘中更新）
        "peak_px": float(entry_px),
        "be_done": False,
        "cur_stop": float(init_stop),
    }


def to_guard_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """把 5m fixed 计划映射成 exit_guard.evaluate 能消费的 plan dict。

    关键：把 tp1 / time_stop / trail 全部置空，只留 HARD_STOP 与 1.5R TP2，
    使 evaluate 的返回严格是「二选一、全手数」两条路径之一。
    EVX 模式不走此映射（由 decide_evx 独立判定）。
    """
    if plan.get("exit_mode") == "evx":
        raise ValueError("[fail-loud] EVX 计划不得走 to_guard_plan")
    return {
        "direction": plan["direction"],
        "entry_px": float(plan["entry_px"]),
        "init_stop": float(plan["init_stop"]),
        "r_unit": float(plan["r_unit"]),
        "lots_open": int(plan.get("lots_open") or plan["lots"]),
        "tp1_px": None,
        "tp1_lots": None,
        "tp2_px": float(plan["tp_px"]),
        "tp2_lots": int(plan["lots"]),
        "rest_lots": 0,
        "time_stop_at": None,
        "trail_stop": None,
        "degraded": False,
    }


def update_evx_stop(plan: dict[str, Any], *, last_price: float) -> dict[str, Any]:
    """CL-20261129-02 · EVX 盘中更新：按最新收盘推进峰值/保本/吊灯止损。

    纯函数，返回新的可变字段 dict（peak_px/be_done/cur_stop），供调用方落库。
    与 run_replay 的 EVX 分支逐字同源：收盘价判峰、浮盈≥be_atr 保本、
    吊灯=峰值∓trail_atr×ATR，取 init_stop 与吊灯中更优者。
    """
    if plan.get("exit_mode") != "evx":
        raise ValueError("[fail-loud] update_evx_stop 仅用于 EVX 计划")
    d = str(plan["direction"]).upper()
    entry = float(plan["entry_px"])
    init = float(plan["init_stop"])
    a = float(plan["atr"])
    trail_atr = float(plan["trail_atr"])
    be_atr = float(plan["be_atr"])
    px = float(last_price)
    peak = float(plan.get("peak_px", entry))
    be_done = bool(plan.get("be_done", False))
    favourable = (px - entry) if d == "LONG" else (entry - px)
    if favourable >= be_atr * a:
        be_done = True
    peak = max(peak, px) if d == "LONG" else min(peak, px)
    trail = (peak - trail_atr * a) if d == "LONG" else (peak + trail_atr * a)
    stop = max(init, trail) if d == "LONG" else min(init, trail)
    if be_done:
        stop = max(stop, entry) if d == "LONG" else min(stop, entry)
    return {"peak_px": peak, "be_done": be_done, "cur_stop": stop}


def decide_evx(plan: dict[str, Any], *, last_price: float,
               bars_held: int | None = None) -> str | None:
    """EVX 触发判定：TRAIL 优先，其次按完整 5m 桶数触发 TIME。"""
    if plan.get("exit_mode") != "evx":
        raise ValueError("[fail-loud] decide_evx 仅用于 EVX 计划")
    stop = float(plan.get("cur_stop", plan["init_stop"]))
    d = str(plan["direction"]).upper()
    px = float(last_price)
    hit = (px <= stop) if d == "LONG" else (px >= stop)
    if hit:
        return "TRAIL"
    cap = plan.get("max_bars")
    if cap is not None and bars_held is not None and int(bars_held) >= int(cap):
        return "TIME"
    return None


def decide(plan: dict[str, Any], *, last_price: float, mult: float = 1.0,
           now: datetime | None = None, bars_held: int | None = None) -> str | None:
    """返回应触发的离场类型。

    * EVX 模式：先 update_evx_stop（调用方负责落库）后用 decide_evx，返回 TRAIL/None；
    * fixed 模式：exit_guard.evaluate，返回 HARD_STOP / TP / None。
    """
    if plan.get("exit_mode") == "evx":
        return decide_evx(plan, last_price=last_price, bars_held=bars_held)
    from app.execution.exit_guard import evaluate

    sigs = evaluate(
        to_guard_plan(plan), last_price=float(last_price), mult=float(mult), now=now)
    kinds = {s.kind for s in sigs}
    if "HARD_STOP" in kinds:
        return "HARD_STOP"
    if "TP2" in kinds:
        return "TP"
    return None


UPSERT_PLAN = text("""
INSERT INTO five_min_exit_plan
    (signal_id, open_order_id, symbol_continuous, real_symbol, exchange, direction,
     lots, entry_px, init_stop, r_unit, tp_px, account, channel, pool_id, status,
     exit_mode, trail_atr, be_atr, atr, peak_px, be_done, cur_stop,
     max_bars, entry_bar_ts, bars_held, lots_open, exit_attempts, exit_filled_lots,
     exit_avg_px, last_exit_state)
VALUES
    (:signal_id, :open_order_id, :symbol_continuous, :real_symbol, :exchange, :direction,
     :lots, :entry_px, :init_stop, :r_unit, :tp_px, :account, :channel, :pool_id, 'OPEN',
     :exit_mode, :trail_atr, :be_atr, :atr, :peak_px, :be_done, :cur_stop,
     :max_bars, :entry_bar_ts, 0, :lots, 0, 0, NULL, NULL)
ON CONFLICT (signal_id) DO UPDATE SET
    open_order_id = EXCLUDED.open_order_id,
    symbol_continuous = EXCLUDED.symbol_continuous,
    real_symbol = EXCLUDED.real_symbol,
    exchange = EXCLUDED.exchange,
    direction = EXCLUDED.direction,
    lots = EXCLUDED.lots,
    -- 开仓累计成交增长时同步重算剩余手数；已离场部分不能被后续开仓回报抹掉。
    lots_open = EXCLUDED.lots - five_min_exit_plan.exit_filled_lots,
    entry_px = EXCLUDED.entry_px,
    init_stop = EXCLUDED.init_stop,
    r_unit = EXCLUDED.r_unit,
    tp_px = EXCLUDED.tp_px,
    account = EXCLUDED.account,
    channel = EXCLUDED.channel,
    pool_id = EXCLUDED.pool_id,
    exit_mode = EXCLUDED.exit_mode,
    trail_atr = EXCLUDED.trail_atr,
    be_atr = EXCLUDED.be_atr,
    atr = EXCLUDED.atr,
    max_bars = EXCLUDED.max_bars,
    entry_bar_ts = COALESCE(five_min_exit_plan.entry_bar_ts, EXCLUDED.entry_bar_ts),
    -- 同一成交基准重复回放不得重置已推进的 EVX 状态；仅成交价/止损距变化时重建。
    peak_px = CASE
        WHEN abs(five_min_exit_plan.entry_px - EXCLUDED.entry_px) <= 0.000001
         AND abs(five_min_exit_plan.init_stop - EXCLUDED.init_stop) <= 0.000001
        THEN five_min_exit_plan.peak_px ELSE EXCLUDED.peak_px END,
    be_done = CASE
        WHEN abs(five_min_exit_plan.entry_px - EXCLUDED.entry_px) <= 0.000001
         AND abs(five_min_exit_plan.init_stop - EXCLUDED.init_stop) <= 0.000001
        THEN five_min_exit_plan.be_done ELSE EXCLUDED.be_done END,
    cur_stop = CASE
        WHEN abs(five_min_exit_plan.entry_px - EXCLUDED.entry_px) <= 0.000001
         AND abs(five_min_exit_plan.init_stop - EXCLUDED.init_stop) <= 0.000001
        THEN five_min_exit_plan.cur_stop ELSE EXCLUDED.cur_stop END,
    updated_at = now()
WHERE five_min_exit_plan.status = 'OPEN'
  AND EXCLUDED.lots > five_min_exit_plan.exit_filled_lots
RETURNING id
""")


def persist_plan(session: Session, plan: dict[str, Any]) -> int | None:
    """落计划；同 signal_id 的 OPEN 计划按最新成交更新，CLOSED 计划不重开。"""
    row = session.execute(UPSERT_PLAN, {
        "signal_id": plan["signal_id"], "open_order_id": plan.get("open_order_id"),
        "symbol_continuous": plan["symbol_continuous"], "real_symbol": plan["real_symbol"],
        "exchange": plan["exchange"], "direction": plan["direction"],
        "lots": plan["lots"], "entry_px": plan["entry_px"],
        "init_stop": plan["init_stop"], "r_unit": plan["r_unit"],
        "tp_px": plan.get("tp_px"), "account": plan["account"], "channel": plan["channel"],
        "pool_id": plan.get("pool_id"),
        "exit_mode": plan.get("exit_mode", "fixed"),
        "trail_atr": plan.get("trail_atr"), "be_atr": plan.get("be_atr"),
        "atr": plan.get("atr"), "peak_px": plan.get("peak_px"),
        "be_done": bool(plan.get("be_done", False)),
        "cur_stop": plan.get("cur_stop", plan["init_stop"]),
        "max_bars": plan.get("max_bars"),
        "entry_bar_ts": plan.get("entry_bar_ts"),
    }).first()
    return int(row[0]) if row else None


UPDATE_EVX_STOP = text("""
UPDATE five_min_exit_plan
SET peak_px = :peak, be_done = :be, cur_stop = :stop, updated_at = now()
WHERE id = :i AND status = 'OPEN' AND exit_mode = 'evx'
""")


def persist_evx_stop(session: Session, plan_id: int, fields: dict[str, Any]) -> None:
    """EVX 盘中把动态止损字段落库（仅 OPEN 的 evx 计划）。"""
    session.execute(UPDATE_EVX_STOP, {
        "peak": fields["peak_px"], "be": bool(fields["be_done"]),
        "stop": fields["cur_stop"], "i": plan_id,
    })


def open_plans(session: Session) -> list[dict[str, Any]]:
    rows = session.execute(text(
        "SELECT * FROM five_min_exit_plan WHERE status IN ('OPEN','EXIT_PENDING') ORDER BY id"
    )).mappings().all()
    return [dict(r) for r in rows]


def count_open_plans(session: Session, pool_id: str | None = None) -> int:
    """CL-20261129-09 · 当前在场计划数（按池统计），供全池并发上限使用。

    以 ``five_min_exit_plan.status='OPEN'`` 为在场真源：入场作业「先下单再落计划」，
    计划关闭与平仓单同一事务提交，故它与订单账本同源且不会漏计。
    """
    if pool_id:
        n = session.execute(text(
            "SELECT count(*) FROM five_min_exit_plan "
            "WHERE status IN ('OPEN','EXIT_PENDING') AND pool_id=:p"), {"p": pool_id}).scalar()
    else:
        n = session.execute(text(
            "SELECT count(*) FROM five_min_exit_plan WHERE status IN ('OPEN','EXIT_PENDING')"
        )).scalar()
    return int(n or 0)


def record_action(session: Session, plan_id: int, kind: str, lots: int,
                  price_ref: float, order_id: int | None, state: str,
                  note: str = "") -> None:
    session.execute(text(
        "INSERT INTO five_min_exit_action "
        "(plan_id, kind, lots, price_ref, order_id, state, note) "
        "VALUES (:p, :k, :l, :px, :oid, :st, :note)"),
        {"p": plan_id, "k": kind, "l": int(lots), "px": round(float(price_ref), 6),
         "oid": order_id, "st": str(state), "note": note})


def persist_eval(session: Session, plan_id: int, *, bars_held: int,
                 bar_ts: datetime) -> None:
    """同一完整桶只推进一次 TIME 计数；缺桶不提前计时。"""
    session.execute(text(
        "UPDATE five_min_exit_plan SET bars_held=:n, last_eval_bar_ts=:ts, updated_at=now() "
        "WHERE id=:i AND status='OPEN' "
        "AND (last_eval_bar_ts IS NULL OR last_eval_bar_ts < :ts)"),
        {"i": plan_id, "n": int(bars_held), "ts": bar_ts})


def mark_exit_pending(session: Session, plan_id: int, *, order_id: int | None,
                      attempt: int, state: str) -> None:
    session.execute(text(
        "UPDATE five_min_exit_plan SET status='EXIT_PENDING', close_order_id=:oid, "
        "exit_attempts=:a, close_order_filled_lots=0, last_exit_state=:st, updated_at=now() "
        "WHERE id=:i AND status='OPEN'"),
        {"i": plan_id, "oid": order_id, "a": int(attempt), "st": state})


def apply_close_order_state(session: Session, plan: dict[str, Any], *, order_id: int,
                            kind: str) -> dict[str, Any]:
    """按 CLOSE 订单最新累计成交快照推进计划；ACK 本身绝不关计划。"""
    from app.execution import persistence

    order = persistence.get_order(order_id, session=session)
    if order is None:
        raise ValueError(f"[fail-loud] CLOSE 订单不存在 id={order_id}")
    summary = persistence.get_fill_summary(order_id, session=session)
    filled = int(summary["filled_lots"])
    remaining = int(plan.get("lots_open") or plan["lots"])
    same_order = int(plan.get("close_order_id") or 0) == int(order_id)
    already = int(plan.get("close_order_filled_lots") or 0) if same_order else 0
    if filled < already:
        raise ValueError(
            f"[fail-loud] CLOSE 累计成交回退：上次 {already}，本次 {filled} plan={plan['id']}")
    # 同一订单的累计快照只应用增量；重复轮询不得再次扣减 lots_open。
    delta = filled - already
    if delta > remaining:
        raise ValueError(
            f"[fail-loud] CLOSE 新增成交 {delta} 超过剩余 {remaining} plan={plan['id']}")
    remain = remaining - delta
    base = {
        "close_order_id": order_id, "exit_attempts": int(plan.get("exit_attempts") or 0),
        "close_order_filled_lots": filled,
        "exit_filled_lots": int(plan.get("exit_filled_lots") or 0) + delta,
        "exit_avg_px": summary["avg_fill_price"], "last_exit_state": order["status"],
        "updated_at": "now()",
    }
    if remain == 0:
        session.execute(text(
            "UPDATE five_min_exit_plan SET status='CLOSED', close_kind=:k, lots_open=0, "
            "close_order_id=:close_order_id, exit_attempts=:exit_attempts, "
            "close_order_filled_lots=:close_order_filled_lots, "
            "exit_filled_lots=:exit_filled_lots, exit_avg_px=:exit_avg_px, "
            "last_exit_state=:last_exit_state, closed_at=now(), updated_at=now() "
            "WHERE id=:i AND status IN ('OPEN','EXIT_PENDING')"),
            {"i": plan["id"], "k": kind, **base})
        return {"state": "CLOSED", "filled_lots": filled,
                "new_filled_lots": delta, "avg_px": summary["avg_fill_price"], "remaining_lots": 0}
    if remain > 0 and order["status"] in ("FILLED", "CLOSED"):
        raise ValueError(
            f"[fail-loud] 终态 {order['status']} 成交未覆盖剩余手数 {remain} plan={plan['id']}，等待对账")
    # 部分成交且订单仍未终态：保持 EXIT_PENDING，等同一订单剩余成交，绝不并发重下。
    if order["status"] not in ("REJECTED", "CANCELED"):
        session.execute(text(
            "UPDATE five_min_exit_plan SET status='EXIT_PENDING', lots_open=:remain, "
            "close_order_id=:close_order_id, exit_attempts=:exit_attempts, "
            "close_order_filled_lots=:close_order_filled_lots, "
            "exit_filled_lots=:exit_filled_lots, exit_avg_px=:exit_avg_px, "
            "last_exit_state=:last_exit_state, updated_at=now() "
            "WHERE id=:i AND status IN ('OPEN','EXIT_PENDING')"),
            {"i": plan["id"], "remain": remain, **base})
        return {"state": "EXIT_PENDING", "filled_lots": filled,
                "new_filled_lots": delta, "avg_px": summary["avg_fill_price"], "remaining_lots": remain}
    if remain > 0:
        session.execute(text(
            "UPDATE five_min_exit_plan SET status='OPEN', lots_open=:remain, "
            "close_order_id=:close_order_id, exit_attempts=:exit_attempts, "
            "close_order_filled_lots=:close_order_filled_lots, "
            "exit_filled_lots=:exit_filled_lots, exit_avg_px=:exit_avg_px, "
            "last_exit_state=:last_exit_state, updated_at=now() "
            "WHERE id=:i AND status IN ('OPEN','EXIT_PENDING')"),
            {"i": plan["id"], "remain": remain, **base})
        return {"state": "OPEN", "filled_lots": filled,
                "new_filled_lots": delta, "avg_px": summary["avg_fill_price"], "remaining_lots": remain}
    raise ValueError(f"[fail-loud] FILLED 订单未覆盖剩余手数 plan={plan['id']}")


def close_plan(session: Session, plan_id: int, kind: str, close_order_id: int | None,
               ) -> None:
    """仅用于已确认无成交的人工取消/旧测试兼容；正常离场必须走成交状态机。"""
    session.execute(text(
        "UPDATE five_min_exit_plan SET status='CLOSED', close_order_id=:oid, "
        "close_kind=:k, lots_open=0, closed_at=now(), updated_at=now() "
        "WHERE id=:i AND status IN ('OPEN','EXIT_PENDING')"),
        {"i": plan_id, "k": kind, "oid": close_order_id})


__all__ = [
    "build_exit_plan", "to_guard_plan", "decide", "persist_plan",
    "open_plans", "record_action", "close_plan",
]

# -*- coding: utf-8 -*-
"""执行层 REST 端点。

P0-1（反解）：`POST /execution/reverse` —— 信号 → 真实合约订单建议（**不直接下单**）。
P0-2 Sprint1（通道，DDL 030）：`/orders` `/positions` `/health` —— 订单落库/下发、持仓、通道健康。

鉴权沿用全局 _auth（见 app/api/__init__.py）。

⚠ **实盘门禁**：会**写库/下单**的端点受 `EXECUTION_ENABLED` 开关约束——关闭时返回 503
并明确说明，**不静默接受**（"开关看似生效实则照跑"是本项目重点缺陷类型）。
只读端点（health/positions/orders 列表）不受门禁，便于观测。
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import fastapi_db_dep, session_scope
from app.core.logging import logger
from app.execution import resolve_signal_to_order
from app.execution.schemas import ExecutionOrder, ReverseRequest

router = APIRouter()


def _require_enabled() -> None:
    """实盘门禁：EXECUTION_ENABLED != 1 → 503（fail-loud，不静默下单）。"""
    if not get_settings().execution.enabled:
        raise HTTPException(
            503,
            "EXECUTION_ENABLED != 1，实盘通道关闭中，拒绝写单/下单。"
            "（仿真验证请显式设置 EXECUTION_BROKER=sim 并开启 EXECUTION_ENABLED）",
        )


def _preopen_gate_block(account: str, action: str) -> dict | None:
    """盘前门下单拦截（CL-20261203-05）。

    只在 ``preopen_gate_block_enabled`` 开关打开时生效；仅拦**开新仓**（OPEN/加仓），
    平仓/减仓（CLOSE*）永远放行（「只减不增」）。

    返回 ``None`` 表示放行；否则返回 dict（含 state/reason）供调用方直接返回。
    """
    if not (action or "").upper().startswith("OPEN"):
        return None
    from app.core.feature_switch import is_enabled
    if not is_enabled("preopen_gate_block_enabled", default=False):
        return None
    from app.risk import preopen_gate as pg
    try:
        with session_scope() as s:
            verdict = pg.read_today_verdict(s, account=account)
    except Exception as exc:  # noqa: BLE001 —— 盘前门读取失败不应把下单打崩，但须可观测
        logger.exception(f"[execution] 盘前门 verdict 读取失败，拒绝开新仓：{exc}")
        return {
            "order_id": None,
            "state": "PREOPEN_GATE_BLOCKED",
            "reason": "盘前门 verdict 读取失败，拒绝开新仓（fail-closed）",
        }
    if verdict is None:
        return {
            "order_id": None,
            "state": "PREOPEN_GATE_BLOCKED",
            "reason": "盘前门作业尚未产出当日 verdict，拒绝开新仓（fail-closed）",
        }
    if verdict in ("RED", "UNKNOWN", "YELLOW"):
        label = {"RED": "禁止开新仓", "UNKNOWN": "数据缺失不可信",
                 "YELLOW": "只减不增"}.get(verdict, verdict)
        return {
            "order_id": None,
            "state": "PREOPEN_GATE_BLOCKED",
            "verdict": verdict,
            "reason": f"盘前门判定 {verdict}（{label}），拒绝开新仓",
        }
    return None


@router.post("/reverse", response_model=ExecutionOrder, tags=["execution"])
def reverse(req: ReverseRequest, db: Session = Depends(fastapi_db_dep)) -> ExecutionOrder:
    """信号(连续888/复权) → 真实合约订单建议。

    返回 ExecutionOrder；blocking_reasons 非空表示该单禁止下发（详见 PRD §3.4）。
    """
    return resolve_signal_to_order(db, req)


# --------------------------------------------------------------------------
# P0-2 Sprint1：通道（DDL 030）
# --------------------------------------------------------------------------
class SubmitOrderReq(BaseModel):
    """落单并（可选）下发。idempotency_key 缺省由 signal/real/action/日期推导。"""

    real_symbol: str = Field(..., examples=["RB2701"])
    exchange: str = Field(..., examples=["SHFE"])
    action: str = Field(..., pattern="^(OPEN|CLOSE|CLOSE_TODAY|CLOSE_YEST)$")
    direction: str = Field(..., pattern="^(BUY|SELL)$")
    price: float = Field(..., gt=0)
    lots: int = Field(..., gt=0)
    # CL-20261121-05 / 5M-P0B：默认 LIMIT 保持既有行为逐位不变；
    # MARKET 仅在网关显式支持时才可生效（ctp_gateway 对未知类型 fail-loud）。
    price_type: str = Field("LIMIT", pattern="^(LIMIT|MARKET)$")
    pool_id: Optional[str] = Field(
        None, description="5M-P0C 池级单持仓归属；不传则完全不启用池级闸")
    symbol_continuous: Optional[str] = None
    signal_id: Optional[str] = None
    multiplier: Optional[float] = None
    price_space: str = Field("raw", pattern="^(raw|adj)$")
    account: Optional[str] = None
    channel: Optional[str] = None
    dry_run: bool = Field(False, description="仅落库不下发（默认 False）")
    # CL-20261205-05：仅 sim broker 消费的成交假设；真实网关忽略。
    sim_slip_ticks: float = Field(0.0, ge=0, description="SIM MARKET 单不利滑点 tick 数")
    sim_tick_size: Optional[float] = Field(None, gt=0, description="SIM 滑点计算使用的合约 tick")
    sim_fee_per_side: float = Field(0.0, ge=0, description="SIM 单边估算手续费（元/手）")


def build_order_dict(req: SubmitOrderReq, account: str | None,
                     channel: str | None, key: str) -> dict[str, Any]:
    """请求 → 落库字典（纯函数，便于离线断言字段贯穿，无需 DB）。"""
    return {
        "signal_id": req.signal_id or f"MANUAL:{req.real_symbol}",
        "symbol_continuous": req.symbol_continuous or f"{req.real_symbol[:-4]}888",
        "real_symbol": req.real_symbol,
        "exchange": req.exchange,
        "action": req.action,
        "direction": req.direction,
        "price": req.price,
        "price_type": req.price_type,
        "pool_id": req.pool_id,
        "price_space": req.price_space,
        "lots": req.lots,
        "multiplier": req.multiplier,
        "notional": (req.price * req.lots * req.multiplier) if req.multiplier else None,
        "sim_slip_ticks": req.sim_slip_ticks,
        "sim_tick_size": req.sim_tick_size,
        "sim_fee_per_side": req.sim_fee_per_side,
        "channel": channel,
        "account": account,
        "idempotency_key": key,
    }


@router.post("/orders", tags=["execution"])
def submit_order(req: SubmitOrderReq) -> dict:
    """落订单（幂等）并可选下发到网关。

    幂等：同 idempotency_key 重复调用返回**同一 order id**，绝不产生第二单。

    ★ 2026-11-06 新增**第二道幂等闸**（跨天场景）
      ----------------------------------------------------
      幂等键含**交易日**（`{signal_id}:{real_symbol}:{action}:{yyyymmdd}`），
      故同一 signal_id **跨天**不再幂等 —— 而"同一个信号"跨天仍只应有一单
      （例：止损单 signal_id 由品种+价格生成，同价跨天会再次平仓）。
      现：调用方**显式**给了 ``signal_id`` 时，下单前按
      ``(account, real_symbol, signal_id)`` 查一次**未终态**订单；命中即
      **拒新单**并返回既有单（只查不改，绝不改动既有订单）。

      ⚠ 仅对**显式** signal_id 生效：缺省 signal_id 是自动生成的
        ``MANUAL:{real_symbol}``，那不是"调用方声明的同一个信号"，
        若也拦跨天，运维第二天想再下一单会被误拒。
    """
    from datetime import date

    from app.execution import execution_runtime, persistence

    _require_enabled()
    cfg = get_settings().execution
    account = req.account if req.account is not None else cfg.account
    channel = req.channel or cfg.channel
    # CL-20261203-05：盘前门下单拦截（仅 OPEN，开关默认关闭，读不到 verdict 即 fail-closed）
    block = _preopen_gate_block(account, req.action)
    if block is not None:
        return block
    key = persistence.build_idempotency_key(
        req.signal_id or f"MANUAL:{req.real_symbol}", req.real_symbol, req.action, date.today())
    if req.signal_id:
        dup = persistence.find_order_by_signal(
            account, req.real_symbol, req.signal_id, only_unsettled=True)
        if dup is not None:
            return {
                "order_id": dup["id"],
                "idempotency_key": dup["idempotency_key"],
                "state": "DUPLICATE_BLOCKED",
                "reason": (
                    f"同 (account={account}, real_symbol={req.real_symbol}, "
                    f"signal_id={req.signal_id}) 已有未终态订单 id={dup['id']} "
                    f"status={dup['status']}（幂等键含交易日，跨天不再幂等）"
                    f"→ 本次**未落新单**（既有订单未被修改）"),
            }
    # CL-20261121-06 / 5M-P0C 第 0 道闸：池级单持仓。仅在显式声明 pool_id
    # 且开关打开时生效；默认关闭/不传 pool_id 时本节完全不触碰现有路径。
    if req.pool_id:
        from app.strategies.five_min.pool_position import PoolPositionGuard

        guard = PoolPositionGuard()
        if req.action.startswith("OPEN"):
            allowed, reason = guard.check_open(req.pool_id, req.real_symbol, req.signal_id)
        else:
            allowed, reason = guard.check_close(req.pool_id, req.real_symbol)
        if not allowed:
            return {
                "order_id": None,
                "state": "POOL_POSITION_BLOCKED",
                "pool_id": req.pool_id,
                "reason": reason,
            }
    order = build_order_dict(req, account, channel, key)
    order_id = persistence.save_order(order)
    if req.dry_run:
        return {"order_id": order_id, "state": "DRY_RUN", "idempotency_key": key}
    res = execution_runtime.submit_order(order_id)
    return {"order_id": order_id, "idempotency_key": key, **res}


@router.post("/sim/orders", tags=["execution"])
def submit_sim_order(req: SubmitOrderReq) -> dict:
    """5m 模拟盘专用下单端点（CL-20261123-02）。

    与 :func:`submit_order` 的唯一区别是**门禁口径**，不是下单逻辑：

    * 不查 ``EXECUTION_ENABLED`` —— 本端点永不触达真实资金；
    * **强制** ``channel=SIM``、``broker=sim``，任一不满足即 503 fail-loud，
      绝不因配置漂移把模拟盘订单送到 CTP/QMT；
    * 其余落库/幂等/网关下发全部复用 :func:`build_order_dict`、
      :mod:`persistence`、:mod:`execution_runtime`，行为与实盘端点逐位一致。

    ⚠ 调用方只应是 5m 模拟扫描作业；人工调用请先确认 ``EXECUTION_BROKER=sim``。
    """
    from datetime import date

    from app.execution import execution_runtime, persistence

    cfg = get_settings().execution
    if str(cfg.broker).lower() != "sim":
        raise HTTPException(
            503,
            f"EXECUTION_BROKER={cfg.broker!r} 非 sim → 拒绝模拟盘下单"
            "（防止配置漂移把 sim 订单送到真实柜台）")
    # 强制 SIM：忽略请求里任何 channel，杜绝调用方误传 REAL/CTP
    channel = "SIM"
    account = req.account or cfg.account or "SIM"
    key = persistence.build_idempotency_key(
        req.signal_id or f"SIM:{req.real_symbol}", req.real_symbol, req.action, date.today())
    if req.signal_id:
        dup = persistence.find_order_by_signal(
            account, req.real_symbol, req.signal_id, only_unsettled=True)
        if dup is not None:
            return {"order_id": dup["id"], "idempotency_key": dup["idempotency_key"],
                    "state": "DUPLICATE_BLOCKED", "channel": channel}
    order = build_order_dict(req, account, channel, key)
    # CL-20261206-03：S2 同品种门与落单同事务，NEW 订单本身作为在途预留。
    # 不使用 PoolPositionGuard（其语义是整池最多一笔，与 S2 多品种并行冲突）。
    if req.pool_id == "5m-s2-sim" and req.action == "OPEN" and persistence.find_order_by_key(key) is None:
        from sqlalchemy import text
        from app.core.db import session_scope
        from app.strategies.five_min.exposure import check_open, variety_code

        variety = variety_code(req.symbol_continuous or req.real_symbol)
        with session_scope() as s:
            s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                      {"k": f"5m-s2-exposure:{variety}"})
            allowed, reason = check_open(
                s, pool_id=req.pool_id, account=account, channel=channel,
                variety=variety, real_symbol=req.real_symbol)
            if not allowed:
                return {"order_id": None, "state": "VARIETY_POSITION_BLOCKED",
                        "pool_id": req.pool_id, "reason": reason}
            order_id = persistence.save_order(order, session=s)
    else:
        order_id = persistence.save_order(order)
    if req.dry_run:
        return {"order_id": order_id, "state": "DRY_RUN", "idempotency_key": key,
                "channel": channel}
    res = execution_runtime.submit_order(order_id)
    return {"order_id": order_id, "idempotency_key": key, "channel": channel, **res}


@router.get("/orders/by-key", tags=["execution"])
def lookup_order_by_key(key: str) -> dict:
    """按**幂等键**查单（只读）。

    ★ 2026-11-06 接线：`persistence.find_order_by_key` 此前**无任何调用方**（死代码），
      "按幂等键查单"这个排查重复下单/丢单的刚需实际不可用。现开放为只读端点。
    """
    from app.execution import persistence

    row = persistence.find_order_by_key(key)
    return {"found": row is not None, "order": row}


@router.get("/orders/by-signal", tags=["execution"])
def lookup_order_by_signal(
    real_symbol: str,
    signal_id: str,
    account: Optional[str] = None,
    unsettled_only: bool = False,
) -> dict:
    """按 ``(account, real_symbol, signal_id)`` 查最近一笔订单（只读）。

    幂等键含交易日 → 跨天不再幂等；本端点给出**跨天**维度的查单能力。
    """
    from app.execution import persistence

    row = persistence.find_order_by_signal(
        account, real_symbol, signal_id, only_unsettled=unsettled_only)
    return {"found": row is not None, "order": row}


@router.get("/orders", tags=["execution"])
def list_orders(limit: int = 50, status: Optional[str] = None) -> dict:
    """列最近订单（只读，不受实盘门禁，便于观测）。"""
    from sqlalchemy import text

    with session_scope() as s:
        sql = "SELECT * FROM execution_order"
        params: dict = {}
        if status:
            sql += " WHERE status = :st"
            params["st"] = status
        sql += " ORDER BY id DESC LIMIT :n"
        params["n"] = max(1, min(int(limit), 500))
        rows = s.execute(text(sql), params).mappings().all()
    return {"count": len(rows), "orders": [dict(r) for r in rows]}


@router.get("/positions", tags=["execution"])
def list_positions(real_symbol: Optional[str] = None) -> dict:
    """列当日持仓快照（只读）。"""
    from sqlalchemy import text

    with session_scope() as s:
        sql = "SELECT * FROM execution_position WHERE snapshot_date = CURRENT_DATE"
        params: dict = {}
        if real_symbol:
            sql += " AND real_symbol = :sym"
            params["sym"] = real_symbol
        sql += " ORDER BY real_symbol"
        rows = s.execute(text(sql), params).mappings().all()
    return {"count": len(rows), "positions": [dict(r) for r in rows]}


@router.get("/health", tags=["execution"])
def execution_health() -> dict:
    """通道健康 + 当前网关模式（明确标注是否仿真，避免误认实盘）。"""
    from app.execution import monitor

    return monitor.health_snapshot()

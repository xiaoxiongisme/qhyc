# -*- coding: utf-8 -*-
"""CL-20261206-02 · 桥接成交应用服务。

把「订单行锁 + 状态迁移 + 累计成交快照 + 订单汇总 + 持仓增量」放进同一个事务。
execution_fill 是累计快照，持仓只应用本次相对上次已落库快照的增量；重复回报幂等。
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.db import session_scope
from app.execution import persistence, position_sync

_ALLOWED_REPORT_STATUSES = {"DRYRUN", "SENT", "PARTIAL", "FILLED", "REJECTED", "CANCELED", "ERROR"}
_FILL_STATUSES = {"PARTIAL", "FILLED"}


def _norm_channel(value: Any) -> str:
    return str(value or "").strip().upper()


def _same_scope(order: dict[str, Any], *, channel: str, account: str | None) -> bool:
    return (
        _norm_channel(order.get("channel")) == _norm_channel(channel)
        and order.get("account") == account
    )


def resolve_fee_source(fee: float | None, source: str) -> str:
    src = str(source or "unknown").lower()
    if src not in ("actual", "estimated", "unknown"):
        raise ValueError(f"[fail-loud] 非法 fee_source={source!r}")
    if fee is not None and src == "unknown":
        src = "actual"
    if src in ("actual", "estimated") and fee is None:
        raise ValueError(f"[fail-loud] fee_source={src} 必须同时提供 fee")
    if fee is not None and float(fee) < 0:
        raise ValueError("[fail-loud] fee 不能为负")
    return src


def apply_bridge_report(
    *,
    order_id: int,
    status: str,
    channel: str,
    account: str | None,
    broker_order_id: str | None = None,
    filled_lots: int = 0,
    avg_price: float = 0.0,
    fee: float | None = None,
    fee_source: str = "unknown",
    error: str | None = None,
) -> dict[str, Any]:
    """原子应用桥报；作用域不匹配、累计回退、状态/成交矛盾均拒绝且不写库。

    ``avg_price`` 是**本次增量均价**，``filled_lots`` 是累计成交手数；
    execution_fill 存的是按累计手数加权的累计均价快照。delta==0 的重复回报
    沿用已落库快照价，只按 actual>estimated>unknown 升级费用，不生成新快照。
    """
    st = str(status or "").upper()
    if st not in _ALLOWED_REPORT_STATUSES:
        raise ValueError(f"未知回报状态 {status!r}")
    cumulative = int(filled_lots or 0)
    px = float(avg_price or 0.0)
    if cumulative < 0 or px < 0:
        raise ValueError("filled_lots/avg_price 不能为负")
    if st in _FILL_STATUSES and (cumulative <= 0 or px <= 0):
        raise ValueError(f"{st} 回报必须提供正数 filled_lots 与 avg_price")
    if st == "REJECTED" and cumulative > 0:
        raise ValueError("REJECTED 回报不能同时声明成交")
    if st in ("SENT", "REJECTED") and cumulative > 0:
        raise ValueError(f"{st} 回报不能携带成交手数")
    src = resolve_fee_source(fee, fee_source)

    with session_scope() as s:
        order = persistence.get_order(order_id, session=s, lock=True)
        if order is None:
            raise LookupError(f"订单不存在 id={order_id}")
        if not _same_scope(order, channel=channel, account=account):
            raise persistence.ExecutionStateError(
                f"订单 {order_id} 不属于桥接作用域 channel={channel} account={account}"
            )
        if st == "DRYRUN":
            return {"ok": True, "order_id": order_id, "action": "logged_only",
                    "note": "dryRun 回报，未改动订单状态"}

        previous = persistence.get_fill_summary(order_id, session=s)
        previous_lots = int(previous["filled_lots"])
        if cumulative < previous_lots:
            raise persistence.ExecutionStateError(
                f"累计成交回退：上次 {previous_lots}，本次 {cumulative}"
            )
        if cumulative > int(order["lots"]):
            raise persistence.ExecutionStateError(
                f"累计成交 {cumulative} 超过订单手数 {order['lots']}"
            )
        if st == "FILLED" and cumulative != int(order["lots"]):
            raise persistence.ExecutionStateError(
                f"FILLED 必须累计成交全部 {order['lots']} 手，本次 {cumulative}"
            )
        if st == "PARTIAL" and cumulative >= int(order["lots"]):
            raise persistence.ExecutionStateError("全部成交应报 FILLED，不能报 PARTIAL")
        if order["status"] == "FILLED" and st != "FILLED":
            raise persistence.ExecutionStateError("FILLED 订单拒绝非 FILLED 的晚到回报")

        fill_id = None
        fill_ts = datetime.now(timezone.utc)
        delta = cumulative - previous_lots
        snapshot_px = px
        if cumulative > 0:
            # avg_price 是本次增量均价，filled_lots 是累计手数：累计快照价必须用
            # 上次累计成本与本次 delta 加权，不能把增量价当成累计均价。
            # delta==0 是重复回报，必须沿用已落库快照价——否则同一累计手数会因
            # 回报里不同的 avg_price 生成新的 fill 行，覆盖订单均价却不触发持仓同步，
            # 造成 execution_order.avg_fill_price 与 position.avg_open_price 分叉（CL-20261206-13）。
            if delta > 0 and previous_lots > 0 and previous["avg_fill_price"] is not None:
                snapshot_px = (
                    float(previous["avg_fill_price"]) * previous_lots + px * delta
                ) / cumulative
            elif delta == 0 and previous["avg_fill_price"] is not None:
                snapshot_px = float(previous["avg_fill_price"])
            bid = broker_order_id or order.get("broker_order_id") or "unknown"
            # 幂等键只含 broker 单号 + 累计手数，绝不含价格——价格是派生量，
            #  broker 重发带不同均价时应命中同一行，不产生第二个快照。
            fill_id = f"{bid}#{cumulative}"
            persistence.save_fill(
                order_id,
                broker_fill_id=fill_id,
                fill_ts=fill_ts,
                fill_price=Decimal(str(snapshot_px)),
                fill_lots=cumulative,
                fee=Decimal(str(fee)) if fee is not None else None,
                fee_source=src,
                session=s,
            )

        # NEW 直报成交在真实网关偶尔可见；同一事务内先补 SENT 再走合法迁移。
        if order["status"] == "NEW" and st in ("PARTIAL", "FILLED"):
            persistence.update_status(order_id, "SENT", broker_order_id=broker_order_id, session=s)
        persistence.update_status(
            order_id,
            st,
            broker_order_id=broker_order_id,
            error=error,
            session=s,
        )

        sync_result: dict[str, Any] = {
            "applied": False, "reason": "no_new_fill" if cumulative > 0 else "no_fill"}
        if delta > 0:
            # 不同订单可能同时影响同一合约；用事务级 advisory lock 串行化持仓读改写。
            lock_key = f"{order.get('channel')}:{order.get('account')}:{order.get('real_symbol')}"
            s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": lock_key})
            sync_result = position_sync.sync_from_fill(
                real_symbol=str(order.get("real_symbol") or ""),
                action=str(order.get("action") or ""),
                direction=str(order.get("direction") or ""),
                fill_lots=cumulative,
                # apply_fill 内部按「上次成本 × 上次手数 + 本次价 × delta」加权，
                # 必须传本次增量均价 px。传累计快照价会让同一笔成交被加权两次
                # （2@3112 + 2@3114 本应 3113，却得 3112.5），账实分叉（CL-20261206-13）。
                fill_price=px,
                channel=str(order.get("channel") or ""),
                account=order.get("account"),
                previous_filled_lots=previous_lots,
                snapshot_date=fill_ts.astimezone(ZoneInfo("Asia/Shanghai")).date(),
                session=s,
            ).as_dict()
            if (not sync_result["applied"]
                    and not sync_result["reason"].startswith("position_sync_disabled")):
                raise persistence.ExecutionStateError(
                    f"成交已受理但持仓同步被拒：{sync_result['reason']}")

        return {
            "ok": True,
            "order_id": order_id,
            "action": "updated",
            "status": st,
            "filled_lots": cumulative,
            "fill_delta": delta,
            "broker_fill_id": fill_id,
            "position_sync": sync_result,
        }

# -*- coding: utf-8 -*-
"""CL-20261206-03 · S2 同品种敞口门。

回测是单品种单持仓；生产用 ``pool + account + channel + variety`` 维度阻断第二笔，
不同品种仍可并行。整池最多一笔的 PoolPositionGuard 语义不同，保持关闭。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from sqlalchemy import text

_TERMINAL = {"FILLED", "CANCELED", "REJECTED", "ERROR"}


def variety_code(symbol: str) -> str:
    """连续码/真实合约 → 品种代码，如 RB888/RB2701 → RB。"""
    m = re.match(r"^([A-Za-z]+)", str(symbol or ""))
    if not m:
        raise ValueError(f"[fail-loud] 无法解析品种代码：{symbol!r}")
    return m.group(1).upper()


def rebuild_exposures(orders: Iterable[dict[str, Any]]) -> tuple[dict[str, int], set[str]]:
    """按时间回放订单账本，返回 (real_symbol净手数, 在途OPEN预留品种集合)。"""
    net: dict[str, int] = {}
    reserved: set[str] = set()
    for o in sorted(orders, key=lambda r: (r.get("created_at"), r.get("id") or 0)):
        status = str(o.get("status") or "").upper()
        action = str(o.get("action") or "").upper()
        sym = str(o.get("real_symbol") or "")
        if not sym:
            continue
        variety = variety_code(sym)
        if status in ("NEW", "SENT") and action == "OPEN":
            reserved.add(variety)
        if status not in ("FILLED", "PARTIAL"):
            continue
        lots = int(o.get("filled_lots") or 0)
        if lots <= 0:
            continue
        sign = 1 if str(o.get("direction") or "").upper() == "BUY" else -1
        net[sym] = net.get(sym, 0) + sign * lots
    return net, reserved


def check_open(
    session,
    *,
    pool_id: str,
    account: str | None,
    channel: str,
    variety: str,
    real_symbol: str | None = None,
) -> tuple[bool, str]:
    """S2 开仓前置门；同品种已有净仓或在途 OPEN 即阻断。"""
    rows = session.execute(text(
        """
        SELECT id, real_symbol, action, direction, status, filled_lots, created_at
          FROM execution_order
         WHERE pool_id=:pool
           AND channel=:channel
           AND account IS NOT DISTINCT FROM :account
         ORDER BY created_at, id
        """), {"pool": pool_id, "channel": channel, "account": account}).mappings().all()
    net, reserved = rebuild_exposures([dict(r) for r in rows])
    v = str(variety).upper()
    if v in reserved:
        return False, f"同品种 {v} 已有在途 OPEN 订单"
    exposed = [sym for sym, lots in net.items() if lots != 0 and variety_code(sym) == v]
    if real_symbol and net.get(real_symbol, 0) != 0:
        exposed.append(real_symbol)
    if exposed:
        return False, f"同品种 {v} 已有在场敞口：{','.join(sorted(set(exposed)))}"
    return True, ""


__all__ = ["variety_code", "rebuild_exposures", "check_open"]

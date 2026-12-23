# -*- coding: utf-8 -*-
"""实盘程序化交易适配层：意图 → 执行层订单契约（CL-20261223-05）。

复用现有执行链路而非另起炉灶：
* 真实合约反解仍走 ``app.execution.resolve_signal_to_order`` / ``/execution/reverse``
  （含交割月护栏 ``roll_policy.delivery_guard`` 与活跃性校验）；
* 落单仍走 ``/execution/orders``（受 ``EXECUTION_ENABLED``、盘前门、幂等、池级闸约束）；
* 本层只提供同形契约与**双开关 fail-loud 门禁**，不绕过任何一道现有护栏。
"""

from __future__ import annotations

from typing import Any

from app.strategies.flow.params import FlowParams
from app.strategies.flow.signal import FlowIntent


def assert_execution_allowed(params: FlowParams) -> None:
    """实盘下单前双硬门禁；任一不满足直接抛错（fail-loud，不静默降级）。"""
    if params.paper_only or not params.execution_enabled:
        raise RuntimeError(
            "[FLOW-EXEC-GATE] 策略参数未显式启用实盘（execution_enabled=False / paper_only=True）")
    if params.require_pre_entry_proof:
        raise RuntimeError(
            "[FLOW-EXEC-GATE] 事前信号关未证明，禁止实盘下单（require_pre_entry_proof=True）")
    try:
        from app.core.config import get_settings
        if not get_settings().execution.enabled:
            raise RuntimeError("[FLOW-EXEC-GATE] EXECUTION_ENABLED != 1，实盘通道关闭中")
    except ImportError as exc:  # pragma: no cover - 纯函数测试环境无 settings 时 fail-loud
        raise RuntimeError(f"[FLOW-EXEC-GATE] 无法读取 EXECUTION_ENABLED: {exc}") from exc


def to_execution_order_intent(
    intent: FlowIntent,
    real_symbol: str,
    exchange: str,
    *,
    params: FlowParams | None = None,
) -> dict[str, Any]:
    """产出与 ``five_min.runner.to_order_intent`` 同形的订单请求体。

    调用方仍须经 ``/execution/reverse`` 校验真实合约与交割月护栏；
    ``params`` 传入时先过双硬门禁，未传则仅做契约转换（供离线单测）。
    """
    if params is not None:
        assert_execution_allowed(params)
    if intent.status != "READY":
        raise ValueError(f"[fail-loud] 非 READY 意图不可下单：{intent.status} ({intent.reason})")
    if intent.lots <= 0:
        raise ValueError("[fail-loud] 手数未计算（lots=0），拒绝生成订单")
    return {
        "real_symbol": real_symbol,
        "exchange": exchange,
        "action": "OPEN",
        "direction": "BUY" if intent.side > 0 else "SELL",
        "price": float(intent.entry_px),
        "price_type": "LIMIT",
        "price_space": "raw",
        "lots": int(intent.lots),
        "symbol_continuous": intent.symbol_continuous,
        "signal_id": intent.signal_id,
        "pool_id": intent.pool_id,
    }

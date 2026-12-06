# -*- coding: utf-8 -*-
"""CL-20261206-02：桥接作用域隔离与累计成交幂等（DB 集成）。"""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.api.routers import execution_bridge
from app.execution import persistence, position_sync

pytestmark = pytest.mark.requires_db


def _order(sig: str, account: str, *, lots: int = 4) -> int:
    return persistence.save_order(dict(
        signal_id=sig, symbol_continuous="RB888", real_symbol="RB2701", exchange="SHFE",
        action="OPEN", direction="BUY", price=3112.0, price_space="raw", lots=lots,
        multiplier=10, notional=3112.0 * lots * 10, channel="CTP", account=account,
        idempotency_key=persistence.build_idempotency_key(sig, "RB2701", "OPEN", date.today()),
    ))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from types import SimpleNamespace
    import app.core.config as config_module
    sig = f"TEST-BRIDGE-{uuid.uuid4().hex[:8]}"
    cfg = SimpleNamespace(enabled=True, channel="CTP", account="TEST-BRIDGE-A")
    monkeypatch.setattr(config_module, "get_settings", lambda: SimpleNamespace(execution=cfg))
    yield sig
    from app.core.db import session_scope
    with session_scope() as s:
        ids = [r[0] for r in s.execute(text(
            "SELECT id FROM execution_order WHERE signal_id LIKE :p"), {"p": sig + "%"})]
        for oid in ids:
            s.execute(text("DELETE FROM execution_fill WHERE order_id=:id"), {"id": oid})
        s.execute(text("DELETE FROM execution_order WHERE signal_id LIKE :p"), {"p": sig + "%"})
        s.execute(text("DELETE FROM execution_position WHERE account LIKE 'TEST-BRIDGE-%'"))


def test_pending_and_claim_are_scoped(_clean):
    sig = _clean
    a = _order(sig + "-A", "TEST-BRIDGE-A")
    b = _order(sig + "-B", "TEST-BRIDGE-B")
    pending = execution_bridge.bridge_pending()
    assert a in [r["id"] for r in pending["orders"]]
    assert b not in [r["id"] for r in pending["orders"]]
    with pytest.raises(HTTPException) as e:
        execution_bridge.bridge_claim(execution_bridge.ClaimReq(order_id=b))
    assert e.value.status_code == 404
    assert execution_bridge.bridge_claim(execution_bridge.ClaimReq(order_id=a))["claimed"] is True


def test_report_scope_and_cumulative_fill_are_atomic(_clean, monkeypatch):
    sig = _clean
    a = _order(sig + "-A", "TEST-BRIDGE-A")
    b = _order(sig + "-B", "TEST-BRIDGE-B")
    assert execution_bridge.bridge_claim(execution_bridge.ClaimReq(order_id=a))["claimed"]
    monkeypatch.setattr(position_sync, "is_sync_enabled", lambda: True)

    with pytest.raises(HTTPException) as e:
        execution_bridge.bridge_report(execution_bridge.ReportReq(
            order_id=b, status="FILLED", filled_lots=4, avg_price=3112.0))
    assert e.value.status_code == 409
    assert persistence.get_order(b)["status"] == "NEW"

    req = execution_bridge.ReportReq(
        order_id=a, status="PARTIAL", broker_order_id="B1", filled_lots=2, avg_price=3112.0)
    first = execution_bridge.bridge_report(req)
    assert first["fill_delta"] == 2 and first["position_sync"]["applied"] is True
    duplicate = execution_bridge.bridge_report(req)
    assert duplicate["fill_delta"] == 0 and duplicate["position_sync"]["reason"] == "no_new_fill"

    full = execution_bridge.bridge_report(execution_bridge.ReportReq(
        order_id=a, status="FILLED", broker_order_id="B1", filled_lots=4, avg_price=3114.0,
        fee=12.0, fee_source="actual"))
    assert full["fill_delta"] == 2
    order = persistence.get_order(a)
    assert order["status"] == "FILLED" and order["filled_lots"] == 4
    assert Decimal(str(order["fee"])) == Decimal("12.0")
    assert float(order["avg_fill_price"]) == 3113.0, "累计均价必须按 2@3112 + 2@3114 加权"
    pos = persistence.get_position("RB2701", channel="CTP", account="TEST-BRIDGE-A")
    assert int(pos["net_lots"]) == 4, "2→2→4 累计回报必须等于 4，不是 6 或 8"
    assert float(pos["avg_open_price"]) == 3113.0

    with pytest.raises(HTTPException) as e:
        execution_bridge.bridge_report(execution_bridge.ReportReq(
            order_id=a, status="PARTIAL", broker_order_id="B1", filled_lots=3, avg_price=3112.0))
    assert e.value.status_code == 409
    assert persistence.get_order(a)["filled_lots"] == 4


def test_duplicate_filled_different_price_is_idempotent(_clean, monkeypatch):
    """CL-20261206-13：重复 FILLED 带不同均价不得生成新快照/覆盖订单与持仓均价。"""
    sig = _clean
    oid = _order(sig + "-DUP", "TEST-BRIDGE-A")
    assert execution_bridge.bridge_claim(execution_bridge.ClaimReq(order_id=oid))["claimed"]
    monkeypatch.setattr(position_sync, "is_sync_enabled", lambda: True)

    execution_bridge.bridge_report(execution_bridge.ReportReq(
        order_id=oid, status="PARTIAL", broker_order_id="B2", filled_lots=2, avg_price=3112.0))
    full = execution_bridge.bridge_report(execution_bridge.ReportReq(
        order_id=oid, status="FILLED", broker_order_id="B2", filled_lots=4, avg_price=3114.0,
        fee=12.0, fee_source="actual"))
    assert full["fill_delta"] == 2
    assert float(persistence.get_order(oid)["avg_fill_price"]) == 3113.0

    # 同一 FILLED 回报重发，broker 带了完全不同的均价：必须命中同一行。
    duplicate = execution_bridge.bridge_report(execution_bridge.ReportReq(
        order_id=oid, status="FILLED", broker_order_id="B2", filled_lots=4, avg_price=9999.0,
        fee=12.0, fee_source="actual"))
    assert duplicate["fill_delta"] == 0
    assert duplicate["position_sync"]["reason"] == "no_new_fill"
    assert float(persistence.get_order(oid)["avg_fill_price"]) == 3113.0, \
        "重复 FILLED 不得覆盖订单累计均价"
    pos = persistence.get_position("RB2701", channel="CTP", account="TEST-BRIDGE-A")
    assert float(pos["avg_open_price"]) == 3113.0, "重复 FILLED 不得造成账实分叉"

    from app.core.db import session_scope
    with session_scope() as s:
        n = s.execute(text(
            "SELECT count(*) FROM execution_fill WHERE order_id=:id"), {"id": oid}).scalar()
    assert n == 2, "同一 broker 单号+累计手数只能有一个快照行，价格不参与幂等键"

# -*- coding: utf-8 -*-
"""CL-20261205-07：费用来源、SIM 估算与订单汇总闭环。"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.api.routers.execution import SubmitOrderReq, build_order_dict
from app.execution import persistence, sim_broker


def _req():
    return SubmitOrderReq(
        real_symbol="FG2701", exchange="CZCE", action="OPEN", direction="BUY",
        price=1200.0, lots=2, price_type="MARKET", sim_fee_per_side=3.5,
    )


def test_sim_fee_is_estimated_not_actual():
    sim_broker.reset()
    res = sim_broker.submit({
        "real_symbol": "FG2701", "direction": "BUY", "action": "OPEN",
        "price": 1200.0, "lots": 2, "price_type": "LIMIT",
        "sim_fee_per_side": 3.5,
    })
    assert res["fee"] == 7.0
    assert res["fee_source"] == "estimated"


def test_order_request_carries_fee_assumption():
    d = build_order_dict(_req(), "SIM", "sim", "COST-1")
    assert d["sim_fee_per_side"] == 3.5


def test_save_fill_rejects_invalid_fee_source():
    with pytest.raises(ValueError, match="fee_source"):
        persistence.save_fill(
            1, broker_fill_id="X", fill_ts=datetime.now(timezone.utc),
            fill_price=1.0, fill_lots=1, fee_source="guessed",
        )


def test_fee_metadata_records_actual_effective_date_and_requested_date(monkeypatch):
    from contextlib import nullcontext
    from app.data import cost

    current = ("ALL", None, None, "FIXED", 3.0, 3.0, "FIXED", 0.01,
               1.0, date(2026, 3, 11), "test", None)

    class Result:
        def __init__(self, rows): self.rows = rows
        def fetchall(self): return self.rows

    class Session:
        def __init__(self): self.calls = 0
        def execute(self, _stmt, _params):
            self.calls += 1
            return Result([] if self.calls == 1 else [current])

    monkeypatch.setattr(cost, "session_scope", lambda: nullcontext(Session()))
    # CL-20261213-05：fee_per_lot 先经 _variety → barstore.variety_of 解析品种，
    # 后者走 DB（dim_symbol/dim_contract）。测试只验费率时效语义，须一并替掉
    # 这个 DB 依赖点，否则无 DB 的 CI 会 OperationalError（getaddrinfo timescaledb）。
    monkeypatch.setattr(cost, "_variety", lambda _s: "RB")
    monkeypatch.setattr(cost, "_FEE_CACHE", {})
    got = cost.fee_per_lot("RB888", "OPEN", contract="RB2701", on_date=date(2020, 1, 2))
    assert got.requested_date == date(2020, 1, 2)
    assert got.fee_as_of == date(2026, 3, 11)
    assert got.fell_back_to_current is True


def test_bridge_fee_defaults_to_actual_when_amount_supplied():
    from app.api.routers.execution_bridge import ReportReq, _report_fee_source

    req = ReportReq(order_id=1, status="FILLED", filled_lots=1, avg_price=1200, fee=3.5)
    assert req.fee == 3.5 and req.fee_source == "unknown"
    assert _report_fee_source(req) == "actual"
    assert _report_fee_source(ReportReq(order_id=1, status="FILLED")) == "unknown"


@pytest.mark.requires_db
def test_fill_updates_order_summary_and_actual_overrides_estimated():
    from sqlalchemy import text
    from app.core.db import session_scope

    sig = f"TEST-COST-{__import__('uuid').uuid4().hex[:12]}"
    order = dict(
        signal_id=sig, symbol_continuous="TEST888", real_symbol="TEST2701",
        exchange="SHFE", action="OPEN", direction="BUY", price=1200.0,
        price_space="raw", lots=2, multiplier=10, notional=24000.0,
        channel="SIM", account="SIM", sim_fee_per_side=3.5,
    )
    order["idempotency_key"] = persistence.build_idempotency_key(
        sig, "TEST2701", "OPEN", date.today())
    oid = persistence.save_order(order)
    try:
        now = datetime.now(timezone.utc)
        persistence.save_fill(
            oid, broker_fill_id="COST-SAME", fill_ts=now, fill_price=1200.0,
            fill_lots=2, fee=7.0, fee_source="estimated",
        )
        row = persistence.get_order(oid)
        assert row["filled_lots"] == 2 and float(row["avg_fill_price"]) == 1200.0
        assert float(row["fee"]) == 7.0 and row["fee_source"] == "estimated"
        persistence.save_fill(
            oid, broker_fill_id="COST-SAME", fill_ts=now, fill_price=1200.0,
            fill_lots=2, fee=6.8, fee_source="actual",
        )
        summary = persistence.get_fill_summary(oid)
        row = persistence.get_order(oid)
        assert summary["fee"] == 6.8 and summary["fee_source"] == "actual"
        assert float(row["fee"]) == 6.8 and row["fee_source"] == "actual"
    finally:
        with session_scope() as s:
            s.execute(text("DELETE FROM execution_order WHERE id=:i"), {"i": oid})

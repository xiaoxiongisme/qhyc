# -*- coding: utf-8 -*-
"""CL-20261206-03：S2 同品种门、TIME、完整桶与离场成交状态机。"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.strategies.five_min import exit_executor
from app.strategies.five_min.exposure import rebuild_exposures, variety_code


def _o(oid, sym, action, direction, status, lots, filled):
    return {"id": oid, "real_symbol": sym, "action": action, "direction": direction,
            "status": status, "filled_lots": filled, "lots": lots,
            "created_at": datetime(2026, 12, 1, 9, 0) + timedelta(minutes=oid)}


def test_exposure_blocks_same_variety_and_releases_after_full_close():
    rows = [
        _o(1, "RB2701", "OPEN", "BUY", "FILLED", 2, 2),
        _o(2, "RB2705", "OPEN", "BUY", "FILLED", 2, 2),
        _o(3, "RB2701", "CLOSE", "SELL", "FILLED", 2, 2),
    ]
    net, reserved = rebuild_exposures(rows[:1])
    assert net["RB2701"] == 2 and not reserved
    net, _ = rebuild_exposures(rows)
    assert net["RB2701"] == 0 and net["RB2705"] == 2
    assert variety_code("RB2705") == "RB"


def test_exposure_reserves_inflight_and_keeps_partial_close():
    net, reserved = rebuild_exposures([_o(1, "FG2701", "OPEN", "BUY", "NEW", 2, 0)])
    assert "FG" in reserved and net == {}
    net, _ = rebuild_exposures([
        _o(1, "FG2701", "OPEN", "BUY", "FILLED", 4, 4),
        _o(2, "FG2701", "CLOSE", "SELL", "PARTIAL", 4, 1),
    ])
    assert net["FG2701"] == 3


def test_evx_time_boundary_and_trail_priority():
    plan = {"exit_mode": "evx", "direction": "LONG", "entry_px": 100,
            "init_stop": 90, "cur_stop": 95, "max_bars": 240}
    assert exit_executor.decide_evx(plan, last_price=100, bars_held=239) is None
    assert exit_executor.decide_evx(plan, last_price=100, bars_held=240) == "TIME"
    assert exit_executor.decide_evx(plan, last_price=94, bars_held=240) == "TRAIL"


def test_replay_time_excludes_next_open_fill_bar():
    import numpy as np
    import pandas as pd
    from app.strategies.five_min.engine import run_replay
    from app.strategies.five_min.signals import Signal

    n = 242  # signal 0 -> next_open fill 1 -> 第240根持有桶为241
    ctx = pd.DataFrame({
        "dt": pd.date_range("2026-12-01 09:00", periods=n, freq="5min"),
        "open": np.full(n, 100.0), "high": np.full(n, 100.0),
        "low": np.full(n, 100.0), "close": np.full(n, 100.0),
        "atr": np.full(n, 1.0),
    })
    cfg = {"exit_mode": "evx", "sl_atr": 1.75, "tp_atr": None,
           "trail_atr": 2.0, "be_atr": 1.0, "max_bars": 240, "risk_r": 500.0}
    trades = run_replay(ctx, [Signal(0, 1, 1.0, "trend_pullback")], "RB888",
                        mult=10, tick=1, fee_per_side=3, cfg=cfg)
    assert len(trades) == 1
    assert trades[0]["reason"] == "TIME"
    assert trades[0]["bars"] == 240


def test_exit_job_isolates_single_bad_plan(monkeypatch):
    from contextlib import nullcontext
    import app.jobs.five_min_exit as sched
    from app.strategies.five_min import exit_executor

    monkeypatch.setattr(sched, "_switch_on", lambda *a, **k: True)
    monkeypatch.setattr(sched, "_push_on", lambda: False)
    monkeypatch.setattr(sched, "session_scope", lambda: nullcontext(object()))
    monkeypatch.setenv("EXECUTION_BROKER", "sim")
    import app.ingest.trading_window as tw
    monkeypatch.setattr(tw, "is_hourly_collection_allowed", lambda _now: True)
    # CL-20261215-10：离场作业增加闭合桶门 + 合成水位等待；单测只验「单计划失败隔离」，
    # 用桩让它直接进入 plan 循环（否则在非边界时点会干净跳过、calls=[]）。
    import app.data.bar5m_gate as gate
    monkeypatch.setattr(tw, "is_bucket_close_boundary", lambda _now: True)
    monkeypatch.setattr(gate, "wait_closed_bucket_ready",
                        lambda *_a, **_k: ("ready", None))
    plans = [{"id": i, "symbol_continuous": "RB888", "status": "EXIT_PENDING",
              "close_order_id": 10 + i, "close_kind": "TRAIL", "lots_open": 1,
              "lots": 1, "entry_px": 100.0, "exit_avg_px": None,
              "last_exit_state": "SENT"} for i in (1, 2)]
    monkeypatch.setattr(exit_executor, "open_plans", lambda _s: plans)
    calls = []
    def fake_apply(_s, plan, *, order_id, kind):
        calls.append(plan["id"])
        if plan["id"] == 1:
            raise ValueError("bad plan")
        return {"state": "CLOSED"}
    monkeypatch.setattr(exit_executor, "apply_close_order_state", fake_apply)
    monkeypatch.setattr(exit_executor, "record_action", lambda *a, **k: None)
    sched._five_min_exit_job()
    assert calls == [1, 2]


def test_terminal_close_with_partial_fill_never_closes_or_reopens(monkeypatch):
    from app.execution import persistence
    monkeypatch.setattr(persistence, "get_order",
                        lambda *_a, **_k: {"id": 99, "status": "FILLED"})
    monkeypatch.setattr(persistence, "get_fill_summary",
                        lambda *_a, **_k: {"filled_lots": 1, "avg_fill_price": 99.0})
    plan = {"id": 1, "lots": 2, "lots_open": 2, "close_order_id": 99,
            "close_order_filled_lots": 0, "exit_filled_lots": 0}
    with pytest.raises(ValueError, match="终态 FILLED 成交未覆盖"):
        exit_executor.apply_close_order_state(object(), plan, order_id=99, kind="TRAIL")


def test_bucket_minute_set_detects_middle_gap():
    from app.data.bar5m_gate import bucket_minute_status
    bucket = datetime(2026, 12, 4, 10, 10)
    class S:
        def __init__(self, rows): self.rows = rows
        def execute(self, *a, **k): return self
        def all(self): return self.rows
    full = [(bucket - timedelta(minutes=i),) for i in range(5)]
    assert bucket_minute_status(S(full), "RB888", bucket) == "OK"
    assert bucket_minute_status(S(full[:-1]), "RB888", bucket) == "MINUTE_SET_MISSING"


def test_contract_price_requires_five_contract_minutes():
    from app.data.contract_price import load_contract_5m_close
    bucket = datetime(2026, 12, 4, 10, 10)
    class S:
        def __init__(self, rows): self.rows = rows
        def execute(self, *a, **k): return self
        def all(self): return self.rows
    full = [(bucket - timedelta(minutes=i), 100.0 + i) for i in range(5)]
    assert load_contract_5m_close(S(full), "RB2701", bar_ts=bucket) == 104.0
    with pytest.raises(ValueError, match="不完整"):
        load_contract_5m_close(S(full[:-1]), "RB2701", bar_ts=bucket)


@pytest.mark.requires_db
def test_s2_submit_blocks_second_same_variety(monkeypatch):
    from types import SimpleNamespace
    import app.core.config as config_module
    from app.api.routers.execution import SubmitOrderReq, submit_sim_order
    from app.execution import persistence, sim_broker
    from app.core.db import session_scope
    from sqlalchemy import text

    sig = f"TEST-S2-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(config_module, "get_settings",
                        lambda: SimpleNamespace(execution=SimpleNamespace(
                            broker="sim", account="TEST-S2", channel="SIM")))
    sim_broker.reset()
    def req(symbol, signal):
        return SubmitOrderReq(
            real_symbol=symbol, exchange="SHFE", action="OPEN", direction="BUY",
            price=3000.0, price_type="MARKET", lots=1, symbol_continuous="RB888",
            signal_id=signal, pool_id="5m-s2-sim", account="TEST-S2", channel="SIM",
            sim_slip_ticks=1.0, sim_tick_size=1.0, sim_fee_per_side=3.0)
    try:
        first = submit_sim_order(req("RB2701", sig + "-1"))
        assert first["state"] == "ACK"
        second = submit_sim_order(req("RB2705", sig + "-2"))
        assert second["state"] == "VARIETY_POSITION_BLOCKED"
    finally:
        with session_scope() as s:
            ids = [r[0] for r in s.execute(text(
                "SELECT id FROM execution_order WHERE signal_id LIKE :p"), {"p": sig + "%"})]
            for oid in ids:
                s.execute(text("DELETE FROM execution_fill WHERE order_id=:id"), {"id": oid})
            s.execute(text("DELETE FROM execution_order WHERE signal_id LIKE :p"), {"p": sig + "%"})


@pytest.mark.requires_db
def test_plan_upsert_recomputes_lots_open_after_open_fill_grows():
    from app.execution import persistence
    from app.core.db import session_scope
    from sqlalchemy import text
    sig = f"TEST-S2-OPENFILL-{uuid.uuid4().hex[:8]}"
    oid = persistence.save_order(dict(
        signal_id=sig, symbol_continuous="RB888", real_symbol="RB2701",
        exchange="SHFE", action="OPEN", direction="BUY", price=3000.0, lots=4,
        multiplier=10, notional=120000.0, channel="SIM", account="TEST-S2",
        idempotency_key=persistence.build_idempotency_key(sig, "RB2701", "OPEN", date.today())))
    plan = exit_executor.build_exit_plan(
        signal_id=sig, open_order_id=oid, symbol_continuous="RB888",
        real_symbol="RB2701", exchange="SHFE", direction="LONG", lots=2,
        entry_px=3000.0, init_stop=2990.0, r_unit=10.0, pool_id="5m-s2-sim",
        exit_mode="evx", trail_atr=2.0, be_atr=1.0, atr=5.0, max_bars=240,
        entry_bar_ts=datetime.now(timezone.utc))
    try:
        with session_scope() as s:
            pid = exit_executor.persist_plan(s, plan)
            persistence.save_fill(oid, broker_fill_id="TEST-OPEN#4@3000.0",
                                  fill_ts=datetime.now(timezone.utc), fill_price=3000.0,
                                  fill_lots=4, fee=12.0, fee_source="estimated", session=s)
            grown = {**plan, "lots": 4, "lots_open": 4}
            assert exit_executor.persist_plan(s, grown) == pid
            row = dict(s.execute(text("SELECT * FROM five_min_exit_plan WHERE id=:i"),
                                 {"i": pid}).mappings().one())
            assert row["lots"] == 4 and row["lots_open"] == 4
    finally:
        with session_scope() as s:
            s.execute(text("DELETE FROM five_min_exit_plan WHERE signal_id=:s"), {"s": sig})
            s.execute(text("DELETE FROM execution_fill WHERE order_id=:id"), {"id": oid})
            s.execute(text("DELETE FROM execution_order WHERE id=:id"), {"id": oid})


@pytest.mark.requires_db
def test_close_plan_waits_for_fill_not_ack():
    from app.execution import persistence
    from app.core.db import session_scope
    from sqlalchemy import text
    sig = f"TEST-S2-PLAN-{uuid.uuid4().hex[:8]}"
    oid = persistence.save_order(dict(
        signal_id=sig + "-open", symbol_continuous="RB888", real_symbol="RB2701",
        exchange="SHFE", action="OPEN", direction="BUY", price=3000.0, lots=2,
        multiplier=10, notional=60000.0, channel="SIM", account="TEST-S2",
        idempotency_key=persistence.build_idempotency_key(sig + "-open", "RB2701", "OPEN", date.today())))
    plan = exit_executor.build_exit_plan(
        signal_id=sig + "-open", open_order_id=oid, symbol_continuous="RB888",
        real_symbol="RB2701", exchange="SHFE", direction="LONG", lots=2,
        entry_px=3000.0, init_stop=2990.0, r_unit=10.0, pool_id="5m-s2-sim",
        exit_mode="evx", trail_atr=2.0, be_atr=1.0, atr=5.0, max_bars=240,
        entry_bar_ts=datetime.now(timezone.utc))
    try:
        with session_scope() as s:
            pid = exit_executor.persist_plan(s, plan)
            row = dict(s.execute(text("SELECT * FROM five_min_exit_plan WHERE id=:i"),
                                 {"i": pid}).mappings().one())
            assert row["max_bars"] == 240 and row["lots_open"] == 2
            assert row["close_order_filled_lots"] == 0
        close_id = persistence.save_order(dict(
            signal_id=sig + "-close", symbol_continuous="RB888", real_symbol="RB2701",
            exchange="SHFE", action="CLOSE", direction="SELL", price=2990.0, lots=2,
            multiplier=10, notional=59800.0, channel="SIM", account="TEST-S2",
            idempotency_key=persistence.build_idempotency_key(sig + "-close", "RB2701", "CLOSE", date.today())))
        with session_scope() as s:
            persistence.update_status(close_id, "SENT", broker_order_id="TEST-ACK", session=s)
            result = exit_executor.apply_close_order_state(
                s, row, order_id=close_id, kind="TRAIL")
            assert result["state"] == "EXIT_PENDING"
            # ERROR 是未确认态而不是终态：后续 SENT/FILLED 晚到回报仍须能推进计划。
            persistence.update_status(close_id, "ERROR", error="transient unknown", session=s)
            result = exit_executor.apply_close_order_state(
                s, row, order_id=close_id, kind="TRAIL")
            assert result["state"] == "EXIT_PENDING"
            persistence.update_status(close_id, "SENT", session=s)
        with session_scope() as s:
            persistence.save_fill(close_id, broker_fill_id="TEST-ACK#1@2990.0",
                                  fill_ts=datetime.now(timezone.utc), fill_price=2990.0,
                                  fill_lots=1, fee=3.0, fee_source="estimated")
            result = exit_executor.apply_close_order_state(
                s, row, order_id=close_id, kind="TRAIL")
            assert result["state"] == "EXIT_PENDING" and result["remaining_lots"] == 1
            assert result["avg_px"] == 2990.0
            row = dict(s.execute(text("SELECT * FROM five_min_exit_plan WHERE id=:i"),
                                 {"i": pid}).mappings().one())
            assert row["lots_open"] == 1 and row["exit_filled_lots"] == 1
            assert row["close_order_filled_lots"] == 1
            # 同一累计快照重复回报：不重复扣减，也不提前关计划。
            result = exit_executor.apply_close_order_state(
                s, row, order_id=close_id, kind="TRAIL")
            assert result["state"] == "EXIT_PENDING" and result["new_filled_lots"] == 0
            row = dict(s.execute(text("SELECT * FROM five_min_exit_plan WHERE id=:i"),
                                 {"i": pid}).mappings().one())
            assert row["lots_open"] == 1 and row["exit_filled_lots"] == 1
            persistence.save_fill(close_id, broker_fill_id="TEST-ACK#2@2990.0",
                                  fill_ts=datetime.now(timezone.utc), fill_price=2990.0,
                                  fill_lots=2, fee=6.0, fee_source="estimated")
            result = exit_executor.apply_close_order_state(
                s, row, order_id=close_id, kind="TRAIL")
            assert result["state"] == "CLOSED" and result["new_filled_lots"] == 1
    finally:
        with session_scope() as s:
            s.execute(text("DELETE FROM five_min_exit_plan WHERE signal_id=:s"), {"s": sig + "-open"})
            for symbol, action in (("RB2701", "OPEN"), ("RB2701", "CLOSE")):
                ids = [r[0] for r in s.execute(text(
                    "SELECT id FROM execution_order WHERE signal_id LIKE :p AND action=:a"),
                    {"p": sig + "%", "a": action})]
                for order_id in ids:
                    s.execute(text("DELETE FROM execution_fill WHERE order_id=:id"), {"id": order_id})
                s.execute(text("DELETE FROM execution_order WHERE signal_id LIKE :p AND action=:a"),
                          {"p": sig + "%", "a": action})

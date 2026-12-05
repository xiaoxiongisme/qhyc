# -*- coding: utf-8 -*-
"""CL-20261205-04/05 · S2 执行链与回测同源回归。

覆盖：
  1. EVX 计划 tp_px=NULL 可真实落库（DB 集成）；
  2. S2 手数直接使用策略意图，不再被 target_risk/1.0*ATR 覆盖；
  3. SIM MARKET + 1 tick 不利滑点，默认 LIMIT 行为不变；
  4. sim 假设从 API → 持久化 → runtime → broker 全链路贯穿；
  5. migration 与不变量守卫真实存在。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.api.routers.execution import SubmitOrderReq, build_order_dict
from app.execution import sim_broker
from app.strategies.five_min.indicators import S2_PRESET

_REPO = Path(__file__).resolve().parents[1]


def _req(**kw):
    base = dict(real_symbol="FG2701", exchange="CZCE", action="OPEN",
                direction="BUY", price=1200.0, lots=2)
    base.update(kw)
    return SubmitOrderReq(**base)


def _scheduler_fn(name: str) -> str:
    src = (_REPO / "app" / "scheduler.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == name)
    return ast.get_source_segment(src, fn) or ""


def test_s2_preset_declares_live_like_fill_assumptions():
    assert S2_PRESET["fill_mode"] == "next_open"
    assert S2_PRESET["slip_ticks"] == 1.0
    assert S2_PRESET["sl_atr"] == 1.75


def test_s2_job_uses_intent_lots_and_market_slippage():
    src = _scheduler_fn("_submit_five_min_sim_order")
    assert src.count('lots=int(it["lots"])') >= 2
    assert 'price_type="MARKET" if s2_caliber else "LIMIT"' in src
    assert "sim_slip_ticks=float(it.get(\"slip_ticks\", 1.0)) if s2_caliber else 0.0" in src
    assert "sim_tick_size=float(it[\"tick\"]) if s2_caliber else None" in src
    assert "s2_caliber=True" in _scheduler_fn("_five_min_s2_scan_job")


def test_s2_plan_uses_actual_fill_not_request():
    src = _scheduler_fn("_five_min_s2_scan_job")
    helper = _scheduler_fn("_submit_five_min_sim_order")
    assert "filled_lots = int(res.get(\"filled_lots\")" in helper
    assert "get_fill_summary" in helper
    assert "entry_px=float(fill_px)" in src
    assert "lots=filled_lots" in src
    assert "init_stop = float(fill_px) - side * r_unit" in src


def test_submit_request_carries_sim_assumptions():
    req = _req(price_type="MARKET", sim_slip_ticks=1.0, sim_tick_size=2.0)
    d = build_order_dict(req, "SIM", "sim", "K1")
    assert d["price_type"] == "MARKET"
    assert d["sim_slip_ticks"] == 1.0 and d["sim_tick_size"] == 2.0
    # 缺省保持既有调用方行为
    d2 = build_order_dict(_req(), "SIM", "sim", "K2")
    assert d2["price_type"] == "LIMIT"
    assert d2["sim_slip_ticks"] == 0.0 and d2["sim_tick_size"] is None


def test_sim_market_applies_adverse_slippage():
    sim_broker.reset()
    buy = sim_broker.submit({
        "price": 1200.0, "lots": 2, "direction": "BUY", "action": "OPEN",
        "price_type": "MARKET", "sim_slip_ticks": 1.0, "sim_tick_size": 2.0,
    })
    assert buy["avg_fill_price"] == 1202.0
    sell = sim_broker.submit({
        "price": 1200.0, "lots": 2, "direction": "SELL", "action": "OPEN",
        "price_type": "MARKET", "sim_slip_ticks": 1.0, "sim_tick_size": 2.0,
    })
    assert sell["avg_fill_price"] == 1198.0


def test_sim_default_limit_is_unchanged():
    sim_broker.reset()
    res = sim_broker.submit({
        "price": 1200.0, "lots": 2, "direction": "BUY", "action": "OPEN",
        "price_type": "LIMIT",
    })
    assert res["avg_fill_price"] == 1200.0


def test_sim_market_slip_requires_tick():
    sim_broker.reset()
    with pytest.raises(ValueError, match="sim_tick_size"):
        sim_broker.submit({
            "price": 1200.0, "lots": 2, "direction": "BUY", "action": "OPEN",
            "price_type": "MARKET", "sim_slip_ticks": 1.0,
        })


def test_migration_and_guard_are_wired():
    mig = (_REPO / "migrations" / "099_s2_execution_parity.sql").read_text(encoding="utf-8")
    assert "ALTER COLUMN tp_px DROP NOT NULL" in mig
    assert "five_min_exit_plan_tp_mode_chk" in mig
    assert mig.count("ADD COLUMN IF NOT EXISTS sim_") == 2
    guard = (_REPO / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8")
    assert '"5M-S2-EXEC-PARITY"' in guard
    assert "def _c_5m_s2_exec_parity" in guard
    executor = (_REPO / "app" / "strategies" / "five_min" / "exit_executor.py").read_text(
        encoding="utf-8")
    assert "ON CONFLICT (signal_id) DO UPDATE SET" in executor
    assert "WHERE five_min_exit_plan.status = 'OPEN'" in executor


@pytest.mark.requires_db
def test_evx_plan_persists_with_null_tp():
    """真实 DB 回归：合法 EVX 计划必须能落库，且 fixed/evx 约束互斥。"""
    from sqlalchemy import text

    from app.core.db import session_scope
    from app.strategies.five_min.exit_executor import build_exit_plan, persist_plan

    sig = f"TEST-S2-PARITY-{__import__('uuid').uuid4().hex[:12]}"
    plan = build_exit_plan(
        signal_id=sig, open_order_id=None, symbol_continuous="TEST888",
        real_symbol="TEST2610", exchange="SHFE", direction="LONG", lots=1,
        entry_px=100.0, init_stop=82.5, r_unit=17.5, pool_id="test-s2-parity",
        exit_mode="evx", trail_atr=2.0, be_atr=1.0, atr=10.0,
    )
    with session_scope() as s:
        pid = persist_plan(s, plan)
        row = s.execute(text(
            "SELECT tp_px, exit_mode FROM five_min_exit_plan WHERE id=:i"
        ), {"i": pid}).mappings().one()
        assert row["tp_px"] is None and row["exit_mode"] == "evx"
        # 模拟离场作业已推进 EVX 状态；同一成交基准重复回放不得重置。
        s.execute(text(
            "UPDATE five_min_exit_plan SET peak_px=105, be_done=true, cur_stop=100 WHERE id=:i"
        ), {"i": pid})
        same_fill = build_exit_plan(
            signal_id=sig, open_order_id=None, symbol_continuous="TEST888",
            real_symbol="TEST2610", exchange="SHFE", direction="LONG", lots=2,
            entry_px=100.0, init_stop=82.5, r_unit=17.5, pool_id="test-s2-parity",
            exit_mode="evx", trail_atr=2.0, be_atr=1.0, atr=10.0,
        )
        pid2 = persist_plan(s, same_fill)
        row2 = s.execute(text(
            "SELECT lots, peak_px, be_done, cur_stop FROM five_min_exit_plan WHERE id=:i"
        ), {"i": pid2}).mappings().one()
        assert pid2 == pid and int(row2["lots"]) == 2
        assert float(row2["peak_px"]) == pytest.approx(105.0)
        assert bool(row2["be_done"]) is True
        assert float(row2["cur_stop"]) == pytest.approx(100.0)
        # 成交价/止损距变化时，按新成交基准重建动态状态。
        changed_fill = build_exit_plan(
            signal_id=sig, open_order_id=None, symbol_continuous="TEST888",
            real_symbol="TEST2610", exchange="SHFE", direction="LONG", lots=2,
            entry_px=100.2, init_stop=82.7, r_unit=17.5, pool_id="test-s2-parity",
            exit_mode="evx", trail_atr=2.0, be_atr=1.0, atr=10.0,
        )
        persist_plan(s, changed_fill)
        row3 = s.execute(text(
            "SELECT entry_px, init_stop, peak_px, be_done, cur_stop "
            "FROM five_min_exit_plan WHERE id=:i"
        ), {"i": pid}).mappings().one()
        assert float(row3["entry_px"]) == pytest.approx(100.2)
        assert float(row3["init_stop"]) == pytest.approx(82.7)
        assert float(row3["peak_px"]) == pytest.approx(100.2)
        assert bool(row3["be_done"]) is False
        assert float(row3["cur_stop"]) == pytest.approx(82.7)
        # CLOSED 计划不得被重复扫描重开或覆盖。
        from app.strategies.five_min.exit_executor import close_plan
        close_plan(s, pid, "TRAIL", None)
        persist_plan(s, changed_fill)
        row4 = s.execute(text(
            "SELECT status, lots FROM five_min_exit_plan WHERE id=:i"
        ), {"i": pid}).mappings().one()
        assert row4["status"] == "CLOSED" and int(row4["lots"]) == 2
        s.execute(text("DELETE FROM five_min_exit_plan WHERE id=:i"), {"i": pid})


@pytest.mark.requires_db
def test_fill_summary_uses_latest_cumulative_snapshot():
    """execution_fill 是累计快照：取最新一行，不能 sum 重复计数。"""
    from datetime import date, datetime, timezone

    from sqlalchemy import text

    from app.core.db import session_scope
    from app.execution import persistence

    sig = f"TEST-S2-FILL-SNAP-{__import__('uuid').uuid4().hex[:12]}"
    order = dict(
        signal_id=sig, symbol_continuous="TEST888", real_symbol="TEST2701",
        exchange="SHFE", action="OPEN", direction="BUY", price=1200.0,
        price_space="raw", lots=2, multiplier=10, notional=24000.0,
        channel="SIM", account="SIM",
    )
    order["idempotency_key"] = persistence.build_idempotency_key(
        sig, "TEST2701", "OPEN", date.today())
    with session_scope() as s:
        oid = persistence.save_order(order)
        # save_order 自开 session；这里只清理，成交明细通过其公开接口写入。
    persistence.save_fill(oid, broker_fill_id="SNAP-1", fill_ts=datetime.now(timezone.utc),
                          fill_price=1202.0, fill_lots=1)
    persistence.save_fill(oid, broker_fill_id="SNAP-2", fill_ts=datetime.now(timezone.utc),
                          fill_price=1203.0, fill_lots=2)
    summary = persistence.get_fill_summary(oid)
    assert summary["filled_lots"] == 2
    assert summary["avg_fill_price"] == 1203.0
    assert summary["fee"] is None and summary["fee_source"] == "unknown"
    with session_scope() as s:
        s.execute(text("DELETE FROM execution_order WHERE id=:i"), {"i": oid})

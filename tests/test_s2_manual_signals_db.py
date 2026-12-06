# -*- coding: utf-8 -*-
"""CL-20261206-07：真实PostgreSQL事务内集成测试，结束统一回滚，不污染生产。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.core.db import get_engine
from app.strategies.five_min import manual

CST = timezone(timedelta(hours=8))
pytestmark = pytest.mark.skipif(
    __import__("os").getenv("QHYC_MANUAL_DB_TEST") != "1",
    reason="需显式QHYC_MANUAL_DB_TEST=1；测试事务最终回滚")


@pytest.fixture()
def session():
    from sqlalchemy.orm import Session
    s = Session(bind=get_engine())
    tx = s.begin()
    try:
        yield s
    finally:
        tx.rollback()
        s.close()


def _signal(s, now):
    return s.execute(text("""
        INSERT INTO manual_trading.signal
          (signal_key,trade_date,symbol,real_symbol,exchange,side,lots,entry_px,stop_px,
           atr,r_unit,margin_estimate,fee_open,fee_close,bar_ts,expires_at,plan)
        VALUES (:k,:d,'RB888','RB2701','SHFE',1,1,4000,3965,2,35,600,3,5,:bar,:exp,
          CAST(:plan AS jsonb))
        RETURNING id
    """), {"k": f"TEST-MANUAL-{now.isoformat()}", "d": now.date(), "bar": now - timedelta(minutes=6),
           "exp": now + timedelta(minutes=4),
           "plan": '{"exit_mode":"evx","mult":10,"atr":2,"trail_atr":2,"be_atr":1,"max_bars":240}'}).scalar()


def test_push_reply_once_record_close_and_idempotency(session):
    now = datetime.now(CST)
    session.execute(text("UPDATE manual_trading.setting SET enabled=true,"
                         "public_base_url='https://test.example' WHERE id=true"))
    sid = _signal(session, now)
    calls = []

    def send(title, body):
        calls.append((title, body))
        return True, "pushplus"

    assert manual.push_pending(session, now=now, send=send) == 1
    assert len(calls) == 1 and "test.example/manual/reply/" in calls[0][1]
    token_hash = session.execute(text("SELECT reply_token_hash FROM manual_trading.signal WHERE id=:i"),
                                 {"i": sid}).scalar()
    assert token_hash and token_hash not in calls[0][1]  # 链接里是原始token，库里只有哈希
    # 从发送正文提取token，验证一次性消费。
    import re
    token = re.search(r"/manual/reply/([A-Za-z0-9_-]+)", calls[0][1]).group(1)
    assert manual.reply(session, token, "FILLED", now=now) == "FILLED"
    with pytest.raises(ValueError):
        manual.reply(session, token, "FILLED", now=now)
    p = session.execute(text("SELECT * FROM manual_trading.position WHERE signal_id=:i"), {"i": sid}).mappings().one()
    assert p["entry_px_source"] == "limit_proxy" and p["status"] == "OPEN"
    r1 = manual.record_execution(session, signal_id=sid, request_id="test-open-1", kind="OPEN",
                                 occurred_at=now, lots=1, price=4002, source="screenshot", fee=4)
    r2 = manual.record_execution(session, signal_id=sid, request_id="test-open-1", kind="OPEN",
                                 occurred_at=now, lots=1, price=4002, source="screenshot", fee=4)
    assert r1["id"] == r2["id"]
    p = session.execute(text("SELECT * FROM manual_trading.position WHERE signal_id=:i"),
                        {"i": sid}).mappings().one()
    assert p["entry_px_source"] == "reported" and float(p["entry_px"]) == 4002
    manual.record_execution(session, signal_id=sid, request_id="test-close-1", kind="CLOSE",
                            occurred_at=now + timedelta(minutes=5), lots=1, price=4010,
                            source="statement", fee=5)
    assert session.execute(text("SELECT status FROM manual_trading.position WHERE signal_id=:i"),
                           {"i": sid}).scalar() == "CLOSED"
    assert session.execute(text("SELECT status FROM manual_trading.signal WHERE id=:i"), {"i": sid}).scalar() == "CLOSED"


def test_multi_signal_same_bar_picks_one_and_never_unique_violation(session):
    """CL-20261206-12：同bar多READY信号必须择一，不能撞唯一索引回滚整轮。"""
    now = datetime(2026, 12, 4, 10, 35, 10, tzinfo=CST)
    bar = datetime(2026, 12, 4, 10, 30, 0, tzinfo=CST)
    session.execute(text("UPDATE manual_trading.setting SET enabled=true,"
                         "public_base_url='https://test.example' WHERE id=true"))
    plan = {"exit_mode": "evx", "mult": 10, "atr": 2, "trail_atr": 2,
            "be_atr": 1, "max_bars": 240}
    intents = [{"status": "READY", "symbol_continuous": sym,
                "signal": {"dt": bar.isoformat(), "side": 1},
                "entry_px": 4000.0, "tick": 1.0, "atr": 2.0,
                "exit_plan": dict(plan)} for sym in ("RB888", "HC888")]
    ids = manual.create_from_intents(session, intents, now=now)
    assert len(ids) == 1  # 字典序择一，且无IntegrityError
    assert session.execute(text("SELECT symbol FROM manual_trading.signal WHERE id=:i"),
                           {"i": ids[0]}).scalar() == "HC888"  # HC888 < RB888 字典序
    assert session.execute(text("SELECT count(*) FROM manual_trading.signal")).scalar() == 1


def test_close_record_accepted_after_exit_alert(session):
    """CL-20261206-12：EVX离场后EXIT_PENDING持仓须能上传平仓记录修正真实成本。"""
    now = datetime.now(CST)
    sid = _signal(session, now)
    session.execute(text("""
        INSERT INTO manual_trading.position
          (signal_id,symbol,real_symbol,side,lots,entry_px,entry_px_source,init_stop,r_unit,
           atr,cur_stop,peak_px,max_bars,entry_bar_ts,status,exit_kind,exit_reference_px,exit_bar_ts)
        VALUES (:s,'RB888','RB2701',1,1,4000,'limit_proxy',3965,35,2,3965,4000,240,:bar,
                'EXIT_PENDING','TRAIL',3964,:bar)
    """), {"s": sid, "bar": now})
    r = manual.record_execution(session, signal_id=sid, request_id=f"probe-close-{now.isoformat()}",
                                kind="CLOSE", occurred_at=now, lots=1, price=4010,
                                source="statement", fee=5)
    assert r["kind"] == "CLOSE"
    assert session.execute(text("SELECT status FROM manual_trading.position WHERE signal_id=:i"),
                           {"i": sid}).scalar() == "CLOSED"


def test_disabled_without_address_never_pushes(session):
    now = datetime.now(CST)
    session.execute(text("UPDATE manual_trading.setting SET enabled=false,public_base_url='' WHERE id=true"))
    sid = _signal(session, now)
    called = []
    assert manual.push_pending(session, now=now, send=lambda *a: called.append(a)) == 0
    assert not called
    assert manual.expire_stale(session, now=now + timedelta(minutes=5)) == 1
    assert session.execute(text("SELECT status FROM manual_trading.signal WHERE id=:i"), {"i": sid}).scalar() == "EXPIRED"


def test_enable_without_public_address_rejected(session):
    with pytest.raises(ValueError):
        manual.update_setting(session, enabled=True, public_base_url="")


def test_exit_alert_retry_reuses_locked_trigger(session):
    now = datetime.now(CST)
    session.execute(text("UPDATE manual_trading.setting SET enabled=true,"
                         "public_base_url='https://test.example' WHERE id=true"))
    sid = _signal(session, now)
    session.execute(text("""
        INSERT INTO manual_trading.position
          (signal_id,symbol,real_symbol,side,lots,entry_px,entry_px_source,init_stop,r_unit,
           atr,cur_stop,peak_px,max_bars,entry_bar_ts,status,exit_kind,exit_reference_px,exit_bar_ts)
        VALUES (:s,'RB888','RB2701',1,1,4000,'limit_proxy',3965,35,2,3965,4000,240,:bar,
                'EXIT_PENDING','TRAIL',3964,:bar)
    """), {"s": sid, "bar": now})
    alerts = manual.monitor_positions(session, now=now)
    assert len(alerts) == 1 and alerts[0]["kind"] == "TRAIL"
    calls = []
    assert manual.push_exit_alerts(session, alerts, now=now,
                                   send=lambda t, b: calls.append((t, b)) or (False, "spool")) == 0
    assert len(calls) == 1
    # 失败不标已通知，下一轮仍重试同一触发，而不是重新扫行情。
    assert manual.monitor_positions(session, now=now) == alerts

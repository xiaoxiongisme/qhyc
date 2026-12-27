# -*- coding: utf-8 -*-
"""CL-20261227-06：真实 PostgreSQL 事务内验证 record_execution 端到端口径，结束回滚。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db import get_engine
from app.strategies.five_min import manual

CST = timezone(timedelta(hours=8))
pytestmark = pytest.mark.skipif(
    __import__("os").getenv("QHYC_MANUAL_DB_TEST") != "1",
    reason="需显式 QHYC_MANUAL_DB_TEST=1；测试事务最终回滚")


@pytest.fixture()
def session():
    s = Session(bind=get_engine())
    tx = s.begin()
    try:
        yield s
    finally:
        tx.rollback()
        s.close()


def test_reported_open_stop_and_fee_recomputed_end_to_end(session):
    now = datetime.now(CST)
    # 真实口径：r_unit=35 元/手、mult=10 → 价格初损 3.5（旧错误口径 35）
    # 故意让 fee_open_feerate 与现行信号价费率不同以验证按开仓上报价重算
    sid = session.execute(text("""
        INSERT INTO manual_trading.signal
          (signal_key,trade_date,symbol,real_symbol,exchange,side,lots,entry_px,stop_px,
           atr,r_unit,margin_estimate,fee_open,fee_close,bar_ts,expires_at,plan)
        VALUES (:k,:d,'RB888','RB2701','SHFE',1,1,4000,3996.5,2,35,600,3,5,:bar,:exp,
          CAST(:plan AS jsonb))
        RETURNING id
    """), {"k": f"TEST-P0-{now.isoformat()}", "d": now.date(),
           "bar": now - timedelta(minutes=6), "exp": now + timedelta(minutes=4),
           "plan": json.dumps({"exit_mode": "evx", "mult": 10, "atr": 2})}).scalar()
    # 上报开仓记录须先处于 FILLED/PLACED（回执态）
    session.execute(text("UPDATE manual_trading.signal SET status='FILLED' WHERE id=:i"), {"i": sid})

    open_px = 4002.0   # 偏离信号价 2 < 0.5*35，放行；旧止损 3967.0，正确止损 3998.5
    close_px = 4010.0
    manual.record_execution(session, signal_id=sid, request_id=f"p0-open-{now.isoformat()}",
                            kind="OPEN", occurred_at=now, lots=1, price=open_px,
                            source="screenshot", fee=4)
    pos = session.execute(text("SELECT * FROM manual_trading.position WHERE signal_id=:i"),
                          {"i": sid}).mappings().one()
    assert abs(float(pos["init_stop"]) - 3998.5) < 1e-9
    assert abs(float(pos["cur_stop"]) - 3998.5) < 1e-9
    assert abs(float(pos["entry_px"]) - open_px) < 1e-9

    expected_fee_open = manual._fee(session, "RB2701", "OPEN", open_px, now.date())
    manual.record_execution(session, signal_id=sid, request_id=f"p0-close-{now.isoformat()}",
                            kind="CLOSE", occurred_at=now + timedelta(minutes=5), lots=1,
                            price=close_px, source="statement", fee=5)
    ev = session.execute(text("""
        SELECT payload FROM manual_trading.event
         WHERE signal_id=:i AND kind='CLOSED' ORDER BY id DESC LIMIT 1
    """), {"i": sid}).scalar()
    assert ev is not None
    assert abs(float(ev["fee_open_reported"]) - expected_fee_open) < 1e-9
    assert abs(float(ev["open_px_for_fee"]) - open_px) < 1e-9
    assert abs(float(ev["fee"]) - (5.0 + expected_fee_open)) < 1e-9

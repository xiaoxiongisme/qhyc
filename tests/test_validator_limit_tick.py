# -*- coding: utf-8 -*-
"""涨跌停接线（M8）+ 价格 tick 方向性对齐（L5）单元测试。

CL-20261203-14 / CL-20261203-13。
"""
from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

from app.execution import validator
from app.execution.validator import align_to_tick, check_limit


# ---------------- L5：align_to_tick 方向性取整 ----------------
def test_align_to_tick_buy_floor():
    # BUY 向下取整：3112.5 / tick 1.0 → 3112.0（避免多付）
    aligned, changed = align_to_tick(3112.5, 1.0, "BUY")
    assert aligned == 3112.0 and changed


def test_align_to_tick_sell_ceil():
    # SELL 向上取整：3112.5 / tick 1.0 → 3113.0（避免贱卖）
    aligned, changed = align_to_tick(3112.5, 1.0, "SELL")
    assert aligned == 3113.0 and changed


def test_align_to_tick_already_aligned():
    aligned, changed = align_to_tick(3112.0, 1.0, "BUY")
    assert aligned == 3112.0 and not changed


def test_align_to_tick_unknown_direction_round():
    # 未知方向 → 四舍五入
    aligned, changed = align_to_tick(3112.6, 1.0, "FLAT")
    assert aligned == 3113.0 and changed


def test_align_to_tick_missing_tick_noop():
    aligned, changed = align_to_tick(3112.5, None, "BUY")
    assert aligned == 3112.5 and not changed


# ---------------- M8：check_limit 真正接线 ----------------
class _FakeSession:
    """最小 mock：按 (sql 关键字, 参数) 返回预设结果。"""

    def __init__(self):
        self._settle = None      # contract_daily 昨结算
        self._price_limit = None  # futures_rule 板幅

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if "contract_daily" in sql and "settle" in sql:
            return _FakeResult(self._settle)
        if "futures_rule" in sql and "price_limit" in sql:
            return _FakeResult(self._price_limit)
        return _FakeResult(None)

    def rollback(self):
        pass


class _FakeResult:
    def __init__(self, val):
        self._val = val

    def fetchone(self):
        return (self._val,) if self._val is not None else None


def _run_check_limit(session, settle, price_limit, price=3000.0):
    session._settle = settle
    session._price_limit = price_limit
    return check_limit(session, "RB2701", price, datetime(2026, 9, 30, 15))


def test_check_limit_within_band(monkeypatch):
    # 昨结算 3000，板幅 10% → 涨停 3300，跌停 2700；price 3000 在带内 → 不阻断
    import app.execution.validator as v
    monkeypatch.setattr(v, "contract_daily_keys", lambda s, sym: [sym])
    s = _FakeSession()
    warns, blocks = _run_check_limit(s, 3000.0, 10.0, price=3000.0)
    assert not blocks


def test_check_limit_above_limit_up(monkeypatch):
    # price 3500 > 涨停 3300 → 阻断
    import app.execution.validator as v
    monkeypatch.setattr(v, "contract_daily_keys", lambda s, sym: [sym])
    s = _FakeSession()
    warns, blocks = _run_check_limit(s, 3000.0, 10.0, price=3500.0)
    assert any("涨停" in b for b in blocks)


def test_check_limit_below_limit_down(monkeypatch):
    # price 2500 < 跌停 2700 → 阻断
    import app.execution.validator as v
    monkeypatch.setattr(v, "contract_daily_keys", lambda s, sym: [sym])
    s = _FakeSession()
    warns, blocks = _run_check_limit(s, 3000.0, 10.0, price=2500.0)
    assert any("跌停" in b for b in blocks)


def test_check_limit_missing_settle_no_block(monkeypatch):
    # 昨结算缺失 → 只告警不阻断（不能臆断超板）
    import app.execution.validator as v
    monkeypatch.setattr(v, "contract_daily_keys", lambda s, sym: [sym])
    s = _FakeSession()
    warns, blocks = _run_check_limit(s, None, 10.0, price=3500.0)
    assert not blocks and any("昨结算" in w for w in warns)


def test_check_limit_missing_price_limit_no_block(monkeypatch):
    # 板幅缺失 → 只告警不阻断
    import app.execution.validator as v
    monkeypatch.setattr(v, "contract_daily_keys", lambda s, sym: [sym])
    s = _FakeSession()
    warns, blocks = _run_check_limit(s, 3000.0, None, price=3500.0)
    assert not blocks and any("板幅" in w for w in warns)


def test_fetch_market_price_probe_failure_uses_savepoint_not_rollback(monkeypatch):
    """CL-20261206-13：探测查询失败只回滚 SAVEPOINT，不 rollback 调用方事务。"""
    class S:
        def __init__(self):
            self.rollback_called = False
            self.savepoint_used = False
            self._n = 0

        def begin_nested(self):
            self.savepoint_used = True
            outer = self

            class Sp:
                def __enter__(self):
                    return outer

                def __exit__(self, exc_type, exc, tb):
                    return False  # 让异常继续上抛到 fetch_market_price 的 except

            return Sp()

        def execute(self, *a, **kw):
            self._n += 1
            if self._n == 1:
                raise RuntimeError("探测表不存在")
            return MagicMock(fetchone=lambda: (3112.0,))

        def rollback(self):
            self.rollback_called = True

    monkeypatch.setattr(validator, "contract_daily_keys", lambda s, sym: ["RB2701"])
    s = S()
    px, gran = validator.fetch_market_price(s, "RB2701", datetime(2026, 12, 6))
    assert px == 3112.0 and gran in ("hourly", "daily"), "探测失败后应降级到备用价源"
    assert s.savepoint_used, "探测查询必须使用 SAVEPOINT 隔离"
    assert not s.rollback_called, "不得 rollback 调用方事务，否则静默丢写入"

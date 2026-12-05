"""apply_fill 持仓滚动契约测试（CL-20261203-01）。

锁定 ``position_manager.apply_fill`` 的三个历史硬伤：
  1. **C1（致命）** 平仓净仓符号反了——旧代码 ``net -= sign*fill_lots`` 导致卖平多
     时净仓越平越多、买平空时净空越平越多，且与正确递减的 long/short_lots 断裂；
  2. **M5** 开仓从不累加 ``today_lots``，平今/平昨判定失效；
  3. **M6** 已有持仓但 ``avg_open_price=None`` 时加权平均裸崩（TypeError）。

本测试纯逻辑、通过 monkeypatch 隔离持久化 I/O。
"""
from __future__ import annotations

import pytest

from app.execution import position_manager
from app.execution.position_manager import Position


class _Recorder:
    """记录最后一次 upsert 的入参，替代 persistence 写库。"""

    def __init__(self, *, net: int, long_: int, short: int, today: int, avg=None):
        self.net = net
        self.long = long_
        self.short = short
        self.today = today
        self.avg = avg
        self.upserted = None

    def upsert(self, **kw):
        self.upserted = kw


def _install(monkeypatch, rec: _Recorder):
    """把 position_manager 依赖的读写都接到 rec 上。"""
    monkeypatch.setattr(
        position_manager.persistence, "get_position",
        lambda *a, **k: {
            "net_lots": rec.net, "long_lots": rec.long, "short_lots": rec.short,
            "today_lots": rec.today, "avg_open_price": rec.avg,
        },
    )
    monkeypatch.setattr(position_manager.persistence, "upsert_position", rec.upsert)


def _assert_written(rec: _Recorder, net, long_, short, today):
    assert rec.upserted is not None, "apply_fill 必须落库"
    assert rec.upserted["net_lots"] == net
    assert rec.upserted["long_lots"] == long_
    assert rec.upserted["short_lots"] == short
    assert rec.upserted["today_lots"] == today


# ---------- C1：平仓净仓方向 ----------

def test_close_long_reduces_net(monkeypatch):
    """持多 +3，卖平 2 → 净仓 +1（绝不能变成 5）。"""
    rec = _Recorder(net=3, long_=3, short=0, today=2, avg=3500.0)
    _install(monkeypatch, rec)
    pos = position_manager.apply_fill(
        real_symbol="RB888", action="CLOSE_TODAY", direction="SELL",
        fill_lots=2, fill_price=3400.0)
    assert pos.net_lots == 1
    _assert_written(rec, net=1, long_=1, short=0, today=0)


def test_close_short_reduces_net(monkeypatch):
    """持空 -5，买平 2 → 净仓 -3（绝不能变成 -7）。"""
    rec = _Recorder(net=-5, long_=0, short=5, today=3, avg=3600.0)
    _install(monkeypatch, rec)
    pos = position_manager.apply_fill(
        real_symbol="RB888", action="CLOSE_YEST", direction="BUY",
        fill_lots=2, fill_price=3550.0)
    assert pos.net_lots == -3
    _assert_written(rec, net=-3, long_=0, short=3, today=3)


def test_close_full_flat(monkeypatch):
    """持多 +2，全平 2 → 净仓 0，成本价失效为 None。"""
    rec = _Recorder(net=2, long_=2, short=0, today=2, avg=3500.0)
    _install(monkeypatch, rec)
    pos = position_manager.apply_fill(
        real_symbol="RB888", action="CLOSE_TODAY", direction="SELL",
        fill_lots=2, fill_price=3400.0)
    assert pos.is_flat
    assert rec.upserted["net_lots"] == 0
    assert rec.upserted["avg_open_price"] is None


# ---------- 开仓（对照，确认未被改坏） ----------

def test_open_long_adds_net(monkeypatch):
    rec = _Recorder(net=0, long_=0, short=0, today=0, avg=None)
    _install(monkeypatch, rec)
    pos = position_manager.apply_fill(
        real_symbol="RB888", action="OPEN", direction="BUY",
        fill_lots=3, fill_price=3500.0)
    assert pos.net_lots == 3
    _assert_written(rec, net=3, long_=3, short=0, today=3)


def test_open_short_adds_net(monkeypatch):
    rec = _Recorder(net=0, long_=0, short=0, today=0, avg=None)
    _install(monkeypatch, rec)
    pos = position_manager.apply_fill(
        real_symbol="RB888", action="OPEN", direction="SELL",
        fill_lots=2, fill_price=3500.0)
    assert pos.net_lots == -2
    _assert_written(rec, net=-2, long_=0, short=2, today=2)


# ---------- M5：开仓累加 today_lots ----------

def test_open_adds_today_lots(monkeypatch):
    """同向加仓时 today_lots 必须同步累加，否则平今/平昨判定失效。"""
    rec = _Recorder(net=2, long_=2, short=0, today=1, avg=3500.0)
    _install(monkeypatch, rec)
    pos = position_manager.apply_fill(
        real_symbol="RB888", action="OPEN", direction="BUY",
        fill_lots=2, fill_price=3600.0)
    assert pos.today_lots == 3
    _assert_written(rec, net=4, long_=4, short=0, today=3)


# ---------- M6：avg=None 时加仓 fail-loud ----------

def test_add_to_existing_without_avg_raises(monkeypatch):
    """已有持仓但成本价缺失 → 加仓必须 fail-loud，禁止猜成本价。"""
    rec = _Recorder(net=2, long_=2, short=0, today=1, avg=None)
    _install(monkeypatch, rec)
    with pytest.raises(ValueError, match="avg_open_price 缺失"):
        position_manager.apply_fill(
            real_symbol="RB888", action="OPEN", direction="BUY",
            fill_lots=2, fill_price=3600.0)


# ---------- 加权平均成本价 ----------

def test_new_trading_day_carries_net_but_resets_today(monkeypatch):
    from datetime import date
    rec = _Recorder(net=3, long_=3, short=0, today=2, avg=3500.0)
    monkeypatch.setattr(position_manager.persistence, "get_position", lambda *a, **k: None)
    monkeypatch.setattr(position_manager.persistence, "get_latest_position",
                        lambda *a, **k: {"net_lots": 3, "long_lots": 3, "short_lots": 0,
                                         "today_lots": 2, "avg_open_price": 3500.0})
    monkeypatch.setattr(position_manager.persistence, "upsert_position", rec.upsert)
    pos = position_manager.apply_fill(
        real_symbol="RB888", action="CLOSE_YEST", direction="SELL", fill_lots=1,
        fill_price=3400.0, snapshot_date=date(2026, 12, 7))
    assert pos.net_lots == 2 and pos.today_lots == 0
    assert rec.upserted["snapshot_date"] == date(2026, 12, 7)


def test_close_rejects_wrong_direction_and_overclose(monkeypatch):
    rec = _Recorder(net=2, long_=2, short=0, today=2, avg=3500.0)
    _install(monkeypatch, rec)
    with pytest.raises(ValueError, match="平仓方向错误"):
        position_manager.apply_fill(
            real_symbol="RB888", action="CLOSE_TODAY", direction="BUY",
            fill_lots=1, fill_price=3400.0)
    with pytest.raises(ValueError, match="超过可平"):
        position_manager.apply_fill(
            real_symbol="RB888", action="CLOSE_TODAY", direction="SELL",
            fill_lots=3, fill_price=3400.0)
    rec.today = 0
    with pytest.raises(ValueError, match="超过今仓"):
        position_manager.apply_fill(
            real_symbol="RB888", action="CLOSE_TODAY", direction="SELL",
            fill_lots=1, fill_price=3400.0)


def test_weighted_avg_on_add(monkeypatch):
    """2 手 @3500 再加 2 手 @3700 → 均价 (2*3500+2*3700)/4 = 3600。"""
    rec = _Recorder(net=2, long_=2, short=0, today=1, avg=3500.0)
    _install(monkeypatch, rec)
    position_manager.apply_fill(
        real_symbol="RB888", action="OPEN", direction="BUY",
        fill_lots=2, fill_price=3700.0)
    assert rec.upserted["avg_open_price"] == 3600.0

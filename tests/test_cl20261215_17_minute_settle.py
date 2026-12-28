# -*- coding: utf-8 -*-
"""CL-20261215-17：分钟源非落定值（在途行/首写残值）修复单测。"""
from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.config import MainContractSpec
from app.ingest import contract_minute_collector as cc_mod
from app.ingest import minute_collector as mc_mod
from app.ingest.contract_minute_collector import _fetch_one as cc_fetch_one
from app.ingest.minute_collector import MinuteCollector, _valid_minute_row

SH = ZoneInfo("Asia/Shanghai")
_REPO = Path(__file__).resolve().parents[1]

SPEC = MainContractSpec(
    symbol="RB888", exchange="SHFE", product="RB", name="螺纹钢",
    unit="元/吨", multiplier=10,
)


def _df_rows(now: datetime) -> list[dict]:
    cur = now.strftime("%Y-%m-%d %H:%M:%S")
    nxt = (now + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
    return [
        {"datetime": cur, "open": 3500, "high": 3502, "low": 3498,
         "close": 3501, "volume": 100, "hold": 1000},
        {"datetime": nxt, "open": 3501, "high": 3503, "low": 3500,
         "close": 3502, "volume": 8, "hold": 1000},
    ]


def test_valid_minute_row_rejects_inprogress_future_label():
    now = datetime.now(SH).replace(second=0, microsecond=0)
    fut = (now + timedelta(minutes=1)).astimezone(timezone.utc)
    cur = now.astimezone(timezone.utc)
    assert _valid_minute_row(fut, 1, 1, 1, 1) is False
    assert _valid_minute_row(cur, 1, 1, 1, 1) is True


def test_fetch_akshare_drops_inprogress_minute(monkeypatch):
    now = datetime.now(SH).replace(second=0, microsecond=0)
    df = pd.DataFrame(_df_rows(now))
    mod = types.ModuleType("akshare")
    mod.futures_zh_minute_sina = lambda **kw: df
    monkeypatch.setitem(sys.modules, "akshare", mod)
    monkeypatch.setattr(mc_mod, "is_collection_window", lambda _dt: True)

    mc = MinuteCollector(None)
    rows = mc._fetch_akshare(SPEC)
    assert len(rows) == 1, rows
    assert rows[0]["ts"] == now.astimezone(timezone.utc)
    assert rows[0]["volume"] == 100


def test_tally_exposes_latest_ohlc_for_settlement():
    mc = MinuteCollector(None)
    t1 = datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 15, 9, 31, tzinfo=timezone.utc)
    rows = [
        {"symbol": "RB888", "ts": t1, "open": 1, "high": 2, "low": 0.5,
         "close": 1.5, "src": "akshare_1min"},
        {"symbol": "RB888", "ts": t2, "open": 2, "high": 3, "low": 1,
         "close": 2.5, "src": "akshare_1min"},
    ]
    mc._tally(rows, len(rows), 0, False)
    assert mc.collected_symbol_ohlc()["RB888"] == (t2, 2.0, 3.0, 1.0, 2.5)
    assert mc.collected_symbol_latest()["RB888"] == t2


def test_contract_fetch_drops_inprogress_minute(monkeypatch):
    now = datetime.now(SH).replace(second=0, microsecond=0)
    df = pd.DataFrame(_df_rows(now))
    mod = types.ModuleType("akshare")
    mod.futures_zh_minute_sina = lambda **kw: df
    monkeypatch.setitem(sys.modules, "akshare", mod)
    # CL-20261228-12：本测试在任意墙钟运行，隔离写入侧时段门以专测在途行过滤。
    monkeypatch.setattr(cc_mod, "is_collection_window", lambda _dt: True)

    sym, rows, err = cc_fetch_one({
        "symbol": "RB2705", "exchange": "SHFE", "variety_code": "RB",
    })
    assert err is None, err
    assert sym == "RB2705"
    assert len(rows) == 1, rows
    assert rows[0]["ts"] == now.astimezone(timezone.utc)
    assert rows[0]["src"] == "akshare_1min_contract"


class _Ctx:
    def __init__(self, rows=None):
        self._rows = rows if rows is not None else [(0,)]

    def rows(self, sql, **params):
        return self._rows

    def scalar(self, sql, **params):
        return None


def test_minute_value_settled_guard_wiring_present():
    sys.path.insert(0, str(_REPO / "scripts" / "ops"))
    import guard_invariants as gi
    ok, label, obs, detail = gi._c_5m_minute_value_settled(_Ctx())
    assert ok, f"{label}: {obs} {detail}"
    assert "no_future_rows=Y" in obs
    assert "mb_settle_gate=Y" in obs and "hot_settle_gate=Y" in obs


def test_minute_value_settled_guard_catches_future_rows():
    sys.path.insert(0, str(_REPO / "scripts" / "ops"))
    import guard_invariants as gi
    ok, _label, obs, detail = gi._c_5m_minute_value_settled(_Ctx(rows=[(3,)]))
    assert not ok and "no_future_rows" in detail, f"{obs} {detail}"

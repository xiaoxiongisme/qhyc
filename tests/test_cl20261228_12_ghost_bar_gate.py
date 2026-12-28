# -*- coding: utf-8 -*-
"""CL-20261228-12：按 bar 自身时间戳的写入侧时段门（幽灵 bar 防复发）。"""
from __future__ import annotations

import ast
import sys
import types
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from app.ingest import contract_minute_collector as cc_mod
from app.ingest.trading_window import is_collection_window

SH = ZoneInfo("Asia/Shanghai")
_REPO = Path(__file__).resolve().parents[1]


def test_mon_midnight_ghost_bar_rejected():
    assert is_collection_window(datetime(2026, 12, 28, 0, 0, tzinfo=SH)) is False
    assert is_collection_window(datetime(2026, 12, 25, 22, 0, tzinfo=SH)) is True
    assert is_collection_window(datetime(2026, 12, 26, 1, 0, tzinfo=SH)) is True
    assert is_collection_window(datetime(2026, 12, 27, 0, 0, tzinfo=SH)) is False


def test_contract_fetch_drops_mon_midnight_ghost(monkeypatch):
    df = pd.DataFrame([
        {"datetime": "2026-12-28 00:00:00", "open": 17970, "high": 17975,
         "low": 17960, "close": 17970, "volume": 17, "hold": 12048},
        {"datetime": "2026-12-25 22:00:00", "open": 18000, "high": 18010,
         "low": 17990, "close": 18005, "volume": 100, "hold": 12000},
    ])
    mod = types.ModuleType("akshare")
    mod.futures_zh_minute_sina = lambda **kw: df
    monkeypatch.setitem(sys.modules, "akshare", mod)
    sym, rows, err = cc_mod._fetch_one({
        "symbol": "AD2702", "exchange": "CZCE", "variety_code": "AD",
    })
    assert err is None, err
    assert len(rows) == 1, rows
    assert rows[0]["ts"].astimezone(SH).strftime("%Y-%m-%d %H:%M") == "2026-12-25 22:00"


def test_writer_gate_wired_in_both_chains():
    for rel in ("app/ingest/contract_minute_collector.py",
                "scripts/ops/extend_index_8888.py"):
        tree = ast.parse((_REPO / rel).read_text(encoding="utf-8"))
        assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == "is_collection_window" for n in ast.walk(tree)), rel

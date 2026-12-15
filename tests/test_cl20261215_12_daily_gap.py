# -*- coding: utf-8 -*-
"""CL-20261215-12：日频链路对 spot_basis 未覆盖品种的断供修复单测。"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


class _Res:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def fetchall(self):
        return self._rows

    def all(self):
        return self._rows

    def scalar(self):
        return self._scalar


def _load_refresh_map():
    path = _REPO / "scripts" / "refresh_main_contract_map.py"
    spec = importlib.util.spec_from_file_location("mcm_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_stale_existing_product_still_gets_oi_inferred():
    """未进 spot_basis 的品种无论 map 是否已有历史行/近期行，都必须继续走 OI 推断。"""
    mcm = _load_refresh_map()

    class _Sess:
        def execute(self, q, params=None):
            s = " ".join(str(q).split())
            if "FROM spot_basis" in s:
                return _Res(rows=[("RB", date(2026, 12, 15), "RB2705"),
                                  ("CU", date(2026, 12, 15), "CU2701")])
            if "FROM futures_symbol" in s:
                return _Res(rows=[("RB", "SHFE", 1), ("AO", "SHFE", 1),
                                  ("CU", "SHFE", 1), ("PK", "CZCE", 1)])
            if "FROM main_contract_map" in s:
                return _Res(rows=[("RB", date(2026, 12, 15)),
                                  ("CU", date(2026, 12, 15)),
                                  ("AO", date(2026, 12, 15)),
                                  ("PK", date(2026, 9, 30))])
            if "FROM contract_daily" in s:
                pfx = str(params.get("pfx", ""))
                if pfx.startswith("ao"):
                    return _Res(rows=[("ao2701", date(2026, 12, 14), 1000),
                                      ("ao2702", date(2026, 12, 15), 2000)])
                if pfx.startswith("pk"):
                    return _Res(rows=[("pk2703", date(2026, 12, 15), 3000)])
                if pfx.startswith("cu"):
                    return _Res(rows=[("cu2701", date(2026, 12, 15), 999)])
                return _Res()
            return _Res()

    out = mcm.derive_rows(_Sess(), since=date(2026, 12, 15))
    ao = [r for r in out if r["product"] == "AO"]
    pk = [r for r in out if r["product"] == "PK"]
    assert ao and ao[0]["src"] == "oi_inferred", "近期已有 map 行但缺 spot_basis 的 AO 仍须 OI 推断"
    assert pk and pk[0]["src"] == "oi_inferred", "历史停更的 PK 仍须 OI 推断"
    assert all(not (r["product"] == "CU" and r["src"] == "oi_inferred") for r in out), \
        "被近期 spot_basis 覆盖的 CU 不再走 OI 推断"


def test_contract_bars_falls_back_to_universe_for_missing_products(monkeypatch):
    import app.ingest.contract_bars as cb

    fetched: list[tuple[str, str]] = []

    def fake_fetch(symbol, days=90, exchange=""):
        fetched.append((symbol, exchange))
        return [{"symbol": symbol, "trade_date": date(2026, 12, 15)}]

    monkeypatch.setattr(cb, "fetch_sina_contract_daily", fake_fetch)
    monkeypatch.setattr(cb, "upsert_contract_daily", lambda s, rows: len(rows))

    class _Sess:
        def execute(self, q, params=None):
            s = " ".join(str(q).split())
            if "FROM spot_basis" in s:
                return _Res(rows=[("RB", "RB2701", "RB2705")])
            if "FROM futures_symbol" in s:
                return _Res(rows=[("RB", "SHFE"), ("AO", "SHFE")])
            if "contract_universe" in s:
                return _Res(rows=[("AO", "AO2702"), ("AO", "AO2701")])
            return _Res()

        def commit(self):
            pass

        def rollback(self):
            pass

    stats = cb.collect_contract_bars(_Sess())
    assert fetched == [
        ("AO2701", "SHFE"), ("AO2702", "SHFE"),
        ("RB2701", "SHFE"), ("RB2705", "SHFE"),
    ]
    assert stats["contracts"] == 4 and stats["rows"] == 4
    assert not stats["errors"]

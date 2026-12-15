# -*- coding: utf-8 -*-
"""CL-20261215-16：无 spot_basis 品种的 map.underlying 对齐 888 实际跟随 + 低置信回落。"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


class _Res:
    def __init__(self, rows=None):
        self._rows = rows or []

    def fetchall(self):
        return self._rows

    def all(self):
        return self._rows

    def scalar(self):
        return None


def _load_refresh_map():
    path = _REPO / "scripts" / "refresh_main_contract_map.py"
    spec = importlib.util.spec_from_file_location("mcm_cl16_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_oi_map_follows_888_empirical_tracking():
    """OI 推断已换月到 LU2701，但 888 分钟线实证仍跟 LU2612 → map 取 LU2612。"""
    mcm = _load_refresh_map()

    class _Sess:
        def execute(self, q, params=None):
            s = " ".join(str(q).split())
            if "FROM spot_basis" in s:
                return _Res([("RB", date(2026, 10, 27), "RB2705")])
            if "FROM futures_symbol" in s:
                return _Res([("RB", "SHFE", 1), ("LU", "SHFE", 1)])
            if "FROM contract_daily" in s:
                return _Res([
                    ("lu2612", date(2026, 10, 22), 50000),
                    ("lu2701", date(2026, 10, 22), 90000),
                    ("lu2612", date(2026, 10, 23), 50000),
                    ("lu2701", date(2026, 10, 23), 90000),
                    ("lu2612", date(2026, 10, 26), 68932),
                    ("lu2701", date(2026, 10, 26), 77752),
                    ("lu2612", date(2026, 10, 27), 54917),
                    ("lu2701", date(2026, 10, 27), 79110),
                ])
            if "FROM l0_raw.minute_bar" in s:
                t0 = str((params or {}).get("t0", ""))
                if t0.startswith(("2026-10-22", "2026-10-23",
                                  "2026-10-26", "2026-10-27")):
                    return _Res([
                        ("LU", "LU2612", 225, 0.0, 6179.72, 4, 1),
                        ("LU", "LU2701", 225, 192.8133, 6179.72, 4, 2),
                    ])
                return _Res()
            if "FROM l3_ref.main_contract_map" in s:
                return _Res([("LU", "LU2701")])
            return _Res()

    out = mcm.derive_rows(_Sess(), since=date(2026, 10, 26))
    lu = {r["trade_date"]: r for r in out if r["product"] == "LU"}
    assert set(lu) == {date(2026, 10, 26), date(2026, 10, 27)}
    for d in (date(2026, 10, 26), date(2026, 10, 27)):
        assert lu[d]["underlying"] == "LU2612", "888 实证跟旧合约，map 不得指向 OI 已穿越的新月"
        assert lu[d]["src"] == "oi_inferred"
        assert lu[d]["change_flag"] is False


def test_low_conf_gap_keeps_oi_map():
    """888 分钟线缺测/低置信时不得覆盖 OI 推断（回落保持 map 原值）。"""
    mcm = _load_refresh_map()

    class _Sess:
        def execute(self, q, params=None):
            s = " ".join(str(q).split())
            if "FROM spot_basis" in s:
                return _Res([("RB", date(2026, 11, 4), "RB2705")])
            if "FROM futures_symbol" in s:
                return _Res([("RB", "SHFE", 1), ("SC", "INE", 1)])
            if "FROM contract_daily" in s:
                return _Res([
                    ("sc2612", date(2026, 11, 3), 30000),
                    ("sc2705", date(2026, 11, 3), 1000),
                    ("sc2612", date(2026, 11, 4), 22035),
                    ("sc2705", date(2026, 11, 4), 500),
                ])
            if "FROM l0_raw.minute_bar" in s:
                # 远月 SC2705 相对 MAD=0.049 > CONF_MAX，被 _drop_low_conf 丢弃
                return _Res([("SC", "SC2705", 208, 33.3831, 676.8507, 6, 1)])
            if "FROM l3_ref.main_contract_map" in s:
                return _Res([("SC", "SC2612")])
            return _Res()

    out = mcm.derive_rows(_Sess(), since=date(2026, 11, 4))
    sc = [r for r in out if r["product"] == "SC"]
    assert sc and sc[0]["underlying"] == "SC2612"

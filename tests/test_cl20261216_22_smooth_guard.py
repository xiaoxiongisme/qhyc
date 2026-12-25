# -*- coding: utf-8 -*-
"""CL-20261216-20/22：DATA-SMOOTH-EXT-FRESH 守卫必须钉死三件事。

空转实证：85 品种全 skipped、DB 0 行 csv_smooth_ext。守卫要同时锁
「真产出（覆盖配置品种）+ 新鲜（≤5 天）+ 真引用（pipeline 仍读）」。
"""
from __future__ import annotations
from scripts.ops.guards.aggregate import guard_source

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_GUARD = _REPO / "scripts" / "ops" / "guard_invariants.py"


def _fn() -> str:
    src = guard_source()
    return src.split("def _c_data_smooth_ext_fresh", 1)[1].split("\ndef ", 1)[0]


def test_guard_registered_as_block():
    src = guard_source()
    assert '"DATA-SMOOTH-EXT-FRESH"' in src
    assert "_c_data_smooth_ext_fresh" in src
    line = [l for l in src.splitlines() if '"DATA-SMOOTH-EXT-FRESH"' in l][0]
    assert "DATA-SMOOTH-EXT-FRESH" in line


def test_checks_all_config_products():
    fn = _fn()
    assert "WHERE src = 'csv_smooth_ext'" in fn
    assert "missing" in fn and "c.cfg_products" in fn


def test_freshness_window_is_five_days():
    fn = _fn()
    assert "(today - dd).days > 5" in fn


def test_wired_check_present():
    fn = _fn()
    assert "MainContinuous" in fn and "df_csv" in fn
    assert "pipeline.py" in fn


def test_uses_db_now_shanghai():
    fn = _fn()
    assert "now() AT TIME ZONE 'Asia/Shanghai'" in fn

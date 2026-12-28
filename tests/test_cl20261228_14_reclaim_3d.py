# -*- coding: utf-8 -*-
"""CL-20261228-14：3 天窗口幂等重采的首根保护（防误标/防写回）。"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.ingest.minute_collector import _mask_first_cumulative

SH = ZoneInfo("Asia/Shanghai")
_REPO = Path(__file__).resolve().parents[1]


def _day_rows(day, start_hm="09:01"):
    base = datetime.strptime(f"{day} {start_hm}", "%Y-%m-%d %H:%M").replace(tzinfo=SH)
    out = []
    for i in range(40):
        out.append({
            "ts": base + timedelta(minutes=i),
            "volume": 100000 if i == 0 else 100,
            "caliber_vol": "single_side",
        })
    return out


def test_mask_only_day_session_0901():
    rows = _day_rows("2026-12-28", "09:01")
    assert _mask_first_cumulative(rows) == 1
    assert rows[0]["volume"] == 0
    assert rows[0]["caliber_vol"] == "first_cumulative_excluded"


def test_full_window_night_start_not_mislabeled():
    rows = _day_rows("2026-12-23", "21:13")
    assert _mask_first_cumulative(rows) == 0
    assert rows[0]["volume"] == 100000
    assert rows[0]["caliber_vol"] == "single_side"


def test_upsert_guards_excluded_first_bar():
    src = (_REPO / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    has_excl = any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "is_distinct_from"
        and any(isinstance(a, ast.Constant)
                and a.value == "first_cumulative_excluded" for a in n.args)
        for n in ast.walk(tree)
    )
    assert has_excl, "_upsert 缺首根剔除标记保护"

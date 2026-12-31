# -*- coding: utf-8 -*-
"""CL-20261231-04：DATA-L0-FIRST-BAR-CUMULATIVE 窗口截断假阳根因与口径对齐单测。"""
from __future__ import annotations

from pathlib import Path

from scripts.ops.guards.data import FIRST_BAR_CUMULATIVE_SQL


ROOT = Path(__file__).resolve().parents[1]


def _hit(first: float, med: float, tot: float, cvol: str = "single_side") -> bool:
    """与守卫 SQL 逐位一致的判据（完整自然日 + 09:01 日盘首根）。"""
    return (first > 10 * max(med, 1) and first > 0.25 * max(tot, 1)
            and (first > 0 or cvol != "first_cumulative_excluded"))


def test_sql_anchored_to_day_session_first_bar():
    sql = FIRST_BAR_CUMULATIVE_SQL
    assert "t = '09:01:00'" in sql
    assert "date_trunc('day', now() AT TIME ZONE 'Asia/Shanghai')" in sql
    assert "row_number()" not in sql
    assert "now() - interval '7 days'" not in sql


def test_real_20261224_night_bar_not_false_positive():
    """AO888/C888 12-24 完整自然日口径下 21:01 夜盘首根非累计量。"""
    assert not _hit(24459, 72, 103069), "AO888 12-24 夜盘首根被误判"
    assert not _hit(67644, 685, 541670), "C888 12-24 夜盘首根被误判"
    # 09:01 日盘首根同样不满足判据
    assert not _hit(1728, 72, 103069)
    assert not _hit(4171, 685, 541670)


def test_old_truncated_window_falsification():
    """旧自然时刻截断窗口把 21:01 当 rn=1 并缩小分母，必然制造 2 行假阳。"""
    assert _hit(24459, 121, 73033), "旧口径未能复现 AO888 假阳"
    assert _hit(67644, 396, 257068), "旧口径未能复现 C888 假阳"


def test_true_cumulative_first_bar_still_detected():
    """盘立方锚点 CF888 2026-12-21 09:01 真实累计量仍须命中。"""
    assert _hit(175475, 8283, 259896)
    assert not _hit(0, 8283, 259896, "first_cumulative_excluded")


def test_collector_first_bar_rule_alignment():
    src = (ROOT / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    # CL-20261231-05：采集侧改为按自然日显式定位 09:01 并输出起点截断审计，
    # 不再依赖 grp[0] 是否 09:01 的静默跳过。
    assert '"09:01" < fhm < "15:00"' in src
    assert "def first_cumulative_audit(" in src
    assert "def assert_first_cumulative_start_boundary(" in src
    assert "_mask_first_cumulative(" in src

# -*- coding: utf-8 -*-
"""CL-20261231-04：DATA-L0-FIRST-BAR-CUMULATIVE 窗口截断假阳根因与口径对齐单测。"""
from __future__ import annotations

from pathlib import Path

from scripts.ops.guards.data import (
    FIRST_BAR_CUMULATIVE_SQL,
    FIRST_CUM_BOUNDARY_AUDIT_SQL,
)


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


def test_boundary_audit_sql_stratified_by_mode_not_flooded_by_realtime():
    """CL-20270101-06：按模式分层取数，消除高频 realtime 挤出 full_window 的采样假阳。"""
    sql = FIRST_CUM_BOUNDARY_AUDIT_SQL
    assert "PARTITION BY extra->>'full_window' ORDER BY run_at DESC" in sql
    assert "WHERE rn <= 10" in sql
    assert "jsonb_typeof(extra->'first_cum_boundary') = 'object'" in sql
    assert "date_trunc('day', now() AT TIME ZONE 'Asia/Shanghai')" in sql
    assert "ORDER BY run_at DESC LIMIT 10" not in sql
    # 判据不放宽：仍要求双路径 + 截断日覆盖成立 + 零泄露
    guard_src = (ROOT / "scripts/ops/guards/data.py").read_text(encoding="utf-8")
    assert 'if not {"full_window", "realtime"}.issubset(b_modes):' in guard_src
    assert "if b.get(\"missing_start_days\") or b.get(\"leaked_days\")" in guard_src
    assert "if b.get(\"truncated_start_days\") and b.get(\"covered_days\")" in guard_src


def test_stratified_sampling_reproduces_old_false_positive_and_detects_missing_mode():
    """复现组：旧 LIMIT 10 必漏 full_window；实验组：分层含双路径；缺任一模式仍 FAIL。"""
    fw = {"fw": "true", "boundary": {"truncated_start_days": 17, "covered_days": ["X"],
                                     "missing_start_days": [], "leaked_days": []}}
    rt = {"fw": "false", "boundary": {"truncated_start_days": 53, "covered_days": ["X"],
                                      "missing_start_days": [], "leaked_days": []}}
    rows = [fw] + [rt] * 15  # rows 按 run_at 升序：1 条较早 full_window + 15 条较新 realtime

    def modes_of(sample):
        return {"full_window" if r["fw"] == "true" else "realtime" for r in sample}

    old_sample = rows[-10:]  # ORDER BY run_at DESC LIMIT 10 → 取最新 10 条（全是 realtime）
    assert not {"full_window", "realtime"}.issubset(modes_of(old_sample)), "旧口径未复现假阳"
    per_mode: dict[str, int] = {}
    stratified = []
    for r in reversed(rows):  # 按 run_at DESC 每个模式各取最近 10 条
        n = per_mode.get(r["fw"], 0) + 1
        per_mode[r["fw"]] = n
        if n <= 10:
            stratified.append(r)
    assert {"full_window", "realtime"}.issubset(modes_of(stratified)), "实验组未覆盖双路径"
    # 反向证伪：任一模式完全缺失时，分层采样也必须 FAIL（非空集假等价）
    for only in ([fw], [rt]):
        assert not {"full_window", "realtime"}.issubset(modes_of(only))

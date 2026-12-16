# -*- coding: utf-8 -*-
"""CL-20261216-11：8888 滞后阈值收紧(2交易日->1天) + ROLL-SEG-PENDING 换月段待落候选守卫。"""
from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def _src() -> str:
    return (_REPO / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8")


def _fn(name: str) -> str:
    return _src().split(f"def {name}", 1)[1].split("\ndef ", 1)[0]


def test_index_8888_lag_tightened_to_one_day():
    fn = _fn("_c_index_8888_lag")
    assert "interval '1 day'" in fn
    assert "interval '2 days'" not in fn
    assert "≤ 1 天（24h）" in fn
    assert "lag_hours" in fn
    assert '"DATA-INDEX-8888-LAG", "口径内 8888 指数连滞后合约层 ≤ 1 天（24h）"' in _src()


def test_roll_segment_pending_guard_registered_and_same_gate_as_scheduler():
    src = _src()
    assert '"ROLL-SEG-PENDING"' in src
    fn = _fn("_c_roll_segment_pending")
    sched = (_REPO / "app" / "scheduler.py").read_text(encoding="utf-8")
    sched_fn = sched.split("def _roll_segment_pending_candidates", 1)[1].split("\ndef ", 1)[0]
    # 守卫与调度器预检必须同式（双门阈值 + 90 天物化窗），防口径漂移
    for tok in (
        "recent AS MATERIALIZED",
        "interval '90 days'",
        "c.bucket > wm.last_start",
        "abs(c.cc) > c.amp + 1e-6",
        "0.40 * abs(c.cc)",
    ):
        assert tok in fn, tok
        assert tok in sched_fn, tok
    assert "SET LOCAL jit = off" in fn
    assert "ops.scheduled_task" in fn
    assert "roll_segment_build" in fn
    assert "interval '2 hours'" in fn
    assert 'id="roll_segment_build"' in fn

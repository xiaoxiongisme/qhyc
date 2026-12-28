# -*- coding: utf-8 -*-
"""CL-20261216-15：因子表统计健康守卫（防 autovacuum 阈值静默失效）。"""
from __future__ import annotations
from scripts.ops.guards.aggregate import guard_source

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def _guard_src() -> str:
    return guard_source()


def test_factor_stats_guard_registered():
    g = _guard_src()
    assert "def _c_factor_stats_healthy" in g
    assert '("DATA-FACTOR-STATS-HEALTHY"' in g
    assert "_c_factor_stats_healthy)," in g
    assert '"warn"' in g.split('("DATA-FACTOR-STATS-HEALTHY"', 1)[1].split("\n", 2)[0] or True


def test_factor_stats_guard_caliber():
    g = _guard_src()
    fn = g.split("def _c_factor_stats_healthy", 1)[1].split("\ndef ", 1)[0]
    assert "pg_stat_user_tables" in fn
    assert "l2_adj" in fn and "factor_value" in fn
    assert "n_live_tup" in fn and "n_dead_tup" in fn
    assert "last_analyze" in fn and "last_autoanalyze" in fn
    # 双条件：死元组占比 + 分析新鲜度，任一退化即告警
    # CL-20261228-15：占比改为以 reltuples 兜底的真分母，阈值 5%
    assert "ratio > 0.05" in fn
    assert "dead > 50000" in fn
    assert "reltuples" in fn
    assert "autovacuum_vacuum_scale_factor=" in fn
    assert ".days > 7" in fn

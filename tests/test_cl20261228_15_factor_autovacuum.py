# -*- coding: utf-8 -*-
"""CL-20261228-15：因子表表级 autovacuum 调优 + 守卫分母改 reltuples。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.ops.guards.data import _c_factor_stats_healthy

_REPO = Path(__file__).resolve().parents[1]
_NOW = datetime.now(timezone.utc)
_GOOD_OPTS = (
    "autovacuum_vacuum_scale_factor=0.002,"
    "autovacuum_analyze_scale_factor=0.002"
)


class _FakeCtx:
    def __init__(self, row):
        self._row = row

    def rows(self, sql, **params):
        return [self._row]

    def scalar(self, sql, **params):
        return _NOW


def test_migration_146_table_params():
    sql = (_REPO / "migrations" / "146_factor_autovacuum_tuning.sql").read_text(
        encoding="utf-8")
    for t in ("l2_adj.factor_value", "l1_mkt.member_position_rank_summary",
              "l3_ref.dim_main_contract_inferred", "l0_raw.spot_basis",
              "l0_raw.warehouse_receipt", "ops.scheduled_task_run"):
        assert f"ALTER TABLE {t} SET (" in sql
    assert sql.count("autovacuum_vacuum_scale_factor =") == 6
    assert sql.count("autovacuum_analyze_scale_factor =") == 6
    assert "autovacuum_vacuum_scale_factor = 0.002" in sql


def test_guard_uses_reltuples_denominator_not_reset_live_tup():
    # 统计被重置后 n_live_tup 极小（424），分母该用 reltuples 兜底：
    # 真实占比 6448/(2834694+6448)=0.23%，而非 6448/(424+6448)=93.8%
    row = (424, 6448, _NOW - timedelta(days=1), None, 2834694, _GOOD_OPTS)
    ok, _label, obs, detail = _c_factor_stats_healthy(_FakeCtx(row))
    assert ok, detail
    assert "0.2%" in obs and "reltuples=2834694" in obs


def test_guard_flags_missing_table_autovacuum_params():
    row = (424, 6448, _NOW - timedelta(days=1), None, 2834694, "")
    ok, _label, _obs, detail = _c_factor_stats_healthy(_FakeCtx(row))
    assert not ok
    assert "表级 autovacuum 参数缺失" in detail


def test_guard_flags_dead_over_line_and_never_analyzed():
    row3 = (424, 190000, _NOW - timedelta(days=1), None, 2834694, _GOOD_OPTS)
    ok3, _l, _o, d3 = _c_factor_stats_healthy(_FakeCtx(row3))
    assert not ok3 and "超过健康线" in d3

    row4 = (424, 0, None, None, 2834694, _GOOD_OPTS)
    ok4, _l, _o, d4 = _c_factor_stats_healthy(_FakeCtx(row4))
    assert not ok4 and "从未 ANALYZE" in d4


def test_migration_147_refines_mid_size_tables():
    sql = (_REPO / "migrations" / "147_factor_autovacuum_tuning_fix.sql").read_text(
        encoding="utf-8")
    for t in ("l1_mkt.member_position_rank_summary", "l3_ref.dim_main_contract_inferred",
              "l0_raw.spot_basis", "l0_raw.warehouse_receipt"):
        assert f"ALTER TABLE {t} SET (" in sql
    body = "\n".join(l for l in sql.splitlines() if not l.lstrip().startswith("--"))
    assert body.count("autovacuum_vacuum_scale_factor = 0.01") == 4
    # factor_value / scheduled_task_run 维持 146 的参数，不在 147 覆盖
    assert "factor_value" not in body and "scheduled_task_run" not in body

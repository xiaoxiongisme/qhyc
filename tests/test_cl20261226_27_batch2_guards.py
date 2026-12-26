# -*- coding: utf-8 -*-
"""CL-20261226-27/28/29：批 2 守卫 fail-closed、退役断言与排程契约测试。"""
from __future__ import annotations

import ast
from pathlib import Path

from scripts.ops import guard_invariants as gi
from scripts.ops.guards.ops_schedule import _c_schedule_parity
from scripts.ops.guards.scope import _c_index_in_scope

_REPO = Path(__file__).resolve().parents[1]


class _FakeCtx:
    def __init__(self, scalars=None, rows_map=None):
        self._scalars = scalars or {}
        self._rows_map = rows_map or {}

    def scalar(self, sql, **kw):
        for k, v in self._scalars.items():
            if k in sql:
                return v
        return None

    def rows(self, sql, **kw):
        for k, v in self._rows_map.items():
            if k in sql:
                return v
        return []


def test_index_in_scope_zero_is_fail_closed():
    ctx = _FakeCtx(scalars={"2026-11": "2026-11-09", "l3_ref.v_tradable_scope": 0})
    # K09/K17 与 K13 SQL 不含表名时按返回顺序兜底：直接构造精确桩
    class _C:
        def __init__(self):
            self.calls = 0

        def scalar(self, sql, **kw):
            self.calls += 1
            return 0 if self.calls >= 2 else "2026-11-09"

        def rows(self, sql, **kw):
            raise AssertionError("fail-closed 不应再查违规行")

    ok, _label, obs, det = _c_index_in_scope(_C())
    assert ok is False
    assert "fail-closed" in obs and "8888" in det


def test_s2_flat_start_retired_from_registry():
    keys = [k for k, _, _, _ in gi.INVARIANTS]
    assert "S2-FLAT-START" not in keys
    assert not hasattr(gi, "_c_s2_flat_start")


def test_scheduler_has_no_fusion_add_job_and_factor_b_at_1915():
    from app.jobs.source_tree import count_job_declarations, find_job_declaration, trigger_of_decl
    found_fusion = count_job_declarations(_REPO, "fusion_scan")
    node = find_job_declaration(_REPO, "factor_value_b_daily")
    assert node is not None
    trig = trigger_of_decl(node)
    fb_trigger = {kw.arg: kw.value.value for kw in trig.keywords
                  if kw.arg in ("hour", "minute") and isinstance(kw.value, ast.Constant)}
    assert found_fusion == 0
    assert fb_trigger == {"hour": 19, "minute": 15}


def test_schedule_parity_pins_retirement():
    rows = {
        "FROM ops.scheduled_task WHERE task_id = ANY": [
            ("v5x_scan", "5,35 * * * *", "apscheduler", "5,35 * * * *"),
            ("v5x_snapshot", "20 15 * * 0-4", "apscheduler", "CronTrigger(day_of_week=mon-fri, hour=15, minute=20)"),
        ],
        "WHERE task_id = 'fusion_scan'": [(False,)],
    }
    ok, _l, obs, det = _c_schedule_parity(_FakeCtx(rows_map=rows))
    assert ok, det
    assert "fusion_add_job=0" in obs and "fusion_scan.enabled=False" in obs

    # S3 负向：字典 schedule 与代码节奏不一致（如中午 12:00）必须红
    bad_sched = dict(rows)
    bad_sched["FROM ops.scheduled_task WHERE task_id = ANY"] = [
        ("v5x_scan", "5,35 * * * *", "apscheduler", "5,35 * * * *"),
        ("v5x_snapshot", "0 12 * * 0-4", "apscheduler", "CronTrigger(day_of_week=mon-fri, hour=15, minute=20)"),
    ]
    ok_bad, _, _, det_bad = _c_schedule_parity(_FakeCtx(rows_map=bad_sched))
    assert ok_bad is False and "v5x_snapshot" in det_bad

    bad_rows = dict(rows)
    bad_rows["WHERE task_id = 'fusion_scan'"] = [(True,)]
    ok2, _, _, det2 = _c_schedule_parity(_FakeCtx(rows_map=bad_rows))
    assert ok2 is False and "未停用" in det2

# -*- coding: utf-8 -*-
"""CL-20270101-07 · V5X 整体退役后的守卫口径回归。

对应 2027-01-01 用户拍板「V5X 已不用、当前策略 S2」后的守卫冲突：
3 条 V5X 自动作业置 enabled=false 后，V5X-SIGNAL-COMPLETENESS 硬断言
``v5x_backfill.enabled=true`` 判红。按 CL-20261212-07 对 v5x_hourly_brief
的既定范式同步口径：

  · V5X-SIGNAL-COMPLETENESS：字典行存在即合法，disabled 为正确物理下线态；
    缺行仍 FAIL（fail-closed，保可恢复性、防物理删行绕过）。
  · STRATEGY-PRIMARY-PUSH-S2：字典层扩展至 V5X 四条自动作业，要求每行都存在
    且 enabled=false，防「V5X 作业复活」与「删行糊绿」。

二者组合闭环，既不 WAIVE、也不放宽阈值。
"""
from __future__ import annotations

import pytest

from scripts.ops.guards.misc_v5x import (
    _c_strategy_primary_push_s2,
    _c_v5x_signal_backfill_wired,
)


V5X_RETIRED = (
    "v5x_hourly_brief",
    "v5x_close_scan",
    "v5x_backfill",
    "v5x_snapshot",
)
S2_ACTIVE = ("five_min_s2_brief", "five_min_s2_eod", "five_min_s2_scan")
SWITCHES = {
    "v5x_live_enabled": False,
    "fusion_v34_live_enabled": False,
    "five_min_s2_push_enabled": True,
    "five_min_s2_sim_enabled": True,
    "five_min_s2_near_enabled": False,
}


class _RetireCtx:
    """合成此刻字典/开关态；不连生产 DB，纯内存判定。"""

    def __init__(self, overrides=None, missing=()):
        self.tasks = {k: False for k in V5X_RETIRED}
        self.tasks.update({k: True for k in S2_ACTIVE})
        self.tasks["ingest_pre_night"] = True
        self.switches = dict(SWITCHES)
        self.schedule = {"ingest_pre_night": "0 20 * * *"}
        self.executor = {"v5x_backfill": "v5x_signal_backfill"}
        if overrides:
            self.tasks.update(overrides.get("tasks", {}))
            self.switches.update(overrides.get("switches", {}))
        for k in missing:
            self.tasks.pop(k, None)

    def rows(self, sql: str, **kw):
        if "cfg_feature_switch" in sql:
            return [(k, v) for k, v in self.switches.items()]
        if "SELECT enabled, executor FROM ops.scheduled_task" in sql:
            if "v5x_backfill" not in self.tasks:
                return []
            return [(self.tasks["v5x_backfill"],
                     self.executor.get("v5x_backfill", ""))]
        if "SELECT schedule FROM ops.scheduled_task" in sql:
            return [(self.schedule["ingest_pre_night"],)]
        if "SELECT task_id, enabled FROM ops.scheduled_task" in sql:
            return [(k, v) for k, v in self.tasks.items()
                    if k in V5X_RETIRED or k in S2_ACTIVE]
        raise AssertionError(f"未预期的 SQL: {sql}")

    def scalar(self, sql: str, **kw):
        raise AssertionError(f"未预期的 scalar SQL: {sql}")


def test_v5x_retired_state_both_guards_pass():
    ctx = _RetireCtx()
    ok1, _, obs1, detail1 = _c_v5x_signal_backfill_wired(ctx)
    assert ok1, detail1
    assert "disabled(V5X已下线)" in obs1
    assert "sched=on" not in obs1
    ok2, _, obs2, detail2 = _c_strategy_primary_push_s2(ctx)
    assert ok2, detail2
    assert "v5x=off" in obs2 and "s2=on" in obs2


@pytest.mark.parametrize("task_id", V5X_RETIRED)
def test_v5x_job_revival_fails_s2_primary(task_id):
    """任一 V5X 自动作业复活必须被 STRATEGY-PRIMARY-PUSH-S2 当场拦下。"""
    ok, _, _, detail = _c_strategy_primary_push_s2(_RetireCtx({"tasks": {task_id: True}}))
    assert not ok
    assert task_id in detail


@pytest.mark.parametrize("task_id", V5X_RETIRED)
def test_v5x_row_delete_fails_s2_primary(task_id):
    """物理删行不得成为糊绿捷径（缺行破坏可恢复性，仍 FAIL）。"""
    ok, _, _, detail = _c_strategy_primary_push_s2(_RetireCtx(missing=(task_id,)))
    assert not ok
    assert f"缺 {task_id} 行" in detail


def test_backfill_row_delete_still_fails_signal_completeness():
    ok, _, _, detail = _c_v5x_signal_backfill_wired(_RetireCtx(missing=("v5x_backfill",)))
    assert not ok
    assert "缺 v5x_backfill" in detail

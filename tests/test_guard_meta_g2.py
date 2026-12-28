# -*- coding: utf-8 -*-
"""G-2 guard_kind 元数据、MILESTONE 自动归档与真空 fail-closed 收口测试。"""
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from scripts.ops.guard_meta import GUARD_META, GuardMeta, match_expected_skip, validate_guard_meta
from scripts.ops.milestone_archive import is_milestone_active, partition_active_invariants
from scripts.ops.guard_invariants import INVARIANTS
from scripts.ops.guards import misc_5m, misc, misc_roll, scope
from scripts.ops.guards.common import Ctx


class _EmptySQLCtx:
    whitelist: set[str] = set()
    cfg_products: set[str] = set()

    def scalar(self, sql: str, **kw):
        return None

    def rows(self, sql: str, **kw):
        return []


def test_guard_meta_exact_coverage_and_kinds():
    validate_guard_meta(INVARIANTS)
    counts = {k: sum(1 for m in GUARD_META.values() if m.guard_kind == k) for k in
              ("INVARIANT", "WIRING", "MILESTONE", "OBSERVABILITY")}
    assert sum(counts.values()) == len(INVARIANTS) == 286  # CL-20261228-01/06/07/11 新增 OPS-PG-MEM-CALIBER / OPS-TSDB-AGG-BOUND / MKT-TEMP-3SECTION / DATA-L0-FIRST-BAR-CUMULATIVE
    assert counts["WIRING"] >= 80
    # MILESTONE 缺 cl_id 或 expires_after 必须在实例化时拒绝
    with pytest.raises(ValueError):
        GuardMeta("MILESTONE", cl_id="CL-X")


def test_milestone_partition_by_closed_cl_and_expiry():
    ms1 = ("M1", "t", "block", lambda c: (True, "t", "o", ""))
    ms2 = ("M2", "t", "block", lambda c: (True, "t", "o", ""))
    inv1 = ("INV", "t", "block", lambda c: (True, "t", "o", ""))
    meta = {
        "M1": GuardMeta("MILESTONE", cl_id="CL-A", expires_after="2099-01-01"),
        "M2": GuardMeta("MILESTONE", cl_id="CL-B", expires_after="2026-12-26"),
        "INV": GuardMeta("INVARIANT"),
    }
    active, archived = partition_active_invariants([ms1, ms2, inv1], meta, {"CL-A"}, datetime(2026, 12, 26, 12))
    assert [x[0] for x in active] == ["INV"]
    assert {r[0] for r in archived} == {"M1", "M2"}
    # 未到期且 CL 未关 → 活跃
    assert is_milestone_active(meta["M1"], set(), date(2026, 12, 26))[0] is True


def test_cal_rule_coverage_empty_is_fail_closed():
    ok, _, obs, _ = misc._c_cal_rule_coverage(_EmptySQLCtx())
    assert not ok and "fail-closed" in obs


def test_synth_watermark_safe_empty_is_fail_closed():
    ok, _, obs, _ = misc_roll._c_synth_watermark_safe(_EmptySQLCtx())
    assert not ok and "fail-closed" in obs
    # 非空正常水位不受影响
    class _Good(_EmptySQLCtx):
        def rows(self, sql: str, **kw):
            if "bar_synth_watermark" in sql:
                from datetime import datetime, timezone
                return [(datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc),
                         datetime(2026, 12, 26, 2, 0, tzinfo=timezone.utc))]
            return []
    ok2, _, _, _ = misc_roll._c_synth_watermark_safe(_Good())
    assert ok2


def test_5m_schedule_parity_unregistered_fail_closed(monkeypatch):
    import app.scheduler_jobs as sj
    monkeypatch.setattr(sj, "build_job_registry", lambda: [])
    monkeypatch.setattr(misc_5m, "_5m_src", lambda *a, **k: "# no handler\n")
    ok, _, obs, _ = misc_5m._c_5m_schedule_parity(_EmptySQLCtx())
    assert not ok and "fail-closed" in obs
    monkeypatch.setattr(sj, "build_job_registry", lambda: [SimpleNamespace(job_id="five_min_scan")])
    monkeypatch.setattr(misc_5m, "_5m_src", lambda *a, **k: "def _five_min_scan_job():\n    pass\n")

    class _DbHas(_EmptySQLCtx):
        def rows(self, sql: str, **kw):
            if "ops.scheduled_task" in sql:
                return [(True, "*/5 * * * *")]
            return []
    ok2, _, _, _ = misc_5m._c_5m_schedule_parity(_DbHas())
    assert ok2


def test_signal_in_whitelist_empty_explicit_allow_empty_and_outlier_still_red():
    ctx = _EmptySQLCtx()
    ctx.whitelist = {"RB"}
    ok, _, obs, _ = scope._c_signal_in_whitelist(ctx)
    assert ok and "NO_SIGNALS_IN_WINDOW" in obs
    meta = GUARD_META["VAR-SIGNAL-IN-WHITELIST"]
    assert meta.allow_empty and meta.allow_empty_reason

    class _Outlier(_EmptySQLCtx):
        def rows(self, sql: str, **kw):
            if "cfg_feature_switch" in sql:
                return [(False, datetime(2026, 11, 8))]
            if "fusion_signal_log" in sql:
                return [("XX", "v5x")]
            return []
    bad_ok, _, _, detail = scope._c_signal_in_whitelist(_Outlier())
    assert not bad_ok and "XX" in detail


def test_expected_skip_match_and_observed_prefix_helper():
    meta = GuardMeta("INVARIANT", expected_skip_reasons=("非采集时段",))
    assert match_expected_skip(meta, True, "非采集时段，跳过")
    assert not match_expected_skip(meta, False, "非采集时段")
    assert not match_expected_skip(meta, True, "rule<=today")

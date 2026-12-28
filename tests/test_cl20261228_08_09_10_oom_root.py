# -*- coding: utf-8 -*-
"""CL-20261228-08/09/10：动态聚合下界、通用计划缓存、OOM 连续稳定判据单测（不连 DB）。"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from scripts.ops.guards import ops_disk
from scripts.ops.guards.ops_disk import (
    OOM_QUIET_REQUIRED_MIN,
    _c_db_oom_kill_watch,
    _c_ops_tsdb_agg_bound,
)

ROOT = Path(__file__).resolve().parents[1]


class _Ctx:
    """按 SQL 特征返回预设行的守卫上下文替身。"""

    def __init__(self, hb_age_min: float, quiet_min: float | None, other: int = 0):
        self.hb_age_min = hb_age_min
        self.quiet_min = quiet_min
        self.other = other

    def rows(self, sql: str, **_params):
        if "host_oom_collect_state" in sql:
            return [("2026-12-28 13:20:00+08", self.hb_age_min)]
        if "max(killed_at)" in sql:
            if self.quiet_min is None:
                return [(None, None)]
            return [("2026-12-28 11:26:18+08", self.quiet_min)]
        return [(self.other,)]


# ---------------------------------------------------------------- CL-20261228-08
def test_alerting_freshness_tables_covered_by_whitelist():
    w = (ROOT / "app/data/tsdb_window.py").read_text(encoding="utf-8")
    a = (ROOT / "app/ops/alerting.py").read_text(encoding="utf-8")
    assert "recent_max_sql" in a
    assert "SELECT max({0}) FROM {1}" not in a
    assert "days=BASELINE_MAX_DAYS" in a

    def _keys(src: str, name: str) -> set[str]:
        tree = ast.parse(src)
        for node in ast.walk(tree):
            tgt = node.target if isinstance(node, ast.AnnAssign) else (
                node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None)
            if ((isinstance(tgt, ast.Attribute) and tgt.attr == name)
                    or (isinstance(tgt, ast.Name) and tgt.id == name)):
                val = node.value
                if isinstance(val, ast.Call):
                    lams = [a for a in val.args if isinstance(a, ast.Lambda)]
                    lams += [kw.value for kw in val.keywords
                             if kw.arg == "default_factory" and isinstance(kw.value, ast.Lambda)]
                    val = lams[0].body if lams else None
                if isinstance(val, ast.Dict):
                    return {k.value for k in val.keys if isinstance(k, ast.Constant)}
        return set()

    fresh = _keys(a, "freshness_tables")
    wl = _keys(w, "MAX_AGG_TABLES")
    assert fresh and fresh <= wl, f"未覆盖的 freshness_tables: {sorted(fresh - wl)}"


def test_agg_bound_guard_catches_dynamic_template():
    ok, label, obs, detail = _c_ops_tsdb_agg_bound(None)
    assert ok, f"{label}: {obs} {detail}"
    assert "dyn_tpl=0" in obs
    assert "unbounded=0" in obs
    dyn = re.compile(r"max\(\s*\{[^}]+\}\s*\)\s+from\s+\{[^}]+\}", re.I)
    bound = re.compile(r"(>=|>)\s*(now\(\)\s*-|:[a-z_]+|make_interval)", re.I)
    legacy = "SELECT max({0}) FROM {1}"
    assert dyn.search(legacy) and not bound.search(legacy)
    safe = "SELECT max({col}) FROM {table} WHERE {col} >= now() - interval '365 days'"
    assert not (dyn.search(safe) and not bound.search(safe))


# ---------------------------------------------------------------- CL-20261228-09
def test_generic_plan_cache_wired_in_all_engine_factories():
    src = (ROOT / "app/core/db.py").read_text(encoding="utf-8")
    bs = (ROOT / "app/data/barstore.py").read_text(encoding="utf-8")
    assert "SET plan_cache_mode = force_generic_plan" in src
    assert "@event.listens_for(engine, \"connect\")" in src
    # get_engine / rebind_engine / _make_hot_read_engine 三处
    assert src.count("_enable_generic_plan_cache(create_engine(") == 3
    for needle in ("pool_reset_on_return=None", "prepare_threshold\": 1",
                   "autocommit\": True"):
        assert needle in src, needle
    assert "get_hot_read_engine" in bs
    tree = ast.parse(src)
    for fn in ("get_engine", "rebind_engine", "_make_hot_read_engine"):
        node = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == fn)
        assert "_enable_generic_plan_cache" in ast.get_source_segment(src, node)
    # 反证：禁止把 reset 设为 'commit' 掩盖（会静默提交未完成的脏事务）；
    # 只看 AST 实参，不误伤 docstring 中的反例说明。
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "pool_reset_on_return" and isinstance(kw.value, ast.Constant):
                    assert kw.value.value != "commit"


def test_pg_mem_caliber_requires_generic_plan():
    class _C:
        def rows(self, sql):
            return [
                ("max_parallel_workers_per_gather", "0", ""),
                ("work_mem", "16384", "kB"),
                ("shared_buffers", "131072", "8kB"),
                ("plan_cache_mode", "force_generic_plan", ""),
            ]

    ok, label, obs, detail = ops_disk._c_pg_mem_caliber(_C())
    assert ok, f"{label}: {obs} {detail}"
    assert "plan_cache_mode=force_generic_plan" in obs

    class _CBad(_C):
        def rows(self, sql):
            return [r for r in super().rows(sql) if r[0] != "plan_cache_mode"] + [
                ("plan_cache_mode", "auto", "")]

    ok2, _, obs2, detail2 = ops_disk._c_pg_mem_caliber(_CBad())
    assert not ok2 and "通用计划缓存" in detail2, (obs2, detail2)


# ---------------------------------------------------------------- CL-20261228-10
def test_oom_quiet_duration_threshold():
    assert OOM_QUIET_REQUIRED_MIN == 60
    src = (ROOT / "scripts/ops/guards/ops_disk.py").read_text(encoding="utf-8")
    # 反假绿：不得回滚为 24h 滚动过滤（否则找不到 last_pg 会误判「从未 OOM」）
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_c_db_oom_kill_watch")
    body = ast.get_source_segment(src, fn)
    assert "interval '24 hours'" not in body


def test_oom_guard_fails_immediately_after_fresh_oom():
    ok, _, obs, detail = _c_db_oom_kill_watch(_Ctx(hb_age_min=2.0, quiet_min=5.0))
    assert not ok
    assert "quiet=5min" in obs
    assert "需 ≥60 分钟" in detail


def test_oom_guard_passes_after_continuous_quiet_period():
    ok, _, obs, _ = _c_db_oom_kill_watch(_Ctx(hb_age_min=2.0, quiet_min=112.0))
    assert ok
    assert "quiet=112min >= 60min" in obs


def test_oom_guard_fails_on_stale_heartbeat_and_passes_without_history():
    ok, _, obs, _ = _c_db_oom_kill_watch(_Ctx(hb_age_min=130.0, quiet_min=112.0))
    assert not ok and "心跳过期" in obs
    ok2, _, obs2, _ = _c_db_oom_kill_watch(_Ctx(hb_age_min=2.0, quiet_min=None))
    assert ok2 and "postgres_oom_all=0" in obs2

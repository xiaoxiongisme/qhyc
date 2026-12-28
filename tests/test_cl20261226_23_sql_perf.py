"""CL-20261226-23：批 1-A 两条慢 SQL 等价改写与 AST 注册断言契约测试。"""
from __future__ import annotations

from app.ops import alerting
from scripts.ops.guards.data import _c_index_8888_seam
from scripts.ops.guards.misc_v5x import _has_add_job_id


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self):
        self.sql = ""
        self.params = {}

    def execute(self, clause, params=None):
        self.sql = str(clause)
        self.params = dict(params or {})
        return _FakeResult([])


class _FakeCtx:
    def __init__(self, ret_rows):
        self.ret_rows = ret_rows
        self.sql = ""

    def rows(self, sql, **params):
        self.sql = sql
        return self.ret_rows


def test_alerting_drift_sql_has_hypertable_lower_bound():
    s = _FakeSession()
    assert alerting._gate_drift_daily_series(s, "xgb_gate") == []
    # 必须在保留 join 条件的同时带分区键 trade_date 的独立常量下界（供 chunk 裁剪）
    assert "b2.trade_date = s.target_date" in s.sql
    assert "b2.trade_date >= current_date - :days" in s.sql
    assert s.params["days"] == alerting.GATE_DRIFT_LOOKBACK_DAYS
    assert s.params["m"] == "xgb_gate"


def test_seam_sql_keeps_windows_and_lateral():
    c = _FakeCtx([(0,)])
    ok, _exp, _obs, _detail = _c_index_8888_seam(c)
    assert ok is True
    assert "CROSS JOIN LATERAL" in c.sql
    # CL-20261228-04：h 分支 400天→62天 等价收紧（i.its>=now()-60d 且接缝<=2d
    # ⇒ h.hts>=now()-62d），实测 14.3s/3GB RSS → 1.474s，消除 PG cgroup OOM
    assert "interval '62 days'" in c.sql
    assert "interval '400 days'" not in c.sql
    assert "interval '60 days'" in c.sql
    assert "extract(epoch from (i.its - h.hts)) <= 2 * 86400" in c.sql
    assert "ORDER BY ts DESC LIMIT 1" in c.sql and "ORDER BY ts ASC LIMIT 1" in c.sql

    c_bad = _FakeCtx([(3,)])
    ok_bad, _e, _o, detail = _c_index_8888_seam(c_bad)
    assert ok_bad is False
    assert "3 个 8888 品种" in detail


def test_has_add_job_id_uses_ast_not_substring():
    src_ok = """
# add_job(id="v5x_snapshot") 只是注释里的字样
S = 'id="v5x_snapshot"'
sched.add_job(
    _v5x_snapshot_job,
    trigger=CronTrigger(hour=15, minute=20),
    id='v5x_snapshot',
)
"""
    assert _has_add_job_id(src_ok, "v5x_snapshot") is True
    assert _has_add_job_id("# id='v5x_snapshot'\nx = 'id=\"v5x_snapshot\"'", "v5x_snapshot") is False
    assert _has_add_job_id("sched.add_job(fn, id='other_job')", "v5x_snapshot") is False

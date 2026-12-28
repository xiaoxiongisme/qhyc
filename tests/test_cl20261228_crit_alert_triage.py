# -*- coding: utf-8 -*-
"""CL-20261228-02/03：12-28 CRIT 告警汇总假问题窗口/阈值降噪防回归。"""
from __future__ import annotations

from datetime import datetime, time, timedelta

import pytest

from app.data import bar5m_gate
from app.ops import alerting


class _R:
    def __init__(self, v):
        self.v = v

    def scalar(self):
        return self.v

    def first(self):
        return self.v[0] if isinstance(self.v, (list, tuple)) and self.v else None

    def scalars(self):
        return self

    def all(self):
        return self.v


class _S:
    """按 SQL 关键字返回固定结果的水位 FakeSession。"""

    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if "bar_synth_watermark" in sql:
            return _R([self.rows["wm"]])
        if "scheduled_task_run" in sql:
            return _R([self.rows["run"]] if self.rows.get("run") else [])
        return _R([])


def test_cl20261228_03_all_four_ba_tables_have_ready_hour_12():
    cfg = alerting.AlertConfig()
    ba_session = {t for t, c in cfg.freshness_cadence.items()
                  if t.startswith("l2_adj.bar_") and c == "session"}
    assert ba_session == {
        "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba",
        "l2_adj.bar_30m_ba", "l2_adj.bar_60m_ba",
    }
    assert cfg.session_ready_hour == {t: 12 for t in ba_session}
    assert cfg.session_open_hour == 10


def test_cl20261228_03_ba_false_warn_gone_at_10_but_true_stale_caught_at_12():
    cfg = alerting.AlertConfig()
    cst = alerting.CST
    d = datetime(2026, 12, 28, tzinfo=cst)
    # 真实交易日序列（跳过周末），与 futures_rule 口径一致
    days = [datetime(2026, 12, x, tzinfo=cst) for x in (22, 23, 24, 25, 28)]
    night = datetime.combine(d, time(1, 0), tzinfo=cst)  # 夜盘 01:00 属 12-25 交易日
    at10 = datetime.combine(d, time(10, 5), tzinfo=cst)
    at12 = datetime.combine(d, time(12, 5), tzinfo=cst)
    want = {"fresh_" + t for t in cfg.session_ready_hour}

    class _CalS:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            if "futures_rule" in sql:
                return _R(sorted(days))
            for tbl in cfg.freshness_tables:
                if " FROM " + tbl in sql:
                    return _R(night if tbl in cfg.session_ready_hour else at10)
            return _R(None)

    early = {x["key"] for x in alerting._check_freshness(_CalS(), cfg, now=at10)}
    noon = {x["key"] for x in alerting._check_freshness(_CalS(), cfg, now=at12)}
    assert not (early & want), "10:05 不得再报四张 BA 的周期性假告警"
    assert want <= noon, "12:05 必须抓到四张 BA 的真断更"


def test_cl20261228_02_active_synth_round_extends_wait(monkeypatch):
    tb = datetime(2026, 12, 28, 10, 5, tzinfo=alerting.CST)
    polls = {"n": 0}

    def fake_scope():
        polls["n"] += 1
        # 第 4 次轮询水位到位（模拟 75s 后 +4s 合成完成）
        cov = tb if polls["n"] >= 4 else tb - timedelta(minutes=5)
        return _S({"wm": (cov, None), "run": (1,)})

    monkeypatch.setattr("app.core.db.session_scope", fake_scope)
    monkeypatch.setattr(bar5m_gate, "_active_synth_round", lambda s, b: True)
    state, covered = bar5m_gate.wait_closed_bucket_ready(
        tb, timeout_sec=0.05, poll_sec=0.01,
        active_round_timeout_sec=0.5, session_close_skip=False)
    assert state == "ready"
    assert covered == tb
    assert polls["n"] >= 4


def test_cl20261228_02_zombie_running_still_fails_loud(monkeypatch):
    tb = datetime(2026, 12, 28, 10, 5, tzinfo=alerting.CST)
    monkeypatch.setattr(
        "app.core.db.session_scope",
        lambda: _S({"wm": (tb - timedelta(minutes=5), None), "run": None}))
    monkeypatch.setattr(bar5m_gate, "_active_synth_round", lambda s, b: False)
    state, _ = bar5m_gate.wait_closed_bucket_ready(
        tb, timeout_sec=0.05, poll_sec=0.01,
        active_round_timeout_sec=0.5, session_close_skip=False)
    assert state == "timeout"


def test_cl20261228_02_round_done_fast_exit(monkeypatch):
    tb = datetime(2026, 12, 28, 10, 5, tzinfo=alerting.CST)
    monkeypatch.setattr(
        "app.core.db.session_scope",
        lambda: _S({"wm": (tb - timedelta(minutes=5), tb + timedelta(seconds=1)),
                    "run": None}))
    state, _ = bar5m_gate.wait_closed_bucket_ready(
        tb, timeout_sec=10.0, poll_sec=0.01, session_close_skip=False)
    assert state == "round_done"


def test_cl20261228_02_active_round_sql_excludes_stale_running():
    import inspect
    src = inspect.getsource(bar5m_gate._active_synth_round)
    assert "task_id = 'minute_and_bars'" in src
    assert "status = 'running'" in src
    assert "interval '90 seconds'" in src


def test_cl20261228_01_pg_mem_caliber_guard():
    from scripts.ops.guards.ops_disk import _c_pg_mem_caliber

    class _C:
        def __init__(self, rows):
            self._rows = rows

        def rows(self, sql):
            return self._rows

    good = _c_pg_mem_caliber(_C([
        ("max_parallel_workers_per_gather", "0", ""),
        ("shared_buffers", "131072", "8kB"),
        ("work_mem", "16384", "kB"),
        ("plan_cache_mode", "force_generic_plan", ""),
    ]))
    assert good[0] is True and "parallel=0" in good[2]
    bad = _c_pg_mem_caliber(_C([
        ("max_parallel_workers_per_gather", "2", ""),
        ("shared_buffers", "131072", "8kB"),
        ("work_mem", "16384", "kB"),
        ("plan_cache_mode", "force_generic_plan", ""),
    ]))
    assert bad[0] is False and "并行查询未关闭" in bad[3]
    # CL-20261228-09：计划缓存漂移必须 FAIL（不放宽）
    no_cache = _c_pg_mem_caliber(_C([
        ("max_parallel_workers_per_gather", "0", ""),
        ("shared_buffers", "131072", "8kB"),
        ("work_mem", "16384", "kB"),
        ("plan_cache_mode", "auto", ""),
    ]))
    assert no_cache[0] is False and "通用计划缓存" in no_cache[3]


def test_cl20261228_04_seam_window_mathematically_equivalent():
    """i.its>=now()-60d 且接缝要求 i.its-h.hts<=2d ⇒ h.hts>=now()-62d。

    故 400 天历史窗口严格冗余；收紧到 62 天后不漏任何可通过接缝判据的样本，
    同时避免 3GB RSS 的 OOM。
    """
    import inspect
    from scripts.ops.guards.data import _c_index_8888_seam

    src = inspect.getsource(_c_index_8888_seam)
    assert "interval '62 days'" in src
    assert "interval '400 days'" not in src
    assert "interval '60 days'" in src
    assert "2 * 86400" in src

    class _C:
        def rows(self, sql):
            return [(0,)]

    ok, _label, obs, detail = _c_index_8888_seam(_C())
    assert ok is True and "CL-20261228-04" in obs and detail == ""


def test_cl20261228_05_barstore_limit_has_chunk_prune_bound(monkeypatch):
    from app.data import barstore

    assert barstore._limit_lookback_days("5m", 1200) == 30
    assert barstore._limit_lookback_days("5m", 400) == 30

    captured = {}

    class _Conn:
        def connect(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(barstore, "_engine", lambda: _Conn())
    monkeypatch.setattr(barstore.pd, "read_sql", lambda sql, conn, params=None: (
        captured.update(sql=str(sql), params=params),
        __import__("pandas").DataFrame(
            {"ts": [], "open": [], "high": [], "low": [], "close": [],
             "volume": [], "oi": []}),
    )[1])

    barstore.load("AO888", freq="5m", caliber="continuous", limit=1200, resolve=False)
    assert "make_interval(days => :lookback_days)" in captured["sql"]
    assert captured["params"]["lookback_days"] == 30
    assert "bucket >= (now()::timestamptz - make_interval(days => :lookback_days))" \
        in captured["sql"]

    # 显式 start 时不叠加下界，避免改写历史回测区间
    captured.clear()
    barstore.load("AO888", freq="5m", caliber="continuous",
                  start="2024-01-01", end="2024-02-01", limit=1200, resolve=False)
    assert "lookback_days" not in captured["params"]
    assert "bucket >= :start" in captured["sql"]

    # end 为历史时刻时下界锚定 end，而不是 now()
    captured.clear()
    barstore.load("AO888", freq="5m", caliber="continuous",
                  end="2024-02-01", limit=1200, resolve=False)
    assert ":end::timestamptz - make_interval(days => :lookback_days)" \
        in captured["sql"]

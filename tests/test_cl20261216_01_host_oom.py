# -*- coding: utf-8 -*-
"""CL-20261216-01：宿主内核 cgroup OOM kill 采集 + 守卫接线单测。"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def _load_collector():
    p = _REPO / "scripts" / "ops" / "host_oom_collect.py"
    spec = importlib.util.spec_from_file_location("host_oom_collect_under_test", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_journal_oom_line():
    mod = _load_collector()
    ts_us = int(datetime(2026, 12, 14, 4, 32, 1, tzinfo=timezone.utc).timestamp() * 1e6)
    line = json.dumps({
        "__REALTIME_TIMESTAMP": str(ts_us),
        "MESSAGE": (
            "Memory cgroup out of memory: Killed process 951507 (postgres) "
            "total-vm:3546020kB, anon-rss:1617332kB, file-rss:4436kB, "
            "shmem-rss:610848kB, UID:70 pgtables:6560kB oom_score_adj:0"
        ),
    })
    noisy = [line, "not json", json.dumps({"MESSAGE": "unrelated kernel line"})]
    ev = mod.parse_journal_lines(noisy)
    assert len(ev) == 1
    assert ev[0]["pid"] == 951507
    assert ev[0]["process"] == "postgres"
    assert ev[0]["anon_rss_kb"] == 1617332
    assert ev[0]["killed_at"].startswith("2026-12-14T04:32:01")


def test_parse_dedupes_overlapping_scan():
    mod = _load_collector()
    ts_us = int(datetime(2026, 12, 14, 4, 32, 1, tzinfo=timezone.utc).timestamp() * 1e6)
    line = json.dumps({
        "__REALTIME_TIMESTAMP": str(ts_us),
        "MESSAGE": "Memory cgroup out of memory: Killed process 1 (postgres) anon-rss:10kB",
    })
    assert len(mod.parse_journal_lines([line, line])) == 1


def test_build_sql_heartbeat_and_upsert():
    mod = _load_collector()
    sql = mod.build_sql([{
        "killed_at": "2026-12-14T04:32:01+00:00",
        "pid": 1,
        "process": "postgres",
        "detail": "it's got quote",
    }], datetime(2026, 12, 16, tzinfo=timezone.utc))
    assert "ON CONFLICT (killed_at, pid, process) DO NOTHING" in sql
    assert "ops.host_oom_collect_state" in sql
    assert "it''s got quote" in sql


def test_guard_registered_and_reads_event_table():
    src = (_REPO / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8")
    assert '"OPS-DB-OOM-KILL-WATCH"' in src
    assert "def _c_db_oom_kill_watch" in src
    assert "ops.host_oom_event" in src
    assert "ops.host_oom_collect_state" in src
    # 迁移与采集脚本存在
    assert (_REPO / "migrations" / "114_host_oom_event_20261216.sql").exists()
    assert (_REPO / "scripts" / "ops" / "host_oom_collect.py").exists()

# -*- coding: utf-8 -*-
"""CL-20261227-02：告警指纹吞失败 + 备份守卫陈旧状态盲点的反向证伪单测。

每类静默失效模式均配「实验组」：
1. 失败集合变化 → 指纹必变；仅次数/msg 数值变化 → 指纹不变；纯 WARN 24h 兜底重推；
2. 备份守卫注入陈旧 JSON / 最近周备 failed / 入口裸路径 → 必 FAIL；正常态 → PASS。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.ops import alerting as a
from scripts.ops.guards import ops_disk


def _jf(tasks, n=1, level="WARN", msg="近 4h 有 1 条 cron 作业失败"):
    return [{"key": "jobfail", "level": level,
             "task_ids": sorted(tasks), "msg": msg + f" 次数={n} lag=9.4d"}]


def test_fingerprint_ignores_counts_and_msg_but_tracks_task_ids():
    base = _jf(["cron_weekly_pgdump"], n=1, msg="A")
    same = _jf(["cron_weekly_pgdump"], n=7, msg="B 9.5d 12:34")
    assert a._digest_fingerprint(base) == a._digest_fingerprint(same)

    added = _jf(["cron_backup_health_daily", "cron_weekly_pgdump"])
    replaced = _jf(["cron_fetch_1min"])
    assert a._digest_fingerprint(added) != a._digest_fingerprint(base)
    assert a._digest_fingerprint(replaced) != a._digest_fingerprint(base)
    assert a._digest_fingerprint(added) != a._digest_fingerprint(replaced)


def test_fingerprint_compatible_with_legacy_key_level_only():
    assert a._digest_fingerprint([{"key": "tmp_warn", "level": "WARN"}]) == \
        a._digest_fingerprint([{"key": "tmp_warn", "level": "WARN", "msg": "任意数值"}])


def test_warn_stale_24h_is_repushed(monkeypatch):
    fp = a._digest_fingerprint(_jf(["cron_weekly_pgdump"]))
    old = datetime.now(a.CST) - timedelta(hours=25)
    monkeypatch.setattr(a, "_digest_last_state", lambda: (fp, old))
    monkeypatch.setattr(a, "_digest_pending_clear", lambda: None)
    should, got_fp, reason = a._should_send_digest(_jf(["cron_weekly_pgdump"]), a.AlertConfig())
    assert should is True and got_fp == fp and "WARN 已静默" in reason

    recent = datetime.now(a.CST) - timedelta(hours=2)
    monkeypatch.setattr(a, "_digest_last_state", lambda: (fp, recent))
    should2, _, reason2 = a._should_send_digest(_jf(["cron_weekly_pgdump"]), a.AlertConfig())
    assert should2 is False and "跳过" in reason2


class _Ctx:
    """可控 Ctx：按 SQL 关键片段返回行，验证守卫真查此刻状态。"""
    def __init__(self, last_status="success", targets=None):
        self.last_status = last_status
        self.targets = targets or {
            "cron_weekly_pgdump": "/bin/bash /Docker/qhyc/scripts/ops/weekly_pgdump.sh",
            "cron_backup_health_daily": "/bin/bash /Docker/qhyc/scripts/ops/weekly_pgdump.sh --report-only",
        }

    def rows(self, sql):
        if "ops.scheduled_task_run" in sql:
            return [(self.last_status,)] if self.last_status != "MISSING" else []
        if "ops.scheduled_task" in sql:
            return [(k, v) for k, v in self.targets.items()]
        raise AssertionError(f"unexpected SQL: {sql}")


def _patch_health(monkeypatch, st: dict):
    health = Path("/app/runtime/backup_health.json")
    real_exists, real_read = Path.exists, Path.read_text
    monkeypatch.setattr(Path, "exists", lambda self: True if str(self) == str(health)
                        else real_exists(self))
    monkeypatch.setattr(Path, "read_text", lambda self, *args, **kwargs:
                        json.dumps(st, ensure_ascii=False) if str(self) == str(health)
                        else real_read(self, *args, **kwargs))


def _healthy():
    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total_gb": 15.12, "max_total_gb": 25, "free_gb": 76,
        "min_free_gb": 20, "copies": 2, "remote_configured": True,
        "relay_mode": True, "offsite_copies": 1, "offsite_age_days": 0,
        "last_restore_list_ok": True,
    }


def test_backup_guard_clean_state_passes(monkeypatch):
    _patch_health(monkeypatch, _healthy())
    ok, _label, observed, detail = ops_disk._c_backup_capacity_safe(_Ctx())
    assert ok is True, detail
    assert "最近周备=success" in observed and "入口=解释器前缀" in observed


def test_backup_guard_rejects_stale_json(monkeypatch):
    st = _healthy()
    st["updated_at"] = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    _patch_health(monkeypatch, st)
    ok, _label, _observed, detail = ops_disk._c_backup_capacity_safe(_Ctx())
    assert ok is False and "陈旧" in detail


def test_backup_guard_rejects_latest_weekly_failed(monkeypatch):
    _patch_health(monkeypatch, _healthy())
    ok, _label, _observed, detail = ops_disk._c_backup_capacity_safe(_Ctx(last_status="failed"))
    assert ok is False and "最近周备实例 status=failed" in detail


def test_backup_guard_rejects_bare_entry_without_executable(monkeypatch):
    _patch_health(monkeypatch, _healthy())
    tg = {
        "cron_weekly_pgdump": "scripts/ops/weekly_pgdump.sh",
        "cron_backup_health_daily": "scripts/ops/weekly_pgdump.sh --report-only",
    }
    ok, _label, _observed, detail = ops_disk._c_backup_capacity_safe(_Ctx(targets=tg))
    assert ok is False and "无解释器前缀" in detail

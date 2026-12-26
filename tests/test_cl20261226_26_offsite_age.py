# -*- coding: utf-8 -*-
"""CL-20261226-26：备份异地年龄 0 天不得被 or 999 显示成 999 天。"""
from __future__ import annotations

import json
from pathlib import Path

from app.ops import alerting
from scripts.ops.guards import ops_disk


def test_offsite_age_zero_preserved_in_both_helpers():
    for fn in (ops_disk._offsite_age_days, alerting._offsite_age_days):
        assert fn({"offsite_age_days": 0}) == 0
        assert fn({"offsite_age_days": 1}) == 1
        assert fn({"offsite_age_days": None}) == 999
        assert fn({}) == 999
        assert fn({"offsite_age_days": "bad"}) == 999


def test_offsite_age_zero_rendered_in_alerts_and_guard(monkeypatch, tmp_path):
    st = {
        "total_gb": 7.56, "max_total_gb": 25, "free_gb": 95,
        "min_free_gb": 20, "copies": 0, "remote_configured": False,
        "relay_mode": True, "offsite_copies": 1, "offsite_age_days": 0,
        "last_restore_list_ok": True,
    }
    health = tmp_path / "backup_health.json"
    health.write_text(json.dumps(st), encoding="utf-8")

    real_exists = Path.exists
    real_read = Path.read_text
    target = Path("/app/runtime/backup_health.json")

    def fake_exists(self):
        if str(self) == str(target):
            return True
        return real_exists(self)

    def fake_read(self, *args, **kwargs):
        if str(self) == str(target):
            return health.read_text(encoding="utf-8")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(Path, "read_text", fake_read)

    out = alerting._check_backup_capacity(None, alerting.AlertConfig())
    assert out, "remote_configured=False 且云端 0 份应触发告警"
    assert any("1 份/0 天前" in x["msg"] and "999" not in x["msg"] for x in out)

    ok, _label, observed, detail = ops_disk._c_backup_capacity_safe(None)
    assert not ok  # 同样场景守卫判失败是正确行为
    assert "异地=1份/0天前" in observed
    assert "999天前" not in observed and "999天前" not in detail

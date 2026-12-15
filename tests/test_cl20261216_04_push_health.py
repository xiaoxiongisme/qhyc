# -*- coding: utf-8 -*-
"""CL-20261216-04：推送投递健康断言接线 + spool 同指纹返回值修复单测。"""
from __future__ import annotations

import json
from pathlib import Path

from app.notify import pushplus as pp

_REPO = Path(__file__).resolve().parents[1]


def test_spool_write_duplicate_returns_same_path(tmp_path, monkeypatch):
    monkeypatch.setattr(pp, "SPOOL_DIR", tmp_path / "spool")
    p1 = pp.spool_write("标题", "内容", source="alert", reason="test")
    p2 = pp.spool_write("标题", "内容", source="alert", reason="test")
    assert p1 is not None and p2 is not None
    assert p1 == p2
    assert p1.exists()
    rec = json.loads(p1.read_text(encoding="utf-8"))
    assert rec["attempts"] == 1
    assert len(list((tmp_path / "spool").glob("*.json"))) == 1


def test_push_delivery_health_guard_registered():
    src = (_REPO / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8")
    assert '"OPS-PUSH-DELIVERY-HEALTHY"' in src
    assert "def _c_push_delivery_healthy" in src
    assert "ops.push_send_ledger" in src
    assert "channel = 'none'" in src

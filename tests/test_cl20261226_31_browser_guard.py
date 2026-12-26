# -*- coding: utf-8 -*-
"""CL-20261226-31：ensure_browser 二进制扫描与守卫纯判据测试。"""
from __future__ import annotations

import os

from scripts.ops.ensure_browser import scan_binaries
from scripts.ops.guards.ops import _browser_health_problems


def _good_state():
    return {
        "ok": True, "binary_ok": True,
        "launch_persistent_ok": True, "consumer_browser_available": True,
        "checked_at_epoch": 1000.0,
    }


def test_scan_binaries_checks_exec_bit(tmp_path):
    chrome_dir = tmp_path / "chromium-1243" / "chrome-linux64"
    chrome_dir.mkdir(parents=True)
    chrome = chrome_dir / "chrome"
    chrome.write_bytes(b"x" * (1024 * 1024 + 10))
    os.chmod(chrome, 0o755)
    no_exec_dir = tmp_path / "chromium-9999" / "chrome-linux64"
    no_exec_dir.mkdir(parents=True)
    bad = no_exec_dir / "chrome"
    bad.write_bytes(b"y" * (1024 * 1024 + 10))
    os.chmod(bad, 0o644)

    rows = scan_binaries(str(tmp_path))
    by_path = {r["path"]: r for r in rows}
    assert len(rows) == 2
    assert any(r["executable"] for r in rows)
    assert not by_path[str(bad)]["executable"]


def test_browser_health_problems_boundaries():
    assert _browser_health_problems(_good_state(), 0.0, 0.5) == []
    assert _browser_health_problems(_good_state(), 26.0, 10.0) == []

    assert any("超期" in p for p in _browser_health_problems(_good_state(), 26.1, 1.0))
    assert any("时钟异常" in p or "超期" in p
               for p in _browser_health_problems(_good_state(), -1.0, 1.0))
    assert any("时间戳" in p for p in _browser_health_problems(_good_state(), None, 1.0))
    assert any("无 warehouse_receipt" in p
               for p in _browser_health_problems(_good_state(), 1.0, None))

    bad = dict(_good_state(), launch_persistent_ok=False)
    assert _browser_health_problems(bad, 1.0, 1.0)

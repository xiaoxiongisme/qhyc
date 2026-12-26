# -*- coding: utf-8 -*-
"""CL-20261226-25：publish.py G-1 门禁契约测试（纯本地单测，不触远端）。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "qhyc_publish_under_test", _REPO / "scripts" / "ops" / "publish.py")
pub = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = pub
_SPEC.loader.exec_module(pub)


def test_auto_add_whitelist_blocks_junk_and_traversal():
    auto, refused = pub._plan_auto_add([
        "app/jobs/new_job.py",
        "tests/test_new.py",
        "migrations/123_new.sql",
        "conftest.py",
        ".env",
        ".env.local",
        "logs/a.log",
        "runtime/dump.json",
        "app/core/../core/x.pyc",
        "scripts/data.bin",
        "/abs/path.py",
    ])
    assert auto == ["app/jobs/new_job.py", "conftest.py",
                    "migrations/123_new.sql", "tests/test_new.py"]
    assert ".env" in refused
    assert "logs/a.log" in refused
    assert "app/core/../core/x.pyc" in refused
    assert "/abs/path.py" in refused
    assert "scripts/data.bin" in refused


def test_restart_cmd_holds_both_fetch_locks():
    cmd = pub._build_restart_cmd("qhyc-api")
    assert pub.FETCH_LOCK in cmd and pub.FETCH_HOT_LOCK in cmd
    # 固定顺序：外层冷锁，内层热锁，最内层 docker restart
    assert cmd.index(pub.FETCH_LOCK) < cmd.index(pub.FETCH_HOT_LOCK) < cmd.index("docker restart")
    assert "docker restart qhyc-api" in cmd
    assert pub.FETCH_HOT_LOCK == "/tmp/fetch_contract_hot.lock"


def test_staging_gate_happy_path(monkeypatch):
    calls = []
    cleanups = []
    monkeypatch.setattr(pub, "_cleanup_staging_worktree",
                        lambda p: cleanups.append(p))

    def fake_ssh(script, timeout=120):
        calls.append(script)
        if "python -m pytest" in script:
            return 0, "......\n980 passed, 40 skipped in 120.3s\n"
        return 0, "ok"

    monkeypatch.setattr(pub, "_ssh_rc", fake_ssh)
    pub._run_staging_pytest_gate("a" * 40)
    joined = "\n".join(calls)
    assert "worktree add --detach" in joined
    assert "/app/web/dist" in joined
    assert "config/cloud.yaml" in joined
    assert "app.__file__" in joined
    assert "python -m pytest tests" in joined
    assert cleanups[0] == cleanups[-1]  # 首尾都清理（幂等）
    assert cleanups[0].endswith("pre_" + "a" * 12)


def test_staging_gate_pytest_failure_still_cleans_and_blocks(monkeypatch):
    cleanups = []
    monkeypatch.setattr(pub, "_cleanup_staging_worktree",
                        lambda p: cleanups.append(p))

    def fake_ssh(script, timeout=120):
        if "python -m pytest" in script:
            return 1, "FAILED tests/test_x.py - assert 1 == 2\n1 failed"
        return 0, "ok"

    monkeypatch.setattr(pub, "_ssh_rc", fake_ssh)
    with pytest.raises(RuntimeError, match="staging pytest 失败"):
        pub._run_staging_pytest_gate("b" * 40)
    assert len(cleanups) >= 2  # finally 兜底清理


def test_staging_gate_rejects_empty_fake_green(monkeypatch):
    monkeypatch.setattr(pub, "_cleanup_staging_worktree", lambda p: None)
    monkeypatch.setattr(pub, "_ssh_rc", lambda s, timeout=120: (0, "no tests ran"))
    with pytest.raises(RuntimeError, match="假绿"):
        pub._run_staging_pytest_gate("c" * 40)


def test_staging_gate_rejects_bad_sha_and_traversal_cleanup(monkeypatch):
    with pytest.raises(ValueError):
        pub._run_staging_pytest_gate("zzz; rm -rf /")
    with pytest.raises(ValueError):
        pub._cleanup_staging_worktree("/tmp/anything")
    with pytest.raises(ValueError):
        pub._cleanup_staging_worktree(
            pub.STAGE_HOST_ROOT + "/pre_../../other")

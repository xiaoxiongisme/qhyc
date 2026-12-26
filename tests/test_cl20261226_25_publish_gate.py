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
    import base64
    cmd = pub._build_restart_cmd("qhyc-api")
    assert cmd.startswith("python3 -c ")
    b64 = cmd.split("b64decode('", 1)[1].split("')", 1)[0]
    py = base64.b64decode(b64).decode("utf-8")
    assert py.index(pub.FETCH_MUTEX_KEY) < py.index(pub.FETCH_HOT_MUTEX_KEY) < py.index('"docker", "restart"')
    assert pub.FETCH_MUTEX_KEY == "qhyc_tr:cron_fetch_1min"
    assert pub.FETCH_HOT_MUTEX_KEY == "qhyc_tr:cron_fetch_contract_hot"
    assert "qhyc_tr:cron_fetch_contract_hot" in py and "docker" in py
    assert 'CONTAINER = \'qhyc-api\'' in py
    assert "pg_advisory_lock(hashtextextended(" in py
    assert "flock" not in py
    # 子命令在持锁后执行，finally 释放锁
    assert py.index("pg_advisory_lock(hashtextextended(") < py.index("subprocess.run([\"docker\", \"restart\"")
    assert "pg_advisory_unlock(hashtextextended(" in py
    with pytest.raises(ValueError):
        pub._build_restart_cmd("qhyc-api; rm -rf /")


def test_drain_blocks_on_failure_and_skip_drain_bypasses(monkeypatch):
    monkeypatch.setattr(pub, "_ssh",
                        lambda s, check=True, timeout=120: (_ for _ in ()).throw(RuntimeError("DRAIN TIMEOUT")))
    assert pub._drain_before_restart(timeout=2) is False
    # skip_drain 不调用远端且大声放行
    monkeypatch.setattr(pub, "_ssh", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应调用")))
    assert pub._drain_before_restart(timeout=2, skip_drain=True) is True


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


def test_sha_prefix_match_handles_7_vs_8_char_collision():
    # 复现 2026-12-26 ad49406 本地 7 位、生产 --short 扩到 8 位 ad494065 的真实碰撞
    full = "ad494065844353ec4246f0539cbb04756485621b"
    assert pub._sha_prefix_match(full[:7], full[:8]) is True
    assert pub._sha_prefix_match(full, full[:7]) is True
    assert pub._sha_prefix_match("", full[:7]) is False
    assert pub._sha_prefix_match(full[:7], "40c7bfe") is False

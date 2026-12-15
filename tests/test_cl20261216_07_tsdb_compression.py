# -*- coding: utf-8 -*-
"""CL-20261216-07：TimescaleDB 压缩策略健康断言 + worker 配置调优单测。"""
from __future__ import annotations

from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]


def test_tsdb_compression_guard_registered():
    src = (_REPO / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8")
    assert '"OPS-TSDB-COMPRESSION-HEALTHY"' in src
    assert "def _c_tsdb_compression_healthy" in src
    assert "timescaledb_information.job_errors" in src
    assert "policy_compression" in src
    assert "stale_uncompressed" in src


def test_tsdb_compression_guard_checks_stale_chunks_and_status():
    src = (_REPO / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8")
    fn = src.split("def _c_tsdb_compression_healthy", 1)[1].split("\ndef _c_", 1)[0]
    assert "interval '7 days'" in fn
    assert "last_run_status" in fn
    assert "NOT c.is_compressed" in fn
    assert "compress_after" in fn
    assert "> 36.0" in fn


@pytest.mark.skipif(
    not (_REPO / "docker-compose.cloud.yml").exists(),
    reason="compose 文件仅在本地/宿主仓库存在（容器内只挂载 app/scripts/tests/migrations）",
)
def test_compose_raises_max_worker_processes_for_timescale():
    yml = (_REPO / "docker-compose.cloud.yml").read_text(encoding="utf-8")
    assert "-cmax_worker_processes=24" in yml
    # 内存上限仍是 5g（CL-20261216-01）
    assert "DB_MEM_LIMIT:-5g" in yml

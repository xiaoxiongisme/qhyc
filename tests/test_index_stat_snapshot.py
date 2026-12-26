# -*- coding: utf-8 -*-
"""DB-3 索引只读快照脚本单测（纯本地文件与 mock，不连真实 DB）。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "index_stat_snapshot_test", _REPO / "scripts" / "ops" / "index_stat_snapshot.py")
mod = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(mod)


def _rows():
    return [
        {"schemaname": "l2_adj", "relname": "member_position_rank", "indexrelname": "idx_mpr_sym",
         "indexrelid": 101, "parent_indexrelid": 101,
         "parent_schema": "l2_adj", "parent_index_name": "idx_mpr_sym",
         "idx_scan": 10, "idx_tup_read": 100, "idx_tup_fetch": 50, "size_bytes": 112000000,
         "indexdef": "CREATE INDEX idx_mpr_sym ON ...",
         "parent_indexdef": "CREATE INDEX idx_mpr_sym ON ...",
         "indisunique": False, "indisprimary": False, "is_partial": False},
        {"schemaname": "_timescaledb_internal", "relname": "_hyper_1_2_chunk", "indexrelname": "idx_chunk_1",
         "indexrelid": 102, "parent_indexrelid": 101,
         "parent_schema": "l2_adj", "parent_index_name": "idx_mpr_sym",
         "idx_scan": 5, "idx_tup_read": 20, "idx_tup_fetch": 5, "size_bytes": 2000,
         "indexdef": "CREATE INDEX idx_chunk_1 ON ...",
         "parent_indexdef": "CREATE INDEX idx_mpr_sym ON ...",
         "indisunique": False, "indisprimary": False, "is_partial": False},
    ]


def test_rollup_groups_by_parent_index():
    roll = mod.rollup_indexes(_rows())
    k = "l2_adj.idx_mpr_sym"
    assert list(roll.keys()) == [k]
    assert roll[k]["idx_scan"] == 15
    assert roll[k]["size_bytes"] == 112002000
    assert roll[k]["child_index_rows"] == 2


def test_save_snapshot_accumulates_days_atomically(tmp_path):
    s1 = mod.save_snapshot(_rows(), tmp_path, day="2026-12-26")
    assert list(s1["days"]) == ["2026-12-26"]
    s2 = mod.save_snapshot(_rows(), tmp_path, day="2026-12-27")
    assert sorted(s2["days"]) == ["2026-12-26", "2026-12-27"]
    on_disk = json.loads((tmp_path / "series.json").read_text(encoding="utf-8"))
    assert on_disk["min_observe_days"] == 10
    assert on_disk["target_observe_days"] == 15
    assert (tmp_path / "snapshot_2026-12-27.json").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_script_is_strictly_read_only():
    src = (_REPO / "scripts" / "ops" / "index_stat_snapshot.py").read_text(encoding="utf-8")
    assert "pg_stat_reset()" not in src
    for verb in ("INSERT INTO", "UPDATE pg_", "DELETE FROM", "ALTER TABLE", "DROP INDEX CONCURRENTLY IF EXISTS"):
        assert verb not in src

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""冷 chunk overlay 单块串行回收（CL-20261226-04）。

背景与实证
----------
CL-20261225-03 OHLC 修复在 l0/l1/l2 产生 822 个 ``status=9`` overlay chunk
（14 GB）。CL-20261225-01 已证对**活跃 chunk** 执行重压缩为负收益（旧堆未截断，
体积反增 ~0.2G），故本脚本只处理 ``status=9 AND creation_time < now()-30d``
的非活跃冷块，且**单块串行 + 逐块行数/体积核对**，绝不批量重压缩。

2026-12-26 试点（chunk 3687, bar_5m, 2026-09-25）：
  74,022,912 B / 220,814 行 → 24,576 B / 220,814 行（回收 99.97%，1.33 s）。

安全闸门
--------
1. 无超过 60 s 的 ``idle in transaction`` 长事务（否则中止，防 VACUUM 阻塞）；
2. 每块前后行数必须逐位一致，status 必须为 1，否则立即中止；
3. 每块独立事务提交，设置
   ``timescaledb.max_tuples_decompressed_per_dml_transaction = 0``；
4. 宿主侧另须保证 /data 可用空间 >= 20G（外层 wrapper 检查）。

用法（容器内执行）
------------------
    python scripts/ops/reclaim_cold_overlay_chunks.py --dry-run
    python scripts/ops/reclaim_cold_overlay_chunks.py --limit 10
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime

from sqlalchemy import text

import sys
from pathlib import Path
_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
from app.core.db import session_scope  # noqa: E402

_SIZE_SQL = "pg_total_relation_size(format('%I.%I', c.schema_name, c.table_name))"
_COUNT_SQL = ("(xpath('/row/count/text()', query_to_xml("
              "format('SELECT count(*) FROM %I.%I', c.schema_name, c.table_name), "
              "false, true, '')))[1]::text::bigint")


def _guard_no_blocking_tx(session) -> tuple[bool, int]:
    n = int(session.execute(text("""
        SELECT count(*) FROM pg_stat_activity
        WHERE state = 'idle in transaction'
          AND now() - query_start > interval '60 seconds'
          AND pid <> pg_backend_pid()
    """)).scalar() or 0)
    return n == 0, n


def _candidates(session, min_age_days: int, limit: int):
    return session.execute(text(f"""
        SELECT c.id, h.table_name AS hypertable, c.schema_name, c.table_name,
               c.creation_time, {_SIZE_SQL} AS bytes_before,
               {_COUNT_SQL} AS rows_before
        FROM _timescaledb_catalog.chunk c
        JOIN _timescaledb_catalog.hypertable h ON h.id = c.hypertable_id
        WHERE c.status = 9 AND NOT c.dropped
          AND c.creation_time < now() - make_interval(days => :days)
        ORDER BY {_SIZE_SQL} DESC, c.id
        LIMIT :lim
    """), {"days": min_age_days, "lim": limit}).all()


def _audit(session, rec: dict) -> None:
    session.execute(text("""
        INSERT INTO ops.overlay_reclaim_audit
          (chunk_id, hypertable, chunk_name, creation_time, bytes_before,
           bytes_after, rows_before, rows_after, elapsed_ms, status_after,
           outcome, note)
        VALUES (:chunk_id, :hypertable, :chunk_name, :creation_time,
                :bytes_before, :bytes_after, :rows_before, :rows_after,
                :elapsed_ms, :status_after, :outcome, :note)
    """), rec)


def run(*, dry_run: bool, limit: int, min_age_days: int) -> dict:
    out: list[dict] = []
    stopped = ""
    with session_scope() as s:
        ok, n_block = _guard_no_blocking_tx(s)
        if not ok:
            return {"stopped": f"存在 {n_block} 个 >60s idle in transaction，拒绝回收", "records": []}
        cands = _candidates(s, min_age_days, limit)
    for c in cands:
        cid, hypertable, schema, table, creation, before, rows_before = c
        full = f"{schema}.{table}"
        base = {"chunk_id": cid, "hypertable": hypertable, "chunk_name": full,
                "creation_time": creation, "bytes_before": before,
                "rows_before": rows_before}
        if dry_run:
            out.append({**base, "outcome": "DRY_RUN"})
            continue
        t0 = time.monotonic()
        try:
            with session_scope() as s:
                ok, n_block = _guard_no_blocking_tx(s)
                if not ok:
                    stopped = f"chunk {cid}: 出现 {n_block} 个阻塞长事务"
                    _audit(s, {**base, "bytes_after": before, "rows_after": rows_before,
                               "elapsed_ms": 0, "status_after": 9,
                               "outcome": "SKIPPED", "note": stopped})
                    break
                s.execute(text("SET timescaledb.max_tuples_decompressed_per_dml_transaction = 0"))
                s.execute(text("SELECT compress_chunk(CAST(:chunk AS regclass), true, true)"),
                          {"chunk": full})
                after = int(s.execute(text(
                    "SELECT " + _SIZE_SQL + " FROM _timescaledb_catalog.chunk c WHERE c.id = :id"),
                    {"id": cid}).scalar() or 0)
                rows_after = int(s.execute(text(
                    "SELECT " + _COUNT_SQL + " FROM _timescaledb_catalog.chunk c WHERE c.id = :id"),
                    {"id": cid}).scalar() or 0)
                status_after = int(s.execute(text(
                    "SELECT status FROM _timescaledb_catalog.chunk c WHERE c.id = :id"),
                    {"id": cid}).scalar() or -1)
                elapsed = int((time.monotonic() - t0) * 1000)
                if rows_after != rows_before or status_after != 1:
                    stopped = (f"chunk {cid}: 行数/状态校验失败 "
                               f"rows {rows_before}->{rows_after} status={status_after}")
                    _audit(s, {**base, "bytes_after": after, "rows_after": rows_after,
                               "elapsed_ms": elapsed, "status_after": status_after,
                               "outcome": "FAILED", "note": stopped})
                    raise RuntimeError(stopped)
                rec = {**base, "bytes_after": after, "rows_after": rows_after,
                       "elapsed_ms": elapsed, "status_after": status_after,
                       "outcome": "RECLAIMED", "note": None}
                _audit(s, rec)
        except Exception as e:  # noqa: BLE001
            stopped = stopped or f"chunk {cid}: {type(e).__name__}: {e}"
            break
        # VACUUM 不能在事务块内执行：独立 autocommit 连接
        from app.core.db import get_engine
        with get_engine().connect().execution_options(
                isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f"VACUUM ANALYZE {full}"))
        out.append(rec)
    freed = sum(r["bytes_before"] - r["bytes_after"] for r in out
                if r.get("outcome") == "RECLAIMED")
    return {"n": len(out), "freed_bytes": freed,
            "freed_mb": round(freed / 1048576, 2),
            "stopped": stopped, "records": out}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--min-age-days", type=int, default=30)
    a = ap.parse_args()
    res = run(dry_run=a.dry_run, limit=a.limit, min_age_days=a.min_age_days)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 1 if res.get("stopped") else 0


if __name__ == "__main__":
    raise SystemExit(main())

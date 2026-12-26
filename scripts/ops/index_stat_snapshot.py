#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DB-3 索引统计只读快照采集（pg_stat_user_indexes 累积序列，不做 pg_stat_reset）。

方案硬约束（第 4 批 DB-3）：
  1. 纯只读 SELECT：绝不执行 ``pg_stat_reset``、DDL 或任何业务表写入；
  2. 每个自然日 23:55 由宿主 crontab 触发一次（覆盖日内交易 + 晚间重算/回填），
     在 ``/app/runtime/index_stat_snapshots``（宿主持久卷）落盘：
       - ``snapshot_YYYYMMDD.json``：当日原始逐关系明细（含 indexdef，便于日后回滚 DDL）；
       - ``series.json``：按日累积 ``rollup_by_index``（跨 chunk/分区同名索引汇总 idx_scan 等）；
  3. 至少观察满 10–15 个完整交易日（目标 15 天）后，才允许基于增量数据讨论
     ``DROP INDEX CONCURRENTLY``；本脚本本身永不删索引、永不清统计。

用法（容器内）：
  docker exec -w /app -e PYTHONPATH=/app qhyc-api python scripts/ops/index_stat_snapshot.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text

DEFAULT_OUT_DIR = "/app/runtime/index_stat_snapshots"
TARGET_OBSERVE_DAYS = 15
MIN_OBSERVE_DAYS = 10
CST = ZoneInfo("Asia/Shanghai")

_QUERY = text("""
SELECT s.schemaname, s.relname, s.indexrelname, s.indexrelid,
       COALESCE(ih.inhparent, s.indexrelid) AS parent_indexrelid,
       pn.nspname AS parent_schema, pc.relname AS parent_index_name,
       s.idx_scan, s.idx_tup_read, s.idx_tup_fetch,
       pg_relation_size(s.indexrelid) AS size_bytes,
       pg_get_indexdef(s.indexrelid) AS indexdef,
       pg_get_indexdef(COALESCE(ih.inhparent, s.indexrelid)) AS parent_indexdef,
       i.indisunique, i.indisprimary,
       (i.indpred IS NOT NULL) AS is_partial
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
LEFT JOIN pg_inherits ih ON ih.inhrelid = s.indexrelid
JOIN pg_class pc ON pc.oid = COALESCE(ih.inhparent, s.indexrelid)
JOIN pg_namespace pn ON pn.oid = pc.relnamespace
WHERE s.schemaname NOT IN
      ('pg_catalog', 'information_schema', 'timescaledb_information', '_timescaledb_catalog',
       '_timescaledb_internal')
ORDER BY s.schemaname, s.relname, s.indexrelname
""")


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    os.replace(tmp, path)


def collect_snapshot() -> list[dict]:
    from app.core.db import get_engine
    rows: list[dict] = []
    with get_engine().connect() as conn:
        # 只读事务保险：即便代码被误改，PG 层也拒绝任何写操作（且禁止 pg_stat_reset）
        for r in conn.execute(_QUERY).mappings().all():
            rows.append(dict(r))
    return rows


def rollup_indexes(rows: list[dict]) -> dict[str, dict]:
    """按父索引（pg_inherits 根）聚合超表所有子 chunk 索引的真实扫描计数。"""
    roll: dict[str, dict] = {}
    for r in rows:
        key = f"{r['parent_schema']}.{r['parent_index_name']}"
        slot = roll.setdefault(key, {
            "idx_scan": 0, "idx_tup_read": 0, "idx_tup_fetch": 0,
            "size_bytes": 0, "child_index_rows": 0,
            "parent_indexdef": r.get("parent_indexdef") or r["indexdef"],
            "is_unique": bool(r["indisunique"]), "is_partial": bool(r["is_partial"]),
        })
        slot["idx_scan"] += int(r["idx_scan"] or 0)
        slot["idx_tup_read"] += int(r["idx_tup_read"] or 0)
        slot["idx_tup_fetch"] += int(r["idx_tup_fetch"] or 0)
        slot["size_bytes"] += int(r["size_bytes"] or 0)
        slot["child_index_rows"] += 1
    return roll


def save_snapshot(rows: list[dict], out_dir: Path, day: str | None = None) -> dict:
    now = datetime.now(CST)
    day = day or now.strftime("%Y-%m-%d")
    roll = rollup_indexes(rows)
    snapshot = {
        "captured_at": now.isoformat(),
        "day": day,
        "row_count": len(rows),
        "rollup_index_count": len(roll),
        "indexes": roll,
        "raw_relations": rows,
    }
    _atomic_write_json(out_dir / f"snapshot_{day}.json", snapshot)
    _atomic_write_json(out_dir / "snapshot_latest.json", snapshot)

    series_path = out_dir / "series.json"
    if series_path.exists():
        try:
            series = json.loads(series_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            series = {}
    else:
        series = {}
    if not isinstance(series.get("days"), dict):
        series = {"version": 1, "started_at": now.isoformat(), "days": {}}
    series["days"][day] = {
        "captured_at": now.isoformat(),
        "row_count": len(rows),
        "rollup_index_count": len(roll),
        # 每日序列只存计数与体积，indexdef 放顶层 index_meta 避免逐日重复膨胀
        "rollup_by_index": {
            k: {kk: vv for kk, vv in v.items() if kk != "parent_indexdef"}
            for k, v in roll.items()
        },
    }
    meta_map = series.setdefault("index_meta", {})
    for k, v in roll.items():
        meta_map[k] = {
            "parent_indexdef": v["parent_indexdef"],
            "is_unique": v["is_unique"],
            "is_partial": v["is_partial"],
        }
    series["last_updated_at"] = now.isoformat()
    series["target_observe_days"] = TARGET_OBSERVE_DAYS
    series["min_observe_days"] = MIN_OBSERVE_DAYS
    _atomic_write_json(series_path, series)
    return series


def main() -> int:
    ap = argparse.ArgumentParser(description="DB-3 pg_stat_user_indexes 只读快照采集")
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    ap.add_argument("--date", default=None, help="覆盖日期标签 YYYY-MM-DD（测试用）")
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    rows = collect_snapshot()
    if not rows:
        print("[index_snapshot] ERROR pg_stat_user_indexes 返回 0 行，拒绝写空快照", file=sys.stderr)
        return 1
    series = save_snapshot(rows, out_dir, day=args.date)
    days = sorted(series["days"].keys())
    summary = {
        "ok": True,
        "out_dir": str(out_dir),
        "snapshot_rows": len(rows),
        "days_recorded": len(days),
        "days": days,
        "target_observe_days": TARGET_OBSERVE_DAYS,
        "min_observe_days": MIN_OBSERVE_DAYS,
        "observation_complete": len(days) >= MIN_OBSERVE_DAYS,
        "pg_stat_reset_executed": False,
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

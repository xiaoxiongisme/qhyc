#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""已压缩不可变 chunk 的一次性全量基线审计（CL-20261226-13）。

背景
----
DATA-NO-VOLUME-SENTINEL / DATA-OHLC-SELF-CONSISTENT 原先每次在线全表扫
3.8 亿行历史压缩存量（pg_stat_statements 实测 221.8 s / 28.3 s 级）。
TimescaleDB 2.17.1 实测不允许对启用压缩的 hypertable 加 CHECK 约束，
但**已压缩 chunk 不可变**，未压缩 chunk 才是活跃写入窗口。

本脚本对每个 (表, 校验类型) 做一次真实全表校验：
  - 发现任何脏行立即 fail-loud 中止，拒绝登记基线；
  - 校验通过后才把当前所有已压缩 chunk 清单登记进 ops.dq_chunk_baseline。
之后守卫只做：未压缩 chunk 实时扫 + 已压缩 chunk 基线覆盖断言，
耗时从分钟级降到毫秒级，且新压缩的未审计 chunk 会立即触发 FAIL。

用法（容器内执行）
------------------
    python scripts/ops/audit_chunk_baseline.py            # 只读校验
    python scripts/ops/audit_chunk_baseline.py --apply     # 落基线留证
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from sqlalchemy import text

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
from app.core.db import session_scope  # noqa: E402

CL_REF = "CL-20261226-13"

VOLUME_TABLES = (
    "l0_raw.minute_bar",
    "l1_mkt.bar_5m", "l1_mkt.bar_15m", "l1_mkt.bar_30m", "l1_mkt.bar_60m",
    "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba",
    "l2_adj.bar_30m_ba", "l2_adj.bar_60m_ba",
)
OHLC_TABLES = (
    "l1_mkt.bar_5m", "l1_mkt.bar_15m",
    "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba",
)
L1_GRID_TABLES = ("bar_5m", "bar_15m", "bar_30m", "bar_60m")
L1_GRID_BAD_LABELS = {
    "bar_60m": ["09:00", "11:00", "13:00", "14:00", "21:00"],
    "bar_30m": ["09:00", "10:30", "11:00", "11:30", "13:30", "14:00", "21:00"],
    "bar_15m": ["09:00", "10:30", "13:30", "21:00"],
    "bar_5m":  ["09:00", "10:20", "10:25", "10:30", "13:30", "21:00"],
}
L1_GRID_PRED = ("symbol = ANY(:syms) "
                "AND bucket >= timestamptz '2015-01-01 00:00+08' "
                "AND to_char(bucket, 'HH24:MI') = ANY(:labs)")
CHECKS = {
    "volume_nonneg": (VOLUME_TABLES, "volume < 0"),
    "ohlc_self_consistent": (
        OHLC_TABLES,
        "high < greatest(open, close) OR low > least(open, close) OR high < low",
    ),
    "l1_session_grid": (tuple(f"l1_mkt.{t}" for t in L1_GRID_TABLES), L1_GRID_PRED),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="写入 ops.dq_chunk_baseline；默认只读校验不写库")
    ap.add_argument("--only", choices=tuple(CHECKS),
                    help="只审计指定校验类型（增量补齐，避免重跑已审类型）")
    ap.add_argument("--statement-timeout", type=int, default=1800000)
    args = ap.parse_args()

    report: list[dict] = []
    with session_scope() as s:
        s.execute(text(f"SET LOCAL statement_timeout = {int(args.statement_timeout)}"))
        syms: list[str] = []
        if not args.only or args.only == "l1_session_grid":
            vs = s.execute(text(
                "SELECT variety_code FROM l3_ref.tradable_variety "
                "WHERE effective_from <= CURRENT_DATE "
                "AND (effective_to IS NULL OR effective_to >= CURRENT_DATE) "
                "ORDER BY 1")).fetchall()
            syms = sorted({v + suf for (v,) in vs for suf in ("888", "8888")})
        selected = {args.only: CHECKS[args.only]} if args.only else CHECKS
        for check_type, (tables, pred) in selected.items():
            for t in tables:
                hs, ht = t.split(".", 1)
                params = {}
                if check_type == "l1_session_grid":
                    params = {"syms": syms, "labs": L1_GRID_BAD_LABELS[ht]}
                t0 = time.monotonic()
                bad = s.execute(
                    text(f"SELECT 1 FROM {t} WHERE {pred} LIMIT 1"), params).scalar()
                if bad is not None:
                    raise RuntimeError(
                        f"FAIL-LOUD: {t} 存在 {check_type} 脏行，拒绝登记基线")
                chunks = s.execute(text("""
                    SELECT chunk_schema, chunk_name
                    FROM timescaledb_information.chunks
                    WHERE hypertable_schema = :hs
                      AND hypertable_name = :ht
                      AND is_compressed
                """), {"hs": hs, "ht": ht}).fetchall()
                if args.apply:
                    for cs, cn in chunks:
                        s.execute(text("""
                            INSERT INTO ops.dq_chunk_baseline
                                (hypertable_schema, hypertable_name, check_type,
                                 chunk_schema, chunk_name, cl_ref)
                            VALUES (:hs, :ht, :ct, :cs, :cn, :ref)
                            ON CONFLICT (hypertable_schema, hypertable_name,
                                         check_type, chunk_schema, chunk_name)
                            DO UPDATE SET verified_at = now(),
                                          cl_ref = EXCLUDED.cl_ref
                        """), {"hs": hs, "ht": ht, "ct": check_type,
                               "cs": cs, "cn": cn, "ref": CL_REF})
                report.append({
                    "check": check_type, "table": t,
                    "compressed_chunks": len(chunks), "clean": True,
                    "ms": round((time.monotonic() - t0) * 1000, 1),
                })
    print(json.dumps({"apply": args.apply, "cl_ref": CL_REF,
                      "tables": report}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

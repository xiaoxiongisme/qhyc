#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DB-1 第 3 步候选甲：已压缩 chunk 原堆追压 + 空索引壳 VACUUM FULL 回收（单批独立 CL）。

背景与实证（2026-12-26）
----------------------
生产 2,020 个 ``is_compressed=true`` 块残留 ``heap + idx`` 物理分配约 65.46 GiB
（``db1_pure_heap_audit/physical_sweep.json``）。隔离容器（TimescaleDB 2.17.1-pg16，
与生产同版）已 L1 验证路径 A+B：

1. 默认 ``compress_chunk(chunk)``（``if_not_compressed => true``、``recompress => false``）
   把已压缩块原堆中的晚到活行压入列存，``FROM ONLY`` 原堆行数归 0、父表强指纹逐位不变；
   严禁误用 ``if_not_compressed => false``（语义是「已压缩则报错」而非重压缩）。
2. ``VACUUM (FULL, ANALYZE) <chunk>``（PG16 不支持 ``ONLY``；chunk 是叶子关系不递归父表）
   把残余空索引页壳收到每索引 8,192 B，父表计划与数据指纹不变。

安全闸门
--------
- 单次 CLI 调用 = 一个微批次（默认 10 块）= 一条独立 ``ops.change_log`` 台账；
  ``invariant_keys`` 恒为 SQL NULL（绝不触发守卫豁免），commit 用完整 40 位 SHA。
- 必须 ``--apply`` 才写库；默认 ``--dry-run`` 只读且连接级 ``default_transaction_read_only=on``。
- 全程单连接 ``AUTOCOMMIT``（``VACUUM FULL`` 不能在事务块内执行），用
  ``SET SESSION lock_timeout``（不是 ``SET LOCAL``，后者在 AUTOCOMMIT 下静默失效）
  并实测 ``current_setting('lock_timeout')`` 核验生效。
- 锁/语句超时（SQLSTATE 55P03 / 57014 / 40P01）记录跳过并可重入，绝不阻塞线上业务。
- 每块校验：前后 ``is_compressed=true``、父表该块时间切片 ``count(*)`` 前后逐位相等、
  ``compress_chunk`` 后 ``count(*) FROM ONLY`` = 0 才执行 ``VACUUM FULL``。
  行数或压缩态异常立即抛 ``DataIntegrityError`` 硬中止（留 ``in_progress`` 台账告警，不虚报 verified）。
- 选块仅取 ``range_end < now() - :min_age_hours``（默认 24h，避开实时/冷补采集窗口），
  且只挑仍有残余的块（``heap_bytes > 0 OR idx_bytes > n_idx*8192 + slack``）——已收壳块
  自动不再入选，天然断点续跑。每块前检查 ``idle in transaction > 60s``，存在则批次中止。

输出
----
stdout 每行一个 JSON 对象（``type=candidate_batch | chunk | batch_summary``），由外层
wrapper 落盘到宿主审计目录；人类可读诊断走 stderr。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TIMEOUT_SQLSTATES = frozenset({"55P03", "57014", "40P01"})

DEFAULT_LOCK_TIMEOUT = "3s"
DEFAULT_STATEMENT_TIMEOUT = "300s"

SQL_CANDIDATES = """
WITH c AS (
    SELECT ch.hypertable_schema, ch.hypertable_name,
           ch.chunk_schema, ch.chunk_name,
           ch.range_start, ch.range_end,
           d.column_name AS time_col,
           EXISTS (SELECT 1 FROM information_schema.columns ic
                    WHERE ic.table_schema = ch.hypertable_schema
                      AND ic.table_name = ch.hypertable_name
                      AND ic.column_name = d.column_name
                      AND ic.data_type = 'date') AS time_is_date,
           pg_relation_size(format('%I.%I', ch.chunk_schema, ch.chunk_name)::regclass) AS heap_bytes,
           pg_indexes_size(format('%I.%I', ch.chunk_schema, ch.chunk_name)::regclass) AS idx_bytes,
           (SELECT count(*) FROM pg_index i
             WHERE i.indrelid = format('%I.%I', ch.chunk_schema, ch.chunk_name)::regclass)::int AS n_indexes
    FROM timescaledb_information.chunks ch
    JOIN timescaledb_information.dimensions d
      ON d.hypertable_schema = ch.hypertable_schema
     AND d.hypertable_name = ch.hypertable_name
     AND d.dimension_number = 1
    WHERE ch.is_compressed
      AND ch.range_end IS NOT NULL
      AND ch.range_end < now() - make_interval(hours => :min_age_hours)
)
SELECT * FROM c
WHERE (heap_bytes > 0 OR idx_bytes > n_indexes * 8192 + :slack_bytes)
  AND (CAST(:ht AS text) IS NULL OR (hypertable_schema || '.' || hypertable_name) = CAST(:ht AS text))
  AND (CAST(:chunk_names AS text[]) IS NULL OR chunk_name = ANY(CAST(:chunk_names AS text[])))
ORDER BY {order_sql}
LIMIT :lim
"""

ORDER_SQL_MAP = {
    "bytes_asc": "(heap_bytes + idx_bytes) ASC, chunk_name ASC",
    "bytes_desc": "(heap_bytes + idx_bytes) DESC, chunk_name ASC",
    "ht_bytes_asc": "(hypertable_schema || '.' || hypertable_name) ASC, (heap_bytes + idx_bytes) ASC",
}

SQL_IDLE_TX_COUNT = """
SELECT count(*) FROM pg_stat_activity
WHERE state = 'idle in transaction'
  AND now() - query_start > interval '60 seconds'
  AND pid <> pg_backend_pid()
"""


class ReclaimError(RuntimeError):
    pass


class DataIntegrityError(ReclaimError):
    """数据指纹/行数/压缩态核验失败：必须立即硬中止，禁止继续下一批。"""


class GateAbort(ReclaimError):
    """外部闸门（如 >60s idle in transaction）触发：安全暂停，可稍后重入。"""


def validate_ident(name: str) -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"非法 SQL 标识符: {name!r}")
    return name


def parse_pg_timeout_ms(val: str) -> int:
    """解析 PG ``current_setting('lock_timeout')`` 返回值（如 '3s'/'3000ms'/'5min'/'0'）为毫秒。"""
    s = str(val).strip().lower()
    m = re.fullmatch(r"(\d+)\s*(us|ms|s|min|h)?", s)
    if not m:
        raise ValueError(f"无法解析超时设置: {val!r}")
    n = int(m.group(1))
    unit = m.group(2) or "ms"
    mult = {"us": 0.001, "ms": 1, "s": 1000, "min": 60000, "h": 3600000}[unit]
    return int(n * mult)


def _is_timeout_err(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    for _ in range(5):
        if cur is None:
            break
        sqlstate = getattr(cur, "sqlstate", None)
        if sqlstate in _TIMEOUT_SQLSTATES:
            return True
        cur = getattr(cur, "orig", None) or getattr(cur, "__cause__", None)
    msg = str(exc).lower()
    return any(k in msg for k in ("lock timeout", "statement timeout", "deadlock detected"))


def qtable(schema: str, name: str) -> str:
    return f'"{validate_ident(schema)}"."{validate_ident(name)}"'


def sql_explain_raw_only(chunk_schema: str, chunk_name: str) -> str:
    # 不带 ONLY 会被 planner hook 展开 DecompressChunk 造成假口径；必须 FROM ONLY。
    return f"EXPLAIN (COSTS OFF) SELECT count(*) FROM ONLY {qtable(chunk_schema, chunk_name)}"


def sql_raw_only_count(chunk_schema: str, chunk_name: str) -> str:
    return f"SELECT count(*) FROM ONLY {qtable(chunk_schema, chunk_name)}"


def sql_parent_slice_count(ht_schema: str, ht_name: str, time_col: str, time_is_date: bool = False) -> str:
    # 根因排坑（CL-20261226-103 实测）：daily_bar.trade_date 是 date，而 chunk range_start
    # 是 UTC 零点对应的 '08:00+08' timestamptz。若对 date 列传 timestamptz 边界，TimescaleDB
    # 行级 Vectorized Filter 用 date(timestamptz)（午夜），而列存 _ts_meta_max_1（date 型）裁剪
    # 却按 timestamptz '08:00' 比较，导致仅含边界日期的压缩批被整批误裁（差 1~53 行假阳性）。
    # 故 date 型时间列必须 CAST AS date 并传纯 'YYYY-MM-DD'，使行过滤与元数据裁剪同为 date=date。
    ctype = "date" if time_is_date else "timestamptz"
    return (
        f"SELECT count(*) FROM {qtable(ht_schema, ht_name)} "
        f"WHERE {validate_ident(time_col)} >= CAST(:r0 AS {ctype}) "
        f"AND {validate_ident(time_col)} < CAST(:r1 AS {ctype})"
    )


def _scalar_first(res) -> int:
    row = res.fetchone()
    if row is None:
        raise ReclaimError("查询未返回行（fetchone=None），拒绝按 0 处理")
    return int(row[0] or 0)


def open_autocommit_conn(*, lock_timeout: str, statement_timeout: str, readonly: bool = False):
    """开启 AUTOCOMMIT 专用连接并 SET SESSION 超时，实测 current_setting 防 SET LOCAL 假设置。"""
    from sqlalchemy import text as sa_text
    from app.core.db import get_engine  # noqa: WPS433 (lazy import 便于无 DB 单测)

    conn = get_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        conn.exec_driver_sql(f"SET SESSION lock_timeout = '{lock_timeout}'")
        conn.exec_driver_sql(f"SET SESSION statement_timeout = '{statement_timeout}'")
        if readonly:
            conn.exec_driver_sql("SET SESSION default_transaction_read_only = on")
        row = conn.execute(sa_text(
            "SELECT current_setting('lock_timeout'), current_setting('statement_timeout')"
        )).fetchone()
        got_lock_ms = parse_pg_timeout_ms(row[0])
        got_stmt_ms = parse_pg_timeout_ms(row[1])
        want_lock_ms = parse_pg_timeout_ms(lock_timeout)
        want_stmt_ms = parse_pg_timeout_ms(statement_timeout)
        if got_lock_ms != want_lock_ms or got_stmt_ms != want_stmt_ms:
            raise ReclaimError(
                f"会话超时设置未生效: lock={got_lock_ms}ms(期望{want_lock_ms}) "
                f"stmt={got_stmt_ms}ms(期望{want_stmt_ms})"
            )
        return conn
    except Exception:
        conn.close()
        raise


def run_sql(conn, sql: str, params: dict | None = None):
    """统一经 SQLAlchemy text() 执行绑定参数查询（兼容 :name 占位与 AUTOCOMMIT）。"""
    from sqlalchemy import text as sa_text
    return conn.execute(sa_text(sql), params or {})


def check_idle_tx_gate(conn) -> tuple[bool, int]:
    n = _scalar_first(run_sql(conn, SQL_IDLE_TX_COUNT))
    return n == 0, n


def assert_raw_plan_no_decompress(conn, chunk_schema: str, chunk_name: str) -> str:
    rows = run_sql(conn, sql_explain_raw_only(chunk_schema, chunk_name)).fetchall()
    plan = " | ".join(str(r[0]) for r in rows)
    if "DecompressChunk" in plan:
        raise DataIntegrityError(
            f"{chunk_schema}.{chunk_name} FROM ONLY 计划仍含 DecompressChunk: {plan}"
        )
    return plan


def process_chunk(conn, cand: dict) -> dict:
    """对单个已压缩 chunk 串行执行候选甲；超时类跳过返回记录，数据异常抛 DataIntegrityError。"""
    cs, cn = cand["chunk_schema"], cand["chunk_name"]
    hs, hn, tcol = cand["hypertable_schema"], cand["hypertable_name"], cand["time_col"]
    validate_ident(cs), validate_ident(cn), validate_ident(hs), validate_ident(hn), validate_ident(tcol)
    full_chunk = f"{cs}.{cn}"
    rec = {
        "type": "chunk",
        "chunk": full_chunk,
        "ht": f"{hs}.{hn}",
        "range_start": str(cand["range_start"]),
        "range_end": str(cand["range_end"]),
        "heap_before": int(cand["heap_bytes"]),
        "idx_before": int(cand["idx_bytes"]),
    }
    t0 = time.monotonic()

    # 1) 实时核验仍处于压缩态
    is_comp = run_sql(
        conn,
        "SELECT is_compressed FROM timescaledb_information.chunks "
        "WHERE chunk_schema = :cs AND chunk_name = :cn",
        {"cs": cs, "cn": cn},
    ).scalar()
    if not is_comp:
        rec.update(outcome="SKIPPED_NOT_COMPRESSED", elapsed_s=round(time.monotonic() - t0, 3))
        return rec

    # 2) 原堆 EXPLAIN 计划核验（元数据操作，不扫页；严禁未加 ONLY 的口径）
    assert_raw_plan_no_decompress(conn, cs, cn)

    # 3) 父表该块时间切片逻辑行数（before）
    t_is_date = bool(cand.get("time_is_date"))
    rec["time_is_date"] = t_is_date
    r0_param = str(cand["range_start"])[:10] if t_is_date else cand["range_start"]
    r1_param = str(cand["range_end"])[:10] if t_is_date else cand["range_end"]
    pr_before = _scalar_first(run_sql(conn, sql_parent_slice_count(hs, hn, tcol, t_is_date),
                                     {"r0": r0_param, "r1": r1_param}))

    # 4) 默认 compress_chunk 追压晚到原堆行入列存
    tc = time.monotonic()
    try:
        run_sql(conn, "SELECT compress_chunk(CAST(:full AS regclass))", {"full": full_chunk})
        rec["compress_ms"] = round((time.monotonic() - tc) * 1000, 1)
    except Exception as exc:  # noqa: BLE001
        if _is_timeout_err(exc):
            run_sql(conn, "SELECT 1")
            rec.update(outcome="SKIPPED_COMPRESS_TIMEOUT", error=str(exc)[:300],
                       parent_rows=pr_before, reclaimed_bytes=0,
                       elapsed_s=round(time.monotonic() - t0, 3))
            return rec
        raise

    # 5) 原堆必须清零才允许 VACUUM FULL（有并发晚写则留待下批，不强收）
    only_rows = _scalar_first(run_sql(conn, sql_raw_only_count(cs, cn)))
    rec["only_rows_after_compress"] = only_rows
    if only_rows != 0:
        rec.update(outcome="SKIPPED_RESIDUAL_HEAP", parent_rows=int(pr_before),
                   reclaimed_bytes=0, elapsed_s=round(time.monotonic() - t0, 3))
        return rec

    # 6) VACUUM (FULL, ANALYZE) <chunk> 收索引页壳（不可加 ONLY，叶子块不递归；AUTOCOMMIT 下可执行）
    tv = time.monotonic()
    try:
        run_sql(conn, f"VACUUM (FULL, ANALYZE) {qtable(cs, cn)}")
        rec["vacuum_ms"] = round((time.monotonic() - tv) * 1000, 1)
    except Exception as exc:  # noqa: BLE001
        if _is_timeout_err(exc):
            run_sql(conn, "SELECT 1")
            rec.update(outcome="PARTIAL_COMPRESS_OK_VACUUM_TIMEOUT", error=str(exc)[:300],
                       parent_rows=int(pr_before), reclaimed_bytes=0,
                       elapsed_s=round(time.monotonic() - t0, 3))
            return rec
        raise

    # 7) 事后强核验：压缩态不变 + 父表切片逻辑行数逐位相等 + 物理字节实测
    is_comp_after = run_sql(
        conn,
        "SELECT is_compressed FROM timescaledb_information.chunks "
        "WHERE chunk_schema = :cs AND chunk_name = :cn",
        {"cs": cs, "cn": cn},
    ).scalar()
    if not is_comp_after:
        raise DataIntegrityError(f"{full_chunk} 回收后 is_compressed=false，疑似被解压！")

    pr_after = _scalar_first(run_sql(conn, sql_parent_slice_count(hs, hn, tcol, t_is_date),
                                    {"r0": r0_param, "r1": r1_param}))
    if int(pr_after) != int(pr_before):
        raise DataIntegrityError(
            f"{full_chunk} 父表切片行数前后不一致: before={pr_before} after={pr_after}，立即硬中止"
        )
    only_rows_final = _scalar_first(run_sql(conn, sql_raw_only_count(cs, cn)))
    if only_rows_final != 0:
        raise DataIntegrityError(f"{full_chunk} VACUUM 后 FROM ONLY 仍有 {only_rows_final} 行")

    heap_after = int(run_sql(conn, "SELECT pg_relation_size(CAST(:fq AS regclass))", {"fq": full_chunk}).scalar() or 0)
    idx_after = int(run_sql(conn, "SELECT pg_indexes_size(CAST(:fq AS regclass))", {"fq": full_chunk}).scalar() or 0)
    before_sz = rec["heap_before"] + rec["idx_before"]
    after_sz = heap_after + idx_after
    rec.update(
        outcome="OK_RECLAIMED" if before_sz > after_sz else "OK_NO_DELTA",
        heap_after=heap_after,
        idx_after=idx_after,
        reclaimed_bytes=before_sz - after_sz,
        parent_rows=int(pr_after),
        parent_rows_unchanged=True,
        is_compressed_after=True,
        elapsed_s=round(time.monotonic() - t0, 3),
    )
    return rec


def _emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str), flush=True)


def git_head_full() -> str:
    out = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True)
    sha = out.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ReclaimError(f"git HEAD 非 40 位完整 SHA: {sha!r}")
    return sha


def create_batch_cl(*, title: str, commit_sha: str, rationale: str, scope: str, note: str) -> str:
    """写入一条 in_progress 台账（invariant_keys 恒 NULL），返回唯一 change_id。"""
    from sqlalchemy import text
    from app.core.db import session_scope

    prefix = time.strftime("CL-%Y%m%d-", time.localtime())
    with session_scope() as s:
        base_n = int(s.execute(text("SELECT count(*) FROM ops.change_log WHERE change_id LIKE :p"),
                               {"p": f"{prefix}%"}).scalar() or 0)
        cid = ""
        for offset in range(1, 10000):
            cand_id = f"{prefix}{base_n + offset:02d}"
            exists = s.execute(text("SELECT 1 FROM ops.change_log WHERE change_id = :i"), {"i": cand_id}).first()
            if not exists:
                cid = cand_id
                break
        if not cid:
            raise ReclaimError("无法分配不冲突的 change_id")
        s.execute(text("""
            INSERT INTO ops.change_log
                (change_id, title, category, status, risk, rationale, change_summary,
                 impact_scope, invariant_keys, decision_note, commit_sha, rollback)
            VALUES (:cid, :title, 'ops', 'in_progress', 'medium', :why, '',
                    :scope, NULL, :note, :commit, :rb)
        """), {
            "cid": cid, "title": title, "why": rationale, "scope": scope, "note": note,
            "commit": commit_sha,
            "rb": "已收块无需回退（仅把原堆行压入列存并回收空索引页壳，父表数据零变化）；剩余未收块停止后续批次即可。",
        })
        s.commit()
    return cid


def finish_batch_cl(change_id: str, *, verified: bool, summary: str, extra_note: str = "") -> None:
    from sqlalchemy import text
    from app.core.db import session_scope

    with session_scope() as s:
        if verified:
            s.execute(text("""
                UPDATE ops.change_log
                   SET status = 'implemented', commit_sha = commit_sha,
                       change_summary = :sum, verified_at = now(), updated_at = now()
                 WHERE change_id = :cid
            """), {"cid": change_id, "sum": summary})
        else:
            s.execute(text("""
                UPDATE ops.change_log
                   SET status = 'in_progress', change_summary = :sum,
                       decision_note = decision_note || :extra, updated_at = now()
                 WHERE change_id = :cid
            """), {"cid": change_id, "sum": summary, "extra": extra_note})
        s.commit()
    # 硬校验：invariant_keys 必须为 SQL NULL；verified 行须满足 commit/verified_at 证据链
    with session_scope() as s:
        r = s.execute(text(
            "SELECT status, invariant_keys, commit_sha, verified_at FROM ops.change_log WHERE change_id = :cid"
        ), {"cid": change_id}).fetchone()
    if r is None or r[1] is not None:
        raise ReclaimError(f"{change_id} 台账校验失败或 invariant_keys 非 NULL: {r}")
    if verified and (r[0] != "implemented" or r[3] is None or not (r[2] and len(r[2]) == 40)):
        raise ReclaimError(f"{change_id} verified 证据链不完整: {r}")


def select_candidates(conn, *, limit: int, min_age_hours: int, slack_bytes: int,
                      ht: str | None, chunk_names: list[str] | None, order: str) -> list[dict]:
    order_sql = ORDER_SQL_MAP.get(order)
    if not order_sql:
        raise ValueError(f"非法排序键: {order}")
    arr_literal = None
    if chunk_names:
        for n in chunk_names:
            validate_ident(n)
        arr_literal = "{" + ",".join(chunk_names) + "}"
    rows = run_sql(conn, SQL_CANDIDATES.format(order_sql=order_sql), {
        "min_age_hours": int(min_age_hours), "slack_bytes": int(slack_bytes),
        "ht": ht, "chunk_names": arr_literal, "lim": int(limit),
    }).fetchall()
    # 兼容无 sqlalchemy Row 的场景（FakeConn 直接给 dict 列表）
    keys = ("hypertable_schema", "hypertable_name", "chunk_schema", "chunk_name",
            "range_start", "range_end", "time_col", "time_is_date", "heap_bytes", "idx_bytes", "n_indexes")
    out = []
    for r in rows:
        if isinstance(r, dict):
            out.append(r)
        else:
            m = r._mapping if hasattr(r, "_mapping") else dict(zip(keys, r))
            out.append({k: m[k] for k in keys})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DB-1 第3步候选甲：默认 compress_chunk + VACUUM FULL 小批回收")
    ap.add_argument("--apply", action="store_true", help="真正执行写库与台账（缺省仅 --dry-run 只读）")
    ap.add_argument("--limit", type=int, default=10, help="本批最多处理块数（默认 10，单批独立 CL）")
    ap.add_argument("--min-age-hours", type=int, default=24, help="只选 range_end 距今超过 N 小时的块（默认 24）")
    ap.add_argument("--slack-bytes", type=int, default=32768, help="索引壳阈值余量（默认 32KiB）")
    ap.add_argument("--ht", default=None, help="只处理指定超表（如 l0_raw.minute_bar）")
    ap.add_argument("--chunks", default="", help="显式指定逗号分隔 chunk_name 清单（优先于 --limit 自动选块）")
    ap.add_argument("--order", default="bytes_asc", choices=sorted(ORDER_SQL_MAP), help="候选块排序")
    ap.add_argument("--lock-timeout", default=DEFAULT_LOCK_TIMEOUT)
    ap.add_argument("--statement-timeout", default=DEFAULT_STATEMENT_TIMEOUT)
    ap.add_argument("--commit-sha", default="", help="40 位 commit SHA（默认取本地 git rev-parse HEAD）")
    ap.add_argument("--title", default="", help="CL 标题前缀")
    ap.add_argument("--inter-chunk-sleep", type=float, default=0.05)
    ap.add_argument("--audit-tag", default="", help="外部审计文件标识（写入 CL decision_note）")
    args = ap.parse_args(argv)

    # 先校验超时格式合法（防注入 SET 语句）
    parse_pg_timeout_ms(args.lock_timeout)
    parse_pg_timeout_ms(args.statement_timeout)
    chunk_names = [s.strip() for s in args.chunks.split(",") if s.strip()] or None
    lim = max(1, int(args.limit))
    if chunk_names:
        lim = max(lim, len(chunk_names)) if len(chunk_names) <= 10000 else lim

    t_start = time.monotonic()
    conn = open_autocommit_conn(lock_timeout=args.lock_timeout, statement_timeout=args.statement_timeout,
                                readonly=not args.apply)
    try:
        ok_gate, n_idle = check_idle_tx_gate(conn)
        if not ok_gate:
            print(f"[db1_step3] 闸门拒绝：存在 {n_idle} 个 >60s idle in transaction 会话", file=sys.stderr)
            _emit({"type": "batch_summary", "outcome": "GATE_ABORT_PRE", "idle_tx": n_idle})
            return 3

        cands = select_candidates(
            conn, limit=lim, min_age_hours=args.min_age_hours, slack_bytes=args.slack_bytes,
            ht=args.ht, chunk_names=chunk_names, order=args.order,
        )
        planned_bytes = sum(int(c["heap_bytes"]) + int(c["idx_bytes"]) for c in cands)
        _emit({"type": "candidate_batch", "mode": "apply" if args.apply else "dry-run",
               "count": len(cands), "planned_bytes": planned_bytes,
               "chunks": [f"{c['chunk_schema']}.{c['chunk_name']}" for c in cands]})

        if not args.apply:
            if cands:
                assert_raw_plan_no_decompress(conn, cands[0]["chunk_schema"], cands[0]["chunk_name"])
            _emit({"type": "batch_summary", "outcome": "DRY_RUN", "planned": len(cands),
                   "planned_bytes": planned_bytes, "elapsed_s": round(time.monotonic() - t_start, 2)})
            return 0

        commit_sha = args.commit_sha or git_head_full()
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            raise ReclaimError(f"--commit-sha 非 40 位完整 SHA: {commit_sha}")

        title = args.title or f"DB-1第3步候选甲批次（{len(cands)}块）"
        rationale = ("DB-1 第1步普查65.46GiB原堆+索引壳，第2步同版隔离实验L1证实默认compress_chunk"
                     "压入晚到行后FROM ONLY归零且父表指纹不变、VACUUM FULL收索引至8KiB页；用户2026-12-26授权候选甲。")
        scope = "l0_raw/l1_mkt/l2_adj 已压缩 chunk 物理页壳（单块串行，lock_timeout=3s）"
        note = f"用户2026-12-26拍板授权DB-1第3步候选甲；invariant_keys=NULL；审计tag={args.audit_tag or 'stdout-jsonl'}"
        cid = create_batch_cl(title=title, commit_sha=commit_sha, rationale=rationale, scope=scope, note=note)
        print(f"[db1_step3] 批次台账 {cid}（in_progress），开始逐块串行处理 {len(cands)} 块", file=sys.stderr)

        results: list[dict] = []
        abort_err: Exception | None = None
        for idx, cand in enumerate(cands):
            # 每块前复查 >60s idle in transaction（防与外部事务堆积相互阻塞）
            ok_gate, n_idle = check_idle_tx_gate(conn)
            if not ok_gate:
                abort_err = GateAbort(f"第 {idx} 块前出现 {n_idle} 个 >60s idle in transaction，安全暂停")
                break
            try:
                rec = process_chunk(conn, cand)
            except DataIntegrityError as exc:
                abort_err = exc
                break
            results.append(rec)
            _emit(rec)
            time.sleep(max(0.0, args.inter_chunk_sleep))

        n_ok = sum(1 for r in results if r["outcome"].startswith("OK_"))
        n_part = sum(1 for r in results if r["outcome"].startswith("PARTIAL_"))
        n_skip = sum(1 for r in results if r["outcome"].startswith("SKIPPED_"))
        reclaimed = sum(max(0, int(r.get("reclaimed_bytes") or 0)) for r in results)
        summary = (
            f"批次台账 {cid}：计划 {len(cands)} 块，实处理 {len(results)} 块（OK={n_ok}、PARTIAL={n_part}、SKIPPED={n_skip}），"
            f"物理 heap+idx 净收 {reclaimed} B（{reclaimed / 2**30:.3f} GiB）；全部 OK 块 FROM ONLY=0、父表切片行数与压缩态前后逐位一致、"
            f"invariant_keys=NULL；lock_timeout={args.lock_timeout}、statement_timeout={args.statement_timeout}。"
            f"审计明细见 stdout JSONL（tag={args.audit_tag or ''}）。"
        )
        if abort_err is not None:
            summary += f" 提前中止（已完成部分逐块核验通过）：{type(abort_err).__name__}: {str(abort_err)[:300]}"
            finish_batch_cl(cid, verified=False, summary=summary, extra_note=f"；中止：{abort_err}"[:800])
            _emit({"type": "batch_summary", "change_id": cid, "outcome": "ABORTED_PARTIAL",
                   "planned": len(cands), "processed": len(results), "ok": n_ok, "part": n_part,
                   "skip": n_skip, "reclaimed_bytes": reclaimed, "error": str(abort_err)[:500],
                   "elapsed_s": round(time.monotonic() - t_start, 2)})
            print(f"[db1_step3] 批次硬中止，CL 保持 in_progress：{abort_err}", file=sys.stderr)
            return 2

        # 正常收尾（含部分锁超时跳过）：本批实际执行过的每块均满足既定核验或明确跳过，允许 verified 收口
        finish_batch_cl(cid, verified=True, summary=summary)
        _emit({"type": "batch_summary", "change_id": cid, "outcome": "OK",
               "planned": len(cands), "processed": len(results), "ok": n_ok, "part": n_part,
               "skip": n_skip, "reclaimed_bytes": reclaimed,
               "elapsed_s": round(time.monotonic() - t_start, 2)})
        print(f"[db1_step3] 批次完成并 verified 收口 {cid}：OK={n_ok} 跳过={n_skip} 部分={n_part} 回收={reclaimed}B", file=sys.stderr)
        return 0
    finally:
        try:
            conn.exec_driver_sql("RESET lock_timeout")
            conn.exec_driver_sql("RESET statement_timeout")
            conn.exec_driver_sql("RESET default_transaction_read_only")
        except Exception:  # noqa: BLE001
            pass
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

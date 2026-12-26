#!/usr/bin/env python3
"""CL-20261224-02：L0/L1/L2 量仓口径按 2020-01-01 单双边切换统一归一。

口径契约（全库目标口径 = 现行单边，与盘立方供应层一致）：
  * 2020-01-01 00:00 Asia/Shanghai（= 2019-12-31 16:00 UTC）之前：
    SHFE / DCE / CZCE / INE 的 volume 与 open_interest 均 ÷2（旧双边 → 单边）；
    CFFEX 自始单边，不调整。
  * 2020-01-01 起：所有交易所保持单边原值；
    但本地 CSV 批导段（src IN ('local_csv_20261030','local_csv_synth_8888')）
    的 DCE 历史上被静态多除了一次 2，需 ×2 补回。换源段（akshare/tqsdk/incr_synth）
    本就是单边，严禁再乘 2。
  * L1 / L2 无 src 列：DCE 补回窗口上界锁定在换源前最后一桶
    （2026-10-30 15:00+08 = 2026-10-30 07:00 UTC），用 bucket < 2026-10-30 08:00 UTC 涵盖。

执行方式（容器内，串行 + 逐 chunk 提交 + 可续跑 + 可回滚）：
    python scripts/ops/attic/normalize_single_side_caliber.py --dry-run
    python scripts/ops/attic/normalize_single_side_caliber.py --apply --layers l0
    python scripts/ops/attic/normalize_single_side_caliber.py --apply --layers l1,l2
    python scripts/ops/attic/normalize_single_side_caliber.py --apply --resume   # 断点续跑
    python scripts/ops/attic/normalize_single_side_caliber.py --rollback         # 逆变换（volume 奇数 ±1 手）

审计：l3_ref.bak_cl20261224_02_chunk_audit 记录每个 chunk 变换前后
      (rows, sum(volume), sum(open_interest)) 与耗时；已有 forward 记录的 chunk 默认跳过，
      保证重复执行不二次除/乘。回滚按逆序处理并标 direction='rollback'。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime

import psycopg2
import psycopg2.extras

CHANGE_ID = "CL-20261224-02"
AUDIT_TABLE = "l3_ref.bak_cl20261224_02_chunk_audit"

# 2020-01-01 00:00 Asia/Shanghai = 2019-12-31 16:00 UTC
CUTOFF = "2019-12-31 16:00:00+00"
# 换源分界：local_csv DCE 末根 2026-10-30 15:00+08 (07:00 UTC)；新源首根 21:01+08
CUTOVER = "2026-10-30 08:00:00+00"
START = "2015-01-01 00:00:00+00"

PRE2020_DOUBLE = "'SHFE','DCE','CZCE','INE'"
L0_SRCS = "('local_csv_20261030','local_csv_synth_8888')"

# 层顺序：先根治 L0，再按高周期优先重建一致性
L0_TABLES = ["l0_raw.minute_bar"]
L1_TABLES = ["l1_mkt.bar_60m", "l1_mkt.bar_30m", "l1_mkt.bar_15m", "l1_mkt.bar_5m"]
L2_TABLES = ["l2_adj.bar_60m_ba", "l2_adj.bar_30m_ba",
             "l2_adj.bar_15m_ba", "l2_adj.bar_5m_ba"]


def connect():
    kw = dict(host=os.getenv("POSTGRES_HOST", "timescaledb"),
              port=int(os.getenv("POSTGRES_PORT", "5432")),
              user=os.getenv("POSTGRES_USER", "futures"),
              password=os.getenv("POSTGRES_PASSWORD", "futures"),
              dbname=os.getenv("POSTGRES_DB", "futures"))
    try:
        return psycopg2.connect(**kw)
    except Exception:
        kw["host"] = "127.0.0.1"
        return psycopg2.connect(**kw)


def ensure_audit(cur):
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS {AUDIT_TABLE} (
            layer_tag   text NOT NULL,
            chunk_name  text NOT NULL,
            range_start timestamptz,
            range_end   timestamptz,
            rows_before bigint,
            vol_before  numeric,
            oi_before   numeric,
            rows_updated bigint,
            vol_after   numeric,
            oi_after    numeric,
            direction   text NOT NULL CHECK (direction IN ('forward','rollback')),
            elapsed_s   numeric,
            done_at     timestamptz DEFAULT now(),
            PRIMARY KEY (layer_tag, chunk_name, direction)
        )
    """)


def chunk_list(cur, table: str):
    schema, name = table.split(".", 1)
    cur.execute("""
        SELECT chunk_schema, chunk_name, range_start, range_end, is_compressed
        FROM timescaledb_information.chunks
        WHERE hypertable_schema = %s AND hypertable_name = %s
          AND range_end > %s::timestamptz AND range_start < %s::timestamptz
        ORDER BY range_start, chunk_name
    """, (schema, name, START, CUTOVER))
    return cur.fetchall()


def done_chunks(cur, table: str, direction: str) -> set[str]:
    cur.execute(f"SELECT chunk_name FROM {AUDIT_TABLE} "
                f"WHERE layer_tag = %s AND direction = %s", (table, direction))
    return {r[0] for r in cur.fetchall()}


def stats(cur, chunk_rel: str):
    cur.execute(f"SELECT count(*), sum(volume), sum(open_interest) FROM {chunk_rel}")
    return cur.fetchone()


def update_sql(table: str, direction: str) -> str:
    """返回带 %s 占位 (rs, re) 的 UPDATE 语句；表名仅来自本脚本白名单。"""
    rev = direction == "rollback"
    if table in L0_TABLES:
        if not rev:
            set_clause = f"""
                volume = CASE
                    WHEN ts < %s::timestamptz AND exchange IN ({PRE2020_DOUBLE})
                        THEN round(volume / 2.0)::bigint
                    WHEN ts >= %s::timestamptz AND exchange = 'DCE'
                        THEN volume * 2
                    ELSE volume END,
                open_interest = CASE
                    WHEN ts < %s::timestamptz AND exchange IN ({PRE2020_DOUBLE})
                        THEN open_interest / 2.0
                    ELSE open_interest END"""
            where_extra = f"""
                AND src IN {L0_SRCS}
                AND ((ts < %s::timestamptz AND exchange IN ({PRE2020_DOUBLE}))
                  OR (ts >= %s::timestamptz AND exchange = 'DCE'))"""
        else:
            set_clause = f"""
                volume = CASE
                    WHEN ts < %s::timestamptz AND exchange IN ({PRE2020_DOUBLE})
                        THEN volume * 2
                    WHEN ts >= %s::timestamptz AND exchange = 'DCE'
                        THEN round(volume / 2.0)::bigint
                    ELSE volume END,
                open_interest = CASE
                    WHEN ts < %s::timestamptz AND exchange IN ({PRE2020_DOUBLE})
                        THEN open_interest * 2.0
                    ELSE open_interest END"""
            where_extra = f"""
                AND src IN {L0_SRCS}
                AND ((ts < %s::timestamptz AND exchange IN ({PRE2020_DOUBLE}))
                  OR (ts >= %s::timestamptz AND exchange = 'DCE'))"""
        return (f"UPDATE {table} SET {set_clause} "
                f"WHERE ts >= %s::timestamptz AND ts < %s::timestamptz {where_extra}")

    # L1 / L2：按 product → exchange 映射判断，DCE 补回窗口锁在换源前
    if not rev:
        set_clause = f"""
            volume = CASE
                WHEN t.bucket < %s::timestamptz AND ex.exchange IN ({PRE2020_DOUBLE})
                    THEN round(t.volume / 2.0)::bigint
                WHEN t.bucket >= %s::timestamptz AND t.bucket < %s::timestamptz
                     AND ex.exchange = 'DCE'
                    THEN t.volume * 2
                ELSE t.volume END,
            open_interest = CASE
                WHEN t.bucket < %s::timestamptz AND ex.exchange IN ({PRE2020_DOUBLE})
                    THEN t.open_interest / 2.0
                ELSE t.open_interest END"""
        where_extra = f"""
            AND ((t.bucket < %s::timestamptz AND ex.exchange IN ({PRE2020_DOUBLE}))
              OR (t.bucket >= %s::timestamptz AND t.bucket < %s::timestamptz
                  AND ex.exchange = 'DCE'))"""
    else:
        set_clause = f"""
            volume = CASE
                WHEN t.bucket < %s::timestamptz AND ex.exchange IN ({PRE2020_DOUBLE})
                    THEN t.volume * 2
                WHEN t.bucket >= %s::timestamptz AND t.bucket < %s::timestamptz
                     AND ex.exchange = 'DCE'
                    THEN round(t.volume / 2.0)::bigint
                ELSE t.volume END,
            open_interest = CASE
                WHEN t.bucket < %s::timestamptz AND ex.exchange IN ({PRE2020_DOUBLE})
                    THEN t.open_interest * 2.0
                ELSE t.open_interest END"""
        where_extra = f"""
            AND ((t.bucket < %s::timestamptz AND ex.exchange IN ({PRE2020_DOUBLE}))
              OR (t.bucket >= %s::timestamptz AND t.bucket < %s::timestamptz
                  AND ex.exchange = 'DCE'))"""
    return f"""
        WITH ex AS (
            SELECT product, max(exchange) AS exchange
            FROM l3_ref.dim_symbol
            WHERE exchange IS NOT NULL AND product ~ '^[A-Za-z]+$'
            GROUP BY product
        )
        UPDATE {table} t SET {set_clause}
        FROM ex
        WHERE substring(t.symbol from '^[A-Za-z]+') = ex.product
          AND t.bucket >= %s::timestamptz AND t.bucket < %s::timestamptz
          {where_extra}"""


def params(table: str, direction: str, rs, re_):
    if table in L0_TABLES:
        return (CUTOFF, CUTOFF, CUTOFF, rs, re_, CUTOFF, CUTOFF)
    return (CUTOFF, CUTOFF, CUTOVER, CUTOFF, rs, re_, CUTOFF, CUTOFF, CUTOVER)


def compact_chunk(conn, cs: str, cn: str) -> str:
    """压缩 chunk 就地 UPDATE 会留下未压缩 overlay 行（status=9，堆/索引约 1GB/chunk）。

    先 recompress 把 overlay 合并进压缩表（status→1），再 VACUUM 回收死元组，
    否则 90+ chunk 的重复存储会写满生产磁盘并触发 PostgreSQL PANIC。
    """
    cur = conn.cursor()
    conn.autocommit = True
    try:
        cur.execute("SELECT status FROM _timescaledb_catalog.chunk WHERE table_name = %s", (cn,))
        row = cur.fetchone()
        if row is None:
            return "no_meta"
        status = row[0]
        if status != 1:
            cur.execute("SET work_mem = '256MB'")
            cur.execute("SELECT compress_chunk(%s::regclass, true, true)",
                        (f"{cs}.{cn}",))
            cur.fetchone()
            cur.execute("RESET work_mem")
            status = 1
        cur.execute(f"VACUUM (ANALYZE) {cs}.{cn}")
        return "recompressed" if status == 1 else "vacuumed"
    finally:
        cur.close()
        conn.autocommit = False


def kill_stale_idle_tx(conn, min_age_s: int = 120):
    """终止长时间 idle in transaction 的泄漏连接，避免其 xmin 阻塞 VACUUM 回收。"""
    cur = conn.cursor()
    conn.autocommit = True
    try:
        cur.execute("""
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND state = 'idle in transaction'
              AND xact_start < now() - make_interval(secs => %s)
              AND pid <> pg_backend_pid()
        """, (min_age_s,))
        killed = [r[0] for r in cur.fetchall() if r[0]]
    finally:
        cur.close()
        conn.autocommit = False
    if killed:
        print(f"  [vacuum-guard] terminated stale idle-in-transaction: {killed}", flush=True)
    return killed


def process_chunk(conn, table: str, cs: str, cn: str, rs, re_, direction: str,
                  apply_change: bool, verify_only: bool = False):
    chunk_rel = f"{cs}.{cn}"
    cur = conn.cursor()
    t0 = time.monotonic()
    try:
        n0, v0, o0 = stats(cur, chunk_rel)
        if verify_only:
            print(f"  [check] {cn[:28]:28s} rows={n0:>9,} vol={v0} oi={o0}", flush=True)
            return
        if apply_change:
            # 直接 UPDATE 压缩 chunk：TimescaleDB 2.17 按压缩段就地重写并保持压缩，
            # 实测 122 万行 chunk 53s，比 decompress+UPDATE+compress(~80s) 更省内存/磁盘。
            # 必须解除默认 100000 行解压上限，否则报 tuple decompression limit exceeded。
            cur.execute("SET LOCAL timescaledb.max_tuples_decompressed_per_dml_transaction = 0")
            cur.execute(update_sql(table, direction),
                        params(table, direction, rs, re_))
            updated = cur.rowcount
            n1, v1, o1 = stats(cur, chunk_rel)
            elapsed = round(time.monotonic() - t0, 2)
            cur.execute(f"""
                INSERT INTO {AUDIT_TABLE}
                    (layer_tag, chunk_name, range_start, range_end,
                     rows_before, vol_before, oi_before,
                     rows_updated, vol_after, oi_after, direction, elapsed_s)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (layer_tag, chunk_name, direction) DO UPDATE SET
                    rows_before=EXCLUDED.rows_before, vol_before=EXCLUDED.vol_before,
                    oi_before=EXCLUDED.oi_before, rows_updated=EXCLUDED.rows_updated,
                    vol_after=EXCLUDED.vol_after, oi_after=EXCLUDED.oi_after,
                    elapsed_s=EXCLUDED.elapsed_s, done_at=now()
            """, (table, cn, rs, re_, n0, v0, o0, updated, v1, o1, direction, elapsed))
            conn.commit()
            print(f"  [ok] {cn[:28]:28s} rows={n0:>9,} updated={updated:>9,} "
                  f"vol {v0} -> {v1} | {elapsed}s", flush=True)
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        raise RuntimeError(f"{table} / {cn}: {type(exc).__name__}: {exc}") from exc
    finally:
        cur.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真正执行（默认只 dry-run）")
    ap.add_argument("--dry-run", action="store_true", help="列出受影响 chunk 与汇总")
    ap.add_argument("--rollback", action="store_true", help="按逆变换回滚")
    ap.add_argument("--resume", action="store_true", help="跳过审计表中已完成的 chunk（默认即跳过）")
    ap.add_argument("--force", action="store_true", help="忽略审计记录强制重跑（危险：会二次除/乘）")
    ap.add_argument("--layers", default="l0,l1,l2", help="逗号分隔：l0,l1,l2")
    ap.add_argument("--max-chunks", type=int, default=0, help="本轮最多处理 chunk 数（0=不限）")
    ap.add_argument("--only-chunk", default="", help="只处理指定 chunk_name")
    ap.add_argument("--chunk-shard", default="",
                    help="固定分片 i/n（如 0/2、1/2）：按全量 chunk 序号取模，多进程分片绝不重叠")
    ap.add_argument("--verify", action="store_true", help="只打印每个 chunk 当前统计，不做变换")
    ap.add_argument("--vacuum-each", action="store_true",
                    help="每处理 1 个 chunk 后立即重压缩+VACUUM 回收 overlay，防磁盘写满")
    ap.add_argument("--compact-overlay", action="store_true",
                    help="仅对 L0 已处理 chunk 做 recompress+VACUUM 空间回收，不做数据变换")
    args = ap.parse_args()
    direction = "rollback" if args.rollback else "forward"

    wanted = {x.strip().lower() for x in args.layers.split(",") if x.strip()}
    tables = []
    for layer in ("l0", "l1", "l2"):
        if layer in wanted:
            tables += {"l0": L0_TABLES, "l1": L1_TABLES, "l2": L2_TABLES}[layer]
    if not tables:
        raise SystemExit("无有效 layer")

    conn = connect()
    conn.autocommit = False
    cur = conn.cursor()
    ensure_audit(cur)
    conn.commit()

    if args.compact_overlay:
        conn.autocommit = True
        cur.execute("""
            SELECT ch.chunk_schema, ch.chunk_name
            FROM timescaledb_information.chunks ch
            JOIN _timescaledb_catalog.chunk c ON c.table_name = ch.chunk_name
            WHERE ch.hypertable_name = 'minute_bar' AND c.status <> 1
            ORDER BY ch.range_start
        """)
        targets = cur.fetchall()
        conn.autocommit = False
        print(f"\n=== compact-overlay: {len(targets)} chunks ===", flush=True)
        for cs, cn in targets:
            kill_stale_idle_tx(conn)
            t0 = time.monotonic()
            sz0 = None
            conn.autocommit = True
            try:
                cur.execute("SELECT pg_size_pretty(pg_total_relation_size(%s::regclass))",
                            (f"{cs}.{cn}",))
                sz0 = cur.fetchone()[0]
            finally:
                conn.autocommit = False
            act = compact_chunk(conn, cs, cn)
            conn.autocommit = True
            try:
                cur.execute("SELECT pg_size_pretty(pg_total_relation_size(%s::regclass))",
                            (f"{cs}.{cn}",))
                sz1 = cur.fetchone()[0]
            finally:
                conn.autocommit = False
            print(f"  [compact] {cn:28s} {sz0} -> {sz1} ({act}, {time.monotonic()-t0:.1f}s)",
                  flush=True)
        return 0

    total = 0
    for table in tables:
        chunks = chunk_list(cur, table)
        if args.chunk_shard and direction == "forward":
            sh, nsh = (int(x) for x in args.chunk_shard.split("/"))
            chunks = [c for idx, c in enumerate(chunks) if idx % nsh == sh]
        done = set() if args.force else done_chunks(cur, table, direction)
        if direction == "rollback":
            # 回滚只处理已有 forward 记录的 chunk，按逆序；且跳过已回滚的
            fwd = done_chunks(cur, table, "forward")
            chunks = [c for c in reversed(chunks) if c[1] in fwd]
        if args.only_chunk:
            chunks = [c for c in chunks if c[1] == args.only_chunk]
        todo = [c for c in chunks if c[1] not in done]
        print(f"\n=== {table}: chunks={len(chunks)}, todo={len(todo)} "
              f"(direction={direction}, apply={args.apply}) ===", flush=True)
        if args.dry_run or not args.apply:
            for cs, cn, rs, re_, comp in todo[:8]:
                print(f"  [plan] {cn} {rs} ~ {re_} compressed={comp}", flush=True)
            if len(todo) > 8:
                print(f"  ... 共 {len(todo)} 个 chunk", flush=True)
            continue
        for cs, cn, rs, re_, comp in todo:
            if args.max_chunks and total >= args.max_chunks:
                print(f"\n[stop] 达到 --max-chunks={args.max_chunks}，本轮结束（可 --resume 续跑）")
                cur.close()
                conn.close()
                return 0
            process_chunk(conn, table, cs, cn, rs, re_, direction, True, args.verify)
            total += 1
            if args.vacuum_each and table in L0_TABLES:
                kill_stale_idle_tx(conn)
                act = compact_chunk(conn, cs, cn)
                print(f"  [compact] {cn:28s} {act}", flush=True)
    cur.close()
    conn.close()
    print(f"\n[done] {CHANGE_ID}: 本轮处理 {total} 个 chunk", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

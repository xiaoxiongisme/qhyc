# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
c.autocommit = True
cur = c.cursor()

print("=" * 70)
print("1) BA MATERIALIZED TABLE INTEGRITY (post-restart)")
print("=" * 70)
for freq, tbl in [("min5", "bar_5m_ba"), ("min15", "bar_15m_ba"),
                  ("min30", "bar_30m_ba"), ("min60", "bar_60m_ba")]:
    cur.execute(f"SELECT count(*) FROM l2_adj.{tbl}")
    n = cur.fetchone()[0]
    cur.execute(f"SELECT count(DISTINCT symbol) FROM l2_adj.{tbl}")
    s = cur.fetchone()[0]
    cur.execute(f"SELECT min(bucket), max(bucket) FROM l2_adj.{tbl}")
    lo, hi = cur.fetchone()
    print(f"  {tbl:12s}: rows={n:>12,} symbols={s:>3} range=[{lo} -> {hi}]")

print("=" * 70)
print("2) API-SIDE READ SMOKE TEST (as-of join path)")
print("=" * 70)
cur.execute("""
    SELECT count(*) FROM l2_adj.bar_15m_ba ba
    JOIN l2_adj.roll_segment rs ON rs.symbol = ba.symbol
      AND rs.seg_start <= ba.bucket
    WHERE ba.symbol = 'RB888'
""")
print(f"  RB888 as-of join sample rows: {cur.fetchone()[0]:,}")

print("=" * 70)
print("3) pg_stat_statements TOP QUERIES (by total_exec_time)")
print("=" * 70)
cur.execute("""
    SELECT
        round(sum(total_exec_time)::numeric, 1) AS total_ms,
        count(*) AS n_stmts,
        round(avg(mean_exec_time)::numeric, 3) AS avg_mean_ms
    FROM pg_stat_statements
""")
tot_ms, n_stmts, avg_mean = cur.fetchone()
print(f"  aggregated: total_exec_time={tot_ms} ms over {n_stmts} distinct statements, avg mean_exec_time={avg_mean} ms")
print()
cur.execute("""
    SELECT
        round(total_exec_time::numeric, 1) AS total_ms,
        round(mean_exec_time::numeric, 3) AS mean_ms,
        calls,
        round(rows::numeric, 0) AS rows_out,
        left(query, 60) AS q
    FROM pg_stat_statements
    ORDER BY total_exec_time DESC
    LIMIT 15
""")
print(f"  {'total_ms':>10} {'mean_ms':>9} {'calls':>6} {'rows':>10}  query")
for total_ms, mean_ms, calls, rows_out, q in cur.fetchall():
    print(f"  {total_ms:>10} {mean_ms:>9} {calls:>6} {rows_out:>10}  {q}")

print("=" * 70)
print("4) SETTINGS")
print("=" * 70)
for setting in ("shared_preload_libraries", "track_activity_query_size",
               "pg_stat_statements.track", "pg_stat_statements.max"):
    cur.execute(f"SHOW {setting}")
    print(f"  {setting:38s}: {cur.fetchone()[0]}")
cur.execute("SELECT count(*) FROM pg_stat_statements WHERE query LIKE 'CREATE EXTENSION%' OR query LIKE 'SELECT pg_stat_statements%'")
print(f"  (internal setup stmts excluded from top list: {cur.fetchone()[0]})")

c.close()
print("PGSS_REPORT_DONE")

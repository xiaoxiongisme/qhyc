# -*- coding: utf-8 -*-
"""应用 041：对 l2_adj.bar_5m_ba 启用压缩（>7 天）+ 自动压缩策略。"""
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
c.autocommit = True
cur = c.cursor()

print("step1: ALTER TABLE SET compress ...")
cur.execute(
    "ALTER TABLE l2_adj.bar_5m_ba SET ("
    "timescaledb.compress, "
    "timescaledb.compress_segmentby = 'symbol', "
    "timescaledb.compress_orderby = 'bucket DESC')"
)
print("  ok")

print("step2: compress chunks older than 7 days ...")
cur.execute(
    "SELECT compress_chunk(i) FROM show_chunks('l2_adj.bar_5m_ba', "
    "older_than => interval '7 days') i"
)
compressed = cur.fetchall()
print("  compressed %d chunks" % len(compressed))

print("step3: add_compression_policy(7 days) ...")
try:
    cur.execute(
        "SELECT add_compression_policy('l2_adj.bar_5m_ba', INTERVAL '7 days')"
    )
    row = cur.fetchone()
    print("  policy job id =", row)
except Exception as e:
    print("  add_compression_policy skipped/failed (may already exist):", e)

# verify
cur.execute(
    "SELECT count(*) FROM _timescaledb_catalog.chunk c "
    "JOIN _timescaledb_catalog.hypertable h ON h.id=c.hypertable_id "
    "WHERE h.table_name='bar_5m_ba' AND c.dropped IS FALSE AND c.compressed IS TRUE"
)
print("compressed chunks now:", cur.fetchone()[0])
cur.close()
c.close()
print("041 APPLIED")

# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
cur = c.cursor()

cur.execute("SELECT count(*) FROM l2_adj.bar_5m_ba")
total = cur.fetchone()[0]
print("bar_5m_ba total rows after compression:", total)

cur.execute(
    "SELECT count(*) FROM _timescaledb_catalog.chunk c "
    "JOIN _timescaledb_catalog.hypertable h ON h.id=c.hypertable_id "
    "WHERE h.table_name='bar_5m_ba' AND c.dropped IS FALSE "
    "AND c.compressed_chunk_id IS NOT NULL"
)
print("compressed chunks:", cur.fetchone()[0])

# transparent read from a compressed (old) region
cur.execute(
    "SELECT count(*) FROM l2_adj.bar_5m_ba "
    "WHERE bucket < '2020-01-01'::timestamptz LIMIT 1"
)
cur.fetchone()
cur.execute(
    "SELECT symbol, bucket, open, adj_offset FROM l2_adj.bar_5m_ba "
    "WHERE bucket < '2016-01-01'::timestamptz LIMIT 3"
)
print("sample read from compressed region:", cur.fetchall())
c.close()
print("VERIFY OK")

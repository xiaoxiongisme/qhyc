# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
cur = c.cursor()
rows = [("min5", "l1_mkt.bar_5m", "l2_adj.bar_5m_ba"),
        ("min15", "l1_mkt.bar_15m", "l2_adj.bar_15m_ba"),
        ("min30", "l1_mkt.bar_30m", "l2_adj.bar_30m_ba"),
        ("min60", "l1_mkt.bar_60m", "l2_adj.bar_60m_ba")]
for freq, src, dst in rows:
    cur.execute("SELECT count(*) FROM %s WHERE symbol ~ '^[A-Za-z]+888$'" % src)
    n888 = cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM %s" % dst)
    ndst = cur.fetchone()[0]
    cur.execute("SELECT count(DISTINCT symbol) FROM %s" % src)
    nsym_src = cur.fetchone()[0]
    print("%s: src_distinct=%d src_888_rows=%d dst_rows=%d (match=%s)"
          % (freq, nsym_src, n888, ndst, n888 == ndst))
c.close()

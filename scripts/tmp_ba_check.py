# -*- coding: utf-8 -*-
"""#8 物化构建前/后状态检查（云端容器内运行）。"""
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

conn = psycopg2.connect(**resolve_conn())
cur = conn.cursor()

cur.execute(
    "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
    "WHERE p.proname='sp_build_l2_back_adjusted' AND n.nspname='l2_adj'"
)
print("procedure sp_build_l2_back_adjusted exists:", cur.fetchone()[0] > 0)

for t in ["bar_5m_ba", "bar_15m_ba", "bar_30m_ba", "bar_60m_ba"]:
    try:
        cur.execute("SELECT count(*) FROM l2_adj.%s" % t)
        cnt = cur.fetchone()[0]
        cur.execute("SELECT min(bucket), max(bucket) FROM l2_adj.%s" % t)
        mn, mx = cur.fetchone()
        print("%-12s rows=%-10d min=%s max=%s" % (t, cnt, mn, mx))
    except Exception as e:
        print("%-12s ERROR %s" % (t, e))

cur.execute("SELECT count(*) FROM l2_adj.back_adjusted_meta")
print("back_adjusted_meta rows:", cur.fetchone()[0])

cur.execute(
    "SELECT freq, count(*) FROM l2_adj.back_adjusted_meta GROUP BY freq ORDER BY freq"
)
print("meta by freq:", cur.fetchall())

cur.close()
conn.close()

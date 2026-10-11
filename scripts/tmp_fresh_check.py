# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
cur = c.cursor()

print("freq | l1_source table            | L1 max(bucket)        | ba max(bucket)        | L1 rows      ba rows")
for freq, l1, ba in [("min5","bar_5m","bar_5m_ba"),
                      ("min15","bar_15m","bar_15m_ba"),
                      ("min30","bar_30m","bar_30m_ba"),
                      ("min60","bar_60m","bar_60m_ba")]:
    cur.execute(f"SELECT max(bucket), count(*) FROM l1_mkt.{l1}")
    l1hi, l1n = cur.fetchone()
    cur.execute(f"SELECT max(bucket), count(*) FROM l2_adj.{ba}")
    bahi, ban = cur.fetchone()
    print(f"{freq:5} | l1_mkt.{l1:12} | {str(l1hi):20} | {str(bahi):20} | {l1n:>11,} {ban:>11,}")
c.close()
print("FRESH_CHECK_DONE")

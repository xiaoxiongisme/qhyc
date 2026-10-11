# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn
c = psycopg2.connect(**resolve_conn())
cur = c.cursor()
print("== active CALL sessions ==")
cur.execute("""
  SELECT pid, state, wait_event_type, wait_event, left(query,70) AS q, now()-query_start AS dur
  FROM pg_stat_activity WHERE state<>'idle' AND query LIKE '%sp_build%' OR (query LIKE '%CALL%' AND state<>'idle')
  ORDER BY dur DESC LIMIT 10
""")
for r in cur.fetchall():
    print(" ", r)
print("== any blocked? ==")
cur.execute("""
  SELECT blocked.pid AS blocked_pid, blocking.pid AS blocking_pid, blocked.query
  FROM pg_locks blocked JOIN pg_locks blocking ON blocked.locktype=blocking.locktype
    AND blocked.database IS NOT DISTINCT FROM blocking.database AND blocked.relation IS NOT DISTINCT FROM blocking.relation
    AND blocked.page IS NOT DISTINCT FROM blocking.page AND blocked.tuple IS NOT DISTINCT FROM blocking.tuple
    AND blocked.virtualxid IS NOT DISTINCT FROM blocking.virtualxid AND blocked.transactionid IS NOT DISTINCT FROM blocking.transactionid
    AND blocked.pid <> blocking.pid
  JOIN pg_stat_activity blocked ON blocked.pid = blocked.pid
  JOIN pg_stat_activity blocking ON blocking.pid = blocking.pid
  WHERE NOT blocked.granted
  LIMIT 10
""")
rows = cur.fetchall()
print("  blocked count:", len(rows))
for r in rows:
    print("  ", r)
print("== bar_5m current max(bucket) (progress check) ==")
cur.execute("SELECT max(bucket) FROM l1_mkt.bar_5m")
print("  ", cur.fetchone()[0])
c.close()

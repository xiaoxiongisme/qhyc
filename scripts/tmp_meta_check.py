# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
cur = c.cursor()

print("== back_adjusted_meta: when each freq was last built ==")
cur.execute("""
    SELECT freq, count(*) AS syms,
           to_char(min(updated_at) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI') AS first_upd,
           to_char(max(updated_at) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI') AS last_upd,
           to_char(max(max_bucket) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI') AS meta_max_bucket
    FROM l2_adj.back_adjusted_meta GROUP BY freq ORDER BY freq
""")
print(f"  {'freq':6} {'syms':>4}  {'first_built':>16}  {'last_built':>16}  {'meta_max_bucket':>16}")
for r in cur.fetchall():
    print(f"  {r[0]:6} {r[1]:>4}  {r[2]:>16}  {r[3]:>16}  {r[4]:>16}")

print()
print("== root L0 source freshness (l0_raw.minute_bar) ==")
cur.execute("SELECT to_regclass('l0_raw.minute_bar')")
rc = cur.fetchone()[0]
if rc:
    cur.execute("SELECT max(trade_datetime) FROM l0_raw.minute_bar")
    print(f"  l0_raw.minute_bar max(trade_datetime) = {cur.fetchone()[0]}")
    cur.execute("SELECT max(trade_datetime) FROM l0_raw.minute_bar WHERE symbol='RB888'")
    print(f"  l0_raw.minute_bar[RB888] max(trade_datetime) = {cur.fetchone()[0]}")
else:
    print("  l0_raw.minute_bar not found (different schema)")

print()
print("== is scheduler L1 job producing? check recent chunks in l1_mkt.bar_5m ==")
cur.execute("""
    SELECT to_char(max(bucket) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI') FROM l1_mkt.bar_5m WHERE bucket > now() - interval '20 days'
""")
print(f"  bar_5m rows with bucket in last 20d: max = {cur.fetchone()[0]}")
c.close()
print("META_CHECK_DONE")

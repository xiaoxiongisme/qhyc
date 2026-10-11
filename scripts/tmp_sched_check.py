# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
cur = c.cursor()

cur.execute("""
    SELECT column_name, data_type FROM information_schema.columns
    WHERE table_name='task_run' ORDER BY ordinal_position
""")
cols = cur.fetchall()
print("task_run columns:", [c[0] for c in cols])
ts_col = next((c[0] for c in cols if 'time' in c[1] or 'date' in c[1]), None)
print("guess ts_col:", ts_col)
if not ts_col:
    c.close(); print("NO_TS"); raise SystemExit

cur.execute(f"""
    SELECT to_char({ts_col} AT TIME ZONE 'Asia/Shanghai','MM-DD HH24:MI') AS t, task_type, status
    FROM task_run ORDER BY {ts_col} DESC LIMIT 25
""")
print("== recent task_run (last 25) ==")
for t, tt, st in cur.fetchall():
    print(f"  {t}  {tt:28} {st}")

print()
print("== L1/bar/minute related in last 7 days ==")
cur.execute(f"""
    SELECT task_type, count(*) AS n, max({ts_col}) AS last_run
    FROM task_run
    WHERE {ts_col} > now() - interval '7 days'
      AND (task_type ILIKE '%l1%' OR task_type ILIKE '%bar%' OR task_type ILIKE '%minute%' OR task_type ILIKE '%roll%' OR task_type ILIKE '%back_adj%')
    GROUP BY task_type ORDER BY last_run DESC
""")
rows = cur.fetchall()
print("  (none)" if not rows else "")
for tt, n, lr in rows:
    print(f"  {tt:28} n={n:>3} last={lr}")
c.close()
print("SCHED_CHECK_DONE")

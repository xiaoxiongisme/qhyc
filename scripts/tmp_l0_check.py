# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
cur = c.cursor()

def probe(tbl):
    cur.execute(f"SELECT to_regclass('{tbl}')")
    if not cur.fetchone()[0]:
        print(f"  {tbl}: (not found)")
        return
    # find ts column
    cur.execute("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema||'.'||table_name = %s AND data_type IN ('timestamp with time zone','timestamp without time zone')
        ORDER BY ordinal_position LIMIT 1
    """, (tbl,))
    row = cur.fetchone()
    if not row:
        print(f"  {tbl}: (no ts column)")
        return
    col = row[0]
    cur.execute(f"SELECT max({col}) FROM {tbl}")
    print(f"  {tbl}.{col} max = {cur.fetchone()[0]}")
    cur.execute(f"SELECT max({col}) FROM {tbl} WHERE symbol='RB888'")
    print(f"  {tbl}[RB888].{col} max = {cur.fetchone()[0]}")

print("== root / staging minute sources ==")
for t in ["l0_raw.minute_bar", "public.minute_bar", "l1_mkt.minute_bar"]:
    try:
        probe(t)
    except Exception as e:
        print(f"  {t}: ERROR {e}")
c.close()
print("L0_CHECK_DONE")

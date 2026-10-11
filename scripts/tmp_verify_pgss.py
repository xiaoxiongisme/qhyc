# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
c.autocommit = True
cur = c.cursor()
cur.execute("SHOW shared_preload_libraries")
print("shared_preload_libraries:", cur.fetchone())
cur.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
print("CREATE EXTENSION ok")
cur.execute("SELECT 1")
cur.execute("SELECT query FROM pg_stat_statements WHERE query LIKE 'SELECT 1%' LIMIT 1")
r = cur.fetchone()
print("pg_stat_statements captured sample:", (r[0][:50] if r else None))
cur.execute("SELECT count(*) FROM pg_stat_statements")
print("pg_stat_statements rows:", cur.fetchone())
c.close()
print("PGSS_VERIFY_DONE")

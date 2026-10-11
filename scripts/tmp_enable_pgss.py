# -*- coding: utf-8 -*-
"""启用 pg_stat_statements：ALTER SYSTEM 写入 postgresql.auto.conf（持久化于 pgdata 卷）。"""
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

c = psycopg2.connect(**resolve_conn())
c.autocommit = True
cur = c.cursor()

cur.execute("SELECT rolname, rolsuper FROM pg_roles WHERE rolname='futures'")
print("role futures:", cur.fetchone())

cur.execute("SHOW shared_preload_libraries")
print("BEFORE:", cur.fetchone())

cur.execute("ALTER SYSTEM SET shared_preload_libraries = 'timescaledb,pg_stat_statements'")
print("ALTER SYSTEM done")

cur.execute("SHOW shared_preload_libraries")
print("SHOW-after-ALTER (still old until restart):", cur.fetchone())

# 确认 postgresql.auto.conf 已写入
cur.execute("SELECT setting FROM pg_file_settings WHERE name='shared_preload_libraries'")
print("pg_file_settings pending:", cur.fetchall())

c.close()
print("PGSS_CONFIGURED")

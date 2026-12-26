"""十期① 探针：58 天缺口的数据源可行性

目的：2026-06-15~2026-09-03 期间 bar_60m/30m/15m/5m 全无。查：
  A. 库里所有 K 线/tick 相关表在该窗口是否有数据（找到可重聚合的源）
  B. 各表的时间跨度与最大/最小时间
  C. 缺口边界精确到哪一天（逐档）
不改任何表。
"""
import sys
sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text
from app.core.config import get_settings

e = create_engine(get_settings().db_url)


def q(sql, **kw):
    with e.connect() as c:
        return c.execute(text(sql), kw).all()


print("=" * 78)
print("A. 列出所有可能承载 K 线/tick 的表")
print("=" * 78)
rows = q("""
 SELECT table_schema, table_name
 FROM information_schema.tables
 WHERE table_schema NOT IN ('pg_catalog','information_schema','_timescaledb_internal','_timescaledb_catalog','_timescaledb_config','_timescaledb_cache','_timescaledb_functions')
   AND (table_name ILIKE '%bar%' OR table_name ILIKE '%tick%' OR table_name ILIKE '%min%'
        OR table_name ILIKE '%kline%' OR table_name ILIKE '%quote%' OR table_name ILIKE '%trade%')
 ORDER BY 1,2
""")
for s, t in rows:
    print(f"  {s}.{t}")

print()
print("=" * 78)
print("B. 逐表：窗口内行数 / 全表最小最大时间")
print("=" * 78)
def probe(schema, table, tcol):
    try:
        with e.connect() as c:
            n_all = c.execute(text(f"SELECT count(*) FROM {schema}.{table}")).scalar()
            rng = c.execute(text(f"SELECT min({tcol}), max({tcol}) FROM {schema}.{table}")).one()
            n_gap = c.execute(text(
                f"SELECT count(*) FROM {schema}.{table} "
                f"WHERE {tcol} >= '2026-06-15' AND {tcol} < '2026-09-04'")).scalar()
            n_days = c.execute(text(
                f"SELECT count(DISTINCT {tcol}::date) FROM {schema}.{table} "
                f"WHERE {tcol} >= '2026-06-15' AND {tcol} < '2026-09-04'")).scalar()
        print(f"  {schema}.{table:26s} total={n_all:>12,}  span=[{rng[0]}, {rng[1]}]  "
              f"gap_rows={n_gap:>10,} gap_days={n_days}")
    except Exception as ex:
        print(f"  {schema}.{table:26s} ERR {type(ex).__name__}: {str(ex)[:60]}")


CAND = [
    ("l1_mkt", "bar_60m", "bucket"), ("l1_mkt", "bar_30m", "bucket"),
    ("l1_mkt", "bar_15m", "bucket"), ("l1_mkt", "bar_5m", "bucket"),
    ("l1_mkt", "bar_1m", "bucket"), ("l0_raw", "daily_bar", "trade_date"),
]
for s, t, c in CAND:
    probe(s, t, c)
for s, t in rows:
    if (s, t) not in [(a, b) for a, b, _ in CAND]:
        # 猜时间列
        try:
            cols = q("""SELECT column_name, data_type FROM information_schema.columns
                        WHERE table_schema=:s AND table_name=:t
                          AND data_type LIKE 'timestamp%' ORDER BY ordinal_position""", s=s, t=t)
            if cols:
                probe(s, t, cols[0][0])
            else:
                print(f"  {s}.{t:26s} 无时间列")
        except Exception as ex:
            print(f"  {s}.{t:26s} ERR {str(ex)[:50]}")

print()
print("=" * 78)
print("C. 缺口精确边界（逐档，2026 年逐月交易日计数）")
print("=" * 78)
for tb in ("bar_60m", "bar_30m", "bar_15m", "bar_5m"):
    rows2 = q(f"""
      SELECT to_char(bucket,'YYYY-MM') m, count(DISTINCT bucket::date) d
      FROM l1_mkt.{tb}
      WHERE bucket >= '2026-01-01' AND bucket < '2026-11-03'
      GROUP BY 1 ORDER BY 1
    """)
    print(f"  {tb}: " + " ".join(f"{m[5:]}={d}" for m, d in rows2))

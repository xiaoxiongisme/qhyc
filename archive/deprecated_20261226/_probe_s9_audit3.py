"""九期复核探针 3：bar 标签口径是否在 2026-11-02 发生切换（决定 P3 结论是否成立）。

B1 l1_mkt 表清单（找 5m/1m 明细表）
B2 最近 40 天，逐日 bucket 小时集合（判断 09/13 点是否只在 11-02 出现）
B3 用 5m 明细聚合 09:00-10:00 / 13:30-14:00，与 60m 的 09:00 / 13:00 对比（判定标签是左端还是右端）
"""
import sys

sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text

from app.core.config import get_settings

engine = create_engine(get_settings().db_url)


def q(sql, **kw):
    with engine.connect() as c:
        return c.execute(text(sql), kw).all()


print("=" * 78)
print("B1 l1_mkt 表清单")
for r in q("SELECT table_name FROM information_schema.tables WHERE table_schema='l1_mkt' ORDER BY 1"):
    print("  ", r[0])

print("=" * 78)
print("B2 最近 40 天 RB888 的 bucket 小时集合")
for r in q("""
    SELECT bucket::date::text AS d,
           string_agg(DISTINCT to_char(bucket,'HH24') , ',' ORDER BY to_char(bucket,'HH24')) AS hours
    FROM l1_mkt.bar_60m
    WHERE symbol='RB888' AND bucket >= '2026-09-15'
    GROUP BY 1 ORDER BY 1
"""):
    print("  ", r[0], r[1])

print("=" * 78)
print("B3 5m 明细聚合对照（若存在）")
tabs = [r[0] for r in q("SELECT table_name FROM information_schema.tables WHERE table_schema='l1_mkt'")]
cand = [t for t in tabs if 'bar' in t and t != 'bar_60m']
print("  候选明细表:", cand)
for t in cand:
    cols = [c[0] for c in q(f"""SELECT column_name FROM information_schema.columns
                                WHERE table_schema='l1_mkt' AND table_name='{t}' ORDER BY ordinal_position""")]
    print(f"  {t} cols={cols}")
    if 'bucket' in cols:
        rows = q(f"""
            SELECT min(bucket)::text, max(bucket)::text, count(*)
            FROM l1_mkt.{t} WHERE symbol='RB888' AND bucket::date='2026-11-02'
        """)
        print(f"     RB888 11-02: {rows[0]}")
print("done.")

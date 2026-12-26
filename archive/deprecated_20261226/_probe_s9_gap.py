"""九期复核探针 5：bar_60m 的整日覆盖缺口（daily_bar 有、60m 无）。

逐层判定：
 C1 列出全部缺口日，判断是连续窗口还是零散
 C2 同一日期 bar_5m / bar_15m / bar_30m 是否有数据（决定能否重聚合修复）
 C3 缺口日落在哪些月份、共多少交易日、占研究窗口比例
 C4 缺口前后，bar_60m 的品种数与日线品种数是否突变
"""
import sys
from collections import Counter

sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text

from app.core.config import get_settings

engine = create_engine(get_settings().db_url)


def q(sql, **kw):
    with engine.connect() as c:
        return c.execute(text(sql), kw).all()


print("C1/C3 缺口日全表（daily_bar 有 888，bar_60m 全日无）")
rows = q("""
    WITH bar AS (SELECT DISTINCT bucket::date d FROM l1_mkt.bar_60m),
         db AS (SELECT DISTINCT trade_date d FROM l0_raw.daily_bar WHERE symbol LIKE '%888%')
    SELECT db.d::text FROM db
    WHERE db.d >= '2021-01-01' AND db.d < '2026-11-03'
      AND NOT EXISTS (SELECT 1 FROM bar WHERE bar.d=db.d) ORDER BY 1
""")
dates = [r[0] for r in rows]
print(f"  n={len(dates)}")
print("  月份分布:", dict(Counter(d[:7] for d in dates)))
print("  全部日期:", dates)

print("\nC2 缺口日的其他周期覆盖")
for t in ("bar_5m", "bar_15m", "bar_30m"):
    n = q(f"""SELECT count(DISTINCT bucket::date) FROM l1_mkt.{t}
              WHERE bucket::date = ANY(:ds)""", ds=dates)[0][0]
    print(f"  {t}: 覆盖 {n}/{len(dates)} 天")

print("\nC4 缺口前后品种数（取缺口首尾各 5 天）")
if dates:
    d0, d1 = dates[0], dates[-1]
    for r in q("""
        SELECT bucket::date::text, count(DISTINCT symbol) FROM l1_mkt.bar_60m
        WHERE bucket >= (:d0)::date - 5 AND bucket <= (:d1)::date + 5
        GROUP BY 1 ORDER BY 1
    """, d0=d0, d1=d1):
        print("   ", r[0], r[1])

print("\nC5 2026 年 bar_60m 有数据的天数 vs daily_bar 有 888 的天数")
print("  bar_60m:", q("""SELECT count(DISTINCT bucket::date) FROM l1_mkt.bar_60m
                       WHERE bucket >= '2026-01-01' AND bucket < '2026-11-03'""")[0][0])
print("  daily_bar:", q("""SELECT count(DISTINCT trade_date) FROM l0_raw.daily_bar
                          WHERE symbol LIKE '%888%' AND trade_date >= '2026-01-01'
                            AND trade_date < '2026-11-03'""")[0][0])
print("done.")

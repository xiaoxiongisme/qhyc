"""九期复核探针 4：把"331/330 周六"这一六期核心数字尽可能复现，定位差异来源。"""
import sys
from collections import Counter

sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text

from app.core.config import get_settings

engine = create_engine(get_settings().db_url)


def q(sql, **kw):
    with engine.connect() as c:
        return c.execute(text(sql), kw).all()


print("变体 A：日历=bar_60m 派生日期，窗口 2021-01-01~2026-11-02，缺 daily_bar(888)")
rows = q("""
    WITH cal AS (SELECT DISTINCT bucket::date d FROM l1_mkt.bar_60m
                 WHERE bucket >= '2021-01-01' AND bucket < '2026-11-03'),
         db AS (SELECT DISTINCT trade_date d FROM l0_raw.daily_bar WHERE symbol LIKE '%888%')
    SELECT cal.d::text, to_char(cal.d,'Dy') FROM cal
    WHERE NOT EXISTS (SELECT 1 FROM db WHERE db.d=cal.d) ORDER BY 1
""")
print(f"  n={len(rows)} 星期={dict(Counter(r[1].strip() for r in rows))}")

print("变体 B：日历=bar_60m 派生日期 ∪ daily_bar 日期，缺 bar_60m（即只有日线没有分钟线）")
rows = q("""
    WITH bar AS (SELECT DISTINCT bucket::date d FROM l1_mkt.bar_60m),
         db AS (SELECT DISTINCT trade_date d FROM l0_raw.daily_bar WHERE symbol LIKE '%888%')
    SELECT db.d::text, to_char(db.d,'Dy') FROM db
    WHERE db.d >= '2021-01-01' AND db.d < '2026-11-03'
      AND NOT EXISTS (SELECT 1 FROM bar WHERE bar.d=db.d) ORDER BY 1
""")
print(f"  n={len(rows)} 星期={dict(Counter(r[1].strip() for r in rows))} 前5={[r[0] for r in rows][:5]}")

print("变体 C：FU888 在 bar_60m 里有 bar 但 daily_bar 无（单品种）")
rows = q("""
    WITH b AS (SELECT DISTINCT bucket::date d FROM l1_mkt.bar_60m
               WHERE symbol='FU888' AND bucket >= '2021-01-01' AND bucket < '2026-11-03'),
         db AS (SELECT DISTINCT trade_date d FROM l0_raw.daily_bar WHERE symbol='FU888')
    SELECT b.d::text, to_char(b.d,'Dy') FROM b
    WHERE NOT EXISTS (SELECT 1 FROM db WHERE db.d=b.d) ORDER BY 1
""")
print(f"  n={len(rows)} 星期={dict(Counter(r[1].strip() for r in rows))}")

print("变体 D：trade_calendar 登记的交易日中缺 bar_60m 的")
rows = q("""
    WITH tc AS (SELECT DISTINCT cal_date d FROM l3_ref.trade_calendar WHERE cal_date >= '2021-01-01'),
         b AS (SELECT DISTINCT bucket::date d FROM l1_mkt.bar_60m)
    SELECT tc.d::text, to_char(tc.d,'Dy') FROM tc
    WHERE NOT EXISTS (SELECT 1 FROM b WHERE b.d=tc.d) ORDER BY 1
""")
print(f"  n={len(rows)} 星期={dict(Counter(r[1].strip() for r in rows))} 前5={[r[0] for r in rows][:5]}")

print("变体 E：窗口内周六总数 vs 有 bar 的周六数")
print("  bar 日历中周六数:",
      q("""SELECT count(DISTINCT bucket::date) FROM l1_mkt.bar_60m
           WHERE EXTRACT(dow FROM bucket)=6 AND bucket >= '2021-01-01'""")[0][0])
print("done.")

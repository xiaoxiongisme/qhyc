"""十期① 探针 3：daily_bar 结构与缺口日清单"""
import sys
sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text
from app.core.config import get_settings

e = create_engine(get_settings().db_url)


def q(sql, **kw):
    with e.connect() as c:
        return c.execute(text(sql), kw).all()


for s, t in (("l0_raw", "daily_bar"), ("l1_mkt", "bar_5m")):
    cols = q("""SELECT column_name, data_type FROM information_schema.columns
                WHERE table_schema=:s AND table_name=:t ORDER BY ordinal_position""", s=s, t=t)
    print(f"{s}.{t}:", ", ".join(c[0] for c in cols))

print()
print("daily_bar 2026-10-14 的 888 行：")
for r in q("""SELECT symbol, trade_date, open, high, low, close, volume, settle
              FROM l0_raw.daily_bar WHERE trade_date='2026-10-14' AND symbol LIKE '%888%'
              ORDER BY symbol LIMIT 4"""):
    print("  ", r)

print()
print("daily_bar 68 天窗口（06-12~09-08）逐日行数：")
rows = q("""SELECT trade_date::text, count(*) FROM l0_raw.daily_bar
            WHERE trade_date BETWEEN '2026-06-12' AND '2026-09-08' GROUP BY 1 ORDER BY 1""")
print(f"  天数={len(rows)}  行数区间={min(r[1] for r in rows)}-{max(r[1] for r in rows)}")
for d, n in rows[:5]:
    print("  ", d, n)

print()
print("bar_60m 2026 年有数据的交易日清单（首尾各 5）：")
rows2 = q("""SELECT DISTINCT bucket::date::text d FROM l1_mkt.bar_60m
             WHERE bucket >= '2026-01-01' AND bucket < '2026-11-03' ORDER BY 1""")
print(f"  n_days={len(rows2)}")
print("  first5:", [r[0] for r in rows2[:5]])
print("  last8:", [r[0] for r in rows2[-8:]])

print()
print("daily_bar 有、bar_60m 无 的 2026 交易日：")
dd = [r[0] for r in q("SELECT DISTINCT trade_date::text FROM l0_raw.daily_bar WHERE trade_date >= '2026-01-01' AND trade_date < '2026-11-03' ORDER BY 1")]
bb = [r[0] for r in q("SELECT DISTINCT bucket::date::text FROM l1_mkt.bar_60m WHERE bucket >= '2026-01-01' AND bucket < '2026-11-03' ORDER BY 1")]
miss = sorted(set(dd) - set(bb))
print(f"  daily_days={len(dd)} bar60_days={len(bb)} missing={len(miss)}")
print("  ", miss)

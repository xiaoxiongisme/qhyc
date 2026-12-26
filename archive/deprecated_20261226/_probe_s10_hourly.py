"""十期① 探针 2：hourly_bar 能否充当 58 天缺口的 bar_60m 替代源

只读，不写表。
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
print("A. hourly_bar 在缺口窗口的逐日明细")
print("=" * 78)
rows = q("""
 SELECT trade_datetime::date d, count(*) n, count(DISTINCT symbol) nsym,
        count(DISTINCT extract(hour from trade_datetime)) nh,
        string_agg(DISTINCT lpad(extract(hour from trade_datetime)::int::text,2,'0'), ','
                   ORDER BY lpad(extract(hour from trade_datetime)::int::text,2,'0')) hrs
 FROM l0_raw.hourly_bar
 WHERE trade_datetime >= '2026-06-15' AND trade_datetime < '2026-09-04'
 GROUP BY 1 ORDER BY 1
""")
for d, n, ns, nh, hrs in rows[:16]:
    print(f"  {d}  rows={n:>5}  sym={ns:>3}  nh={nh:>2}  hours={hrs}")
print(f"  ... 共 {len(rows)} 天；合计 rows={sum(r[1] for r in rows):,}")

print()
print("=" * 78)
print("B. 重叠日等价性：hourly_bar vs bar_60m")
print("=" * 78)
for d in ("2026-05-06", "2026-05-13", "2026-10-14", "2026-10-21"):
    a = q("""SELECT trade_datetime, symbol, open, high, low, close, volume
             FROM l0_raw.hourly_bar WHERE trade_datetime::date = :d""", d=d)
    b = q("""SELECT bucket, symbol, open, high, low, close, volume
             FROM l1_mkt.bar_60m WHERE bucket::date = :d""", d=d)
    ka = {(r[0].isoformat(), r[1]): r[2:] for r in a}
    kb = {(r[0].isoformat(), r[1]): r[2:] for r in b}
    common = set(ka) & set(kb)
    eq = sum(1 for k in common if ka[k] == kb[k])
    print(f"  {d}: hourly={len(ka)} bar60={len(kb)} common={len(common)} exact_eq={eq} "
          f"hourly_only={len(set(ka)-set(kb))} bar60_only={len(set(kb)-set(ka))}")
    for k in [k for k in common if ka[k] != kb[k]][:2]:
        print(f"     diff {k}: hourly={ka[k]} bar60={kb[k]}")

print()
print("=" * 78)
print("C. 缺口内每小时品种覆盖")
print("=" * 78)
for d in ("2026-07-15", "2026-08-12"):
    rows2 = q("""SELECT trade_datetime, count(DISTINCT symbol) FROM l0_raw.hourly_bar
                 WHERE trade_datetime::date = :d GROUP BY 1 ORDER BY 1""", d=d)
    print(f"  {d}: " + " | ".join(f"{r[0].strftime('%H:%M')}={r[1]}" for r in rows2))

print()
print("=" * 78)
print("D. 缺口内 daily_bar 覆盖（可作交叉校验基准）")
print("=" * 78)
for d in ("2026-07-15", "2026-08-12"):
    r = q("""SELECT count(*) FROM l0_raw.daily_bar WHERE trade_date = :d""", d=d)
    print(f"  {d}: daily_bar rows={r[0][0]}")

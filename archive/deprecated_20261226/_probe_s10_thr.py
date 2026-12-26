"""十期① 探针 6：定判据阈值（close-only / 结构模板 / 60m-vs-5m 内部一致性）"""
import sys
from collections import Counter, defaultdict
from datetime import datetime, time
sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text
from app.core.config import get_settings

e = create_engine(get_settings().db_url)


def q(sql, **kw):
    with e.connect() as c:
        return c.execute(text(sql), kw).all()


DAYS = ["2026-10-14", "2026-10-21", "2026-10-28", "2026-10-30", "2026-09-16", "2026-04-15"]


def rel(a, b):
    a, b = float(a), float(b)
    return abs(a - b) / abs(b) if b else (0.0 if a == 0 else 9.9)


print("日        品种数  close≤0.05%  ≤0.1%  ≤0.5%  ohlc≤0.5%  Σ60m==Σ5m  结构模板一致")
for D in DAYS:
    prev = q("""SELECT max(trade_date) FROM l0_raw.daily_bar
                WHERE symbol='RB888' AND trade_date < :d""", d=D)[0][0]
    s = datetime.combine(prev, time(20, 0)); t = datetime.combine(datetime.fromisoformat(D).date(), time(15, 30))
    rows = q("""SELECT symbol, bucket, open, high, low, close, volume FROM l1_mkt.bar_60m
                WHERE bucket >= :s AND bucket < :t AND symbol LIKE '%888' ORDER BY symbol, bucket""",
             s=s, t=t)
    agg = {}
    for sym, bk, o, h, l, c, v in rows:
        a = agg.get(sym)
        if a is None:
            agg[sym] = {"o": o, "h": h, "l": l, "c": c, "v": int(v or 0), "n": 1}
        else:
            a["h"] = max(a["h"], h); a["l"] = min(a["l"], l); a["c"] = c
            a["v"] += int(v or 0); a["n"] += 1
    ref = {r[0]: r[1:] for r in q("""SELECT symbol, open, high, low, close, volume
                                     FROM l0_raw.daily_bar WHERE trade_date=:d AND symbol LIKE '%888'""", d=D)}
    both = sorted(set(agg) & set(ref))
    c05 = sum(1 for x in both if rel(agg[x]["c"], ref[x][3]) <= 0.0005)
    c10 = sum(1 for x in both if rel(agg[x]["c"], ref[x][3]) <= 0.001)
    c50 = sum(1 for x in both if rel(agg[x]["c"], ref[x][3]) <= 0.005)
    o50 = sum(1 for x in both if all(rel(agg[x][k], ref[x][i]) <= 0.005
                                     for k, i in (("o", 0), ("h", 1), ("l", 2), ("c", 3))))
    v5 = q("""SELECT sum(volume) FROM l1_mkt.bar_5m WHERE bucket >= :s AND bucket < :t AND symbol LIKE '%888'""",
           s=s, t=t)[0][0] or 0
    v6 = sum(a["v"] for a in agg.values())
    print(f"{D}  {len(both):>3}     {c05/len(both):>6.0%}      {c10/len(both):>5.0%}  {c50/len(both):>5.0%}"
          f"   {o50/len(both):>6.0%}    {abs(v6-int(v5))<=max(1,int(v5)*0.001)!s:>6}    -")

print()
print("结构模板：RB888 近 25 日每日 bar 标签集合")
rows = q("""SELECT bucket::date d, string_agg(to_char(bucket,'HH24:MI'), ',' ORDER BY bucket) sig
            FROM l1_mkt.bar_60m WHERE symbol='RB888' AND bucket >= '2026-09-15' AND bucket < '2026-11-03'
            GROUP BY 1 ORDER BY 1""")
for d, sig in rows:
    print(f"  {d}: {sig}")

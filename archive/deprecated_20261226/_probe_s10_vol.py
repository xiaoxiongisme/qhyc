"""十期① 探针 5：成交量口径溯源（daily vs 5m vs 60m）"""
import sys
from datetime import datetime, time
sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text
from app.core.config import get_settings

e = create_engine(get_settings().db_url)


def q(sql, **kw):
    with e.connect() as c:
        return c.execute(text(sql), kw).all()


D, PREV = "2026-10-14", "2026-10-13"
s = datetime.combine(datetime.fromisoformat(PREV).date(), time(20, 0))
t = datetime.combine(datetime.fromisoformat(D).date(), time(15, 30))

print("品种      Σ60m        Σ5m       daily   60m/5m  5m/daily  60m/daily")
for sym in ("A888", "AL888", "AP888", "RB888", "SC888", "IF888"):
    r60 = q("""SELECT sum(volume) FROM l1_mkt.bar_60m WHERE bucket>=:s AND bucket<:t AND symbol=:y""",
            s=s, t=t, y=sym)[0][0] or 0
    r5 = q("""SELECT sum(volume) FROM l1_mkt.bar_5m WHERE bucket>=:s AND bucket<:t AND symbol=:y""",
           s=s, t=t, y=sym)[0][0] or 0
    rd = q("""SELECT volume FROM l0_raw.daily_bar WHERE trade_date=:d AND symbol=:y""",
           d=D, y=sym)
    rd = int(rd[0][0]) if rd else 0
    f = lambda a, b: f"{a/b:.3f}" if b else "-"
    print(f"{sym:7s} {int(r60):>10,} {int(r5):>10,} {rd:>10,}  {f(r60,r5):>6s}  {f(r5,rd):>7s}  {f(r60,rd):>7s}")

print()
print("60m 覆盖的分钟区间 vs 5m（RB888, 10-14 日盘）：")
b60 = q("""SELECT bucket FROM l1_mkt.bar_60m WHERE bucket::date=:d AND symbol='RB888' ORDER BY 1""", d=D)
b5 = q("""SELECT bucket FROM l1_mkt.bar_5m WHERE bucket::date=:d AND symbol='RB888' ORDER BY 1""", d=D)
print("  60m:", " ".join(x[0].strftime("%H:%M") for x in b60))
print("  5m :", " ".join(x[0].strftime("%H:%M") for x in b5))
print(f"  5m 根数={len(b5)}  首={b5[0][0]}  末={b5[-1][0]}")

print()
print("把 5m 聚合为与 60m 同样的 4+2 段，看缺口在哪一小时：")
for a, b in (("09:00", "10:00"), ("10:00", "10:15"), ("10:15", "11:15"), ("11:15", "11:30"),
             ("13:30", "14:15"), ("14:15", "15:00"), ("21:00", "22:00"), ("22:00", "23:00")):
    r = q("""SELECT coalesce(sum(volume),0), count(*) FROM l1_mkt.bar_5m
             WHERE symbol='RB888' AND bucket >= CAST(:d AS date) + CAST(:a AS time) AND bucket < CAST(:d AS date) + CAST(:b AS time)""",
          d=D, a=a, b=b)[0]
    r2 = q("""SELECT coalesce(sum(volume),0), count(*) FROM l1_mkt.bar_60m
              WHERE symbol='RB888' AND bucket >= CAST(:d AS date) + CAST(:a AS time) AND bucket < CAST(:d AS date) + CAST(:b AS time)""",
           d=D, a=a, b=b)[0]
    print(f"  {a}-{b}: 5m vol={int(r[0]):>8,} ({r[1]:>2} 根)   60m vol={int(r2[0]):>8,} ({r2[1]} 根)")

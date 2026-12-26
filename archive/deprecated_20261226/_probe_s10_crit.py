"""十期① 探针 4：完整交易日判据为何不达标"""
import sys
from datetime import datetime, time
sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text
from app.core.config import get_settings

e = create_engine(get_settings().db_url)


def q(sql, **kw):
    with e.connect() as c:
        return c.execute(text(sql), kw).all()


D = "2026-10-14"
PREV = "2026-10-13"
syms_ref = [r[0] for r in q("SELECT DISTINCT symbol FROM l0_raw.daily_bar WHERE trade_date=:d AND symbol LIKE '%888'", d=D)]
syms_60 = [r[0] for r in q("SELECT DISTINCT symbol FROM l1_mkt.bar_60m WHERE bucket::date=:d", d=D)]
print(f"daily_bar 888 品种数={len(syms_ref)}  bar_60m 当日品种数={len(syms_60)}")
print("  仅 daily 有:", sorted(set(syms_ref) - set(syms_60)))
print("  仅 bar60 有:", sorted(set(syms_60) - set(syms_ref)))

s = datetime.combine(datetime.fromisoformat(PREV).date(), time(20, 0))
t = datetime.combine(datetime.fromisoformat(D).date(), time(15, 30))
rows = q("""SELECT symbol, bucket, open, high, low, close, volume FROM l1_mkt.bar_60m
            WHERE bucket >= :s AND bucket < :t AND symbol LIKE '%888'
            ORDER BY symbol, bucket""", s=s, t=t)
agg = {}
for sym, bk, o, h, l, c, v in rows:
    a = agg.get(sym)
    if a is None:
        agg[sym] = {"o": o, "h": h, "l": l, "c": c, "v": int(v or 0), "n": 1, "bars": [bk]}
    else:
        a["h"] = max(a["h"], h); a["l"] = min(a["l"], l); a["c"] = c
        a["v"] += int(v or 0); a["n"] += 1; a["bars"].append(bk)

ref = {r[0]: {"o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": int(r[5] or 0)}
       for r in q("""SELECT symbol, open, high, low, close, volume FROM l0_raw.daily_bar
                     WHERE trade_date=:d AND symbol LIKE '%888'""", d=D)}

print("\n逐品种偏差（前 12 个不一致的）：")
bad = 0
for sym in sorted(set(agg) & set(ref)):
    a, r = agg[sym], ref[sym]
    dv = abs(a["v"] - r["v"]) / r["v"] if r["v"] else 0
    px = [abs(float(a[k]) - float(r[k])) / float(r[k]) for k in "ohlc"]
    if dv > 0.01 or max(px) > 0.0015:
        bad += 1
        if bad <= 12:
            print(f"  {sym:8s} bars={a['n']} [{a['bars'][0].strftime('%m-%d %H:%M')}→{a['bars'][-1].strftime('%m-%d %H:%M')}] "
                  f"vol60={a['v']:>9,} daily={r['v']:>9,} ({(a['v']/r['v'] if r['v'] else 0):.3f}x) | "
                  f"O {float(a['o']):.1f}/{float(r['o']):.1f} H {float(a['h']):.1f}/{float(r['h']):.1f} "
                  f"L {float(a['l']):.1f}/{float(r['l']):.1f} C {float(a['c']):.1f}/{float(r['c']):.1f}")
print(f"  合计不一致 {bad}/{len(set(agg)&set(ref))}")

print("\n各品种当日 bar 时间戳（取 2 个做样本）：")
for sym in ("RB888", "SC888", "T888", "IF888"):
    if sym in agg:
        print(f"  {sym}: " + " ".join(b.strftime("%H:%M") for b in agg[sym]["bars"]))

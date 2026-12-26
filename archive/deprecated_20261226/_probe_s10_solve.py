"""十期① 探针 7：用 5m 反解 60m bar 的真实覆盖窗口"""
import sys
from datetime import datetime, time
sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text
from app.core.config import get_settings

e = create_engine(get_settings().db_url)


def q(sql, **kw):
    with e.connect() as c:
        return c.execute(text(sql), kw).all()


def solve(sym, day, n5_from_day_before=True):
    b6 = q("""SELECT bucket, open, high, low, close, volume FROM l1_mkt.bar_60m
              WHERE symbol=:y AND bucket::date=:d ORDER BY bucket""", y=sym, d=day)
    b5 = q("""SELECT bucket, open, high, low, close, volume FROM l1_mkt.bar_5m
              WHERE symbol=:y AND bucket::date=:d ORDER BY bucket""", y=sym, d=day)
    print(f"\n=== {sym} {day} ===")
    print("  5m  根数", len(b5))
    for b in b6:
        bk, o, h, l, c, v = b
        # 在 5m 序列里找连续区间，使 sum(vol)==v 且 O/H/L/C 全等
        hit = None
        for i in range(len(b5)):
            ov, hv, lv, cum = None, None, None, 0
            for j in range(i, len(b5)):
                cum += int(b5[j][5] or 0)
                ov = b5[i][1] if ov is None else ov
                hv = b5[j][2] if hv is None else max(hv, b5[j][2])
                lv = b5[j][3] if lv is None else min(lv, b5[j][3])
                if cum > int(v) + 1:
                    break
                if cum == int(v) and ov == o and hv == h and lv == l and b5[j][4] == c:
                    hit = (b5[i][0], b5[j][0], j - i + 1)
                    break
            if hit:
                break
        if hit:
            print(f"  60m @{bk.strftime('%m-%d %H:%M')} vol={int(v):>8,} ← 5m[{hit[0].strftime('%H:%M')}..{hit[1].strftime('%H:%M')}] {hit[2]} 根")
        else:
            print(f"  60m @{bk.strftime('%m-%d %H:%M')} vol={int(v):>8,} ← 未匹配（O/H/L/C 或量不吻合）")


solve("RB888", "2026-10-14")
solve("AP888", "2026-10-14")
solve("RB888", "2026-11-02")
solve("SC888", "2026-11-02")

print()
print("=== 新口径 2026-11-02（RB888，含夜盘 21:00）===")
for r in q("""SELECT bucket, open, high, low, close, volume FROM l1_mkt.bar_60m
              WHERE symbol='RB888' AND bucket >= '2026-11-02' ORDER BY bucket"""):
    print(f"  {r[0].strftime('%m-%d %H:%M')}  O={r[1]} H={r[2]} L={r[3]} C={r[4]} V={int(r[5] or 0):,}")
print("  5m 同日：")
for r in q("""SELECT bucket, volume FROM l1_mkt.bar_5m
              WHERE symbol='RB888' AND bucket >= '2026-11-02' ORDER BY bucket"""):
    print(f"    {r[0].strftime('%H:%M')}={int(r[1] or 0):,}", end="")
print()

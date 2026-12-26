"""九期复核探针 2：把审计发现坐实或推翻。

 A1 2026-11-02 的 bar 标签口径是否与历史不同（含 volume 对照）
 A2 缺失交易日事实按研究窗口 2021-01-01~2026-10-30 重算（原"331/330"）
 A3 futures_rule 的 162/163 品种差、异常高 margin_ratio 明细
 A4 权益口径：session_map 2026 MDD=0 是否构造伪影（当日平仓盈亏是否有负日）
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
print("A1 2026-11-02 vs 2026-10-30 的同一品种 bar 明细（开高低收量）")
for sym in ("RB888", "AU888"):
    for d in ("2026-10-30", "2026-11-02"):
        rows = q("""
            SELECT bucket::text, open, high, low, close, volume
            FROM l1_mkt.bar_60m
            WHERE symbol=:s AND bucket::date = :d
            ORDER BY bucket
        """, s=sym, d=d)
        print(f"  {sym} {d}: n={len(rows)}")
        for r in rows:
            print("    ", r[0], f"O={r[1]} H={r[2]} L={r[3]} C={r[4]} V={r[5]}")

print("=" * 78)
print("A2 研究窗口内缺失日重算（2021-01-01 ~ 2026-10-30）")
rows = q("""
    WITH cal AS (SELECT DISTINCT bucket::date AS d FROM l1_mkt.bar_60m
                 WHERE bucket >= '2021-01-01' AND bucket < '2026-10-31'),
         db  AS (SELECT DISTINCT trade_date AS d FROM l0_raw.daily_bar WHERE symbol LIKE '%888%')
    SELECT cal.d::text, to_char(cal.d,'Dy') FROM cal
    WHERE NOT EXISTS (SELECT 1 FROM db WHERE db.d = cal.d)
    ORDER BY 1
""")
miss = rows
n_cal_win = q("""SELECT count(DISTINCT bucket::date) FROM l1_mkt.bar_60m
                 WHERE bucket >= '2021-01-01' AND bucket < '2026-10-31'""")[0][0]
print("  窗口内日历日数 =", n_cal_win)
print(f"  缺 888 日数 = {len(miss)}")
from collections import Counter
print("  星期分布:", dict(Counter(r[1].strip() for r in miss)))
nonwk = [r for r in miss if r[1].strip() not in ("Sat", "Sun")]
print(f"  非周末缺失 = {len(nonwk)} -> {[r[0] for r in nonwk][:10]}")
# 逐品种口径：不是所有品种都有 888，看看"每日至少 N 个品种有 bar"
rows = q("""
    SELECT bucket::date::text, count(DISTINCT symbol) FROM l1_mkt.bar_60m
    WHERE bucket >= '2021-01-01' AND bucket < '2026-10-31'
    GROUP BY 1 ORDER BY 2 ASC LIMIT 12
""")
print("  每日品种数最少的 12 天:", rows)

print("=" * 78)
print("A3 futures_rule 品种数与异常率")
print("  distinct code =", q("SELECT count(DISTINCT code) FROM public.futures_rule")[0][0])
print("  distinct variety =", q("SELECT count(DISTINCT variety) FROM public.futures_rule")[0][0])
print("  margin_ratio>=20 的 code 明细:")
for r in q("""
    SELECT code, max(margin_ratio), min(margin_ratio), count(*)
    FROM public.futures_rule WHERE margin_ratio >= 20 GROUP BY 1 ORDER BY 2 DESC
"""):
    print("   ", r)

print("=" * 78)
print("A4 当日平仓盈亏为负的交易日数（判断 MDD=0 是否合理）")
# 用 daily_bar 的 888 主连无法直接看策略；改为看成交层面：不在此探针内做，留给本地脚本。
print("  (由本地 audit 脚本用 trades 明细判定)")
print("done.")

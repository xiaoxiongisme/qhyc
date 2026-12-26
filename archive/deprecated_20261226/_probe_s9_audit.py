"""九期复核探针：审计历史结论中的数据库层事实（不写库，只读）。

覆盖四类待核事实：
 F1 bar_60m 的 bucket 语义（是 bar 开始还是结束？21 点是否有 bar？）
 F2 2026-11-02 收盘 bar 是否仍缺（15:00 品种数）
 F3 "331 个缺失交易日 / 330 个是周六" 这一六期核心事实
 F4 futures_rule 的行数 / 品种数 / 百分数单位 / 是否有 effective_date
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


print("=" * 70)
print("F1 bucket 语义：bar_60m 按小时分布 + 单日内最近若干 bar")
rows = q("""
    SELECT EXTRACT(hour FROM bucket)::int AS h, count(*) AS n
    FROM l1_mkt.bar_60m
    WHERE bucket >= '2025-01-01'
    GROUP BY 1 ORDER BY 1
""")
print("  小时分布(2025起):", {r[0]: r[1] for r in rows})

rows = q("""
    SELECT symbol, bucket::text, open, close
    FROM l1_mkt.bar_60m
    WHERE symbol='RB888' AND bucket >= '2026-10-29' AND bucket < '2026-10-31'
    ORDER BY bucket LIMIT 40
""")
print("  RB888 2026-10-29~30 前 40 根:")
for r in rows:
    print("   ", r[0], r[1], r[2], r[3])

print("=" * 70)
print("F2 收盘 bar 是否落盘")
rows = q("SELECT max(bucket)::text FROM l1_mkt.bar_60m")
print("  max(bucket) 全体:", rows[0][0])
rows = q("""
    SELECT bucket::text, count(DISTINCT symbol) AS n_sym
    FROM l1_mkt.bar_60m
    WHERE bucket >= '2026-10-28'
    GROUP BY 1 ORDER BY 1
""")
print("  2026-10-28 起 逐 bucket 品种数:")
for r in rows[-30:]:
    print("   ", r[0], r[1])

print("=" * 70)
print("F3 缺失交易日与星期分布")
# daily_bar 的 888 主连覆盖日 vs bar_60m 派生日历（floor(D) 并集）
rows = q("""
    WITH cal AS (SELECT DISTINCT bucket::date AS d FROM l1_mkt.bar_60m),
         db  AS (SELECT DISTINCT trade_date AS d FROM l0_raw.daily_bar WHERE symbol LIKE '%888%')
    SELECT cal.d::text, to_char(cal.d,'Dy') FROM cal
    WHERE NOT EXISTS (SELECT 1 FROM db WHERE db.d = cal.d)
    ORDER BY 1
""")
miss = rows
print(f"  日历日但 daily_bar 无 888 的天数 = {len(miss)}")
wd = Counter(r[1].strip() for r in miss)
print("  星期分布:", dict(wd))
print("  前 5 个非周六缺失日:", [r[0] for r in miss if r[1].strip() != 'Sat'][:5])
n_cal = q("SELECT count(DISTINCT bucket::date) FROM l1_mkt.bar_60m")[0][0]
print(f"  日历日总数 = {n_cal}, 覆盖率 = {(1-len(miss)/n_cal)*100:.3f}%")
# 剔除周末后的剩余缺口
non_wk = [r for r in miss if r[1].strip() not in ('Sat', 'Sun')]
print(f"  剔除周六/周日后仍缺 = {len(non_wk)} 天 -> {[r[0] for r in non_wk][:8]}")

print("=" * 70)
print("F4 futures_rule 结构")
cols = q("""
    SELECT column_name, data_type FROM information_schema.columns
    WHERE table_schema='public' AND table_name='futures_rule' ORDER BY ordinal_position
""")
print("  列:", [c[0] for c in cols])
rows = q("SELECT count(*), count(DISTINCT code), min(trade_date)::text, max(trade_date)::text, max(margin_ratio), min(margin_ratio) FROM public.futures_rule")
print("  rows/codes/span/max_rate/min_rate:", rows[0])
rows = q("""
    SELECT count(*) FROM public.futures_rule WHERE margin_ratio > 1.5
""")
print("  margin_ratio>1.5 的行数（若为 0 说明不是小数口径）:", rows[0][0])
print("  done.")

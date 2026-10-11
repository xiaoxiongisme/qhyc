# -*- coding: utf-8 -*-
"""#8 物化表验收：行数/范围对齐 + adj_offset 自洽 + raw 反解一致性。"""
import sys
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

conn = psycopg2.connect(**resolve_conn())
cur = conn.cursor()

FREQS = [("min5", "l1_mkt.bar_5m", "l2_adj.bar_5m_ba"),
         ("min15", "l1_mkt.bar_15m", "l2_adj.bar_15m_ba"),
         ("min30", "l1_mkt.bar_30m", "l2_adj.bar_30m_ba"),
         ("min60", "l1_mkt.bar_60m", "l2_adj.bar_60m_ba")]

print("=== 1) 行数 / 范围对齐 ===")
for freq, src, dst in FREQS:
    cur.execute("SELECT count(*) FROM %s" % src)
    n_src = cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM %s" % dst)
    n_dst = cur.fetchone()[0]
    cur.execute("SELECT max(bucket) FROM %s" % src)
    mx_src = cur.fetchone()[0]
    cur.execute("SELECT max(bucket) FROM %s" % dst)
    mx_dst = cur.fetchone()[0]
    cur.execute("SELECT count(DISTINCT symbol) FROM %s" % dst)
    nsym = cur.fetchone()[0]
    print("  %-5s src=%d dst=%d match=%s nsym=%d max_src=%s max_dst=%s"
          % (freq, n_src, n_dst, n_src == n_dst, nsym, mx_src, mx_dst))

print("=== 2) adj_offset 自洽（与独立 as-of 重算逐位一致）===")
SAMPLES = [("RB888", "min15"), ("IF888", "min5"), ("CU888", "min60"), ("A888", "min30")]
DST = {"min5": "l2_adj.bar_5m_ba", "min15": "l2_adj.bar_15m_ba",
       "min30": "l2_adj.bar_30m_ba", "min60": "l2_adj.bar_60m_ba"}
for sym, freq in SAMPLES:
    dst = DST[freq]
    cur.execute(
        "SELECT max(abs(b.adj_offset - off.off)) FROM %s b "
        "LEFT JOIN LATERAL ("
        "  SELECT COALESCE((r.cum_offset + COALESCE(r.price_shift,0)),0) AS off "
        "  FROM l2_adj.roll_segment r "
        "  WHERE r.symbol=b.symbol AND r.freq='%s' AND r.seg_start <= b.bucket "
        "  ORDER BY r.seg_start DESC LIMIT 1) off ON true "
        "WHERE b.symbol='%s'" % (dst, freq, sym)
    )
    print("  %s/%s max|stored-recomputed adj_offset| = %s" % (sym, freq, cur.fetchone()[0]))

print("=== 3) raw 反解一致性（adj_open - adj_offset == raw.open，逐位）===")
SRC = {"min5": "l1_mkt.bar_5m", "min15": "l1_mkt.bar_15m",
       "min30": "l1_mkt.bar_30m", "min60": "l1_mkt.bar_60m"}
for sym, freq in SAMPLES:
    src = SRC[freq]
    dst = DST[freq]
    cur.execute(
        "SELECT max(abs((b.open - b.adj_offset) - s.open)) FROM %s b "
        "JOIN %s s ON s.symbol=b.symbol AND s.bucket=b.bucket "
        "WHERE b.symbol='%s'" % (dst, src, sym)
    )
    print("  %s/%s max|(adj_open-adj_offset)-raw_open| = %s" % (sym, freq, cur.fetchone()[0]))

conn.close()
print("VALIDATION DONE")

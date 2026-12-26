#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CL-20261226-18：L2 后复权只读影子对拍（方案一，5 个交易日门槛）。

隔离性铁律：
  · 只读 l1_mkt.bar_* / l2_adj.roll_segment / l3_ref.tradable_scope_array()
    与生产 l2_adj.bar_*_ba；对拍阶段 SET TRANSACTION READ ONLY；
  · 唯一写入目标是 shadow_cl18.l2_recon_log，严禁写 l2_adj.*、严禁回填历史；
  · 重算公式逐字取自 l2_adj.sp_build_l2_back_adjusted 的 v_asof/v_diff/v_ins：
      off = COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                      FROM l2_adj.roll_segment r
                      WHERE r.symbol=b.symbol AND r.freq=:freq AND r.seg_start <= b.bucket
                      ORDER BY r.seg_start DESC LIMIT 1), 0)
      ba.open/high/low/close = b.open/high/low/close + off，其余列逐列 IS DISTINCT FROM。

用法（容器）：
    python scripts/ops/shadow_l2_recon.py [--as-of YYYY-MM-DD] [--data-pct 62] [--apply]
默认只读打印，不写库；--apply 才写 shadow_cl18.l2_recon_log。
"""
from __future__ import annotations

import argparse
import os
import time
from datetime import date

from sqlalchemy import text

from app.core.db import session_scope
from scripts.ops.guards.common import _sh_day_utc_bounds

FREQS = {
    "min5": ("l1_mkt.bar_5m", "l2_adj.bar_5m_ba"),
    "min15": ("l1_mkt.bar_15m", "l2_adj.bar_15m_ba"),
    "min30": ("l1_mkt.bar_30m", "l2_adj.bar_30m_ba"),
    "min60": ("l1_mkt.bar_60m", "l2_adj.bar_60m_ba"),
}

RECON_SQL = """
WITH b AS (
    SELECT symbol, bucket, open, high, low, close, volume, amount, open_interest
    FROM {src}
    WHERE bucket >= :lo AND bucket < :hi
      AND symbol = ANY(:syms)
), calc AS (
    SELECT b.symbol, b.bucket,
           b.open  + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS open,
           b.high  + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS high,
           b.low   + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS low,
           b.close + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS close,
           b.volume, b.amount, b.open_interest,
           COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                     FROM l2_adj.roll_segment r
                     WHERE r.symbol=b.symbol AND r.freq=:freq
                       AND r.seg_start <= b.bucket
                     ORDER BY r.seg_start DESC LIMIT 1), 0) AS adj_offset
    FROM b
)
SELECT count(*), count(*) FILTER (WHERE
       a.open IS DISTINCT FROM c.open
    OR a.high IS DISTINCT FROM c.high
    OR a.low IS DISTINCT FROM c.low
    OR a.close IS DISTINCT FROM c.close
    OR a.volume IS DISTINCT FROM c.volume
    OR a.amount IS DISTINCT FROM c.amount
    OR a.open_interest IS DISTINCT FROM c.open_interest
    OR a.adj_offset IS DISTINCT FROM c.adj_offset)
FROM calc c
LEFT JOIN {dst} a ON a.symbol=c.symbol AND a.bucket=c.bucket
"""


def _root_used_pct() -> float:
    st = os.statvfs("/")
    used = (st.f_blocks - st.f_bfree) / max(st.f_blocks, 1)
    return round(used * 100, 2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", default="", help="目标上海自然日 YYYY-MM-DD，默认最近交易日")
    ap.add_argument("--data-pct", type=float, default=None, help="宿主 /data 已用百分比（由宿主 df 传入）")
    ap.add_argument("--apply", action="store_true", help="写入 shadow_cl18.l2_recon_log；默认只读")
    args = ap.parse_args()

    root_pct = _root_used_pct()
    with session_scope() as s:
        s.execute(text("SET LOCAL statement_timeout = 600000"))
        as_of = args.as_of or str(s.execute(text(
            "SELECT max(trade_date) FROM futures_rule WHERE trade_date <= CURRENT_DATE"
        )).scalar())
        lo, hi = _sh_day_utc_bounds(as_of)
        scope = s.execute(text("SELECT l3_ref.tradable_scope_array()")).scalar() or []
        # 生产 l2_adj.bar_*_ba 仅覆盖 38 个 888 主连（不含 8888 指数层），
        # 影子口径必须与生产 BA 表覆盖一致，否则 8888 会被误判为「缺行」。
        syms = [x for x in scope if x.endswith("888") and not x.endswith("8888")]
        if not syms:
            raise RuntimeError("l3_ref.tradable_scope_array() 无 888 主连，拒绝以全品种口径对拍")
        s.execute(text("SET TRANSACTION READ ONLY"))
        results = []
        for freq, (src, dst) in FREQS.items():
            t0 = time.monotonic()
            checked, diff = s.execute(
                text(RECON_SQL.format(src=src, dst=dst)),
                {"lo": lo, "hi": hi, "syms": syms, "freq": freq},
            ).one()
            ms = round((time.monotonic() - t0) * 1000, 1)
            results.append((as_of, freq, lo, hi, int(checked), int(diff), ms, root_pct, args.data_pct, diff == 0))
            print(f"{as_of} {freq:5s} checked={checked:6d} diff={diff:4d} ms={ms:8.1f} equal={diff == 0}")
        # 结束只读事务后再写影子日志（严格隔离，绝不写 l2_adj.*）
        s.commit()
        if args.apply:
            for as_of, freq, lo, hi, checked, diff, ms, rp, dp, eq in results:
                s.execute(text("""
                    INSERT INTO shadow_cl18.l2_recon_log
                        (as_of_date, freq, window_lo, window_hi, checked_rows, diff_rows,
                         elapsed_ms, root_used_pct, data_used_pct, bitwise_equal)
                    VALUES (:d, :f, :lo, :hi, :n, :diff, :ms, :rp, :dp, :eq)
                    ON CONFLICT (as_of_date, freq) DO UPDATE SET
                        checked_rows=EXCLUDED.checked_rows, diff_rows=EXCLUDED.diff_rows,
                        elapsed_ms=EXCLUDED.elapsed_ms, root_used_pct=EXCLUDED.root_used_pct,
                        data_used_pct=EXCLUDED.data_used_pct, bitwise_equal=EXCLUDED.bitwise_equal,
                        checked_at=now()
                """), {"d": as_of, "f": freq, "lo": lo, "hi": hi, "n": checked,
                       "diff": diff, "ms": ms, "rp": rp, "dp": dp, "eq": eq})
            print("APPLIED -> shadow_cl18.l2_recon_log")

        # 门槛统计：连续交易日、4 freq 全等、水位不升
        rows = s.execute(text("""
            SELECT as_of_date, count(*) AS n,
                   count(*) FILTER (WHERE bitwise_equal) AS eq,
                   min(root_used_pct) AS root_pct,
                   min(data_used_pct) AS data_pct
            FROM shadow_cl18.l2_recon_log
            GROUP BY 1 ORDER BY 1 DESC
        """)).fetchall()
        streak = 0
        for r in rows:
            if r[1] == len(FREQS) and r[2] == len(FREQS):
                streak += 1
            else:
                break
        print(f"STREAK={streak}/5 (4 freq x 交易日全等)")
        print("READY_FOR_DECISION=", streak >= 5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

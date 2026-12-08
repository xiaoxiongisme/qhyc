\timing on
-- 今日主力是否盘中切换？（口径内 4 品种）
SELECT variety_code, symbol,
       min(ts) AS first_ts, max(ts) AS last_ts, count(*) AS n,
       max(open_interest) AS max_oi
FROM l0_raw.minute_bar
WHERE layer='contract' AND variety_code IN ('M','OI','SR','SS')
  AND ts >= '2026-12-08 00:00+08'::timestamptz AND ts < '2026-12-09 00:00+08'::timestamptz
GROUP BY 1,2
HAVING max(open_interest) > 0
ORDER BY 1, max_oi DESC;
-- 已记的换月段
SELECT variety_code, seg_start, seg_end, old_symbol, new_symbol,
       offset, created_at
FROM l2_adj.roll_segment
WHERE variety_code IN ('M','OI','SR','SS')
ORDER BY variety_code, seg_start DESC LIMIT 20;

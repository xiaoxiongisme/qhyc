-- CL-20261216-05：一次性收口历史数据质量工单噪音
--
-- 背景（2026-12-16 核查）：
--   anomaly_ticket  open 3553 / pending 17539 / resolved 692；
--   其中 bar_{15,30,60}m.missing_bars 未处理 3987 条（2026-10-09 ~ 12-15），
--   全部是日检 17:35 以「今日」按 bucket::date（自然日）计数造成的假阳性：
--   当晚 21:00 起的夜盘桶尚未发生（其落在同一自然日、归属下一交易日），
--   故当日必然比历史完整自然日中位少 2 根夜盘桶（4 vs 6 / 8 vs 12 / 15 vs 23 /
--   6 vs 8，缺失 ~33%）。见 data_selfcheck.check_missing 修复（改为检查上一
--   完整交易日历日）+ 每日自动归档 >30 天未处理工单。
--   另有 2015-2026 历史回填 ROLL_GATE_NO_CHANGE open 3402 条等超期单。
BEGIN;

-- 1) 超 30 天未处理：归档（保留原 note + 标记）
UPDATE public.anomaly_ticket
   SET status = 'resolved',
       resolved_at = now(),
       note = left(coalesce(note, '')
                   || ' | auto-closed: stale >30d (CL-20261216-05)', 500)
 WHERE status IN ('pending', 'open')
   AND created_at < now() - interval '30 days';

-- 2) 近 30 天的 bar_* missing_bars 未处理单：全部为自然日切分假阳性，收口
UPDATE public.anomaly_ticket
   SET status = 'resolved',
       resolved_at = now(),
       note = left(coalesce(note, '')
                   || ' | auto-closed: false-positive day-boundary missing_bars (CL-20261216-05)', 500)
 WHERE status IN ('pending', 'open')
   AND field LIKE 'bar_%.missing_bars';

COMMIT;

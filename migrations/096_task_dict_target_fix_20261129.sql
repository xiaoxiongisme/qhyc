-- 096_task_dict_target_fix_20261129.sql
-- CL-20261129-13 补丁：095 之后 OPS-TASK-DICT-ALIGNED 首轮报出的两处残留
--
--  1) archive_nontradable 的 target 写的是**归档输出目录**
--     （/Docker/qhyc_archive/nontradable），不是入口。入口是
--     scripts/ops/archive_nontradable.py（scheduler._archive_nontradable_job 调它）。
--     输出目录移到 meta.archive_dir，语义分开：target=谁在跑，archive_dir=写到哪。
--  2) cron_bar_consistency_check 的 schedule 仍是 'unknown'——095 只补了
--     schedule_desc 与 target，漏了 schedule 本身（实测 crontab 为 30 9 * * *）。

BEGIN;

UPDATE ops.scheduled_task
   SET target = 'scripts/ops/archive_nontradable.py',
       meta = (meta - 'archive_dir') || jsonb_build_object(
                'archive_dir', '/Docker/qhyc_archive/nontradable',
                'source_of_truth', 'scripts/ops/archive_nontradable.py'),
       updated_at = now()
 WHERE task_id = 'archive_nontradable';

UPDATE ops.scheduled_task
   SET schedule = '30 9 * * *',
       schedule_desc = '每日 09:30（crontab 经 task_runner 包装）',
       target = 'scripts/validate/run_bar_consistency_daily.py',
       updated_at = now()
 WHERE task_id = 'cron_bar_consistency_check';

COMMIT;

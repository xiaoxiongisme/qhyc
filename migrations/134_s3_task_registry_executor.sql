-- CL-20261226-36（第 3 批 S3）：消除 9 个 JobCatalog 作业的假 executor='manual' 标签并补真实节奏
-- 背景：旧版 task_registry 只按 executor='apscheduler' 过滤禁用/改期，9 个在跑 APScheduler 作业被
--       标成 manual（rebuild_dict_dryrun 等 schedule='unknown'）或 'manual'，v5x_scan 因此绕过
--       enabled=False 禁用门每半小时 0s 空转。S3 代码改为跨 executor 只按 task_id 过滤（绝不 add_job）。
-- 幂等：IS DISTINCT FROM 守卫；不改任何 enabled（v5x_scan 保持 enabled=False）。
-- 同时用 JobDef.handler 精确回填 9 行的真实 target（其中 6 行原 target 为空串，消除字典「查不到入口」黄警）。
-- 5 段 cron 均已用 apscheduler CronTrigger.get_next_fire_time 连续 6 次触发逐位验证与代码原触发器等价
-- （APScheduler 0=周一…6=周日：sun=6、mon-fri=0-4）。
-- 非 5 段两个保留原触发器类型：
--   reap_stale_running_periodic = 'interval:1800'（IntervalTrigger 30min，_parse_db_trigger 原生解析）；
--   v5x_close_scan = 'non-cron:or_trigger'（OrTrigger 10 个 :10 秒触发点，避免强转 5 段 cron 抹掉 :10 秒偏移）。
-- 执行：python scripts/db_apply_migrations.py --only 134_s3_task_registry_executor.sql --apply

BEGIN;

UPDATE ops.scheduled_task SET executor = 'apscheduler'
WHERE task_id IN (
    'collect_roll_yield', 'reap_stale_running_periodic', 'rebuild_dict_dryrun',
    'seed_futures_rule', 'sync_trading_cost', 'v5x_backfill', 'v5x_close_scan',
    'v5x_scan', 'v5x_snapshot'
) AND executor IS DISTINCT FROM 'apscheduler';

UPDATE ops.scheduled_task SET schedule = 'interval:1800' WHERE task_id = 'reap_stale_running_periodic' AND schedule IS DISTINCT FROM 'interval:1800';
UPDATE ops.scheduled_task SET schedule = 'non-cron:or_trigger' WHERE task_id = 'v5x_close_scan' AND schedule IS DISTINCT FROM 'non-cron:or_trigger';
UPDATE ops.scheduled_task SET schedule = '40 3 * * 6' WHERE task_id = 'rebuild_dict_dryrun' AND schedule IS DISTINCT FROM '40 3 * * 6';
UPDATE ops.scheduled_task SET schedule = '20 3 * * 6' WHERE task_id = 'sync_trading_cost' AND schedule IS DISTINCT FROM '20 3 * * 6';
UPDATE ops.scheduled_task SET schedule = '50 8 * * 0-4' WHERE task_id = 'v5x_backfill' AND schedule IS DISTINCT FROM '50 8 * * 0-4';
UPDATE ops.scheduled_task SET schedule = '20 15 * * 0-4' WHERE task_id = 'v5x_snapshot' AND schedule IS DISTINCT FROM '20 15 * * 0-4';
UPDATE ops.scheduled_task SET schedule = '0,15,25,45 8,19,20,21,22,23 * * *' WHERE task_id = 'seed_futures_rule' AND schedule IS DISTINCT FROM '0,15,25,45 8,19,20,21,22,23 * * *';

UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_collect_roll_yield_job' WHERE task_id = 'collect_roll_yield' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_collect_roll_yield_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/runtime.py::_reap_stale_running_periodic' WHERE task_id = 'reap_stale_running_periodic' AND target IS DISTINCT FROM 'app/jobs/runtime.py::_reap_stale_running_periodic';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_rebuild_dict_dryrun_job' WHERE task_id = 'rebuild_dict_dryrun' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_rebuild_dict_dryrun_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_seed_futures_rule_job' WHERE task_id = 'seed_futures_rule' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_seed_futures_rule_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_sync_trading_cost_job' WHERE task_id = 'sync_trading_cost' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_sync_trading_cost_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_backfill_job' WHERE task_id = 'v5x_backfill' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_backfill_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_close_scan_job' WHERE task_id = 'v5x_close_scan' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_close_scan_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_scan_job' WHERE task_id = 'v5x_scan' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_scan_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_snapshot_job' WHERE task_id = 'v5x_snapshot' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_snapshot_job';

DO $$
DECLARE
    leftover integer;
BEGIN
    SELECT count(*) INTO leftover
    FROM ops.scheduled_task
    WHERE task_id IN (
        'collect_roll_yield', 'reap_stale_running_periodic', 'rebuild_dict_dryrun',
        'seed_futures_rule', 'sync_trading_cost', 'v5x_backfill', 'v5x_close_scan',
        'v5x_scan', 'v5x_snapshot'
    )
      AND (executor <> 'apscheduler' OR schedule IN ('manual', 'unknown'));
    IF leftover <> 0 THEN
        RAISE EXCEPTION 'S3 task registry alignment incomplete: % rows', leftover;
    END IF;
END $$;

COMMIT;

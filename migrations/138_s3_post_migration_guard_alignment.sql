-- 138_s3_post_migration_guard_alignment.sql
-- S3 migration 134 把 seed_futures_rule / reap_stale_running_periodic 如实标为
-- executor='apscheduler' 后，二者已确认是「写 ops.scheduled_task_run 的高频流水作业」，
-- 按 OPS-TASK-STATUS-SOURCE 规则必须开启心跳（expected_gap_days 非 NULL，不能靠 NULL 掩盖）。
-- 同时修正 v5x_snapshot 过期的 meta.code_cron（旧值 minute=5，代码实为 15:20）。
BEGIN;

UPDATE ops.scheduled_task
SET expected_gap_days = 1, updated_at = now()
WHERE task_id IN ('seed_futures_rule', 'reap_stale_running_periodic')
  AND expected_gap_days IS NULL;

UPDATE ops.scheduled_task
SET meta = jsonb_set(COALESCE(meta, '{}'::jsonb), '{code_cron}',
                     to_jsonb('CronTrigger(day_of_week=mon-fri, hour=15, minute=20)'::text)),
    updated_at = now()
WHERE task_id = 'v5x_snapshot';

DO $$
DECLARE n int;
BEGIN
    SELECT count(*) INTO n FROM ops.scheduled_task
    WHERE task_id IN ('seed_futures_rule', 'reap_stale_running_periodic')
      AND expected_gap_days = 1;
    IF n <> 2 THEN
        RAISE EXCEPTION 'expected_gap_days backfill incomplete: %', n;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM ops.scheduled_task
                   WHERE task_id = 'v5x_snapshot'
                     AND meta->>'code_cron' LIKE '%minute=20%') THEN
        RAISE EXCEPTION 'v5x_snapshot meta.code_cron not updated';
    END IF;
END $$;

COMMIT;

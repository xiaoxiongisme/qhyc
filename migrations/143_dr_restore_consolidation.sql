-- 143_dr_restore_consolidation.sql
-- CL-20261226-204 / Task #59：DR 恢复演练脚本收编仓内单一真相与 task_runner。
-- 节奏保持 10 5 * * 0 不变；只把字典 target 从仓外游离路径改为仓内相对路径
-- （crontab 由运维脚本同步切为 task_runner.py --task-id cron_dr_restore_drill 包装，
--  与 G-4 cron_ops_cleanup / cron_weekly_pgdump 模式一致）。
BEGIN;

UPDATE ops.scheduled_task
SET target = 'scripts/ops/dr_restore_drill.sh', updated_at = now()
WHERE task_id = 'cron_dr_restore_drill';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id = 'cron_dr_restore_drill'
          AND target = 'scripts/ops/dr_restore_drill.sh'
          AND executor = 'crontab'
          AND schedule = '10 5 * * 0'
          AND enabled
    ) THEN
        RAISE EXCEPTION 'cron_dr_restore_drill consolidation target/schedule check failed';
    END IF;
END $$;

COMMIT;

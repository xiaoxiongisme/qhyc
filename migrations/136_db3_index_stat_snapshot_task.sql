-- 136_db3_index_stat_snapshot_task.sql
-- DB-3：登记索引只读快照任务（宿主 crontab 55 23 * * *，经 task_runner 执行）
BEGIN;

INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, target, enabled)
VALUES (
    'cron_index_stat_snapshot',
    'DB-3 索引统计只读快照',
    'DB-3：每日 23:55 只读导出 pg_stat_user_indexes 快照到 /app/runtime/index_stat_snapshots，积累 10-15 个完整交易日观察基线（不做 pg_stat_reset，不自动删索引）',
    'crontab', '55 23 * * *', 'scripts/ops/index_stat_snapshot.py', true
)
ON CONFLICT (task_id) DO NOTHING;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id = 'cron_index_stat_snapshot'
          AND executor = 'crontab' AND schedule = '55 23 * * *'
          AND enabled AND target = 'scripts/ops/index_stat_snapshot.py'
    ) THEN
        RAISE EXCEPTION 'cron_index_stat_snapshot dictionary row missing or misconfigured';
    END IF;
END $$;

COMMIT;

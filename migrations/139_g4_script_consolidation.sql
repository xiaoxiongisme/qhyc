-- 139_g4_script_consolidation.sql
-- G-4：仓外运维脚本收编回仓库单一真相 + manual_tunnel_url_sync 纳入 task_runner。
-- 硬边界：绝不修改 cron_dr_restore_drill / dr_restore_drill.sh 相关行（留待 DR 红后专项收编）。
BEGIN;

-- 1) 修正字典里指向旧 /opt 或 qhyc_work 外部副本的 target（与 crontab 同步切回仓内路径）
UPDATE ops.scheduled_task
SET target = 'scripts/ops/ops_monitor.py', updated_at = now()
WHERE task_id = 'cron_ops_monitor' AND target LIKE '%/opt/%';

UPDATE ops.scheduled_task
SET target = 'scripts/ops/ops_monitor.py --daily', updated_at = now()
WHERE task_id = 'cron_ops_monitor_daily' AND target LIKE '%/opt/%';

UPDATE ops.scheduled_task
SET target = 'scripts/ops/ops_cleanup.sh', updated_at = now()
WHERE task_id = 'cron_ops_cleanup' AND (target LIKE '%/opt/%' OR target LIKE '%/home/ubuntu/%');

UPDATE ops.scheduled_task
SET target = 'scripts/ops/weekly_pgdump.sh', updated_at = now()
WHERE task_id = 'cron_weekly_pgdump' AND target LIKE '%/home/ubuntu/%';

UPDATE ops.scheduled_task
SET target = 'scripts/ops/weekly_pgdump.sh --report-only', updated_at = now()
WHERE task_id = 'cron_backup_health_daily' AND target LIKE '%/home/ubuntu/%';

-- 2) 原每分钟裸跑 bash 的 manual_tunnel_url_sync.sh 收编 task_runner
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location, enabled, expected_gap_days)
VALUES (
    'cron_manual_tunnel_url_sync',
    '人工回执域名健康守护',
    '每分钟探测 manual_trading.setting.public_base_url 的 /health（连续 3 次不可达推 PushPlus，不改写固定域名），由 task_runner 统一持锁与记账',
    'crontab', '* * * * *', '每分钟',
    'scripts/ops/manual_tunnel_url_sync.sh', 'cloud-host', true, 1
)
ON CONFLICT (task_id) DO UPDATE
SET executor = 'crontab',
    schedule = '* * * * *',
    schedule_desc = EXCLUDED.schedule_desc,
    target = EXCLUDED.target,
    expected_gap_days = COALESCE(ops.scheduled_task.expected_gap_days, 1);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id IN (
            'cron_ops_monitor', 'cron_ops_monitor_daily', 'cron_ops_cleanup',
            'cron_weekly_pgdump', 'cron_backup_health_daily', 'cron_manual_tunnel_url_sync'
        )
          AND (target LIKE '%/opt/%' OR target LIKE '%/home/ubuntu/%' OR target IS NULL)
    ) THEN
        RAISE EXCEPTION 'G-4 dictionary target still points outside repo';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id = 'cron_manual_tunnel_url_sync'
          AND executor = 'crontab' AND schedule = '* * * * *' AND enabled
    ) THEN
        RAISE EXCEPTION 'cron_manual_tunnel_url_sync dictionary row misconfigured';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id = 'cron_dr_restore_drill'
          AND target = '/home/ubuntu/qhyc_work/scripts/dr_restore_drill.sh'
    ) THEN
        RAISE EXCEPTION 'DR dictionary target must stay untouched tonight';
    END IF;
END $$;

COMMIT;

-- 141_g2_guard_meta_milestone_wiring.sql
-- G-2：MILESTONE 自动归档审计表 + WIRING pytest 双跑一致性日志表 + 每日双跑登记行。
-- 只新增 sidecar 元数据表与非 DR crontab 字典行，不触碰任何业务表、开关、DR 配置。
BEGIN;

CREATE TABLE IF NOT EXISTS ops.milestone_guard_archive (
    guard_key text PRIMARY KEY,
    cl_id text,
    expires_after date,
    reason text NOT NULL,
    first_archived_at timestamptz NOT NULL DEFAULT now(),
    last_archived_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_milestone_guard_archive_cl_id
    ON ops.milestone_guard_archive (cl_id);

CREATE TABLE IF NOT EXISTS ops.wiring_dualrun_log (
    check_date date NOT NULL,
    guard_key text NOT NULL,
    pytest_ok boolean NOT NULL,
    guard_ok boolean NOT NULL,
    match boolean NOT NULL,
    source text NOT NULL DEFAULT 'pytest_dualrun',
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (check_date, guard_key)
);
CREATE INDEX IF NOT EXISTS ix_wiring_dualrun_log_date_match
    ON ops.wiring_dualrun_log (check_date, match);

INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location, enabled, expected_gap_days)
VALUES (
    'cron_wiring_dualrun',
    'WIRING 守卫 pytest 双跑一致性记录',
    '每日 09:25（09:20 全量守卫跑完之后）执行 WIRING pytest 参数化用例并与守卫函数结果比对，写 ops.wiring_dualrun_log；满 7 个自然日一致后才可申请从每日守卫下线',
    'crontab', '25 9 * * *', '每日 09:25',
    'scripts/ops/wiring_dualrun.py', 'cloud', true, 1
)
ON CONFLICT (task_id) DO UPDATE
SET executor = 'crontab',
    schedule = '25 9 * * *',
    target = EXCLUDED.target,
    expected_gap_days = COALESCE(ops.scheduled_task.expected_gap_days, 1);

DO $$
BEGIN
    IF to_regclass('ops.milestone_guard_archive') IS NULL
       OR to_regclass('ops.wiring_dualrun_log') IS NULL THEN
        RAISE EXCEPTION 'G-2 sidecar tables missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id = 'cron_wiring_dualrun'
          AND executor = 'crontab' AND schedule = '25 9 * * *' AND enabled
    ) THEN
        RAISE EXCEPTION 'cron_wiring_dualrun row misconfigured';
    END IF;
END $$;

COMMIT;

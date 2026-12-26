-- 137_s5_watermark_shadow.sql
-- S5（5m 数据水位影子实验组）：旁路影子表 + 显式开关 + 字典行对齐。
-- 绝不修改生产 five_min_s2_scan 的触发器/enabled，绝不含下单权限或触发器切换。
BEGIN;

CREATE TABLE IF NOT EXISTS ops.shadow_watermark_log (
    id BIGSERIAL PRIMARY KEY,
    job_id TEXT NOT NULL,
    t_close TIMESTAMPTZ NOT NULL,
    detected_at TIMESTAMPTZ NOT NULL,
    elapsed_from_close_ms INTEGER NOT NULL,
    probe_ms NUMERIC(10,3),
    status TEXT NOT NULL CHECK (status IN ('triggered', 'skipped')),
    reason TEXT NOT NULL,
    coverage NUMERIC(5,4),
    session_kind TEXT NOT NULL,
    signal_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_shadow_watermark_log_job_close UNIQUE (job_id, t_close)
);

CREATE INDEX IF NOT EXISTS ix_shadow_watermark_log_t_close
    ON ops.shadow_watermark_log (t_close DESC);
CREATE INDEX IF NOT EXISTS ix_shadow_watermark_log_status_reason
    ON ops.shadow_watermark_log (status, reason);

INSERT INTO cfg_feature_switch (switch_key, switch_name, switch_group, enabled, value, description)
VALUES ('five_min_s2_watermark_shadow_enabled', '5m 水位影子实验组开关', 'strategy', true, 'true',
        'S5 旁路影子触发器：只写 ops.shadow_watermark_log，不下单、不替换生产 job；false 一键关闭影子')
ON CONFLICT (switch_key) DO NOTHING;

INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, target, enabled)
VALUES (
    'five_min_s2_watermark_shadow',
    '5m 水位影子实验组',
    'S5：2s 心跳数据水位影子实验（IDLE 零 SQL，只写 ops.shadow_watermark_log，不替换生产扫描、不下单；满 10 交易日样本后由用户拍板是否切换）',
    'apscheduler', 'interval:2',
    'app/jobs/watermark_shadow.py::_five_min_s2_watermark_shadow_job',
    true
)
ON CONFLICT (task_id) DO UPDATE
SET executor = 'apscheduler',
    schedule = 'interval:2',
    target = EXCLUDED.target;

DO $$
BEGIN
    IF to_regclass('ops.shadow_watermark_log') IS NULL THEN
        RAISE EXCEPTION 'ops.shadow_watermark_log missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id = 'five_min_s2_watermark_shadow'
          AND executor = 'apscheduler' AND schedule = 'interval:2'
          AND enabled AND target LIKE 'app/jobs/watermark_shadow.py::_%'
    ) THEN
        RAISE EXCEPTION 'five_min_s2_watermark_shadow dictionary row misconfigured';
    END IF;
END $$;

COMMIT;

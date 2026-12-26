-- 140_s5_watermark_shadow_heartbeat.sql
-- S5 补登心跳期望：2s 高频影子作业持续写 ops.scheduled_task_run，绝不能 expected_gap_days=NULL
-- （否则触发 OPS-TASK-STATUS-SOURCE「高频流水作业被置 NULL」如实告警，等同无心跳监控）。
BEGIN;

UPDATE ops.scheduled_task
SET expected_gap_days = 1, updated_at = now()
WHERE task_id = 'five_min_s2_watermark_shadow'
  AND expected_gap_days IS NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM ops.scheduled_task
        WHERE task_id = 'five_min_s2_watermark_shadow'
          AND expected_gap_days = 1
    ) THEN
        RAISE EXCEPTION 'five_min_s2_watermark_shadow expected_gap_days not pinned to 1';
    END IF;
END $$;

COMMIT;

-- 135_s4_task_runner_skipped.sql
-- S4：task_runner 互斥锁冲突（未执行）新增状态 'skipped'，与 'disabled_skipped'
-- （字典 enabled=false 主动禁用跳过）区分。
-- NOT VALID 加约束只短暂持 SHARE ROW EXCLUSIVE，随后 VALIDATE CONSTRAINT 只持
-- SHARE UPDATE EXCLUSIVE（不阻塞正常读写），同事务原子提交。
BEGIN;

ALTER TABLE ops.scheduled_task_run
    DROP CONSTRAINT scheduled_task_run_status_check,
    ADD CONSTRAINT scheduled_task_run_status_check
    CHECK ((status = ANY (ARRAY[
        'running'::text, 'success'::text, 'failed'::text, 'missed'::text,
        'disabled_skipped'::text, 'timeout'::text, 'aborted'::text, 'skipped'::text
    ]))) NOT VALID;

ALTER TABLE ops.scheduled_task_run
    VALIDATE CONSTRAINT scheduled_task_run_status_check;

DO $$
DECLARE ok bool;
BEGIN
    SELECT convalidated INTO ok
    FROM pg_constraint
    WHERE conrelid = 'ops.scheduled_task_run'::regclass
      AND conname = 'scheduled_task_run_status_check';
    IF ok IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'scheduled_task_run_status_check missing or convalidated=false';
    END IF;
END $$;

COMMIT;

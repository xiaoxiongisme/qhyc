-- CL-20261214-12（补）: 运行流水 (task_id, scheduled_run_time) 唯一，杜绝并发重复行。
--
-- 实证（2026-12-14 22:50）：five_min_exit_scan 一次调度出现两行——
--   id=53720 event_first duration=0.06s、id=53721 duration=300.03s，srt 完全相同。
-- 原因：EXECUTED（worker 线程）与 SUBMITTED（调度线程）并发到达，record_start 的
-- 「先 SELECT 再 INSERT」不是原子操作，两边都没看见对方的未提交行 → 各插一条；
-- 后一条没人收尾，直到下一轮 EXECUTED 落到「最近一条 running」兜底才以 300s 收掉。
-- 处置：① 先清洗历史重复（保留终态优先、收尾更晚、id 更大的一条）；
--       ② 建表达式唯一索引做数据库级兜底，record_start 改 ON CONFLICT DO NOTHING。
BEGIN;

WITH d AS (
    SELECT id,
           row_number() OVER (
               PARTITION BY task_id, payload->>'scheduled_run_time'
               ORDER BY (payload ? 'event_first') DESC,   -- 真实收尾的那条（EXECUTED 先到）
                        (status <> 'running') DESC,        -- 再优选已成终态的
                        finished_at ASC NULLS LAST,        -- 更早收尾=真实执行，晚的必是错位
                        id ASC) AS rn
    FROM ops.scheduled_task_run
    WHERE payload->>'scheduled_run_time' IS NOT NULL
)
DELETE FROM ops.scheduled_task_run t
USING d
WHERE t.id = d.id AND d.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS ops_scheduled_task_run_srt_uniq
    ON ops.scheduled_task_run (task_id, (payload->>'scheduled_run_time'))
    WHERE payload->>'scheduled_run_time' IS NOT NULL;

COMMENT ON INDEX ops.ops_scheduled_task_run_srt_uniq IS
  '同一 (task_id, scheduled_run_time) 只允许一条流水：SUBMITTED 与 EXECUTED 事件'
  '可能并发到达，进程内 SELECT-then-INSERT 无法原子去重，靠本索引兜底。CL-20261214-12';

COMMIT;

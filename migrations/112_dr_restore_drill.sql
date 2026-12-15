-- CL-20261215-08：灾备可恢复性演练记录表
--
-- 背景：周备份（scripts/ops/weekly_pgdump.sh）只做 `pg_restore --list`
--   （TOC 可解析）校验，从未真正恢复过；pg_dump 连续 4 个周日输出
--   "hypertable/chunk/continuous_agg 循环外键，可能无法恢复"警告从未处理。
--   实证：schema 恢复到空库后 hypertable 数=0、父表查不到 K 线；
--   族级恢复 923 万行 → 18.9 万行。**备份成功 ≠ 可恢复**。
--
-- 本表把"可恢复"变成每天被守卫检查的事实：演练脚本写行，守卫读行。
CREATE TABLE IF NOT EXISTS ops.dr_restore_drill (
    id              bigserial PRIMARY KEY,
    drilled_at      timestamptz     NOT NULL DEFAULT now(),
    target          text            NOT NULL,          -- 演练覆盖的关键表清单
    src_rows        bigint          NOT NULL DEFAULT 0,
    restored_rows   bigint          NOT NULL DEFAULT 0,
    coverage        numeric(6,4),                      -- 恢复行数/源行数
    hypertables_src bigint          NOT NULL DEFAULT 0,
    hypertables_dst bigint          NOT NULL DEFAULT 0,
    elapsed_s       numeric(12,2),                     -- 演练耗时（近似 RTO）
    dump_bytes      bigint          NOT NULL DEFAULT 0,
    status          text            NOT NULL,          -- ok | degraded | fail
    detail          text
);

COMMENT ON TABLE ops.dr_restore_drill IS
    'CL-20261215-08 灾备恢复演练记录：每次演练写一行，守卫 OPS-DR-RESTORE-DRILL 消费';

CREATE INDEX IF NOT EXISTS idx_dr_restore_drill_at
    ON ops.dr_restore_drill (drilled_at DESC);

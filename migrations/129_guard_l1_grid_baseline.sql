-- CL-20261226-13: L1 会话网格旧残留守卫纳入 chunk 生命周期基线
-- 128 首次执行时枚举只有两类；本迁移幂等扩展第三类 l1_session_grid，
-- 对应 L1-SESSION-GRID（pg_stat_statements 实测 20.7 s/次 × 19，
-- 根因是 2015-01-01 起 11 年 + to_char(bucket,...) 导致无法走索引/剪枝）。
ALTER TABLE ops.dq_chunk_baseline
    DROP CONSTRAINT IF EXISTS dq_chunk_baseline_check_type_check;
ALTER TABLE ops.dq_chunk_baseline
    ADD CONSTRAINT dq_chunk_baseline_check_type_check
    CHECK (check_type IN ('volume_nonneg', 'ohlc_self_consistent',
                          'l1_session_grid'));

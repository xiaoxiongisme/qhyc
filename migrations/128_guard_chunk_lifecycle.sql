-- CL-20261226-13: 守卫同族全表扫一次清零 —— chunk 生命周期分层基线表
--
-- 根因：DATA-NO-VOLUME-SENTINEL / DATA-OHLC-SELF-CONSISTENT 每次在线全表扫
-- 3.8 亿行历史压缩存量（pg_stat_statements 实测 221.8s / 28.3s 级），
-- 违反 qhyc-change-ledger 铁律 #6「断言必须衡量现在的行为」。
--
-- TimescaleDB 2.17.1 实测：启用压缩的 hypertable 不允许 ADD CHECK 约束
-- (ERROR: operation not supported on hypertables that have compression enabled)；
-- 但已压缩 chunk 不可变，未压缩 chunk 才是活跃写入窗口。
-- 因此将存量不变量拆成两层：
--   1) 已压缩 chunk：一次性全量审计通过的 chunk 清单落本表留证，
--      守卫 O(未审计压缩块数) 断言「无漏审压缩块」；
--   2) 未压缩 chunk：守卫实时逐块扫描谓词，覆盖全部新写入。
-- 任何新压缩的 chunk 若未经过基线审计，守卫立即 FAIL（可证伪）。
CREATE TABLE IF NOT EXISTS ops.dq_chunk_baseline (
    hypertable_schema text NOT NULL,
    hypertable_name   text NOT NULL,
    check_type        text NOT NULL
        CHECK (check_type IN ('volume_nonneg', 'ohlc_self_consistent',
                              'l1_session_grid')),
    chunk_schema      text NOT NULL,
    chunk_name        text NOT NULL,
    verified_at       timestamptz NOT NULL DEFAULT now(),
    cl_ref            text NOT NULL,
    PRIMARY KEY (hypertable_schema, hypertable_name, check_type,
                 chunk_schema, chunk_name)
);

COMMENT ON TABLE ops.dq_chunk_baseline IS
    'CL-20261226-13 已压缩不可变 chunk 的一次性全量基线审计留证；配合未压缩 chunk 实时扫描消除守卫全表扫';

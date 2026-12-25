-- CL-20261226-04: 冷 chunk overlay 回收审计表
CREATE TABLE IF NOT EXISTS ops.overlay_reclaim_audit (
    id             bigserial PRIMARY KEY,
    chunk_id       integer NOT NULL,
    hypertable     text NOT NULL,
    chunk_name     text NOT NULL,
    creation_time  timestamptz NOT NULL,
    bytes_before   bigint NOT NULL,
    bytes_after    bigint NOT NULL,
    rows_before    bigint NOT NULL,
    rows_after     bigint NOT NULL,
    elapsed_ms     integer NOT NULL,
    status_after   integer NOT NULL,
    outcome        text NOT NULL CHECK (outcome IN ('RECLAIMED','SKIPPED','FAILED')),
    note           text,
    run_at         timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_overlay_reclaim_audit_run
    ON ops.overlay_reclaim_audit (run_at DESC, chunk_id);

COMMENT ON TABLE ops.overlay_reclaim_audit IS
    'CL-20261226-04 冷 chunk overlay 单块串行回收：逐块行数/体积/耗时/状态审计';

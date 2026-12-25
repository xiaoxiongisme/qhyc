-- CL-20261226-02: 盘立方 10 类可迁移机制 → qhyc 工程协议旁路表
-- 原子配额与受理口径（机制 #2）+ 写操作回执与结果未知对账（机制 #4）
-- 只读/旁路，不触实盘交易表
CREATE TABLE IF NOT EXISTS ops.plf_protocol_quota (
    namespace        text NOT NULL,
    quota_key        text NOT NULL,
    day              date NOT NULL,
    used             integer NOT NULL DEFAULT 0,
    last_accepted_at timestamptz,
    operation_id     text,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, quota_key, day)
);

CREATE TABLE IF NOT EXISTS ops.plf_protocol_operation (
    operation_id text PRIMARY KEY,
    kind         text NOT NULL,
    payload      jsonb NOT NULL DEFAULT '{}'::jsonb,
    state        text NOT NULL DEFAULT 'UNKNOWN'
                 CHECK (state IN ('UNKNOWN','ACCEPTED','SUCCEEDED','FAILED','CANCELED')),
    receipt      jsonb,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_plf_protocol_operation_state
    ON ops.plf_protocol_operation (state, created_at DESC);

COMMENT ON TABLE ops.plf_protocol_quota IS
    'CL-20261226-02 机制#2：DB 原子计次 + 最小受理间隔，不可重试错误不扣额度';
COMMENT ON TABLE ops.plf_protocol_operation IS
    'CL-20261226-02 机制#4：写操作 operation_id 与状态对账，结果未知禁止盲重';

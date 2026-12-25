-- CL-20261226-06: 采集侧取数元数据旁路落库
-- 借鉴盘立方单组回测响应中的 history_exhaustion / correction_count /
-- data_range_policy 三个披露字段，落到 qhyc 原生采集链路（akshare 主源）。
-- 与盘立方账号权限零耦合：无智策权限时 qhyc 采集与元数据记录照常运行。
-- 旁路表，不反写 public.* / l0_raw.* / l1_mkt.* 任何业务数据。
CREATE TABLE IF NOT EXISTS ops.collect_range_metadata (
    id                   bigserial PRIMARY KEY,
    chain                text NOT NULL,
    collect_key          text NOT NULL,
    source               text,
    symbol               text,
    requested_lo         timestamptz,
    requested_hi         timestamptz,
    actual_lo            timestamptz,
    actual_hi            timestamptz,
    bar_count            integer NOT NULL DEFAULT 0,
    completed_windows    integer NOT NULL DEFAULT 0,
    history_exhaustion   integer NOT NULL DEFAULT 0,
    correction_count     integer NOT NULL DEFAULT 0,
    data_range_policy    text NOT NULL DEFAULT 'actual_bars'
        CHECK (data_range_policy IN ('actual_bars', 'calendar_forced', 'unknown')),
    extra                jsonb NOT NULL DEFAULT '{}'::jsonb,
    recorded_at          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_collect_range_metadata_chain_at
    ON ops.collect_range_metadata (chain, recorded_at DESC);

COMMENT ON TABLE ops.collect_range_metadata IS
    'CL-20261226-06 采集取数元数据旁路表：history_exhaustion / correction_count / data_range_policy 分列披露，不反写行情主链';

-- CL-20261226-18：L2 后复权 SP 与压缩运维影子跟踪（方案一：5 个交易日逐位一致 + 水位不升）
-- 边界：本 migration 只创建独立影子 schema 与日志表；严禁写 l2_adj.*、严禁回填历史。
CREATE SCHEMA IF NOT EXISTS shadow_cl18;

COMMENT ON SCHEMA shadow_cl18 IS
    'CL-20261226-18 影子跟踪：L2 后复权只读对拍证据，与生产 l2_adj.* 严格隔离';

CREATE TABLE IF NOT EXISTS shadow_cl18.l2_recon_log (
    id              bigserial PRIMARY KEY,
    as_of_date      date NOT NULL,
    freq            text NOT NULL CHECK (freq IN ('min5', 'min15', 'min30', 'min60')),
    window_lo       timestamptz NOT NULL,
    window_hi       timestamptz NOT NULL,
    checked_rows    bigint NOT NULL CHECK (checked_rows >= 0),
    diff_rows       bigint NOT NULL CHECK (diff_rows >= 0),
    elapsed_ms      numeric NOT NULL CHECK (elapsed_ms >= 0),
    root_used_pct   numeric,
    data_used_pct   numeric,
    bitwise_equal   boolean NOT NULL,
    note            text,
    checked_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (as_of_date, freq)
);

CREATE INDEX IF NOT EXISTS ix_shadow_l2_recon_date
    ON shadow_cl18.l2_recon_log (as_of_date DESC, freq);

COMMENT ON TABLE shadow_cl18.l2_recon_log IS
    'CL-20261226-18：只读对拍 l1_mkt + l2_adj.roll_segment 重算值 vs 生产 l2_adj.bar_*_ba；'
    '门槛=连续 5 个交易日 4 freq 全部 bitwise_equal 且根盘//data 水位不升，满门槛后由用户拍板是否优化 SP/压缩策略';

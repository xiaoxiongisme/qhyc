-- CL-20270102-01：L0-F 突发事件监测台账（2 小时入档 SLA 的可判定分母）
-- 与 fund_shadow.fund_archive_event 配合：watch 记录「识别到什么、何时首次发现、是否入档、滞后多少」，
-- 事件卡记录「A/B/C 分级事实与四时点」，二者缺一不可，禁止空集假等价。
CREATE TABLE IF NOT EXISTS fund_shadow.fund_event_watch (
    watch_id           bigserial PRIMARY KEY,
    event_id           text NOT NULL,
    source_code        text NOT NULL,
    url                text NOT NULL DEFAULT '',
    headline           text NOT NULL,
    published_at       timestamptz NOT NULL,
    first_detected_at  timestamptz NOT NULL DEFAULT now(),
    last_detected_at   timestamptz NOT NULL DEFAULT now(),
    severity           text NOT NULL CHECK (severity IN ('HIGH', 'MEDIUM', 'NONE')),
    rule_ids           text NOT NULL DEFAULT '',
    varieties          text NOT NULL DEFAULT '',
    status             text NOT NULL CHECK (status IN ('HIT_HIGH', 'HIT_MEDIUM', 'NO_HIT', 'PARSE_FAILED')),
    ingested_at        timestamptz,
    lag_seconds        double precision,
    backfill_flag      boolean NOT NULL DEFAULT false,
    content_sha256     text NOT NULL,
    run_mode           text NOT NULL DEFAULT 'collect',
    CONSTRAINT uq_fund_event_watch_candidate UNIQUE (source_code, content_sha256)
);

CREATE INDEX IF NOT EXISTS ix_fund_event_watch_severity
    ON fund_shadow.fund_event_watch (severity, status, first_detected_at DESC);

COMMENT ON TABLE fund_shadow.fund_event_watch IS
    'CL-20270102-01：重大供给冲击监测台账；HIT_HIGH 须 2 小时内入 fund_archive_event，守卫 FUND-EVENT-SHOCK-INGEST-SLA 消费';

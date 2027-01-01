-- CL-20270101-01：实际海关序列（iFinD/Wind）首次出现日观测台账
-- 结构化商业源不提供逐条 published_at（Wind 仅 meta.updateDate 序列级更新日），
-- 因此「首次出现日」必须由持续观测台账沉淀，区分提前泄露 / 终端滞后 / 首次接入基线。
CREATE TABLE IF NOT EXISTS fund_shadow.fund_calendar_observation (
    obs_id            bigserial PRIMARY KEY,
    vendor            text NOT NULL
                      CHECK (vendor IN ('WINDS', 'IFIND', 'MYSTEEL', 'OFFICIAL')),
    vendor_code       text NOT NULL,
    vendor_name       text NOT NULL DEFAULT '',
    report_period     date NOT NULL,
    first_observed_at timestamptz NOT NULL,
    last_observed_at  timestamptz NOT NULL,
    n_observations    integer NOT NULL DEFAULT 1 CHECK (n_observations >= 1),
    value_text        text NOT NULL DEFAULT '',
    series_update_date text NOT NULL DEFAULT '',
    baseline          boolean NOT NULL DEFAULT false,
    baseline_reason   text NOT NULL DEFAULT '',
    ingested_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_fund_cal_obs UNIQUE (vendor, vendor_code, report_period),
    CONSTRAINT ck_fund_cal_obs_order CHECK (last_observed_at >= first_observed_at)
);

CREATE INDEX IF NOT EXISTS idx_fund_cal_obs_period
    ON fund_shadow.fund_calendar_observation (vendor_code, report_period, first_observed_at);

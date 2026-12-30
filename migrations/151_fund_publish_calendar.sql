-- CL-20261230-03：基本面 PIT 官方发布日历（门槛 A3 落地）
-- 结构化源（Wind/Mysteel/iFinD）不提供逐条 published_at，必须按官方原文逐期锚定
-- 首次可得日；未核验的默认推导值禁止写入 fund_factor_daily。
CREATE TABLE IF NOT EXISTS fund_shadow.fund_publish_calendar (
    calendar_id   bigserial PRIMARY KEY,
    source_code   text NOT NULL,
    series_code   text NOT NULL,
    report_period date NOT NULL,
    published_at  timestamptz NOT NULL,
    effective_at  timestamptz NOT NULL,
    evidence_url  text NOT NULL,
    content_sha256 text NOT NULL,
    verified      boolean NOT NULL DEFAULT true,
    ingested_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_fund_publish_calendar UNIQUE (source_code, series_code, report_period),
    CONSTRAINT ck_fund_pub_effective CHECK (effective_at = published_at + interval '1 day'),
    CONSTRAINT ck_fund_pub_after_period CHECK (published_at::date > report_period)
);

CREATE INDEX IF NOT EXISTS idx_fund_pub_calendar_lookup
    ON fund_shadow.fund_publish_calendar (source_code, series_code, report_period, published_at);

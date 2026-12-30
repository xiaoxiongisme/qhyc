-- 150_fund_shadow.sql
-- CL-20261230-03（schema）：基本面记录模块 Phase 1 双层影子骨架。
-- 背景：PRD docs/期货量化交易系统PRD.md:51,56 已定义 FundamentalsStore.load 为上层取基本面
-- 唯一入口，但 app/data/ 无实现；既有 inventory/spot_basis 仅有 report_date、无 published_at，
-- 按报告期对齐回测会产生未来函数。Wind/Mysteel/iFinD 结构化接口亦无逐条 published_at。
-- 改动范围：只新建独立影子 schema fund_shadow 的 6 张表，不改任何行情/信号/交易/资金/生产主表。
-- 回滚：DROP SCHEMA fund_shadow CASCADE（代码侧所有守卫随之降级，回到旧行为）。

BEGIN;

CREATE SCHEMA IF NOT EXISTS fund_shadow;

-- L0-F ①：来源注册表（一手性分级 + 发布日历规则）
CREATE TABLE IF NOT EXISTS fund_shadow.fund_source_registry (
    source_code               text PRIMARY KEY,
    source_name               text NOT NULL,
    publisher                 text NOT NULL DEFAULT '',
    source_grade              text NOT NULL CHECK (source_grade IN ('A', 'B', 'C')),
    url                       text NOT NULL DEFAULT '',
    publish_lag_default_days  integer NOT NULL DEFAULT 0 CHECK (publish_lag_default_days >= 0),
    publish_rule              text NOT NULL DEFAULT '',
    notes                     text NOT NULL DEFAULT '',
    created_at                timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE fund_shadow.fund_source_registry IS
    'CL-20261230-03：基本面来源注册表（A 官方公告/B 可引用非一手/C 框架推断）与首次可得日规则';

-- L0-F ②：文档快照档案（append_only 语义；四时点分离）
CREATE TABLE IF NOT EXISTS fund_shadow.fund_archive_doc (
    doc_id          text PRIMARY KEY,
    source_code     text NOT NULL REFERENCES fund_shadow.fund_source_registry(source_code),
    variety         text NOT NULL,
    factor_family   text NOT NULL DEFAULT '',
    title           text NOT NULL DEFAULT '',
    url             text NOT NULL DEFAULT '',
    report_period   date NOT NULL,
    published_at    timestamptz NOT NULL,
    collected_at    timestamptz NOT NULL DEFAULT now(),
    ingested_at     timestamptz NOT NULL DEFAULT now(),
    source_grade    text NOT NULL CHECK (source_grade IN ('A', 'B', 'C')),
    content_sha256  text NOT NULL,
    backfill_flag   boolean NOT NULL DEFAULT false,
    raw_text        text NOT NULL DEFAULT '',
    CONSTRAINT ck_fund_doc_period_le_pub
        CHECK (report_period <= (published_at AT TIME ZONE 'Asia/Shanghai')::date)
);

CREATE INDEX IF NOT EXISTS ix_fund_archive_doc_timeline
    ON fund_shadow.fund_archive_doc (variety, published_at, report_period);

COMMENT ON TABLE fund_shadow.fund_archive_doc IS
    'CL-20261230-03：L0-F 事实档案快照（report_period≠published_at≠collected_at≠ingested_at，禁覆盖）';

-- L0-F ③：事件卡档案（事实→机制推断→未解释残差三段强制结构）
CREATE TABLE IF NOT EXISTS fund_shadow.fund_archive_event (
    event_id              text PRIMARY KEY,
    variety               text NOT NULL,
    event_date            date NOT NULL,
    event_type            text NOT NULL DEFAULT '',
    headline              text NOT NULL DEFAULT '',
    fact_a                text NOT NULL DEFAULT '',
    mechanism_c           text NOT NULL DEFAULT '',
    unexplained_residual  text NOT NULL DEFAULT '',
    source_grade          text NOT NULL CHECK (source_grade IN ('A', 'B', 'C')),
    published_at          timestamptz NOT NULL,
    collected_at          timestamptz NOT NULL DEFAULT now(),
    ingested_at           timestamptz NOT NULL DEFAULT now(),
    source_code           text NOT NULL DEFAULT '',
    url                   text NOT NULL DEFAULT '',
    content_sha256        text NOT NULL,
    backfill_flag         boolean NOT NULL DEFAULT false,
    event_kind            text NOT NULL DEFAULT 'fundamental'
);

CREATE INDEX IF NOT EXISTS ix_fund_archive_event_asof
    ON fund_shadow.fund_archive_event (variety, published_at, event_date);

COMMENT ON TABLE fund_shadow.fund_archive_event IS
    'CL-20261230-03：L0-F 事件/归因卡（fact_a/mechanism_c/unexplained_residual 三段，文本永不直入策略）';

-- L0-F ④：覆盖度账（品种×年份×来源×字段族；NO_COVERAGE 显式入账，防空集假等价）
CREATE TABLE IF NOT EXISTS fund_shadow.fund_archive_coverage (
    variety          text NOT NULL,
    year             integer NOT NULL CHECK (year BETWEEN 1990 AND 2100),
    source_code      text NOT NULL,
    factor_family    text NOT NULL,
    expected_docs    integer NOT NULL DEFAULT 1 CHECK (expected_docs >= 0),
    actual_docs      integer NOT NULL DEFAULT 0 CHECK (actual_docs >= 0),
    coverage_status  text NOT NULL
        CHECK (coverage_status IN ('OK', 'PARTIAL', 'NO_COVERAGE', 'NOT_APPLICABLE')),
    reason           text NOT NULL DEFAULT '',
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (variety, year, source_code, factor_family)
);

COMMENT ON TABLE fund_shadow.fund_archive_coverage IS
    'CL-20261230-03：覆盖矩阵账（分母非空、缺年显式 NO_COVERAGE，防空集假等价）';

-- L1-F ①：日频结构化因子（effective_at = published_at + lag_days，lag_days>=1）
CREATE TABLE IF NOT EXISTS fund_shadow.fund_factor_daily (
    factor_id       bigserial PRIMARY KEY,
    variety         text NOT NULL,
    factor_code     text NOT NULL,
    report_period   date NOT NULL,
    published_at    timestamptz NOT NULL,
    effective_at    timestamptz NOT NULL,
    lag_days        integer NOT NULL DEFAULT 1 CHECK (lag_days >= 1),
    value           double precision NOT NULL,
    unit            text NOT NULL DEFAULT '',
    source_code     text NOT NULL,
    source_grade    text NOT NULL CHECK (source_grade IN ('A', 'B', 'C')),
    backfill_flag   boolean NOT NULL DEFAULT false,
    ingested_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_fund_factor_daily UNIQUE (variety, factor_code, report_period, published_at, source_code),
    CONSTRAINT ck_fund_factor_effective
        CHECK (effective_at = published_at + (lag_days || ' days')::interval)
);

CREATE INDEX IF NOT EXISTS ix_fund_factor_daily_asof
    ON fund_shadow.fund_factor_daily (variety, factor_code, effective_at, published_at);

COMMENT ON TABLE fund_shadow.fund_factor_daily IS
    'CL-20261230-03：L1-F 日频因子（PIT 对齐锁 effective_at=published_at+lag_days；backfill 禁入回测）';

-- L1-F ②：事件标记因子（事件型结构化信号，同样受 PIT 锁约束）
CREATE TABLE IF NOT EXISTS fund_shadow.fund_factor_event_flag (
    flag_id        bigserial PRIMARY KEY,
    variety        text NOT NULL,
    event_code     text NOT NULL,
    event_date     date NOT NULL,
    published_at   timestamptz NOT NULL,
    effective_at   timestamptz NOT NULL,
    lag_days       integer NOT NULL DEFAULT 1 CHECK (lag_days >= 1),
    flag_value     integer NOT NULL DEFAULT 1,
    source_code    text NOT NULL,
    backfill_flag  boolean NOT NULL DEFAULT false,
    ingested_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_fund_factor_event_flag UNIQUE (variety, event_code, event_date, published_at),
    CONSTRAINT ck_fund_event_flag_effective
        CHECK (effective_at = published_at + (lag_days || ' days')::interval)
);

CREATE INDEX IF NOT EXISTS ix_fund_factor_event_flag_asof
    ON fund_shadow.fund_factor_event_flag (variety, effective_at, published_at);

COMMENT ON TABLE fund_shadow.fund_factor_event_flag IS
    'CL-20261230-03：L1-F 事件标记因子（PIT 对齐锁与日频因子同源）';

COMMIT;

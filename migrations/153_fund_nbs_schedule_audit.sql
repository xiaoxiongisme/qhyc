-- CL-20270101-08：国家统计局日程表页面变更 vs 锁定清单哈希巡检台账
-- 每周巡检脚本 scripts/ops/nbs_schedule_drift_check.py --record 写入；
-- 守卫 FUND-NBS-SCHEDULE-DRIFT-CHECKED 只读核验，绝不联网、绝不自动改锁定清单。
CREATE TABLE IF NOT EXISTS fund_shadow.fund_nbs_schedule_audit (
    check_id             bigserial PRIMARY KEY,
    url                  text NOT NULL,
    year                 integer NOT NULL,
    page_sha256          text NOT NULL,
    page_calendar_sha256 text NOT NULL DEFAULT '',
    lock_calendar_sha256 text NOT NULL DEFAULT '',
    status               text NOT NULL CHECK (status IN (
        'DRIFT_NONE', 'DRIFT_DETECTED',
        'PAGE_CHANGED_CALENDAR_STABLE', 'DRIFT_CHECK_FAILED')),
    n_page               integer NOT NULL DEFAULT 0,
    n_lock               integer NOT NULL DEFAULT 0,
    diff_json            jsonb NOT NULL DEFAULT '{}'::jsonb,
    checked_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fund_nbs_schedule_audit_url_time
    ON fund_shadow.fund_nbs_schedule_audit (url, checked_at DESC);

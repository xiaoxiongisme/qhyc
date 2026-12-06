-- CL-20261206-07: S2 人工信号与回执账本；与 SIM 表/券商完全隔离。
-- 总开关默认关闭；配置公网回执地址前不得启用。
BEGIN;
CREATE SCHEMA IF NOT EXISTS manual_trading;

CREATE TABLE IF NOT EXISTS manual_trading.setting (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    enabled boolean NOT NULL DEFAULT false,
    public_base_url text NOT NULL DEFAULT '',
    capital numeric(18,2) NOT NULL DEFAULT 50000 CHECK (capital > 0),
    risk_budget numeric(18,2) NOT NULL DEFAULT 1000 CHECK (risk_budget > 0),
    margin_cap numeric(18,2) NOT NULL DEFAULT 20000 CHECK (margin_cap > 0),
    margin_rate numeric(8,6) NOT NULL DEFAULT 0.15
        CHECK (margin_rate > 0 AND margin_rate <= 1),
    max_open integer NOT NULL DEFAULT 1 CHECK (max_open = 1),
    slip_ticks numeric(8,4) NOT NULL DEFAULT 1 CHECK (slip_ticks >= 0),
    validity_minutes integer NOT NULL DEFAULT 10 CHECK (validity_minutes BETWEEN 1 AND 15),
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO manual_trading.setting(id) VALUES (true) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS manual_trading.signal (
    id bigserial PRIMARY KEY,
    signal_key text NOT NULL UNIQUE,
    trade_date date NOT NULL,
    symbol text NOT NULL,
    real_symbol text NOT NULL,
    exchange text NOT NULL,
    side smallint NOT NULL CHECK (side IN (-1,1)),
    lots integer NOT NULL CHECK (lots > 0),
    entry_px numeric(18,6) NOT NULL CHECK (entry_px > 0),
    stop_px numeric(18,6) NOT NULL CHECK (stop_px > 0),
    atr numeric(18,6) NOT NULL CHECK (atr > 0),
    r_unit numeric(18,6) NOT NULL CHECK (r_unit > 0),
    margin_estimate numeric(18,2) NOT NULL CHECK (margin_estimate > 0),
    fee_open numeric(18,4) NOT NULL CHECK (fee_open >= 0),
    fee_close numeric(18,4) NOT NULL CHECK (fee_close >= 0),
    bar_ts timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','PUSHED','PLACED','FILLED','SKIPPED','NOT_SEEN','EXPIRED','CLOSED')),
    reply text CHECK (reply IN ('PLACED','FILLED','SKIPPED','NOT_SEEN')),
    reply_token_hash text UNIQUE,
    reply_expires_at timestamptz,
    reply_at timestamptz,
    push_attempts integer NOT NULL DEFAULT 0 CHECK (push_attempts >= 0),
    pushed_at timestamptz,
    last_error text,
    plan jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (expires_at > bar_ts)
);
-- 未确认成交的 PLACED 也占额度：未知敞口不得再发新信号。
CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_signal_active
    ON manual_trading.signal ((1))
    WHERE status IN ('PENDING','PUSHED','PLACED');
CREATE INDEX IF NOT EXISTS ix_manual_signal_day ON manual_trading.signal(trade_date, created_at);
CREATE INDEX IF NOT EXISTS ix_manual_signal_retry
    ON manual_trading.signal(status, expires_at) WHERE status='PENDING';

CREATE TABLE IF NOT EXISTS manual_trading.position (
    id bigserial PRIMARY KEY,
    signal_id bigint NOT NULL UNIQUE REFERENCES manual_trading.signal(id),
    symbol text NOT NULL,
    real_symbol text NOT NULL,
    side smallint NOT NULL CHECK (side IN (-1,1)),
    lots integer NOT NULL CHECK (lots > 0),
    entry_px numeric(18,6) NOT NULL CHECK (entry_px > 0),
    entry_px_source text NOT NULL CHECK (entry_px_source IN ('limit_proxy','reported','statement')),
    init_stop numeric(18,6) NOT NULL,
    r_unit numeric(18,6) NOT NULL,
    atr numeric(18,6) NOT NULL,
    cur_stop numeric(18,6) NOT NULL,
    peak_px numeric(18,6) NOT NULL,
    be_done boolean NOT NULL DEFAULT false,
    max_bars integer NOT NULL DEFAULT 240,
    entry_bar_ts timestamptz NOT NULL,
    bars_held integer NOT NULL DEFAULT 0 CHECK (bars_held >= 0),
    status text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','EXIT_PENDING','CLOSED')),
    exit_kind text,
    exit_reference_px numeric(18,6),
    exit_bar_ts timestamptz,
    exit_notified_at timestamptz,
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_position_active ON manual_trading.position ((1))
    WHERE status IN ('OPEN','EXIT_PENDING');

CREATE TABLE IF NOT EXISTS manual_trading.execution_report (
    id bigserial PRIMARY KEY,
    request_id text NOT NULL UNIQUE,
    signal_id bigint NOT NULL REFERENCES manual_trading.signal(id),
    kind text NOT NULL CHECK (kind IN ('OPEN','CLOSE')),
    occurred_at timestamptz NOT NULL,
    lots integer NOT NULL CHECK (lots > 0),
    price numeric(18,6) NOT NULL CHECK (price > 0),
    fee numeric(18,4) CHECK (fee >= 0),
    source text NOT NULL CHECK (source IN ('screenshot','statement','manual')),
    attachment_path text,
    note text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_manual_report_signal ON manual_trading.execution_report(signal_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_report_one_open
    ON manual_trading.execution_report(signal_id) WHERE kind='OPEN';
CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_report_one_close
    ON manual_trading.execution_report(signal_id) WHERE kind='CLOSE';

CREATE TABLE IF NOT EXISTS manual_trading.event (
    id bigserial PRIMARY KEY,
    signal_id bigint REFERENCES manual_trading.signal(id),
    kind text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_manual_event_signal ON manual_trading.event(signal_id, id);

-- 三个新作业的字典与默认关闭开关一致；task_run_based=False，不伪造宿主流水。
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target,
     location, enabled, expected_gap_days, owner, tags, meta)
VALUES
 ('s2_manual_tick','S2人工信号盘中扫描/回执监控',
  'CL-20261206-07：每5分钟处理完整5m确认、PushPlus重试、过期和持仓离场提醒；不连接券商，不写SIM订单。',
  'apscheduler','*/5 * * * *','每5分钟（完整日盘，作业内执行时段门）',
  'app.scheduler:_s2_manual_tick_job','cloud',true,1,'qhyc',
  ARRAY['5m','strategy','s2','manual'],'{"switch_key":"manual_trading.setting.enabled","no_task_run":true}'::jsonb),
 ('s2_manual_plan','S2人工信号盘前计划',
  'CL-20261206-07：08:45生成人工R1000候选计划；正式信号仍须盘中完整5m确认。',
  'apscheduler','45 8,20 * * 0-4','工作日20:45夜盘前/08:45日盘前','app.scheduler:_s2_manual_plan_job',
  'cloud',true,NULL,'qhyc',ARRAY['5m','strategy','s2','manual'],
  '{"switch_key":"manual_trading.setting.enabled","no_task_run":true}'::jsonb),
 ('s2_manual_review','S2人工信号收盘复盘',
  'CL-20261206-07：15:15汇总当日信号/回执/持仓，提示上传截图或成交记录。',
  'apscheduler','15 15 * * 0-4','工作日15:15','app.scheduler:_s2_manual_review_job',
  'cloud',true,NULL,'qhyc',ARRAY['5m','strategy','s2','manual'],
  '{"switch_key":"manual_trading.setting.enabled","no_task_run":true}'::jsonb)
ON CONFLICT (task_id) DO UPDATE SET enabled=true, schedule=EXCLUDED.schedule,
    schedule_desc=EXCLUDED.schedule_desc, target=EXCLUDED.target, meta=EXCLUDED.meta,
    expected_gap_days=EXCLUDED.expected_gap_days;
-- 注意：不得新增 cfg_feature_switch 开关键，否则 OPS-SWITCH-JOB-CONSIST 会与
-- s2_manual_enabled 派生出的 s2_manual 任务名冲突。唯一总开关在 manual_trading.setting。
ALTER TABLE manual_trading.position ADD COLUMN IF NOT EXISTS exit_bar_ts timestamptz;
COMMENT ON TABLE manual_trading.signal IS 'CL-20261206-07: 人工信号，绝不写 execution_order/五分钟SIM离场表';
COMMENT ON COLUMN manual_trading.position.entry_px_source IS 'FILLED回执先以限价代理，记录上传后修正为reported/statement';

COMMIT;

-- 145_mkt_temp_signal.sql
-- CL-20261227-07：市场温度计开火信号（观察期）台账表 + 字典登记。
-- 边界：
--   1) 只新增 ops.mkt_temp_signal 一张旁路台账（每 60m 桶一行），不改任何行情/信号/交易表；
--   2) 只推信号、不接交易：唯一写入源 scripts/ops/mkt_temp_signal.py，只读 l1_mkt.bar_60m 与
--      l3_ref.tradable_variety，不 import execution / 订单 / 策略模块；
--   3) 观察期 30 交易日后由用户决定是否回测/实盘；本迁移不启用任何交易开关；
--   4) 阈值口径（P80=1.40%、P90=1.71%，训练期 2017-2022 白名单 38 品种 ×888 60m）写在脚本常量里，
--      改动须另立 CL 并改 MKT-TEMP-SIGNAL-WIRED 守卫。
BEGIN;

CREATE TABLE IF NOT EXISTS ops.mkt_temp_signal (
    bucket          timestamptz  NOT NULL,
    trade_day       date         NOT NULL,
    n_sym           integer      NOT NULL CHECK (n_sym >= 0),
    mkt_abs5        double precision NOT NULL CHECK (mkt_abs5 >= 0),
    mkt_breadth     double precision,
    mkt_disp        double precision,
    pctile          double precision CHECK (pctile IS NULL OR (pctile >= 0 AND pctile <= 100)),
    state           text         NOT NULL CHECK (state IN ('calm', 'fire', 'hot', 'thin')),
    prev_state      text         CHECK (prev_state IS NULL OR prev_state IN ('calm', 'fire', 'hot')),
    flipped         boolean      NOT NULL DEFAULT false,
    pushed          boolean      NOT NULL DEFAULT false,
    push_channel    text,
    summary_pushed  boolean      NOT NULL DEFAULT false,
    obs_day         integer,
    computed_at     timestamptz  NOT NULL DEFAULT now(),
    pushed_at       timestamptz,
    CONSTRAINT pk_mkt_temp_signal PRIMARY KEY (bucket),
    -- thin = 不评级（无分位、无翻转）；评级态必须有分位
    CONSTRAINT ck_mkt_temp_rating CHECK (
        (state = 'thin' AND pctile IS NULL AND flipped = false)
        OR (state IN ('calm', 'fire', 'hot') AND pctile IS NOT NULL)
    )
);

COMMENT ON TABLE ops.mkt_temp_signal IS
    'CL-20261227-07 市场温度计开火信号台账（观察期）：mkt_abs5=白名单38品种60m过去5小时|涨跌幅|截面均值；state: calm/fire/hot/thin；只读信号不接交易';

CREATE INDEX IF NOT EXISTS ix_mkt_temp_signal_trade_day ON ops.mkt_temp_signal (trade_day);

-- 任务字典（宿主机 crontab 经 task_runner 包装；schedule 与 crontab 行必须逐字一致）
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location, enabled, tags, meta)
VALUES
    ('cron_mkt_temp_signal', '市场温度计开火信号', 'CL-20261227-07 每 60m 桶推 mkt_abs5 状态到微信并记账（只读信号不接交易）',
     'crontab', '*/2 * * * *', '每 2 分钟轮询（桶收盘 60s 后处理）',
     'scripts/ops/mkt_temp_signal.py', 'cloud', true, ARRAY['observe', 'signal'], '{}'::jsonb)
ON CONFLICT (task_id) DO NOTHING;

COMMIT;

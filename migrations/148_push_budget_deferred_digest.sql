-- 148_push_budget_deferred_digest.sql
-- CL-20261228-17（schema）+ CL-20261228-18（code）：推送客户端请求预算 + 非紧急消息收盘汇总队列。
-- 背景（12-28 一手数据）：pushplus 微信服务号渠道按「账号 + 请求次数」计日额度
--   （实名 200 次/日，失败请求同样计次）；当日实测 315 次，其中 qhyc 仅 37 次，
--   其余 278 次来自同账号的其他调用方（不在本机）。旧实现只有告警条数配额、且只
--   在 alerting 生效：交易信号与告警共用额度池，无客户端请求上限，盘中状态类信号
--   逐条外发（真实模式 = 11-06 「告警刷爆额度→交易信号静默」同根因）。
-- 改动范围：只新增两张 ops 旁路表，不改任何行情/信号/交易/资金表；
--   代码侧在 app/notify/pushplus.py（预算计数/优先级/收盘汇总）、
--   app/jobs/risk_ops.py（巡检后触发汇总，复用既有 ops_alert_check 调度，不新增常驻任务）、
--   scripts/ops/mkt_temp_signal.py（显式标 priority=normal）。
-- 回滚：DROP TABLE ops.push_request_budget, ops.push_deferred（两张表均为旁路，删表后代码自动降级为旧行为）。
-- 调参（环境变量，默认值写在代码）：PUSH_DAILY_REQUEST_LIMIT=150（客户端总上限，
--   给平台 200 留 50 余量）、PUSH_CRITICAL_RESERVE=80（预留给交易信号与 CRIT 告警）。

BEGIN;

-- 每日 pushplus HTTP 请求计数（跨进程/重启一致；每次真实请求前原子 +1，含重试与失败）
CREATE TABLE IF NOT EXISTS ops.push_request_budget (
    day        date        NOT NULL PRIMARY KEY,
    used       integer     NOT NULL DEFAULT 0 CHECK (used >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE ops.push_request_budget IS
    'CL-20261228-17：pushplus 每日请求计数（客户端预算闸门；每次真实 HTTP 请求+1，失败/重试同样计次）';

-- 非紧急消息收盘汇总队列：盘中/预算不足时入队，收盘后 flush 合并成一条发送
CREATE TABLE IF NOT EXISTS ops.push_deferred (
    id         bigserial   PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    source     text        NOT NULL DEFAULT '',
    title      text        NOT NULL,
    content    text        NOT NULL,
    fp         text        NOT NULL,
    sent_at    timestamptz,
    sent_batch text
);

COMMENT ON TABLE ops.push_deferred IS
    'CL-20261228-17：非紧急推送收盘汇总队列（sent_at IS NULL=待汇总；同指纹在待发期内幂等，送达后 60 天清理）';

-- 待发期内同指纹去重（仅约束 sent_at IS NULL 的行，历史已发行不占唯一性）
CREATE UNIQUE INDEX IF NOT EXISTS ux_push_deferred_pending_fp
    ON ops.push_deferred (fp) WHERE sent_at IS NULL;

CREATE INDEX IF NOT EXISTS ix_push_deferred_pending
    ON ops.push_deferred (id) WHERE sent_at IS NULL;

COMMIT;

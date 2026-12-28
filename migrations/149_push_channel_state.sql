-- 149_push_channel_state.sql
-- CL-20261229-01（schema）：pushplus 推送通道状态机（暂停 / 分钟滑窗 / 连续失败计数）。
-- 背景（12-28/29 一手实测）：
--   · pushplus 平台按「账号 + 请求次数」计额度（实名 200 次/日，失败/被拒也计次）；
--   · 20:10 起 qhyc 推送全部返回 code=900（账号当日额度耗尽），告警落 spool；
--   · push_spool_replay 每 10 分钟重放全部积压、每条 2 次请求（含重试），退出码 1
--     → 调度流水记 failed → CRIT「调度作业失败」→ 再落 spool 的正反馈，近 4h 17 次；
--   · 00:02 日额度重置后 3 秒内连发 17 条 → 前 5 条成功、其后全部 code=999
--     （平台每分钟 5 次上限），旧实现仍对每条失败立即重试，越限越重试。
-- 改动范围：只新增一张 ops 旁路状态表，不改任何行情/信号/交易/资金表。
-- 回滚：DROP TABLE ops.push_channel_state（删表后代码侧所有治理自动降级为放行，回到旧行为）。

BEGIN;

CREATE TABLE IF NOT EXISTS ops.push_channel_state (
    channel              text PRIMARY KEY,
    paused_until         timestamptz,              -- 此前不发起任何真实 HTTP 请求
    pause_reason         text        NOT NULL DEFAULT '',
    consecutive_failures integer     NOT NULL DEFAULT 0,
    last_error_code      text        NOT NULL DEFAULT '',
    last_error_detail    text        NOT NULL DEFAULT '',
    last_failure_at      timestamptz,
    last_success_at      timestamptz,
    win_started_at       timestamptz,              -- 当前 60s 滑窗起点
    win_count            integer     NOT NULL DEFAULT 0,
    updated_at           timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE ops.push_channel_state IS
    'CL-20261229-01：pushplus 通道状态机（paused_until 暂停期 0 请求；60s 滑窗限流；连续失败退避）';

COMMIT;

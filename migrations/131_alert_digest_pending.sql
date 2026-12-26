-- CL-20261226-20：digest 告警反乒乓消抖的候选状态表（Prometheus Alertmanager for:2 同源思想）
-- 机制：纯 WARN 的状态变化必须连续 2 轮巡检（ops_alert_check 每 10 分钟）指纹一致才推送；
-- 仅出现 1 轮的瞬时 WARN 闪烁直接丢弃，杜绝 A→B→A 乒乓切换刷屏；含 CRIT 的新状态零延迟直通。
-- 单行表（id=1 约束），空表 = 当前无待确认候选；仅由 alerting.py 读写，不影响任何交易/生产数据。

CREATE TABLE IF NOT EXISTS ops.alert_digest_pending (
    id          smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    fp          text NOT NULL,
    n_seen      integer NOT NULL DEFAULT 1 CHECK (n_seen >= 1),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE ops.alert_digest_pending IS
    'CL-20261226-20：digest 非 CRIT 状态切换两轮确认暂存（防空状态乒乓推送）；空表=无待确认候选';

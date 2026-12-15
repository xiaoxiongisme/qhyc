-- CL-20261216-01：宿主内核 cgroup OOM kill 独立事件表 + 采集心跳
--
-- 背景：2026-12-07~14 内核 OOM killer 在 qhyc-timescaledb 的 4GiB cgroup 内
--   杀 postgres 后端 13 次（PG 日志 "server process ... was terminated by
--   signal 9: Killed"；cgroup memory.events oom=110/oom_kill=16，
--   memory.peak=4295507968 ≈ 4GiB 上限，容器 RestartCount=0 所以 postmaster
--   存活、无重启痕迹）。旧守卫 OPS-OOM-KILL-WATCH 只查
--   ops.scheduled_task_run.exit_code=137（作业进程被杀），对 DB 后端被 cgroup
--   OOM kill 完全失明。
--
-- 采集：宿主 crontab 每 10 分钟经 task_runner 执行 scripts/ops/host_oom_collect.py，
--   解析 journalctl -k 的 "Memory cgroup out of memory: Killed process" 行写入本表，
--   并刷新 ops.host_oom_collect_state(id=1) 心跳。守卫 OPS-DB-OOM-KILL-WATCH
--   读两张表（此刻判定：近 24h 无 postgres 被杀 且 心跳新鲜）。
CREATE TABLE IF NOT EXISTS ops.host_oom_event (
    id          bigserial   PRIMARY KEY,
    killed_at   timestamptz NOT NULL,          -- 内核日志时间（journalctl __REALTIME_TIMESTAMP）
    pid         integer     NOT NULL,
    process     text        NOT NULL,          -- 被杀进程名（如 postgres）
    detail      text,                          -- 原始 "Memory cgroup out of memory..." 行
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (killed_at, pid, process)           -- 重叠扫描幂等去重
);

COMMENT ON TABLE ops.host_oom_event IS
    'CL-20261216-01 宿主内核 cgroup OOM kill 事件（postgres 等进程），守卫 OPS-DB-OOM-KILL-WATCH 消费';

CREATE INDEX IF NOT EXISTS idx_host_oom_event_at
    ON ops.host_oom_event (killed_at DESC);

CREATE TABLE IF NOT EXISTS ops.host_oom_collect_state (
    id           smallint    PRIMARY KEY CHECK (id = 1),
    last_run_at  timestamptz NOT NULL,
    scanned_since timestamptz,
    events_seen  integer     NOT NULL DEFAULT 0,
    detail       text
);

COMMENT ON TABLE ops.host_oom_collect_state IS
    'CL-20261216-01 host_oom_collect.py 采集心跳（守卫判鲜活，防「采集器挂了=假绿」）';

INSERT INTO ops.host_oom_collect_state (id, last_run_at, detail)
VALUES (1, now(), 'migration 114 init')
ON CONFLICT (id) DO NOTHING;

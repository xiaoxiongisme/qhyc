-- 095_task_dict_alignment_20261129.sql
-- CL-20261129-13：任务字典与真实运行态对齐（用户 2026-11-29 要求"字典要对得上"）
--
-- 背景与实证（不是猜测，逐条来自生产库/宿主实测）：
--   1) 12 条 TimescaleDB 压缩策略（job 1000-1013，schedule 12:00:00）从未登记到
--      字典，字典里只有一条笼统的 crontab 行 cron_compress_chunks；
--   2) 5 条实际由 crontab 驱动的任务被标成 executor='manual'
--      （cron_git_sync_check / cron_invariant_guard / infer_main_contract_daily /
--       daily_derived_reconcile），cron_bar_consistency_check 的 schedule 还是
--      'unknown' —— 从字典根本看不出它们在跑；
--   3) push_spool_replay 的 target 写成 'runtime/push_spool'（既不是脚本也不是
--      函数），v5x_hourly_brief / cron_sync_account_equity 的 target 为空；
--   4) cloud_local_sync 标成 apscheduler/15 3 * * *，但代码里它**只在
--      CLOUD_SYNC_ENABLED=1 的同步专用实例注册**，云端生产永不启用 → 字典
--      谎报"每天 03:15 在跑"。
--
-- 纪律：本迁移只改字典（ops.scheduled_task），**不碰任何调度行为**——
--   executor='apscheduler' 的行才会被 _reregister_schedules_from_db 用来覆盖
--   cron；把它改成 'manual' 只会让字典如实描述，不会改变实际触发。

BEGIN;

-- ---------------------------------------------------------------- 1. TSDB 策略
-- 逐条登记 12 条压缩策略 + 3 条系统保留策略（job_id 稳定，故以 meta.tsdb_job_id
-- 作为对账键；task_id 用人可读的名字）。
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location,
     enabled, owner, tags, meta)
VALUES
    ('tsdb_compress_l0_daily_bar',       'TimescaleDB 压缩策略 l0_raw.daily_bar',       '压缩日线超表历史 chunk（只读归档仍可查）', 'timescaledb_job', '12:00:00', '每 12 小时', 'l0_raw.daily_bar',       'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1000, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l2_main_continuous', 'TimescaleDB 压缩策略 l2_adj.main_continuous', '压缩主连连续合约超表历史 chunk',           'timescaledb_job', '12:00:00', '每 12 小时', 'l2_adj.main_continuous', 'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1001, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l0_hourly_bar',      'TimescaleDB 压缩策略 l0_raw.hourly_bar',      '压缩小时线超表历史 chunk',                 'timescaledb_job', '12:00:00', '每 12 小时', 'l0_raw.hourly_bar',      'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1002, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l1_bar_5m',          'TimescaleDB 压缩策略 l1_mkt.bar_5m',          '压缩 5m 派生超表历史 chunk',               'timescaledb_job', '12:00:00', '每 12 小时', 'l1_mkt.bar_5m',          'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1004, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l0_minute_bar',      'TimescaleDB 压缩策略 l0_raw.minute_bar',      '压缩分钟线超表历史 chunk（L0 唯一再生源）', 'timescaledb_job', '12:00:00', '每 12 小时', 'l0_raw.minute_bar',      'cloud', true, 'qhyc', ARRAY['tsdb','compression','l0'], '{"tsdb_job_id": 1005, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l2_bar_5m_ba',       'TimescaleDB 压缩策略 l2_adj.bar_5m_ba',       '压缩 5m 后复权超表历史 chunk',             'timescaledb_job', '12:00:00', '每 12 小时', 'l2_adj.bar_5m_ba',       'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1007, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l1_bar_15m',         'TimescaleDB 压缩策略 l1_mkt.bar_15m',         '压缩 15m 派生超表历史 chunk',              'timescaledb_job', '12:00:00', '每 12 小时', 'l1_mkt.bar_15m',         'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1008, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l1_bar_30m',         'TimescaleDB 压缩策略 l1_mkt.bar_30m',         '压缩 30m 派生超表历史 chunk',              'timescaledb_job', '12:00:00', '每 12 小时', 'l1_mkt.bar_30m',         'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1009, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l1_bar_60m',         'TimescaleDB 压缩策略 l1_mkt.bar_60m',         '压缩 60m 派生超表历史 chunk',              'timescaledb_job', '12:00:00', '每 12 小时', 'l1_mkt.bar_60m',         'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1010, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l2_bar_15m_ba',      'TimescaleDB 压缩策略 l2_adj.bar_15m_ba',      '压缩 15m 后复权超表历史 chunk',            'timescaledb_job', '12:00:00', '每 12 小时', 'l2_adj.bar_15m_ba',      'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1011, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l2_bar_30m_ba',      'TimescaleDB 压缩策略 l2_adj.bar_30m_ba',      '压缩 30m 后复权超表历史 chunk',            'timescaledb_job', '12:00:00', '每 12 小时', 'l2_adj.bar_30m_ba',      'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1012, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_compress_l2_bar_60m_ba',      'TimescaleDB 压缩策略 l2_adj.bar_60m_ba',      '压缩 60m 后复权超表历史 chunk',            'timescaledb_job', '12:00:00', '每 12 小时', 'l2_adj.bar_60m_ba',      'cloud', true, 'qhyc', ARRAY['tsdb','compression'], '{"tsdb_job_id": 1013, "proc_name": "policy_compression"}'::jsonb),
    ('tsdb_job_telemetry',               'TimescaleDB 遥测采集',                        '收集作业/压缩统计到 telemetry 表',         'timescaledb_job', '24:00:00', '每 24 小时', 'policy_telemetry', 'cloud', true, 'qhyc', ARRAY['tsdb','system'], '{"tsdb_job_id": 1, "proc_name": "policy_telemetry"}'::jsonb),
    ('tsdb_job_error_retention',         'TimescaleDB 作业错误保留策略',                '清理超过 1 个月的作业错误记录（当前停用）', 'timescaledb_job', '1 mon', '每月', 'policy_job_error_retention', 'cloud', false, 'qhyc', ARRAY['tsdb','system'], '{"tsdb_job_id": 2, "proc_name": "policy_job_error_retention"}'::jsonb),
    ('tsdb_job_stat_history_retention',  'TimescaleDB 作业统计保留策略',                '清理超过 1 个月的作业统计历史',             'timescaledb_job', '1 mon', '每月', 'policy_job_stat_history_retention', 'cloud', true, 'qhyc', ARRAY['tsdb','system'], '{"tsdb_job_id": 3, "proc_name": "policy_job_stat_history_retention"}'::jsonb)
ON CONFLICT (task_id) DO UPDATE
    SET executor = EXCLUDED.executor,
        schedule = EXCLUDED.schedule,
        target = EXCLUDED.target,
        enabled = EXCLUDED.enabled,
        meta = ops.scheduled_task.meta || EXCLUDED.meta,
        updated_at = now();

-- ---------------------------------------------------------------- 2. 失真修正
-- 2.1 实际在 crontab 里跑，却被登记成 manual/unknown 的 5 条（宿主的 crontab 逐行核对）
UPDATE ops.scheduled_task SET executor = 'crontab', schedule = '0 9 * * *',
       schedule_desc = '每日 09:00（crontab 经 task_runner 包装）',
       target = 'scripts/check_git_prod_sync.py', updated_at = now()
 WHERE task_id = 'cron_git_sync_check';

UPDATE ops.scheduled_task SET executor = 'crontab', schedule = '10 9 * * *',
       schedule_desc = '每日 09:10（crontab 经 task_runner 包装）',
       target = 'scripts/ops/guard_invariants.py --record --alert', updated_at = now()
 WHERE task_id = 'cron_invariant_guard';

UPDATE ops.scheduled_task SET executor = 'crontab',
       schedule_desc = '每日 09:30（crontab 经 task_runner 包装）',
       target = 'scripts/validate/run_bar_consistency_daily.py', updated_at = now()
 WHERE task_id = 'cron_bar_consistency_check';

UPDATE ops.scheduled_task SET executor = 'crontab',
       schedule_desc = '交易日 18:30（crontab 经 task_runner 包装）',
       target = 'scripts/ops/infer_main_contract.py --days 5 --apply', updated_at = now()
 WHERE task_id = 'infer_main_contract_daily';

UPDATE ops.scheduled_task SET executor = 'crontab',
       schedule_desc = '交易日 20:30（crontab 经 task_runner 包装）',
       target = 'scripts/ops/reconcile_daily_derived.py', updated_at = now()
 WHERE task_id = 'daily_derived_reconcile';

-- 2.2 target 缺失/写错
UPDATE ops.scheduled_task
   SET target = 'scripts/ops/push_spool_replay.py',
       schedule_desc = '每 10 分钟（:02/:12/…），把推送失败落盘的消息重放',
       meta = meta || '{"source_of_truth": "scripts/ops/push_spool_replay.py"}'::jsonb,
       updated_at = now()
 WHERE task_id = 'push_spool_replay';

UPDATE ops.scheduled_task
   SET target = 'app/scheduler.py::_v5x_hourly_brief_job',
       meta = meta || '{"source_of_truth": "app/scheduler.py::_v5x_hourly_brief_job"}'::jsonb,
       updated_at = now()
 WHERE task_id = 'v5x_hourly_brief';

UPDATE ops.scheduled_task
   SET target = 'scripts/ops/upsert_equity.py --from-account-equity',
       updated_at = now()
 WHERE task_id = 'cron_sync_account_equity';

-- 2.3 cloud_local_sync：只在 CLOUD_SYNC_ENABLED=1 的同步专用实例注册。
-- 云端生产永不启用，标成 apscheduler + 每日 cron 等于谎报"在跑"。
UPDATE ops.scheduled_task
   SET executor = 'manual',
       schedule = 'unknown',
       schedule_desc = '仅 CLOUD_SYNC_ENABLED=1 的同步专用实例按 CLOUD_SYNC_CRON_HOUR/MINUTE 注册；云端生产不启用',
       target = 'app/scheduler.py::_sync_cloud_local_job',
       meta = meta || '{"sync_only": true, "note": "CL-20261129-13：云端不注册（_build_scheduler 的 SYNC-ONLY 分支）"}'::jsonb,
       updated_at = now()
 WHERE task_id = 'cloud_local_sync';

-- 2.4 archive_nontradable：0 次运行不是故障——作业 2026-11-07 才上线，
-- 11-01 03:20 早于上线时间，首个触发点是 2026-12-01 03:20。
UPDATE ops.scheduled_task
   SET meta = meta || '{"first_fire": "2026-12-01T03:20:00+08:00", "note": "CL-20261129-13：作业 2026-11-07 上线，11-01 早于上线，故 30 天内 0 次运行属正常；2026-11 批次已手工跑过（l3_ref.nontradable_archive_log batch_key=2026-11）"}'::jsonb,
       updated_at = now()
 WHERE task_id = 'archive_nontradable';

COMMIT;

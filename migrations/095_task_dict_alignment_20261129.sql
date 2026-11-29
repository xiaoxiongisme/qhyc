-- 095_task_dict_alignment_20261129.sql
-- CL-20261129-13：任务字典与真实运行态对齐（用户 2026-11-29 要求"字典要对得上"）
--
-- 背景与实证（逐条来自生产库/宿主实测，不是猜测）：
--   1) 12 条 TimescaleDB 压缩策略（job 1000-1013，schedule 12:00:00）只登记了
--      1000/1001/1002/1004/1005/1007 六条（migration 073），**1008-1013 六条
--      （l1_mkt.bar_15m/30m/60m、l2_adj.bar_15m/30m/60m_ba）完全没登记**；
--      字典里另有一条笼统的 crontab 行 cron_compress_chunks，看起来像"压缩只有一件事"；
--   2) 5 条实际由 crontab 驱动的任务被标成 executor='manual'
--      （cron_git_sync_check / cron_invariant_guard / infer_main_contract_daily /
--       daily_derived_reconcile），cron_bar_consistency_check 的 schedule 还是
--      'unknown' —— 从字典根本看不出它们每天在跑；
--   3) push_spool_replay 的 target 写成 'runtime/push_spool'（既不是脚本也不是
--      函数），v5x_hourly_brief / cron_sync_account_equity 的 target 为空；
--   4) cloud_local_sync 标成 apscheduler/15 3 * * *，但代码里它**只在
--      CLOUD_SYNC_ENABLED=1 的同步专用实例注册**，云端生产永不启用 → 字典
--      谎报"每天 03:15 在跑"。
--
-- 纪律：本迁移只改字典（ops.scheduled_task），**不碰任何调度行为**——
--   executor='apscheduler' 的行才会被 _reregister_schedules_from_db 用来覆盖
--   cron；把它改成 'manual' 只会让字典如实描述，不会改变实际触发。
--
-- ⚠ 命名约定：TSDB 行必须叫 ``tsdb_job_<job_id>``。OPS-TASK-STATUS-SOURCE 用
--   ``regexp_replace(task_id,'^tsdb_job_','')::int`` 反查 jobs 表，换别的名字
--   会让那条断言直接 ::int 转型报错（本次实操踩过）。

BEGIN;

-- ---------------------------------------------------------------- 1. TSDB 策略
-- 只补 1008-1013 六条缺口；1000-1007 与 1/2/3 已由 073 登记，不重复插入。
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location,
     enabled, owner, tags, meta)
VALUES
    ('tsdb_job_1008', 'bar_15m 压缩策略',
     '按 12h 周期压缩 l1_mkt.bar_15m 历史 chunk（只读归档仍可查）',
     'timescaledb_job', '12:00:00', '每 12 小时', 'hypertable=bar_15m',
     'cloud', true, 'qhyc', ARRAY['tsdb', 'compression'],
     '{"status_source": "timescaledb_information.job_stats（TSDB 后台 worker，从不写 ops.scheduled_task_run）"}'::jsonb),
    ('tsdb_job_1009', 'bar_30m 压缩策略',
     '按 12h 周期压缩 l1_mkt.bar_30m 历史 chunk（只读归档仍可查）',
     'timescaledb_job', '12:00:00', '每 12 小时', 'hypertable=bar_30m',
     'cloud', true, 'qhyc', ARRAY['tsdb', 'compression'],
     '{"status_source": "timescaledb_information.job_stats（TSDB 后台 worker，从不写 ops.scheduled_task_run）"}'::jsonb),
    ('tsdb_job_1010', 'bar_60m 压缩策略',
     '按 12h 周期压缩 l1_mkt.bar_60m 历史 chunk（只读归档仍可查）',
     'timescaledb_job', '12:00:00', '每 12 小时', 'hypertable=bar_60m',
     'cloud', true, 'qhyc', ARRAY['tsdb', 'compression'],
     '{"status_source": "timescaledb_information.job_stats（TSDB 后台 worker，从不写 ops.scheduled_task_run）"}'::jsonb),
    ('tsdb_job_1011', 'bar_15m_ba 压缩策略',
     '按 12h 周期压缩 l2_adj.bar_15m_ba 历史 chunk（只读归档仍可查）',
     'timescaledb_job', '12:00:00', '每 12 小时', 'hypertable=bar_15m_ba',
     'cloud', true, 'qhyc', ARRAY['tsdb', 'compression'],
     '{"status_source": "timescaledb_information.job_stats（TSDB 后台 worker，从不写 ops.scheduled_task_run）"}'::jsonb),
    ('tsdb_job_1012', 'bar_30m_ba 压缩策略',
     '按 12h 周期压缩 l2_adj.bar_30m_ba 历史 chunk（只读归档仍可查）',
     'timescaledb_job', '12:00:00', '每 12 小时', 'hypertable=bar_30m_ba',
     'cloud', true, 'qhyc', ARRAY['tsdb', 'compression'],
     '{"status_source": "timescaledb_information.job_stats（TSDB 后台 worker，从不写 ops.scheduled_task_run）"}'::jsonb),
    ('tsdb_job_1013', 'bar_60m_ba 压缩策略',
     '按 12h 周期压缩 l2_adj.bar_60m_ba 历史 chunk（只读归档仍可查）',
     'timescaledb_job', '12:00:00', '每 12 小时', 'hypertable=bar_60m_ba',
     'cloud', true, 'qhyc', ARRAY['tsdb', 'compression'],
     '{"status_source": "timescaledb_information.job_stats（TSDB 后台 worker，从不写 ops.scheduled_task_run）"}'::jsonb)
ON CONFLICT (task_id) DO NOTHING;

-- ---------------------------------------------------------------- 2. 失真修正
-- 2.1 实际在 crontab 里跑，却被登记成 manual/unknown 的 5 条（宿主 crontab 逐行核对）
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

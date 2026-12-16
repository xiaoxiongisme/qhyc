-- CL-20261216-12：主连(continuous)分钟缺口自愈作业 continuous_gap_backfill
--
-- 背景：主连 1min 由 akshare 新浪单源采集（MinuteCollector），单品种接口失败/
--   空返回只记 warning 即跳过该分钟，无重试/对拍补漏。按 (品种,分钟) 对拍
--   contract 有而 continuous 无的缺口，30 天内几乎每日发生（12-04 达 31 品种·分钟），
--   集中在交易时段边界；传导到 L1 bar_* 该桶 OHLC 不全。
--
-- 方案：APScheduler 作业 continuous_gap_backfill（app/scheduler.py::
--   _continuous_gap_backfill_job，每 5 分钟 :03/:08/.../:58，错开 minute_and_bars
--   的 :00/:05 与 roll_segment 的 :02/:07），持采集 advisory 锁，单条 SQL 从
--   contract 层「该分钟成交量最大的合约」派生补齐 continuous 缺口；无缺口零写入。
--   L1 由下一轮合成的 overlap=1 天窗口自动重算吸收。
--   总闸沿用 ops.scheduled_task.enabled（sp_enabled）。
BEGIN;

INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location,
     enabled, expected_gap_days, owner, tags, meta)
VALUES
    ('continuous_gap_backfill',
     '主连分钟缺口自愈',
     'CL-20261216-12：每 5 分钟从 contract 层主力合约（该分钟成交量最大）派生补齐 '
     || 'continuous(主连) 分钟缺口；akshare 单源采集单品种失败即跳过该分钟，'
     || '造成 L1 bar_* 桶 OHLC 不全。持采集 advisory 锁，无缺口零写入。',
     'apscheduler',
     '3,8,13,18,23,28,33,38,43,48,53,58 * * * *',
     '每 5 分钟（相位 :03/:08/.../:58，错开 minute_and_bars :00/:05 与 roll_segment :02/:07）；无缺口零写入',
     'app/scheduler.py::_continuous_gap_backfill_job',
     'cloud-container',
     TRUE,
     3,
     'qhyc',
     ARRAY['l0', 'continuous', 'minute', 'gap', 'backfill'],
     '{"src": "backfill_continuous_from_main", "lock": "minute_pipeline", "window": "1 day"}'::jsonb
    )
ON CONFLICT (task_id) DO UPDATE SET
    name = EXCLUDED.name,
    purpose = EXCLUDED.purpose,
    executor = EXCLUDED.executor,
    schedule = EXCLUDED.schedule,
    schedule_desc = EXCLUDED.schedule_desc,
    target = EXCLUDED.target,
    location = EXCLUDED.location,
    enabled = EXCLUDED.enabled,
    expected_gap_days = EXCLUDED.expected_gap_days,
    tags = EXCLUDED.tags,
    meta = EXCLUDED.meta,
    updated_at = now();

COMMIT;

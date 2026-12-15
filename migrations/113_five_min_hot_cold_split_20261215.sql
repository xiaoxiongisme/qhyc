-- CL-20261215-10：合约分钟抓取热/冷分层（热 */5 主力+离场计划，冷窗口全市场+指数层）
--
-- 背景：cron_fetch_1min 每 15 分钟抓全市场 629 合约 70-150s，与 5m 扫描/合成同在
--   */5 整点同秒触发；minute_and_bars 一轮 60-80s（串行采集 53 品种 ≈37s +
--   extend_index_8888 ≈33s + 合成 ≈8s），扫描读上一桶/在途桶，实测 14 次整池空扫
--   （67-72/76 品种 IN_PROGRESS 或 NO_MINUTE）。用户拍板冷热分层：
--     热：*/5 只采 S2∪默认池当前主力 + 开放离场计划 real_symbol（约 50 合约），
--         5m 闭合桶边界后 4s 采，供离场取价/执行；minute_and_bars 6 并发采集 +
--         目标分钟短重试 + 合成（不再内联 extend_index_8888）。
--     冷：休盘窗口 02:30-08:50 / 12:00-13:00 / 16:00-20:00 跑全市场合约抓取 +
--         extend_index_8888 + L1 增量合成（index 层）。cron 仍 */15 触发，
--         脚本内 is_cold_layer_window 门控（窗口外直接退出，不碰网络/DB）。
-- 频率单一真相是 ops.scheduled_task.schedule，且宿主 crontab 行经 task_runner
--   镜像比对（OPS-SCHEDULE-SOURCE-ALIGNED）。本迁移必须与宿主 crontab 同步：
--     */5  ... --task-id cron_fetch_contract_hot --shell-cmd '... fetch_contract_1min.py --hot --workers 6'
--     */15 ... --task-id cron_fetch_1min --shell-cmd '... fetch_contract_1min.py --cold-only --with-index --workers 8'
BEGIN;

INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location,
     enabled, expected_gap_days, owner, tags, meta)
VALUES
    ('cron_fetch_contract_hot',
     '1 分钟行情热路径采集（主力+离场计划合约，每 5 分钟）',
     'CL-20261215-10。每 5 分钟（仅 5m 闭合桶时点、边界后 4s）只采 S2∪默认池当前主力真实合约'
     || ' + 开放离场计划 real_symbol（约 50 个），写 l0_raw.minute_bar layer=contract；'
     || '供 5m 离场取价（5/5 完整桶）与执行层反解，热路径不被全市场抓取阻塞',
     'crontab',
     '*/5 * * * *',
     '每 5 分钟（脚本内 is_bucket_close_boundary 门控，仅闭合桶时点实际采集）',
     'docker exec qhyc-api python scripts/fetch_contract_1min.py --hot --workers 6',
     'cloud-host',
     TRUE,
     1,
     'qhyc',
     ARRAY['l0', 'minute', 'hot', 'contract', '5m'],
     '{"mode": "hot", "source_of_truth": "scripts/fetch_contract_1min.py", "clock": "*/5 boundary + 4s"}'::jsonb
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

UPDATE ops.scheduled_task
SET name = '1 分钟行情冷层采集（全市场合约+指数层扩展，仅休盘窗口）',
    purpose = 'CL-20261215-10。全市场活跃合约 1 分钟抓取 + extend_index_8888 指数层扩展 + L1 增量合成；'
       || '仅在冷层窗口 02:30-08:50 / 12:00-13:00 / 16:00-20:00 实际执行（脚本内门控，窗口外直接退出）',
    schedule = '*/15 * * * *',
    schedule_desc = '每 15 分钟触发；仅冷层窗口（02:30-08:50 / 12:00-13:00 / 16:00-20:00）实际执行',
    target = 'docker exec qhyc-api python scripts/fetch_contract_1min.py --cold-only --with-index --workers 8',
    meta = jsonb_set(coalesce(meta, '{}'::jsonb), '{mode}', '"cold"'::jsonb),
    updated_at = now()
WHERE task_id = 'cron_fetch_1min';

COMMIT;

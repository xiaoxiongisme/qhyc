-- CL-20261216-09（P0-2）：sp_build_l2_roll_segment 挂周期作业 roll_segment_build
--
-- 背景（2026-12-16 全面核查）：
--   l2_adj.roll_segment 全表停在 2026-11-04 22:00，查无任何周期作业调用
--   sp_build_l2_roll_segment（字典行 executor=stored_proc / schedule=按需）。
--   11-05~12-16 白名单 38 品种已检出 26 次换月事件全部不落段 → l2_adj.bar_*_ba
--   跨换月沿用旧 cum_offset，后复权价不连续（回测/指标/信号取价全部受影响）。
--
-- 方案：
--   新增 APScheduler 作业 roll_segment_build（app/scheduler.py::_roll_segment_build_job，
--   每 5 分钟 :02/:07/.../:57），先做与存储过程同式的 15m 双门轻量预检
--   （|cc|>amp 且 idx_delta<0.4|cc|，只看 min15 roll_segment 末段起点之后的新桶）：
--   无候选时 <0.2s 零写入；命中时对候选品种四频 CALL public.sp_build_l2_roll_segment
--   并级联 CALL l2_adj.sp_build_l2_back_adjusted(f, sym, true) 重算该品种 BA
--   （不等 02:55/11:55/15:55 的整批 back_adjusted_rebuild；该作业之后凭签名
--   一致回到廉价增量）。
--   相位错开 minute_and_bars（*/5 的 :00/:05），等新闭合 15m 桶与 8888 指数层落盘。
--   星期位为 *，避免 CronTrigger.from_crontab 的星期语义陷阱（OPS-WEEKLY-DOW）。
--   不新增 cfg_feature_switch 开关；总闸沿用 ops.scheduled_task.enabled（sp_enabled）。
BEGIN;

INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target, location,
     enabled, expected_gap_days, owner, tags, meta)
VALUES
    ('roll_segment_build',
     'L2 换月段增量构建 + BA 级联',
     'CL-20261216-09（P0-2）：每 5 分钟双门预检换月事件（与 sp_build_l2_roll_segment 同式）；'
     || '命中时对候选品种四频 CALL public.sp_build_l2_roll_segment 追加段，并 CALL '
     || 'l2_adj.sp_build_l2_back_adjusted(f,sym,true) 级联重算 BA。此前该存储过程无任何周期作业，'
     || 'roll_segment 停在 2026-11-04。',
     'apscheduler',
     '2,7,12,17,22,27,32,37,42,47,52,57 * * * *',
     '每 5 分钟（相位 :02/:07/.../:57，错开 minute_and_bars 的 :00/:05）；无候选时零写入',
     'app/scheduler.py::_roll_segment_build_job',
     'cloud-container',
     TRUE,
     3,
     'qhyc',
     ARRAY['l2', 'roll', 'ba', 'roll_segment'],
     '{"precheck": "l1_mkt.bar_15m double gate; min15 roll_segment watermark", "cascade_ba": true}'::jsonb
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
   SET schedule = '随调用方',
       schedule_desc = 'roll_segment_build 作业（*/5 预检命中）按品种四频调用；冷层窗口 02:45-08:50/12:00-13:00/16:00-20:00 后 index 层就绪才会命中',
       enabled = TRUE,
       updated_at = now()
 WHERE task_id = 'sp_build_l2_roll_segment';

COMMIT;

-- CL-20261129-09 · 5m 离场作业轮询 30min → 5min（与回测 5m bar 决策粒度对齐）
-- 背景：离场作业原在 :05/:35 触发，而分钟采集 minute_and_bars 在 :07/:37 落库
--   （akshare 1min → bar_5m 视图刷新粒度 30min）。作业恒早于当轮采集触发，
--   于是每一轮都在消费**上一批**数据，止损/吊灯的实际决策延迟≈30 分钟；
--   回测里同一信号是按每根 5m bar 收盘判定离场。改 */5 后，新落库的 bar
--   在 ≤5 分钟内被消费（数据刷新粒度仍由采集节奏决定，属另一议题）。
-- 频率单一真相是 ops.scheduled_task.schedule（scheduler_resync 每 30min 用
--   字典覆盖代码 CronTrigger），故必须与 app/scheduler.py 同 commit 改：
--     代码 CronTrigger(minute="5,35") → minute="*/5"
-- 顺带修正两处漂移：
--   1) meta.switch_key 仍写 087 的旧名 five_min_exit_scan_enabled，实际开关
--      已被 088 改名为 five_min_exit_sim_enabled（代码 _switch_on 用新名）；
--   2) 开关描述里"每 :05/:35"随频率一起更新。
BEGIN;

UPDATE ops.scheduled_task
SET schedule = '*/5 * * * *',
    name = '5m 模拟盘离场扫描（sim，每 5 分钟）',
    purpose = '每 5 分钟轮询 five_min_exit_plan 的 OPEN 计划，按 5M-EXIT-CALIBER '
       || '(fixed/evx) 决策后经 /execution/sim/orders 下 CLOSE 单；'
       || '独立开关 five_min_exit_sim_enabled 控制，默认关闭；强制 broker=sim',
    schedule_desc = '每 5 分钟（与回测 5m bar 决策粒度对齐；数据刷新粒度由采集决定）',
    meta = jsonb_set(
        jsonb_set(meta, '{switch_key}', '"five_min_exit_sim_enabled"'::jsonb),
        '{poll_minutes}', '5'::jsonb),
    updated_at = now()
WHERE task_id = 'five_min_exit_scan';

UPDATE l3_ref.cfg_feature_switch
SET description = 'CL-20261124-06 / CL-20261129-09。false=离场作业整轮跳过（默认，现状逐位不变）；'
       || 'true=每 5 分钟轮询 five_min_exit_plan 的 OPEN 计划，按 5M-EXIT-CALIBER '
       || '决策后经 /execution/sim/orders 下 CLOSE 单。'
       || '强制 broker=sim；实盘开关 five_min_pool_position_enabled 保持 off。'
       || '命名沿用 084 错位模式（映射 five_min_exit_sim 无对应 task），'
       || '由本开关单独控制执行，task five_min_exit_scan 常驻注册。',
    updated_at = now()
WHERE switch_key = 'five_min_exit_sim_enabled';

COMMIT;

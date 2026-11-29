-- CL-20261129-16 · 5m S2 推送四段 + 数据/决策节奏统一到 5 分钟
--
-- 一、为什么要动频率（不是"优化"，是口径不一致）
--   bar_5m 落在 l1_mkt（实体表），由 minute_and_bars 从 minute_bar 合成，
--   **它的刷新粒度就是该作业的频率**。原 cron 7,37 = 每 30 分钟一轮，于是：
--     · 离场作业（CL-20261129-09 已改 */5）每 5 分钟读的仍是同一批 bar，
--       真正"止损被打穿 30 分钟才发现"的根因在数据侧，不在作业频率；
--     · S2 扫描 5,35（30 分钟）时，某根 bar 的信号要等 25 分钟才被扫到，
--       入场价取"那一轮最新 bar 的收盘"，与回测 next_open 最多差 25 分钟。
--   实测单轮成本：采集 15s + 合成 10s ≈ 25s；指数层 subprocess ≈110s（日级需求）。
--   故：管线改 */5，指数层在代码里只在 minute%30==0 的两轮补（维持原 30 分钟频率），
--   单轮 25s 远小于 300s 间隔。
--
-- 二、推送时点（08:45 / 盘中每 5 分钟 / 成交即推 / 14:45）
--   08:45 与 14:45 两个固定时点需要独立的作业字典行；盘中的接近预警与
--   成交/离场回执是扫描/离场作业的尾部动作，不单独立行（同一进程内顺序执行，
--   另立作业会重复取数且可能并发抢会话）。
--
-- 三、两个新开关
--   five_min_s2_push_enabled  总开关（四段全静默/全开）
--   five_min_s2_near_enabled  仅"接近预警"（噪音最大的一段，可单独关）
--   默认均为 true：本次是**只读推送**，零资金风险，且用户要求按建议时点落地。
--   交易侧开关（five_min_s2_sim_enabled / five_min_exit_sim_enabled）逐位不变。
BEGIN;

-- ① 总开关：四段推送
INSERT INTO l3_ref.cfg_feature_switch
    (switch_key, switch_name, switch_group, enabled, description)
VALUES
    ('five_min_s2_push_enabled', '5m S2 推送总开关（四段：盘前/接近/成交/收盘前）',
     'strategy', true,
     'CL-20261129-16。false=四段推送全静默（交易与落库完全不受影响）；'
     || 'true=08:45 盘前清单 + 盘中距触发线≤0.5ATR 接近预警 + 开平仓回执 + '
     || '14:45 收盘前小结。去重用 ops.notify_dedup（kind+日期/信号键），'
     || '跨调度器重启有效，送达成功后才占位。推送是旁路，失败只记日志。')
ON CONFLICT (switch_key) DO UPDATE
SET switch_name = EXCLUDED.switch_name,
    switch_group = EXCLUDED.switch_group,
    -- 重复执行不覆盖用户手动改过的开关状态（只补元数据）
    enabled = l3_ref.cfg_feature_switch.enabled,
    description = EXCLUDED.description,
    updated_at = now();

-- ② 接近预警单独开关（噪音最大的一段）
INSERT INTO l3_ref.cfg_feature_switch
    (switch_key, switch_name, switch_group, enabled, description)
VALUES
    ('five_min_s2_near_enabled', '5m S2 接近预警（距触发线≤0.5ATR，可单独关）',
     'strategy', true,
     'CL-20261129-16。仅在 five_min_s2_push_enabled=true 时生效。'
     || '条件：日线门开 + 5m 曲线同向 + 距 EMA21 ≤0.5ATR + 该品种无在场计划。'
     || '限流：同品种每日至多 1 条、单轮至多 3 条、全池每日至多 8 条。'
     || '只是预警不是指令——成立条件是 5m 收盘上穿 EMA21 且 hist/ATR>0.10。')
ON CONFLICT (switch_key) DO UPDATE
SET switch_name = EXCLUDED.switch_name,
    switch_group = EXCLUDED.switch_group,
    -- 重复执行不覆盖用户手动改过的开关状态（只补元数据）
    enabled = l3_ref.cfg_feature_switch.enabled,
    description = EXCLUDED.description,
    updated_at = now();

-- ③ 分钟管线 30 分钟 → 5 分钟（频率单一真相；代码 CronTrigger 同 commit 改）
UPDATE ops.scheduled_task
SET schedule = '*/5 * * * *',
    schedule_desc = '每 5 分钟（bar_5m 刷新粒度 = 本作业频率；指数层每 30 分钟补一次）',
    purpose = purpose || ' CL-20261129-16：由 30 分钟改 5 分钟，使 bar_5m 的刷新粒度'
       || '与 5m 决策/离场作业（均 */5）对齐；指数层 _extend_index_8888 改由代码'
       || '在 minute%30==0 的两轮触发，维持原 30 分钟频率。',
    updated_at = now()
WHERE task_id = 'minute_and_bars';

-- ④ S2 扫描 30 分钟 → 5 分钟（入场价与回测 next_open 对齐）
UPDATE ops.scheduled_task
SET schedule = '*/5 * * * *',
    schedule_desc = '每 5 分钟（信号在下一轮即被消费；白盘 9-15 由信号层门控）',
    purpose = replace(
        purpose, '每 :05/:35 扫白名单 38 品种',
        '每 5 分钟扫白名单 38 品种（CL-20261129-16：由 :05/:35 改 */5，'
        || '使入场价贴近回测 next_open 口径）'),
    meta = jsonb_set(meta, '{poll_minutes}', '5'::jsonb),
    updated_at = now()
WHERE task_id = 'five_min_s2_scan';

-- ⑤ 08:45 盘前清单
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target,
     location, enabled, expected_gap_days, owner, tags, meta)
VALUES
    ('five_min_s2_brief',
     '5m S2 盘前清单推送（08:45 mon-fri）',
     '工作日 08:45 按最后一根已收盘 5m bar 计算 38 品种的日线门/曲线配合/'
     || '距触发线(EMA21)多少 ATR/预估止损/手数，推一条 markdown 清单；'
     || '盘前只给条件句不给固定点位（EMA21 日内漂移中位 3.2ATR）。'
     || '总开关 five_min_s2_push_enabled，去重 ops.notify_dedup(kind=five_min_s2_premarket)',
     'apscheduler', '45 8 * * 0-4', '工作日 08:45（开盘前 15 分钟）',
     'app.scheduler:_five_min_s2_brief_job', 'cloud', true, 3, 'qhyc',
     ARRAY['5m', 'strategy', 's2', 'push'],
     '{"switch_key": "five_min_s2_push_enabled", "push_kind": "five_min_s2_premarket",'
     ' "dedup": "ops.notify_dedup by trade date",'
     ' "source_of_truth": "app/scheduler.py::_five_min_s2_brief_job",'
     ' "broker_requirement": "none(read-only)"}'::jsonb)
ON CONFLICT (task_id) DO UPDATE
SET name = EXCLUDED.name, purpose = EXCLUDED.purpose,
    schedule = EXCLUDED.schedule, schedule_desc = EXCLUDED.schedule_desc,
    target = EXCLUDED.target, enabled = EXCLUDED.enabled,
    expected_gap_days = EXCLUDED.expected_gap_days, tags = EXCLUDED.tags,
    meta = EXCLUDED.meta, updated_at = now();

-- ⑥ 14:45 收盘前小结
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc, target,
     location, enabled, expected_gap_days, owner, tags, meta)
VALUES
    ('five_min_s2_eod',
     '5m S2 收盘前小结推送（14:45 mon-fri）',
     '工作日 14:45 汇总 5m-s2-sim 池：在场笔数与浮动、今日开/平成交数、'
     || '未成交挂单数，推一条 markdown。最后一根可入场 bar 为 14:50'
     || '（15:00 那根已被时段门排除），14:45 是收盘前唯一确认窗口。'
     || '刻意不做自动撤单（S2 无跨 bar 挂单，无可撤对象）。'
     || '总开关 five_min_s2_push_enabled，去重 ops.notify_dedup(kind=five_min_s2_eod)',
     'apscheduler', '45 14 * * 0-4', '工作日 14:45（收盘前 15 分钟）',
     'app.scheduler:_five_min_s2_eod_job', 'cloud', true, 3, 'qhyc',
     ARRAY['5m', 'strategy', 's2', 'push'],
     '{"switch_key": "five_min_s2_push_enabled", "push_kind": "five_min_s2_eod",'
     ' "dedup": "ops.notify_dedup by trade date",'
     ' "source_of_truth": "app/scheduler.py::_five_min_s2_eod_job",'
     ' "pool_id": "5m-s2-sim", "broker_requirement": "none(read-only)"}'::jsonb)
ON CONFLICT (task_id) DO UPDATE
SET name = EXCLUDED.name, purpose = EXCLUDED.purpose,
    schedule = EXCLUDED.schedule, schedule_desc = EXCLUDED.schedule_desc,
    target = EXCLUDED.target, enabled = EXCLUDED.enabled,
    expected_gap_days = EXCLUDED.expected_gap_days, tags = EXCLUDED.tags,
    meta = EXCLUDED.meta, updated_at = now();

COMMIT;

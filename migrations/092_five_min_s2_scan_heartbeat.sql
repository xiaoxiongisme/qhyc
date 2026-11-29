-- CL-20261129-03 · five_min_s2_scan 任务字典口径对齐 + 心跳补齐
-- 背景：CL-20261129-02 把 S2 口径改成最终策略（W_TREND+EVX+38 品种，
--   白盘 9-15），但 ops.scheduled_task 里 five_min_s2_scan 的 meta/描述
--   仍是旧口径（EB 夜盘动能 / symbols=["EB888"] / schedule_desc 夜间门控）。
-- 两处修复：
--   1) expected_gap_days=NULL → 3：CL-20261128-02 建任务时漏设（白盘两作业均为 3）。
--      开关 off 期间流水未累积到阈值，守卫 OPS-TASK-STATUS-SOURCE 未暴露；
--      开关打开后 24h success 达 35 次，触发"高频流水作业被置 NULL"阻断。
--   2) meta.symbols 改 38 品种 + cfg/exit_mode 标注 EVX，名称/用途/节奏描述对齐白盘。
UPDATE ops.scheduled_task
SET expected_gap_days = 3,
    name = '5m S2 模拟盘扫描（sim，最终策略 W_TREND+EVX+38品种）',
    purpose = '复用 runner.scan_once 每 :05/:35 扫白名单 38 品种，传 cfg=S2_PRESET'
       || '(trend_pullback+EVX吊灯保本)/symbols=S2_SYMBOLS，意图经反解后由 '
       || '/execution/sim/orders 落 SIM 单；独立开关 five_min_s2_sim_enabled，默认关闭',
    schedule_desc = '每整点后 :05/:35（与白盘扫描同节奏，白盘 9-15 由信号层门控）',
    meta = jsonb_set(jsonb_set(
        meta, '{symbols}',
        '["A888","AO888","AP888","BR888","BU888","C888","CF888","EB888","EG888",'
        '"FG888","FU888","HC888","I888","JD888","JM888","L888","M888","MA888",'
        '"OI888","P888","PF888","PK888","PP888","PX888","RB888","RM888","SA888",'
        '"SF888","SH888","SI888","SM888","SP888","SR888","SS888","TA888","UR888",'
        '"V888","Y888"]'::jsonb),
        '{exit_mode}', '"evx"'::jsonb),
    updated_at = now()
WHERE task_id = 'five_min_s2_scan';

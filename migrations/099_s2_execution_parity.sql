-- CL-20261205-04 / CL-20261205-05 · S2 执行链与回测口径对齐
--
-- 1) EVX 没有固定止盈：build_exit_plan 明确写 tp_px=NULL，旧 schema 的
--    NOT NULL 使所有合法 EVX 计划落库失败。改为 nullable，并用 CHECK 钉住：
--      fixed -> tp_px 必须非空；evx -> tp_px 必须为空。
-- 2) S2 模拟盘采用 MARKET + 1 tick 不利滑点，贴近回测 next_open + slip_ticks=1。
--    这两个字段只供 sim broker 消费，真实网关忽略；落库以保证假设可审计。
--
-- 幂等：ALTER / DROP CONSTRAINT IF EXISTS / ADD COLUMN IF NOT EXISTS 可重复执行。
-- 回退：删除 sim_* 两列并恢复 tp_px NOT NULL（仅在没有 EVX 计划时可行）。

BEGIN;

ALTER TABLE public.five_min_exit_plan
    ALTER COLUMN tp_px DROP NOT NULL;

ALTER TABLE public.five_min_exit_plan
    DROP CONSTRAINT IF EXISTS five_min_exit_plan_tp_mode_chk;

ALTER TABLE public.five_min_exit_plan
    ADD CONSTRAINT five_min_exit_plan_tp_mode_chk
    CHECK (
        (exit_mode = 'evx' AND tp_px IS NULL)
        OR
        (exit_mode = 'fixed' AND tp_px IS NOT NULL)
    );

ALTER TABLE public.execution_order
    ADD COLUMN IF NOT EXISTS sim_slip_ticks numeric,
    ADD COLUMN IF NOT EXISTS sim_tick_size numeric;

COMMENT ON COLUMN public.five_min_exit_plan.tp_px IS
    'fixed 模式为 1.5R 止盈；EVX 模式无止盈，必须为 NULL（CL-20261205-04）';
COMMENT ON COLUMN public.execution_order.sim_slip_ticks IS
    '仅 sim broker：MARKET 单不利滑点 tick 数；真实网关忽略（CL-20261205-05）';
COMMENT ON COLUMN public.execution_order.sim_tick_size IS
    '仅 sim broker：计算 sim_slip_ticks 使用的合约 tick；真实网关忽略（CL-20261205-05）';

COMMIT;

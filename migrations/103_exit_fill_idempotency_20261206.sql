-- CL-20261206-03 · 离场累计成交幂等：部分成交保持 EXIT_PENDING，重复回报不重复扣减 lots_open。
-- 只扩展计划字段，不改历史订单与成交。
BEGIN;

ALTER TABLE public.five_min_exit_plan
    ADD COLUMN IF NOT EXISTS close_order_filled_lots integer NOT NULL DEFAULT 0;

ALTER TABLE public.five_min_exit_plan
    DROP CONSTRAINT IF EXISTS five_min_exit_plan_close_fill_nonnegative;
ALTER TABLE public.five_min_exit_plan ADD CONSTRAINT five_min_exit_plan_close_fill_nonnegative
    CHECK (close_order_filled_lots >= 0);

COMMENT ON COLUMN public.five_min_exit_plan.close_order_filled_lots IS
    'CL-20261206-03: 当前 close_order_id 已计入计划的累计成交手数；新 attempt 置0，防重复回报重复扣减';

COMMIT;

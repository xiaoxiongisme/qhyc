-- CL-20261206-03 · S2 执行闭环：240 根 TIME、同品种敞口、离场成交状态机。
-- 存量计划默认兼容；本迁移只扩展字段/约束，不改历史订单与成交。
BEGIN;

ALTER TABLE public.five_min_exit_plan
    ADD COLUMN IF NOT EXISTS max_bars integer,
    ADD COLUMN IF NOT EXISTS entry_bar_ts timestamptz,
    ADD COLUMN IF NOT EXISTS last_eval_bar_ts timestamptz,
    ADD COLUMN IF NOT EXISTS bars_held integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS lots_open integer,
    ADD COLUMN IF NOT EXISTS exit_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS exit_filled_lots integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS exit_avg_px numeric,
    ADD COLUMN IF NOT EXISTS last_exit_state text;

UPDATE public.five_min_exit_plan SET lots_open = lots WHERE lots_open IS NULL;

ALTER TABLE public.five_min_exit_plan
    ALTER COLUMN lots_open SET NOT NULL,
    ALTER COLUMN lots_open SET DEFAULT 1;

ALTER TABLE public.five_min_exit_plan
    DROP CONSTRAINT IF EXISTS five_min_exit_plan_status_check;
ALTER TABLE public.five_min_exit_plan ADD CONSTRAINT five_min_exit_plan_status_check
    CHECK (status IN ('OPEN','EXIT_PENDING','CLOSED','CANCELED'));
ALTER TABLE public.five_min_exit_plan ADD CONSTRAINT five_min_exit_plan_bars_nonnegative
    CHECK (bars_held >= 0 AND exit_attempts >= 0 AND exit_filled_lots >= 0);
ALTER TABLE public.five_min_exit_plan ADD CONSTRAINT five_min_exit_plan_lots_open_positive
    CHECK (lots_open >= 0 AND (status IN ('CLOSED','CANCELED') OR lots_open > 0));

ALTER TABLE public.five_min_exit_action
    DROP CONSTRAINT IF EXISTS five_min_exit_action_kind_check;
ALTER TABLE public.five_min_exit_action ADD CONSTRAINT five_min_exit_action_kind_check
    CHECK (kind IN ('HARD_STOP','TP','TRAIL','TIME'));

DROP INDEX IF EXISTS ix_five_min_exit_plan_open;
CREATE INDEX ix_five_min_exit_plan_active
    ON public.five_min_exit_plan (status) WHERE status IN ('OPEN','EXIT_PENDING');

COMMENT ON COLUMN public.five_min_exit_plan.max_bars IS
    'CL-20261206-03: S2 EVX 最多持有完整5m桶数；NULL=fixed/未启用TIME';
COMMENT ON COLUMN public.five_min_exit_plan.entry_bar_ts IS
    'CL-20261206-03: 开仓成交所在完整5m桶，TIME只统计其后的完整桶';
COMMENT ON COLUMN public.five_min_exit_plan.lots_open IS
    'CL-20261206-03: 尚未成交平仓的剩余手数；累计成交覆盖它才关计划';
COMMENT ON COLUMN public.five_min_exit_plan.exit_filled_lots IS
    'CL-20261206-03: 历次CLOSE订单累计已成交手数（订单内累计快照之和）';

COMMIT;

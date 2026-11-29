-- CL-20261129-02 · S2 口径改成最终策略（W_TREND + EVX 吊灯保本离场 + 38 品种）
-- five_min_exit_plan 增加 EVX 离场所需字段。全部 nullable / 默认值，
-- 存量 fixed 计划逐字不变（exit_mode='fixed' 为默认）。
ALTER TABLE public.five_min_exit_plan
    ADD COLUMN IF NOT EXISTS exit_mode text NOT NULL DEFAULT 'fixed',
    ADD COLUMN IF NOT EXISTS trail_atr numeric,
    ADD COLUMN IF NOT EXISTS be_atr numeric,
    ADD COLUMN IF NOT EXISTS atr numeric,
    ADD COLUMN IF NOT EXISTS peak_px numeric,
    ADD COLUMN IF NOT EXISTS be_done boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS cur_stop numeric;

COMMENT ON COLUMN public.five_min_exit_plan.exit_mode IS
    'CL-20261129-02: fixed=固定止盈1.5R(白盘两族); evx=吊灯+保本无固定止盈(S2/最终策略)';
COMMENT ON COLUMN public.five_min_exit_plan.cur_stop IS
    'CL-20261129-02: EVX 盘中按峰值/保本动态更新的当前止损价';

-- EVX 吊灯离场需要 TRAIL 作为合法 action kind（原仅 HARD_STOP/TP）
ALTER TABLE public.five_min_exit_action DROP CONSTRAINT IF EXISTS five_min_exit_action_kind_check;
ALTER TABLE public.five_min_exit_action ADD CONSTRAINT five_min_exit_action_kind_check
    CHECK (kind = ANY (ARRAY['HARD_STOP', 'TP', 'TRAIL']));
-- close_kind 原无约束，EVX 吊灯关计划写 'TRAIL'，无需改

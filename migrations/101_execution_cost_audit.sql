-- CL-20261205-07：成交费用与订单成交汇总闭环。
-- 既有 execution_order.filled_lots/avg_fill_price 已存在但从未随 fill 更新；
-- execution_fill.fee 可空且无法区分真实费用与仿真估算。本迁移只补审计字段，
-- 不臆造历史真实费用：旧成交统一标记 unknown，费用保持 NULL。
BEGIN;

ALTER TABLE public.execution_fill
    ADD COLUMN IF NOT EXISTS fee_source TEXT NOT NULL DEFAULT 'unknown';

ALTER TABLE public.execution_fill
    DROP CONSTRAINT IF EXISTS execution_fill_fee_source_chk;
ALTER TABLE public.execution_fill
    ADD CONSTRAINT execution_fill_fee_source_chk
    CHECK (fee_source IN ('actual', 'estimated', 'unknown'));
ALTER TABLE public.execution_fill
    DROP CONSTRAINT IF EXISTS execution_fill_fee_nonnegative_chk;
ALTER TABLE public.execution_fill
    ADD CONSTRAINT execution_fill_fee_nonnegative_chk CHECK (fee IS NULL OR fee >= 0);

ALTER TABLE public.execution_order
    ADD COLUMN IF NOT EXISTS fee NUMERIC,
    ADD COLUMN IF NOT EXISTS fee_source TEXT NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS sim_fee_per_side NUMERIC;

ALTER TABLE public.execution_order
    DROP CONSTRAINT IF EXISTS execution_order_fee_source_chk;
ALTER TABLE public.execution_order
    ADD CONSTRAINT execution_order_fee_source_chk
    CHECK (fee_source IN ('actual', 'estimated', 'unknown'));
ALTER TABLE public.execution_order
    DROP CONSTRAINT IF EXISTS execution_order_fee_nonnegative_chk;
ALTER TABLE public.execution_order
    ADD CONSTRAINT execution_order_fee_nonnegative_chk CHECK (fee IS NULL OR fee >= 0);
ALTER TABLE public.execution_order
    DROP CONSTRAINT IF EXISTS execution_order_sim_fee_nonnegative_chk;
ALTER TABLE public.execution_order
    ADD CONSTRAINT execution_order_sim_fee_nonnegative_chk
    CHECK (sim_fee_per_side IS NULL OR sim_fee_per_side >= 0);

UPDATE public.execution_fill SET fee_source = 'unknown' WHERE fee_source IS NULL;
UPDATE public.execution_order SET fee_source = 'unknown' WHERE fee_source IS NULL;

-- 用每个订单最新累计成交快照回填既有汇总列；fee 仍保持 NULL/unknown。
UPDATE public.execution_order o
SET filled_lots = f.fill_lots,
    avg_fill_price = f.fill_price,
    fee = f.fee,
    fee_source = f.fee_source,
    updated_at = now()
FROM public.execution_fill f
WHERE f.id = (
    SELECT max(f2.id) FROM public.execution_fill f2 WHERE f2.order_id = o.id
);

COMMENT ON COLUMN public.execution_fill.fee_source IS
    'actual=网关/经纪商真实费用；estimated=SIM 按费率表估算；unknown=未提供且不可推算';
COMMENT ON COLUMN public.execution_order.fee IS
    '最新累计成交快照的手续费（元）；与 execution_fill.fee 同源，不由订单请求值臆造';
COMMENT ON COLUMN public.execution_order.sim_fee_per_side IS
    '仅 SIM：策略意图提供的单边估算费率（元/手），真实网关忽略';

COMMIT;

-- CL-20261226-07: S2 双轨归因全覆盖与 MISSING_FILL 语义拆分
-- 只写 ops 旁路，不反写 public.* 交易表，不改 ops.s2_dual_track_recon 的
-- recon_status CHECK 枚举；以新增列 missing_reason 与独立归因表记录证据链。
ALTER TABLE ops.s2_dual_track_recon
    ADD COLUMN IF NOT EXISTS missing_reason text;

CREATE TABLE IF NOT EXISTS ops.s2_dual_attribution (
    plan_id              bigint PRIMARY KEY REFERENCES ops.s2_dual_track_recon(plan_id) ON DELETE CASCADE,
    recon_status         text NOT NULL,
    missing_reason       text,
    attribution_code     text NOT NULL,
    entry_order_status   text,
    exit_order_status    text,
    entry_fee_source     text,
    exit_fee_source      text,
    evidence             jsonb NOT NULL DEFAULT '{}'::jsonb,
    attributed_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_s2_dual_attribution_code
    ON ops.s2_dual_attribution (attribution_code, attributed_at DESC);

COMMENT ON TABLE ops.s2_dual_attribution IS
    'CL-20261226-07 S2 双轨对账归因旁路表：T+1 覆盖后续所有已收盘计划，拆分订单缺失与 bar 缺失语义';

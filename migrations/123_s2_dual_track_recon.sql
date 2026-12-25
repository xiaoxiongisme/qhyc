-- CL-20261226-01: S2 实盘-回测双轨口径对账（旁路影子表，不触交易表）
-- 三口径分列：真实成交(live_fill)、实盘代理(signal_close)、回测默认(next_open)
-- 口径差异必须显式披露，严禁在未声明情况下混用（CL-20261206-14）
CREATE TABLE IF NOT EXISTS ops.s2_dual_track_recon (
    plan_id                  bigint PRIMARY KEY REFERENCES public.five_min_exit_plan(id) ON DELETE CASCADE,
    signal_id                text NOT NULL,
    symbol_continuous        text NOT NULL,
    real_symbol              text NOT NULL,
    direction                text NOT NULL,
    lots                     integer NOT NULL,
    multiplier               numeric(20,4),
    r_unit                   numeric,
    entry_bar_ts             timestamptz,
    closed_at                timestamptz,
    entry_live_px            numeric,
    exit_live_px             numeric,
    live_fee                 numeric,
    live_pnl                 numeric,
    entry_signal_close_px    numeric,
    exit_signal_close_px     numeric,
    signal_close_pnl         numeric,
    entry_next_open_px       numeric,
    exit_next_open_px        numeric,
    next_open_pnl            numeric,
    diff_live_vs_signal_close numeric,
    diff_live_vs_next_open   numeric,
    max_dev_r                numeric,
    recon_status             text NOT NULL CHECK (recon_status IN ('MATCH','WARN','ALERT','MISSING_FILL')),
    caliber_disclosed        boolean NOT NULL DEFAULT true,
    is_baseline              boolean NOT NULL DEFAULT false,
    note                     text,
    recon_at                 timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_s2_dual_track_recon_closed
    ON ops.s2_dual_track_recon (closed_at DESC);

COMMENT ON TABLE ops.s2_dual_track_recon IS
    'CL-20261226-01 S2 双轨口径对账旁路表：live_fill / signal_close / next_open 三口径分列，只读派生不反写交易';

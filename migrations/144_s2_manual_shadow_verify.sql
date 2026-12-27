-- 144_s2_manual_shadow_verify.sql
-- CL-20261227-05：S2 人工闭环前置审计的独立影子验证表（对照/实验双组）。
-- 边界：
--   1) 物理隔离：只新增 ops.s2_manual_shadow_verify 一张影子表，绝不改 manual_trading.* 任何行/结构；
--   2) 强约束：channel='SHADOW' 且 live_effect='NONE'，任何 LIVE 声明在 DB 层直接拒绝；
--   3) 同源输入、旁路落库：唯一写入源 scripts/ops/s2_manual_shadow_verify.py，只读读取历史信号做
--      对照组（现行 0.5R/1%/信号价开仓费）与实验组（显式止损边界+上报价重算开仓费）对拍；
--   4) 严禁回填历史、严禁作为下单/启用开关输入；是否启用人工闭环仍须用户单独拍板。
BEGIN;

CREATE TABLE IF NOT EXISTS ops.s2_manual_shadow_verify (
    run_id              text        NOT NULL CHECK (btrim(run_id) <> ''),
    signal_id           bigint      NOT NULL CHECK (signal_id > 0),
    case_kind           text        NOT NULL CHECK (case_kind IN ('EXACT','WARN_BAND','REJECT_BAND')),
    group_name          text        NOT NULL CHECK (group_name IN ('CONTROL','EXPERIMENT')),
    channel             text        NOT NULL DEFAULT 'SHADOW' CHECK (channel = 'SHADOW'),
    live_effect         text        NOT NULL DEFAULT 'NONE' CHECK (live_effect = 'NONE'),
    symbol              text        NOT NULL,
    side                smallint    NOT NULL CHECK (side IN (-1, 1)),
    lots                integer     NOT NULL CHECK (lots > 0),
    entry_px            numeric(20, 6) NOT NULL CHECK (entry_px > 0),
    reported_px         numeric(20, 6) NOT NULL CHECK (reported_px > 0),
    r_unit              numeric(20, 6) NOT NULL CHECK (r_unit > 0),
    deviation           numeric(20, 6) NOT NULL CHECK (deviation >= 0),
    deviation_pct       numeric(14, 8) NOT NULL,
    reject_limit        numeric(20, 6) NOT NULL CHECK (reject_limit > 0),
    warn_limit          numeric(20, 6) NOT NULL CHECK (warn_limit > 0),
    stop_px_signal      numeric(20, 6) NOT NULL,
    stop_dist_price     numeric(20, 6) NOT NULL CHECK (stop_dist_price > 0),
    stop_px_reported    numeric(20, 6) NOT NULL,
    stop_displacement   numeric(20, 6) NOT NULL,
    stop_bound_ok       boolean     NOT NULL,
    fee_open_signal     numeric(20, 6) NOT NULL CHECK (fee_open_signal >= 0),
    fee_open_reported   numeric(20, 6) NOT NULL CHECK (fee_open_reported >= 0),
    fee_delta_yuan      numeric(20, 6) NOT NULL,
    decision            text        NOT NULL CHECK (decision IN ('REJECT','WARN_ACCEPT','ACCEPT')),
    created_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pk_s2_manual_shadow_verify PRIMARY KEY (run_id, signal_id, case_kind, group_name)
);

COMMENT ON TABLE ops.s2_manual_shadow_verify IS
    'S2人工闭环前置影子验证日志（对照组=现行代码口径，实验组=候选新算法；channel=SHADOW/live_effect=NONE，严禁反写manual_trading.*或作为启用依据）';
COMMENT ON COLUMN ops.s2_manual_shadow_verify.fee_delta_yuan IS
    '实验组按上报价重算开仓费减去对照组按信号价预估开仓费（元/笔，已乘手数）；正值=低估开仓费';
COMMENT ON COLUMN ops.s2_manual_shadow_verify.stop_displacement IS
    '上报价重建止损与信号初损之差 abs(stop_px_reported - stop_px_signal)；对照组误用元/手 r_unit 作价格偏移，在报价=信号价时仍偏移0.8~0.99R';

DO $$
DECLARE
    n_chk int;
    n_nn int;
BEGIN
    IF to_regclass('ops.s2_manual_shadow_verify') IS NULL THEN
        RAISE EXCEPTION 'ops.s2_manual_shadow_verify missing';
    END IF;
    SELECT count(*) INTO n_chk
    FROM pg_constraint
    WHERE conrelid = 'ops.s2_manual_shadow_verify'::regclass
      AND convalidated
      AND contype IN ('p', 'c');
    -- 18 个列级 CHECK + 1 个主键 = 19（实测 PG16）
    IF n_chk < 19 THEN
        RAISE EXCEPTION 's2_manual_shadow_verify p/c constraints incomplete: %', n_chk;
    END IF;
    SELECT count(*) INTO n_nn
    FROM pg_attribute
    WHERE attrelid = 'ops.s2_manual_shadow_verify'::regclass
      AND attname IN ('run_id', 'signal_id', 'case_kind', 'group_name', 'channel', 'live_effect')
      AND attnotnull;
    IF n_nn < 6 THEN
        RAISE EXCEPTION 's2_manual_shadow_verify NOT NULL columns incomplete: %', n_nn;
    END IF;
END $$;

COMMIT;

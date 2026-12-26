-- 142_ledger_shadow_tables.sql
-- 第 5 批（细项 6 / D1-F1）：真实账户净值与持仓的独立影子表（ledger_*_shadow）。
-- 边界：
--   1) 物理隔离：只新增两张 ledger_*_shadow 表，绝不改 account_equity / portfolio_equity / execution_position；
--   2) 强约束：account / trade_date / channel / source 非空，channel 仅 BROKER / SIM，equity > 0（含本金的总权益而非盈亏）；
--   3) 影子先行：数据仅作 brake_scalar 影子评估与样本积累，激活真实熔断须满 20 有效交易日并由用户单独拍板；
--   4) 不新增 scheduled_task 字典行、不新增 crontab、不改任何开关（避免高频流水与心跳误报）。
BEGIN;

CREATE TABLE IF NOT EXISTS public.ledger_account_equity_shadow (
    account       text NOT NULL CHECK (btrim(account) <> ''),
    channel       text NOT NULL CHECK (channel IN ('BROKER', 'SIM')),
    trade_date    date NOT NULL,
    equity        numeric(20, 2) NOT NULL CHECK (equity > 0),
    available     numeric(20, 2),
    margin_used   numeric(20, 2) CHECK (margin_used IS NULL OR margin_used >= 0),
    source        text NOT NULL CHECK (btrim(source) <> ''),
    note          text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pk_ledger_account_equity_shadow PRIMARY KEY (account, channel, trade_date)
);

COMMENT ON TABLE public.ledger_account_equity_shadow IS
    '真实/仿真账户总权益影子表（CSV 或手工导入；严禁作为下单/真实熔断直接输入，切换需满20交易日且用户拍板）';
COMMENT ON COLUMN public.ledger_account_equity_shadow.equity IS
    '含本金的账户总权益（非累计盈亏；peak<=0 会导致 brake_scalar 回撤不可计算）';
COMMENT ON COLUMN public.ledger_account_equity_shadow.channel IS
    '账户通道来源：BROKER=券商实盘结算，SIM=仿真；与实盘执行开关无关';
COMMENT ON COLUMN public.ledger_account_equity_shadow.source IS
    '导入来源留证（如 broker_csv:<文件名> 或 manual_entry），不允许空串';

CREATE TABLE IF NOT EXISTS public.ledger_position_shadow (
    account       text NOT NULL CHECK (btrim(account) <> ''),
    channel       text NOT NULL CHECK (channel IN ('BROKER', 'SIM')),
    trade_date    date NOT NULL,
    symbol        text NOT NULL CHECK (btrim(symbol) <> ''),
    direction     text NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    lots          integer NOT NULL CHECK (lots >= 0),
    avg_price     numeric(20, 4) CHECK (avg_price IS NULL OR avg_price > 0),
    source        text NOT NULL CHECK (btrim(source) <> ''),
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pk_ledger_position_shadow PRIMARY KEY (account, channel, trade_date, symbol, direction)
);

COMMENT ON TABLE public.ledger_position_shadow IS
    '账户收盘持仓影子快照（按 account+channel+trade_date 原子整组替换；严禁反写 execution_position）';
COMMENT ON COLUMN public.ledger_position_shadow.direction IS
    '持仓方向：LONG=多仓，SHORT=空仓（CSV 支持 多/空/LONG/SHORT，拒绝含糊的买/卖）';

DO $$
DECLARE
    n_chk int;
    n_nn int;
BEGIN
    IF to_regclass('public.ledger_account_equity_shadow') IS NULL
       OR to_regclass('public.ledger_position_shadow') IS NULL THEN
        RAISE EXCEPTION 'ledger shadow tables missing';
    END IF;
    -- PG16 主键(p)与 CHECK(c)约束共 13 条（两表各 1 PK + 5/6 个 CHECK）
    SELECT count(*) INTO n_chk
    FROM pg_constraint
    WHERE conrelid IN ('public.ledger_account_equity_shadow'::regclass,
                      'public.ledger_position_shadow'::regclass)
      AND convalidated
      AND contype IN ('p', 'c');
    IF n_chk < 13 THEN
        RAISE EXCEPTION 'ledger shadow p/c constraints incomplete: %', n_chk;
    END IF;
    -- 两表 account/channel/trade_date/source 共 8 个 NOT NULL 必须真实生效
    SELECT count(*) INTO n_nn
    FROM pg_attribute
    WHERE attrelid IN ('public.ledger_account_equity_shadow'::regclass,
                      'public.ledger_position_shadow'::regclass)
      AND attname IN ('account', 'channel', 'trade_date', 'source')
      AND attnotnull;
    IF n_nn < 8 THEN
        RAISE EXCEPTION 'ledger shadow NOT NULL columns incomplete: %', n_nn;
    END IF;
END $$;

COMMIT;

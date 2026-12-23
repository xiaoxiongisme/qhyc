-- CL-20261223-05：流畅趋势 + 路径 A/B 叠加策略模块（面向取代 S2 与程序化交易）
--
-- 背景与口径（2026-12-23 归档锁定）：
--   * 流畅定义（盘立方 MI 唯一基准）：0.5% 反转切段 + 收益≥15%（0.15×保证金率）
--     + 整段 ER≥0.7 + 任意连续 20H 滚动 ER≥0.3 + 时长≤80H + 最大回撤≤3%；
--     19,475 段 / 覆盖 33.41%（20% 门槛 12,608 段 / 24.31%）。
--   * 路径 A（当日移仓）：按换月日新旧合约收盘价差如实计入真实权益，
--     累计收益下移约 3%；路径 B（分档空仓窗口）：gap_p90 ≥5%→±3 交易日、
--     1%~5%→±2、<1%→±1，把最大单段压到 204.80%。叠加顺序先 B 后 A。
--   * 保证金率以用户桌面 qhyc_费率和保证金核对_20261205.xlsx（快照 2026-12-04）
--     为准，38 白名单均值 14.61%；AO 缺失用系统数据库 12% 兜底。
--     废弃统一 10% 假设，不混用 l3_ref.cfg_symbol_margin 的多空分开口径。
--
-- 生产边界（不可回退）：
--   * 本模块默认不接实盘下单（execution_enabled=False / paper_only=True）；
--     S2 / five_min / v5x / execution 主链路 / 生产调度字典 / 生产 888 零改动。
--   * 段级净值恒标注 ideal_segment（等权单利、段重叠、未扣手续费滑点），
--     不得当作可实盘净值；"段值得抓、但事前抓不到"的裁决尚未解除。
--   * 不变量守卫：FLOW-OVERLAY-WIRED / FLOW-MARGIN-CALIBER / FLOW-EXEC-GATE。
BEGIN;

-- 1) 用户保证金率快照（38 白名单，多空同值，小数形式）
CREATE TABLE IF NOT EXISTS l3_ref.flow_margin_snapshot (
    variety_code    text           NOT NULL,
    margin_rate     numeric(8,6)   NOT NULL CHECK (margin_rate > 0 AND margin_rate < 1),
    source          text           NOT NULL DEFAULT 'user_xlsx_20261204',
    snapshot_date   date           NOT NULL DEFAULT '2026-12-04',
    updated_at      timestamptz    NOT NULL DEFAULT now(),
    PRIMARY KEY (variety_code)
);

INSERT INTO l3_ref.flow_margin_snapshot (variety_code, margin_rate, source) VALUES
    ('A', 0.12), ('AO', 0.12), ('AP', 0.16), ('BR', 0.22), ('BU', 0.22),
    ('C', 0.10), ('CF', 0.13), ('EB', 0.16), ('EG', 0.16), ('FG', 0.16),
    ('FU', 0.29), ('HC', 0.11), ('I', 0.14), ('JD', 0.13), ('JM', 0.20),
    ('L', 0.15), ('M', 0.13), ('MA', 0.15), ('OI', 0.13), ('P', 0.14),
    ('PF', 0.15), ('PK', 0.12), ('PP', 0.15), ('PX', 0.15), ('RB', 0.11),
    ('RM', 0.13), ('SA', 0.14), ('SF', 0.13), ('SH', 0.15), ('SI', 0.16),
    ('SM', 0.13), ('SP', 0.11), ('SR', 0.11), ('SS', 0.11), ('TA', 0.15),
    ('UR', 0.15), ('V', 0.15), ('Y', 0.13)
ON CONFLICT (variety_code) DO UPDATE
    SET margin_rate = EXCLUDED.margin_rate,
        source      = EXCLUDED.source,
        updated_at  = now();

COMMENT ON TABLE l3_ref.flow_margin_snapshot IS
    'CL-20261223-05 用户保证金率快照（2026-12-04，38 白名单，均值14.61%）：'
    '流畅定义收益门槛与路径A纠偏分母唯一真源；AO 缺失用数据库12%兜底。'
    '禁止回退统一10%，不得混用 cfg_symbol_margin 多空分开口径。';

-- 2) 路径 B 逐品种换月价差画像（gap_p90 与建议空仓窗口）
CREATE TABLE IF NOT EXISTS l3_ref.flow_roll_gap_profile (
    product        text           NOT NULL,
    gap_p90        numeric(10,6),            -- 换月价差 90 分位（小数）
    gap_max        numeric(10,6),
    n_rolls        integer,
    window_days    smallint       NOT NULL DEFAULT 3 CHECK (window_days BETWEEN 0 AND 10),
    rule_version   text           NOT NULL DEFAULT 'plf_vol_max_k2_v2',
    computed_at    timestamptz    NOT NULL DEFAULT now(),
    PRIMARY KEY (product)
);

COMMENT ON TABLE l3_ref.flow_roll_gap_profile IS
    'CL-20261223-05 路径B分档画像：gap_p90>=5%→±3交易日、1%~5%→±2、<1%→±1；'
    '由 scripts/ops/build_flow_gap_profile.py 从 v_plf_mi_roll_events+contract_daily 复算，'
    '缺失 gap_p90 的品种按最严档 fail-closed，不得臆造填充。';

-- 3) 参数预设快照（防研究与实盘参数漂移）
CREATE TABLE IF NOT EXISTS l3_ref.flow_params (
    preset_key     text           NOT NULL,
    data_source    text           NOT NULL CHECK (data_source IN ('plf','server')),
    return_target  numeric(8,6)   NOT NULL,
    reversal_pct   numeric(8,6)   NOT NULL,
    er_min         numeric(8,6)   NOT NULL,
    rolling_er_min numeric(8,6)   NOT NULL,
    rolling_er_win integer        NOT NULL,
    max_bars       integer        NOT NULL,
    max_dd_pct     numeric(8,6)   NOT NULL,
    path_a_enabled boolean        NOT NULL,
    path_b_enabled boolean        NOT NULL,
    execution_enabled boolean     NOT NULL DEFAULT false,
    note           text,
    updated_at     timestamptz    NOT NULL DEFAULT now(),
    PRIMARY KEY (preset_key)
);

INSERT INTO l3_ref.flow_params
    (preset_key, data_source, return_target, reversal_pct, er_min, rolling_er_min,
     rolling_er_win, max_bars, max_dd_pct, path_a_enabled, path_b_enabled, note)
VALUES
    ('flow_15pct_plf',    'plf',    0.15, 0.005, 0.70, 0.30, 20, 80, 0.03, true, true,
     '盘立方MI基准15%门槛：19475段/33.41%'),
    ('flow_20pct_plf',    'plf',    0.20, 0.005, 0.70, 0.30, 20, 80, 0.03, true, true,
     '盘立方MI基准20%门槛：12608段/24.31%'),
    ('flow_40pct_capital','plf',    0.40, 0.005, 0.70, 0.30, 20, 80, 0.03, true, true,
     '资金统一40%保证金收益：幅度=0.4×保证金率'),
    ('flow_15pct_server', 'server', 0.15, 0.005, 0.70, 0.30, 20, 80, 0.03, true, true,
     '服务器888对照口径（仅对照，不与plf混算）')
ON CONFLICT (preset_key) DO UPDATE
    SET return_target = EXCLUDED.return_target,
        reversal_pct  = EXCLUDED.reversal_pct,
        er_min        = EXCLUDED.er_min,
        rolling_er_min = EXCLUDED.rolling_er_min,
        rolling_er_win = EXCLUDED.rolling_er_win,
        max_bars      = EXCLUDED.max_bars,
        max_dd_pct    = EXCLUDED.max_dd_pct,
        note          = EXCLUDED.note,
        updated_at    = now();

COMMENT ON TABLE l3_ref.flow_params IS
    'CL-20261223-05 流畅策略参数预设；execution_enabled 恒 false，实盘启用须另立CL并过事前信号关。';

-- 4) 路径 A/B 叠加审计视图（真实引用影子换月视图 + 分档画像表）
CREATE OR REPLACE VIEW l3_ref.v_flow_roll_overlay AS
SELECT ev.trade_date,
       ev.product,
       ev.from_contract,
       ev.to_contract,
       ev.from_date,
       ev.rule_k,
       ev.rule_version,
       g.gap_p90,
       g.window_days
FROM l3_ref.v_plf_mi_roll_events ev
LEFT JOIN l3_ref.flow_roll_gap_profile g ON g.product = ev.product
WHERE ev.rule_k = 2;

COMMENT ON VIEW l3_ref.v_flow_roll_overlay IS
    'CL-20261223-05 路径A/B叠加审计视图：真实引用 v_plf_mi_roll_events 与 '
    'flow_roll_gap_profile（vol_max K=2，纯事前无未来函数）；不接生产实盘下单。';

COMMIT;

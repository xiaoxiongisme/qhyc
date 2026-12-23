-- CL-20261223-06：盘立方 MI 小时线 plf 基准统计落库（仅汇总，不含逐根 K 线）
--
-- 背景与合规边界：
--   * 2026-12-23 用户裁决：38 品种流畅段研究以盘立方主连 MI 为唯一基准，
--     15% 门槛 19,475 段 / 33.41%，20% 门槛 12,608 段 / 24.31%。
--   * 按 plf-cli 取数规范，逐根 K 线仅在内存中分析，禁止写盘；本迁移只承载
--     汇总统计（段数、覆盖率、理想抓段收益、逐品种基准），供系统内复算对账与
--     后续取代 S2 的门禁核验。
--   * 所有累计收益恒为 ideal_segment（等权单利、段重叠、未扣手续费滑点），
--     不是可实盘净值；execution_enabled 仍全 false。
--   * 不变量守卫：FLOW-PLF-BASELINE。
BEGIN;

CREATE TABLE IF NOT EXISTS l3_ref.flow_plf_baseline (
    preset_key       text           NOT NULL,
    window_key       text           NOT NULL CHECK (window_key IN ('B0','A_only','B_only','A_plus_B')),
    n_segments       integer        NOT NULL CHECK (n_segments >= 0),
    coverage_pct     numeric(8,4),
    total_bars       integer        NOT NULL,
    products         integer        NOT NULL,
    cum_return_pct   numeric(14,4)  NOT NULL,
    mean_return_pct  numeric(12,4)  NOT NULL,
    median_return_pct numeric(12,4) NOT NULL,
    win_rate         numeric(8,6)   NOT NULL,
    max_single_pct   numeric(12,4)  NOT NULL,
    min_single_pct   numeric(12,4)  NOT NULL,
    equity_dd_ratio  numeric(10,6),
    blocked_by_B     integer        NOT NULL DEFAULT 0,
    source_label     text           NOT NULL,
    valuation_basis  text           NOT NULL DEFAULT 'ideal_segment',
    window_start     date           NOT NULL,
    window_end       date           NOT NULL,
    injected_at      timestamptz    NOT NULL DEFAULT now(),
    note             text,
    PRIMARY KEY (preset_key, window_key)
);

COMMENT ON TABLE l3_ref.flow_plf_baseline IS
    'CL-20261223-06 盘立方主连MI小时线的 plf 基准统计（仅汇总，禁止存逐根K线）。'
    '由 scripts/ops/inject_flow_plf_baseline.py 从内存管道回测结果注入；'
    'ideal_segment 等权单利口径，不是可实盘净值；15%门槛19,475段/33.41%，20%门槛12,608段/24.31%。';

CREATE TABLE IF NOT EXISTS l3_ref.flow_plf_baseline_pervar (
    preset_key       text           NOT NULL,
    product          text           NOT NULL,
    bars             integer        NOT NULL,
    n_segments       integer        NOT NULL,
    coverage_pct     numeric(8,4),
    avg_return_pct   numeric(12,4)  NOT NULL,
    max_return_pct   numeric(12,4)  NOT NULL,
    avg_er           numeric(8,6),
    avg_bars         numeric(8,4),
    source_label     text           NOT NULL,
    injected_at      timestamptz    NOT NULL DEFAULT now(),
    PRIMARY KEY (preset_key, product)
);

COMMENT ON TABLE l3_ref.flow_plf_baseline_pervar IS
    'CL-20261223-06 plf 基准逐品种汇总统计（仅汇总，无逐根K线）；'
    '与 l3_ref.flow_plf_baseline 同批注入，用于逐品种对账与漂移检测。';

CREATE OR REPLACE VIEW l3_ref.v_flow_plf_baseline AS
SELECT b.preset_key,
       b.window_key,
       b.n_segments,
       b.coverage_pct,
       b.cum_return_pct,
       b.win_rate,
       b.valuation_basis,
       b.window_start,
       b.window_end,
       b.source_label,
       b.injected_at
FROM l3_ref.flow_plf_baseline b
JOIN l3_ref.flow_params p ON p.preset_key = b.preset_key
WHERE p.data_source = 'plf'
  AND b.valuation_basis = 'ideal_segment';

COMMENT ON VIEW l3_ref.v_flow_plf_baseline IS
    'CL-20261223-06 plf 基准审计视图：真实引用 flow_plf_baseline 与 flow_params，'
    '只允许 data_source=plf 且 ideal_segment 的汇总统计。';

COMMIT;

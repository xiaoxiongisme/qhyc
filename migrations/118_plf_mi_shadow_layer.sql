-- CL-20261223-01（方案A）：盘立方主连换月影子对齐层
--
-- 背景与实证（2026-12-23，38 白名单品种 78,011 品种日，2017-01-03 ~ 2026-12-23）：
--   * 盘立方主连 MI 是单合约直接拼接、不做复权/平滑：95.30% 品种日与服务器
--     l0_raw.contract_daily 某具体月份合约收盘完全相等，99.73% 误差 <=0.1%。
--   * 换月规律 =「当日成交量最大合约，连续 2 个交易日确认后切换」
--     （vol_max + K=2）：逐日一致率 98.33%（77,804 高置信日），换月 ±1 交易日命中 76.73%。
--     对照：vol_max K=1 为 97.15%、oi_max K=5 为 95.40%、main_contract_map K=2 为 91.46%。
--   * 用 main_contract_map 连续 >=5 日分歧做仲裁会把一致率拉低到 94.01%，
--     故影子层**不启用**该仲裁，仅保留纯 vol_max K=2 规则。
--   * 生成时过滤 contract_daily 年份错标脏行（未来 >2 年如 2017 年 MA2705、
--     过期 >3 年如 2025 年 FG1601），平局按 (volume, oi, symbol) 确定性排序。
--   * 服务器 X888 来自新浪现成主连，换月规则在新浪端；两边 409,240 个共同收盘时点
--     92.54% 完全一致、3.55% 价差 >0.5% 且成片聚集，根因是换月日错开。
--
-- 口径边界（必须遵守）：
--   * 本表是**影子对齐层**，只供与盘立方对照 / "以盘立方为准"的研究与临时移仓规则使用。
--   * 不改动生产 X888 采集、l0_raw / l1_mkt / l2_adj、V5X 实盘回测及任何生产调度。
--   * 生成脚本：scripts/ops/build_plf_mi_map.py
--   * 按需调取移仓规则：scripts/ops/plf_mi_roll_rule.py
--   * 不变量守卫：PLF-MI-SHADOW-WIRED / PLF-MI-SHADOW-FRESH
BEGIN;

CREATE TABLE IF NOT EXISTS l3_ref.plf_mi_map (
    trade_date     date        NOT NULL,
    product        text        NOT NULL,
    plf_contract   text        NOT NULL,  -- 按盘立方规则对齐的跟随合约（4位年份标准化，如 MA1705）
    signal_vol_max text        NOT NULL,  -- 当日成交量最大合约（连2日确认后触发切换）
    rule_k         smallint    NOT NULL DEFAULT 2,
    change_flag    boolean     NOT NULL DEFAULT false,  -- 相对上一交易日 plf_contract 是否换月
    rule_version   text        NOT NULL DEFAULT 'plf_vol_max_k2_v1',
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trade_date, product)
);

CREATE INDEX IF NOT EXISTS idx_plf_mi_map_product_date
    ON l3_ref.plf_mi_map (product, trade_date);
CREATE INDEX IF NOT EXISTS idx_plf_mi_map_change
    ON l3_ref.plf_mi_map (product, change_flag) WHERE change_flag = true;

COMMENT ON TABLE l3_ref.plf_mi_map IS
    'CL-20261223-01 盘立方主连换月影子对齐层（非生产888）：'
    'plf_contract=当日成交量最大合约连续2交易日确认后切换；'
    '实证逐日一致率98.33%(77804日)。仅研究与临时移仓规则使用。';
COMMENT ON COLUMN l3_ref.plf_mi_map.plf_contract IS
    '影子层跟随的具体月份合约（4位年份，如 MA1705），与盘立方 MI 单合约拼接口径对齐';
COMMENT ON COLUMN l3_ref.plf_mi_map.signal_vol_max IS
    '当日 l0_raw.contract_daily 中该产品成交量最大合约；平局按持仓量优先';

-- 换月事件视图：供按需调取/临时建基于盘立方的移仓换月规则，真实引用 plf_mi_map。
CREATE OR REPLACE VIEW l3_ref.v_plf_mi_roll_events AS
SELECT trade_date,
       product,
       prev_contract AS from_contract,
       plf_contract  AS to_contract,
       prev_date     AS from_date,
       signal_vol_max,
       rule_k,
       rule_version
FROM (
    SELECT trade_date,
           product,
           plf_contract,
           signal_vol_max,
           rule_k,
           rule_version,
           lag(plf_contract) OVER (PARTITION BY product ORDER BY trade_date) AS prev_contract,
           lag(trade_date)   OVER (PARTITION BY product ORDER BY trade_date) AS prev_date
    FROM l3_ref.plf_mi_map
) t
WHERE prev_contract IS NOT NULL
  AND prev_contract <> plf_contract;

COMMENT ON VIEW l3_ref.v_plf_mi_roll_events IS
    'CL-20261223-01 盘立方影子对齐换月事件视图（由 l3_ref.plf_mi_map 派生，仅研究/临时口径）';

COMMIT;

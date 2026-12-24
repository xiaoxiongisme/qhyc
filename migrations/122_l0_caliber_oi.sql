-- =============================================================================
-- 122_l0_caliber_oi.sql
-- CL-20261224-02：L0 量仓口径契约显式化（单边归一）
--
-- 背景：
--   上期所 / 大商所 / 郑商所 / 能源中心自 2020-01-01 起成交量与持仓量由双边改单边；
--   中金所自始、广期所设立即为单边。生产库此前仅按 exchange='DCE' 静态对 volume ÷2，
--   open_interest 完全未归一，且 caliber_vol 全库标 'single_side'，与实际不符。
--   本迁移追加 caliber_oi 元数据列，与既有 caliber_vol 共同声明「全库单边」契约。
--
-- 口径契约（全库目标口径 = 现行单边，与盘立方供应层一致）：
--   * 2020-01-01 前四所（SHFE/DCE/CZCE/INE）：volume 与 open_interest 均 ÷2；
--   * 2020-01-01 起：所有交易所保持源单边原值（不再对 DCE 静态 ÷2）。
--
-- 回滚：ALTER TABLE l0_raw.minute_bar DROP COLUMN IF EXISTS caliber_oi;
-- =============================================================================
BEGIN;

ALTER TABLE l0_raw.minute_bar
    ADD COLUMN IF NOT EXISTS caliber_oi text NOT NULL DEFAULT 'single_side';

COMMENT ON COLUMN l0_raw.minute_bar.caliber_vol IS
    '成交量口径：single_side=现行单边（2020前四所已÷2）；double_side_raw=历史双边原值（禁止直接跨年比较）';
COMMENT ON COLUMN l0_raw.minute_bar.caliber_oi IS
    '持仓量口径：single_side=现行单边（2020前四所已÷2）；double_side_raw=历史双边原值';

COMMIT;

-- 101_fix_cost_8variety_20261205.sql
-- 用户实盘记录核对（2026-12-05）第二波：8 个品种费率更正
-- 原则：全部按实盘记录统一为「全部合约 ALL」档，删除分档（CONTRACTS/MONTHS）
-- 台账：CL-20261205-1X（执行时登记）
-- 幂等：所有 UPDATE 带 WHERE 精确行定位；DELETE 带 variety_code + scope_kind 过滤

BEGIN;

-- ============ AP 苹果：平今 20 → 10 元/手（固定） ============
UPDATE l3_ref.dim_trading_cost
SET fee_value = 10.0, exchange_fee_value = 10.0,
    source = 'czce_official', note = '实盘记录更正2026-12-05：平今10元/手'
WHERE variety_code = 'AP' AND instrument_kind = 'FUTURE'
  AND action = 'CLOSE_TODAY' AND scope_kind = 'ALL' AND effective_to IS NULL;

-- ============ FG 玻璃：三动作 6 → 2 元/手（固定） ============
UPDATE l3_ref.dim_trading_cost
SET fee_value = 2.0, exchange_fee_value = 2.0,
    source = 'czce_official', note = '实盘记录更正2026-12-05：2元/手'
WHERE variety_code = 'FG' AND instrument_kind = 'FUTURE'
  AND scope_kind = 'ALL' AND effective_to IS NULL;

-- ============ FU 燃料油：删分档，开仓/平昨 1‱，平今 3‱ ============
-- 先删分档（CONTRACTS + MONTHS）
DELETE FROM l3_ref.dim_trading_cost
WHERE variety_code = 'FU' AND instrument_kind = 'FUTURE'
  AND scope_kind IN ('CONTRACTS', 'MONTHS') AND effective_to IS NULL;
-- 改 ALL 档：开仓/平昨 0.1‱ → 1‱
UPDATE l3_ref.dim_trading_cost
SET fee_value = 1.0, exchange_fee_value = 1.0, fee_type = 'PCT',
    source = 'exchange_notice_20260311', note = '实盘记录更正2026-12-05：1‱'
WHERE variety_code = 'FU' AND instrument_kind = 'FUTURE'
  AND action IN ('OPEN', 'CLOSE_YEST') AND scope_kind = 'ALL' AND effective_to IS NULL;
-- 平今：免收 → 3‱
UPDATE l3_ref.dim_trading_cost
SET fee_value = 3.0, exchange_fee_value = 3.0, fee_type = 'PCT',
    source = 'exchange_notice_20260311', note = '实盘记录更正2026-12-05：平今3‱'
WHERE variety_code = 'FU' AND instrument_kind = 'FUTURE'
  AND action = 'CLOSE_TODAY' AND scope_kind = 'ALL' AND effective_to IS NULL;

-- ============ HC 热卷：删分档，三动作统一 1‱ ============
DELETE FROM l3_ref.dim_trading_cost
WHERE variety_code = 'HC' AND instrument_kind = 'FUTURE'
  AND scope_kind = 'CONTRACTS' AND effective_to IS NULL;
UPDATE l3_ref.dim_trading_cost
SET fee_value = 1.0, exchange_fee_value = 1.0, fee_type = 'PCT',
    source = 'exchange_notice_20260311', note = '实盘记录更正2026-12-05：三动作统一1‱'
WHERE variety_code = 'HC' AND instrument_kind = 'FUTURE'
  AND scope_kind = 'ALL' AND effective_to IS NULL;

-- ============ PF 短纤：开仓/平昨 3 → 2 元，平今 3 → 免收 ============
UPDATE l3_ref.dim_trading_cost
SET fee_value = 2.0, exchange_fee_value = 2.0, fee_type = 'FIXED',
    source = 'czce_official', note = '实盘记录更正2026-12-05：2元/手'
WHERE variety_code = 'PF' AND instrument_kind = 'FUTURE'
  AND action IN ('OPEN', 'CLOSE_YEST') AND scope_kind = 'ALL' AND effective_to IS NULL;
UPDATE l3_ref.dim_trading_cost
SET fee_value = 0.0, exchange_fee_value = 0.0, fee_type = 'FREE',
    source = 'czce_official', note = '实盘记录更正2026-12-05：平今免收'
WHERE variety_code = 'PF' AND instrument_kind = 'FUTURE'
  AND action = 'CLOSE_TODAY' AND scope_kind = 'ALL' AND effective_to IS NULL;

-- ============ PX 对二甲苯：平今 1‱ → 免收 ============
UPDATE l3_ref.dim_trading_cost
SET fee_value = 0.0, exchange_fee_value = 0.0, fee_type = 'FREE',
    source = 'czce_official', note = '实盘记录更正2026-12-05：平今免收'
WHERE variety_code = 'PX' AND instrument_kind = 'FUTURE'
  AND action = 'CLOSE_TODAY' AND scope_kind = 'ALL' AND effective_to IS NULL;

-- ============ SA 纯碱：三动作 4‱ → 1‱ ============
UPDATE l3_ref.dim_trading_cost
SET fee_value = 1.0, exchange_fee_value = 1.0, fee_type = 'PCT',
    source = 'czce_official', note = '实盘记录更正2026-12-05：1‱'
WHERE variety_code = 'SA' AND instrument_kind = 'FUTURE'
  AND scope_kind = 'ALL' AND effective_to IS NULL;

-- ============ SH 烧碱：平今 1‱ → 免收 ============
UPDATE l3_ref.dim_trading_cost
SET fee_value = 0.0, exchange_fee_value = 0.0, fee_type = 'FREE',
    source = 'czce_official', note = '实盘记录更正2026-12-05：平今免收'
WHERE variety_code = 'SH' AND instrument_kind = 'FUTURE'
  AND action = 'CLOSE_TODAY' AND scope_kind = 'ALL' AND effective_to IS NULL;

COMMIT;

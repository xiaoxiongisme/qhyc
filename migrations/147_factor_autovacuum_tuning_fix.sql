-- 147_factor_autovacuum_tuning_fix.sql
-- CL-20261228-15 修正：146 把小表的比例因子置 0（threshold=50），但 VACUUM ANALYZE
-- 揭示其真实行数远大于 pg_stat 重置后的 n_live_tup（spot_basis 119,370 /
-- member_position_rank_summary 85,456 / dim_main_contract_inferred 9,646 /
-- warehouse_receipt 941,404）。对 27 万～94 万行、日均仅百次更新的表，固定阈值 50
-- 会让 autovacuum 过于频繁地全表扫描（cost_delay 下每次数十秒）。改为 1% 比例 +
-- 固定下限，保持「有界清理」但不浪费 I/O。factor_value / scheduled_task_run 维持 146。
BEGIN;

ALTER TABLE l1_mkt.member_position_rank_summary SET (
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_threshold = 500,
    autovacuum_analyze_scale_factor = 0.01,
    autovacuum_analyze_threshold = 500
);
ALTER TABLE l3_ref.dim_main_contract_inferred SET (
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_threshold = 200,
    autovacuum_analyze_scale_factor = 0.01,
    autovacuum_analyze_threshold = 200
);
ALTER TABLE l0_raw.spot_basis SET (
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_threshold = 500,
    autovacuum_analyze_scale_factor = 0.01,
    autovacuum_analyze_threshold = 500
);
ALTER TABLE l0_raw.warehouse_receipt SET (
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_threshold = 1000,
    autovacuum_analyze_scale_factor = 0.01,
    autovacuum_analyze_threshold = 1000
);

COMMIT;

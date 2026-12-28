-- 146_factor_autovacuum_tuning.sql
-- CL-20261228-15：高频写表的表级 autovacuum 阈值调优（死元组复发根因修复）
--
-- 背景：autovacuum 的 vacuum 触发阈值 =
--       autovacuum_vacuum_threshold + autovacuum_vacuum_scale_factor * reltuples
--       （reltuples = pg_class 里上次 VACUUM/ANALYZE 的行数估算）。
--       l2_adj.factor_value 真实 2,834,694 行、默认 scale 0.2 → 阈值 56.6 万死元组；
--       该表每天被 UPSERT 改 ~1 万行，要 ~56 天才触发一次清理。实测该表
--       autovacuum_count=0 / last_autovacuum 为空（2026-12-28 实查）。
--       2026-12-16（CL-20261216-15）只做过一次 VACUUM ANALYZE（治标）；12-28 死元组
--       又累积 6448，且 pg_stat 的 n_live_tup 被统计重置清成 424，守卫读数因此成了
--       93.8% 假象（真实 dead/(reltuples+dead)=6448/2.84M=0.23%）。
--
-- 本迁移只改以下 6 张表的表级存储参数（autovacuum 阈值），不改数据、不改表结构。
-- 注意：DDL 不自动回填已累积的死元组，验收时需另跑一次 VACUUM (ANALYZE)。
BEGIN;

-- 大表：日更 ~1 万行，阈值降到 0.002*2.83M + 1000 ≈ 6.7k → 约 1 天清理一次
ALTER TABLE l2_adj.factor_value SET (
    autovacuum_vacuum_scale_factor = 0.002,
    autovacuum_vacuum_threshold = 1000,
    autovacuum_analyze_scale_factor = 0.002,
    autovacuum_analyze_threshold = 1000
);

-- 高频整表重写的小表（~50 行、每天全表 UPDATE）：比例因子置 0，固定 50 死元组即清
ALTER TABLE l1_mkt.member_position_rank_summary SET (
    autovacuum_vacuum_scale_factor = 0,
    autovacuum_vacuum_threshold = 50,
    autovacuum_analyze_scale_factor = 0,
    autovacuum_analyze_threshold = 50
);
ALTER TABLE l3_ref.dim_main_contract_inferred SET (
    autovacuum_vacuum_scale_factor = 0,
    autovacuum_vacuum_threshold = 50,
    autovacuum_analyze_scale_factor = 0,
    autovacuum_analyze_threshold = 50
);
ALTER TABLE l0_raw.spot_basis SET (
    autovacuum_vacuum_scale_factor = 0,
    autovacuum_vacuum_threshold = 50,
    autovacuum_analyze_scale_factor = 0,
    autovacuum_analyze_threshold = 50
);
ALTER TABLE l0_raw.warehouse_receipt SET (
    autovacuum_vacuum_scale_factor = 0,
    autovacuum_vacuum_threshold = 50,
    autovacuum_analyze_scale_factor = 0,
    autovacuum_analyze_threshold = 50
);

-- 高频流水表：18 万行、3.1 万死元组（默认阈值 3.6 万，差一步触发）：0.05*180k+2000≈11k
ALTER TABLE ops.scheduled_task_run SET (
    autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_threshold = 2000,
    autovacuum_analyze_scale_factor = 0.05,
    autovacuum_analyze_threshold = 2000
);

COMMIT;

-- CL-20261223-02：contract_daily 年份错标与别名重复行——单列数据质量工单与源表修复
--
-- 实证（2026-12-23，l0_raw.contract_daily 全量 1,874,952 行）：
--   1) 年份/月份错标 10,392 行 / 9 品种 / 88 个合约码：
--      * tqsdk / csv_tq_20261106 历史回填把郑商所 3 位码年份十位误写成 2
--        （如 2017 年 MA2705，实为 MA1705；2025 年 FG1601，实为 FG2601），
--        导致同一 symbol 串横跨多个年份、与规范 4 位码行同价同量重复。
--      * 其中 8,853 行具备强证据（月份非法 / 过期>3年 / 未来>3年 / 未来=3年且有同价合法镜像），
--        可安全隔离删除；余 1,539 行全为 SC 原油 36 个 3 年远月合约（gap=3、无同价镜像、
--        成交 1~18 手），属交易所真实挂牌，仅登记 contract_year_suspect 工单保留不删。
--   2) 别名重复 12,167 组 / 24,334 行：郑商所 5 位短码（如 UR701）与 6 位规范码
--      （UR2701）同日成对，每组均有规范码；203 组短码 OHLCV 与规范码不一致
--      （短码成交量 0 / 滞后价，规范码带真实成交与 settle），故统一删短码保留规范码。
--
-- 修复流程（scripts/ops/fix_contract_daily_dq.py）：
--   * 三类独立 reason 写入追加型工单表 l0_raw.data_quality_flag：
--       contract_year_mismatch（删除）/ contract_year_suspect（保留复核）
--       contract_alias_duplicate（删除）
--   * 待删行先原样落入本隔离表，再从源表删除，保证可回滚；脚本幂等。
--   * 不变量守卫：DATA-CONTRACT-DAILY-CLEAN
BEGIN;

CREATE TABLE IF NOT EXISTS l0_raw.contract_daily_dq_quarantine (
    LIKE l0_raw.contract_daily INCLUDING DEFAULTS INCLUDING CONSTRAINTS,
    reason          text        NOT NULL,
    quarantined_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_cd_dq_quarantine_reason_date
    ON l0_raw.contract_daily_dq_quarantine (reason, trade_date);
CREATE INDEX IF NOT EXISTS idx_cd_dq_quarantine_symbol_date
    ON l0_raw.contract_daily_dq_quarantine (symbol, trade_date);

COMMENT ON TABLE l0_raw.contract_daily_dq_quarantine IS
    'CL-20261223-02 源表 contract_daily 脏行隔离备份（年份错标/别名重复），'
    '按 (symbol, trade_date, version, reason) 与 l0_raw.data_quality_flag 工单对应，'
    '保留原始行以便回滚；工单与修复脚本 scripts/ops/fix_contract_daily_dq.py。';
COMMENT ON COLUMN l0_raw.contract_daily_dq_quarantine.reason IS
    'contract_year_mismatch（年份错标强证据）或 contract_alias_duplicate（郑商所3位短码别名）';

COMMIT;

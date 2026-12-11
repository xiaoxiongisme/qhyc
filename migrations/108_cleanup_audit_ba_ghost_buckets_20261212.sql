-- CL-20261212-02: 清理审计触发的 BA_60m 幽灵桶
--
-- 背景: 2026-12-12 00:30 审计调用 theoretical_positions 时触发 BA 派生,
-- 写入 AO888/SS888 的 2026-12-12 00:05 桶; 但 L1 同桶已被 purge 重建删除,
-- 且 BA 价(AO 2951)与 L1 真实价(2618)完全不符 —— 属残留幽灵桶。
-- V5X 直接读 BA, 幽灵桶会占状态机桶位; BAR-GRID-VALID 守卫因此 FAIL。
--
-- 本 migration 是幂等的: 只删除在 L1_60m 中不存在对应桶的 BA 行,
-- 且限定 symbol/bucket, 不影响任何合法数据。生产已于 2026-12-12 00:48
-- 手工执行同语义 DELETE (DELETE 2), 守卫恢复 PASS; 此文件固化该修复。

DELETE FROM l2_adj.bar_60m_ba a
WHERE a.symbol IN ('AO888', 'SS888')
  AND a.bucket = '2026-12-12 00:05:00+08'
  AND NOT EXISTS (
    SELECT 1 FROM l1_mkt.bar_60m l
    WHERE l.symbol = a.symbol AND l.bucket = a.bucket
  );

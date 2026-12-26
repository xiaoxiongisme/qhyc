# Q3 一次性历史脚本暂存区（attic）

本目录脚本由 `git mv` 从 `scripts/ops/` 迁入，仅作历史留证与紧急回滚参考。
- 观察期：自 `CL-20261226-45` 发布起观察满 1 个发布周期（无守卫、任务或人工引用需求）。
- 期满后另立独立 CL 删除；删除前须再次跑四通道可达性检查。
- 当前成员：
  - `normalize_single_side_caliber.py`：CL-20261224-02 单双边口径一次性归一（审计表 `l3_ref.bak_cl20261224_02_chunk_audit`）。
  - `repair_index_layer.py`：CL-20261107-13/-14 早期 8888 指数层 ffill 污染一次性修复（路径深度已修正为 parents[3]）。

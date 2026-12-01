-- CL-20261130-04 · 关停旧白盘池 five_min_scan，消除与 S2 的双池口径混淆
--
-- 背景（生产实证，非推断）：
--   * five_min_scan（旧白盘池，pool_id=5m-sim）与 five_min_s2_scan
--     （最终策略 W_TREND+EVX+白盘归一，pool_id=5m-s2-sim）长期并行：
--       five_min_scan enabled=t / schedule=5,35 * * * * / 10 品种 DEFAULT_SYMBOLS；
--       five_min_s2_scan enabled=t / schedule=*/5 / 38 品种 S2_SYMBOLS。
--   * 11-27 21:05 PP888 的孤儿单（signal_id=2026-11-12 旧信号）出自旧池；
--     CL-20261129-17 已清理其 6 笔孤儿计划，但旧池开关未关 → 会复发。
--   * 双池口径不同（旧池含时区错配的 UTC 小时门，S2 已按 CL-20261130-02
--     归一北京墙钟白盘 9-15），在「实盘稳健可执行」目标下是最大可执行风险。
--
-- 处理方式（最小侵入，可逆）：
--   双开关同置 f：
--     cfg_feature_switch.five_min_sim_scan_enabled —— 代码注册层，作业每次执行
--       读到此开关为 off 即整轮跳过（scheduler._five_min_scan_job）；
--     ops.scheduled_task.five_min_scan.enabled —— 字典层，调度器应用字典时
--       把 enabled=false 的作业从 apscheduler 移除（task_registry）。
--   后者是最终裁決层（双开关打架时字典赢），故两者必须同向。
--
-- 保留不动（S2 依赖）：five_min_s2_scan / five_min_exit_scan /
--   five_min_s2_brief / five_min_s2_eod，以及对应 s2/exit/push 开关。
--
-- 幂等：UPDATE 用 WHERE enabled=true 限定，重复执行不产生额外变更。
-- 回退：把这两处 enabled 重新置 t 即恢复旧池（不建议——会与 S2 双池并行）。
UPDATE cfg_feature_switch
   SET enabled = false, updated_at = now()
 WHERE switch_key = 'five_min_sim_scan_enabled' AND enabled = true;

UPDATE ops.scheduled_task
   SET enabled = false, updated_at = now()
 WHERE task_id = 'five_min_scan' AND enabled = true;

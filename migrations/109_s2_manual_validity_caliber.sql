-- CL-20261214-10: validity_minutes 口径正名（方案①，行为不变）。
-- 实证：5 条历史信号均为 bar_ts+10min 过期、bar_ts+5min 落库，用户实际窗口仅 5 分钟。
-- 该字段语义是「从 bar 起点起算的信号总有效期」，不是用户看到信号后的可回执时长。
BEGIN;
COMMENT ON COLUMN manual_trading.setting.validity_minutes IS
  'S2人工信号有效期(分钟)：从bar起点起算，非用户回执窗口；信号在bar收盘(bar+5min)落库，用户实际回执窗口=validity_minutes-5分钟；expires_at=bar_ts+validity_minutes。CL-20261214-10';
COMMIT;

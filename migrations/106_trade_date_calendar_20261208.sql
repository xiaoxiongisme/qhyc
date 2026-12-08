-- =============================================================================
-- 106：交易日历源分离 —— l3_ref.trade_date_calendar（CL-20261208-09）
--
-- 根因（2026-12-08 夜盘实证）：assign_td 只需要「某日是否开市」这一**日期存在性**，
-- 却只能读 futures_rule 的 DISTINCT trade_date；而 futures_rule 是「每合约规则」表，
-- 行的发布时点由 akshare 规则源决定（当日 08:00~20:45+ 才陆续可得，2026-12-08 直至
-- 21:47 手动补种才拿到 12-09）。两职合一 ⇒ 规则源晚发 = 日期存在性也拿不到 =
-- 夜盘 bar 归属 fail-loud ⇒ v5x_scan 整晚哑火（12-07 事故 13 次 failed 同根）。
--
-- 本表只承担「日期存在性」，数据源 akshare.tool_trade_date_hist_sina
-- （沪深交易所交易日历，一次返回全量历史+未来已定日期，发布时点远早于规则源）。
-- 纪律：
--   * **绝不向 futures_rule 插日期行** —— 播种脚本以「库内最大日期」为续跑水位，
--     插日期行会让它永久跳过权威规则源。
--   * 消费方（v5x/context._open_day_set）只取**并集**且仅并入 seeded_through 之后
--     的日期：官方已确认区间内 futures_rule 是唯一权威（节假日判定以它为准）。
--   * 本表缺失/未播种时消费方退化为原行为（同迁移 031 先例），由守卫
--     CALENDAR-FORWARD-COVERAGE 的静态接线断言防回归。
-- =============================================================================
CREATE TABLE IF NOT EXISTS l3_ref.trade_date_calendar (
    trade_date DATE PRIMARY KEY,
    source     TEXT NOT NULL DEFAULT 'sina_tool_trade_date_hist',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE l3_ref.trade_date_calendar IS
    '交易日历（仅日期存在性，源=akshare.tool_trade_date_hist_sina）。'
    'CL-20261208-09：把「是否开市」从 futures_rule（每合约规则表，发布时点受限）解耦。'
    '消费方只做并集且仅用 seeded_through 之后的日期，绝不反写 futures_rule。';
CREATE INDEX IF NOT EXISTS trade_date_calendar_date_idx
    ON l3_ref.trade_date_calendar (trade_date);

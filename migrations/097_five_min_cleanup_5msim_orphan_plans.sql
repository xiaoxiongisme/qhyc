-- CL-20261129-17 · 清理 five_min_exit_plan 中 pool_id='5m-sim' 的 6 笔孤儿持仓
--
-- 背景（实证，非推断）：
--   * 这 6 笔（id 1/2/3/4/8/12）建仓时间 2026-11-25 00:05 ~ 11-27 21:05，
--     但 signal_id 里带的是 11-02 ~ 11-20 的旧信号 —— 因为 runner.scan_once
--     取 ``s = sigs[-1]``（该品种历史上最后一个信号）且当时**没有信号时效门**，
--     只用 bar 新鲜度门判"最新 bar 够不够新"，不判"信号本身有多旧"。
--   * five_min_exit_sim_enabled 直到 CL-20261129-03（11-29 16:59）才打开，
--     故 11-25~11-27 期间离场作业对这些仓位完全没托管（five_min_exit_action
--     全表 0 行可证）⇒ 它们是「建了但没人管」的裸仓。
--   * 按 2026-11-27 23:00 最后一根 5m close 结算，6 笔毛浮亏合计 -37,950；
--     其中 5 笔已击穿 init_stop。若离场闭环当时生效，按各自 init_stop 结算
--     应只亏约 -7,144 ⇒ 未托管导致额外多亏约 -30,806。
--
-- 处理方式（最小侵入、可审计、不伪造成交）：
--   status OPEN -> CLOSED，close_kind='FORCE_CLEANUP'，note 写清结算价/浮亏/
--   止损是否击穿。**不写 five_min_exit_action、不补 CLOSE 订单**：SIM 通道
--   filled_lots 恒为 0、execution_position 无对应品种，本来就没有真实持仓账，
--   伪造平仓单只会污染订单账本与后续对账。
--
-- 幂等：仅处理 status='OPEN'，重复执行不会二次改动已完成的行。
--
-- 已知遗留（不在本次处理范围）：
--   execution_order 里这批 OPEN 单仍是 FILLED 且无对应 CLOSE，若将来打开
--   five_min_pool_position_enabled（其「整池 1 笔」语义已被 S2 的 max_open
--   取代，现为 f），订单账本回放会认为 5m-sim 池仍在场而阻断新开仓。届时
--   需先按 pool_id 重建该池账本，不要直接开闸。
WITH px AS (
    SELECT p.id,
           p.direction,
           p.lots,
           p.entry_px,
           p.init_stop,
           b.bucket  AS last_bar,
           b.close   AS last_px,
           v.multiplier,
           CASE WHEN p.direction = 'LONG'
                THEN b.close - p.entry_px
                ELSE p.entry_px - b.close END AS pts,
           CASE WHEN p.direction = 'LONG'
                THEN b.close <= p.init_stop
                ELSE b.close >= p.init_stop END AS breached
    FROM five_min_exit_plan p
    JOIN dim_variety v
      ON v.variety_code = left(p.symbol_continuous, length(p.symbol_continuous) - 3)
    JOIN LATERAL (
        SELECT bucket, close FROM bar_5m
        WHERE symbol = p.symbol_continuous
        ORDER BY bucket DESC
        LIMIT 1
    ) b ON true
    WHERE p.pool_id = '5m-sim'
      AND p.status  = 'OPEN'
)
UPDATE five_min_exit_plan t
SET status     = 'CLOSED',
    close_kind = 'FORCE_CLEANUP',
    closed_at  = now(),
    updated_at = now(),
    note = format(
        'CL-20261129-17 人工结清：建仓于离场开关关闭期（five_min_exit_sim_enabled '
        '至 11-29 16:59 才打开），期间无任何离场托管。按 %s 收盘价 %s 结算，'
        '毛浮亏 %s 元（不含手续费）；init_stop=%s，已击穿=%s。'
        '不产生平仓单：SIM filled_lots=0 且 execution_position 无该品种，无真实持仓账。',
        to_char(px.last_bar, 'YYYY-MM-DD HH24:MI'),
        px.last_px,
        round(px.pts * px.lots * px.multiplier, 0),
        px.init_stop,
        CASE WHEN px.breached THEN '是' ELSE '否' END
    )
FROM px
WHERE t.id = px.id
  AND t.status = 'OPEN';

-- 校验：5m-sim 池不得残留 OPEN
DO $$
DECLARE n int;
BEGIN
    SELECT count(*) INTO n FROM five_min_exit_plan
     WHERE pool_id = '5m-sim' AND status = 'OPEN';
    IF n <> 0 THEN
        RAISE EXCEPTION 'CL-20261129-17 清理未完成：仍有 % 笔 5m-sim OPEN 计划', n;
    END IF;
    RAISE NOTICE 'CL-20261129-17 清理完成：5m-sim 池无 OPEN 残留';
END $$;

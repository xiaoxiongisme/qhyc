-- CL-20261226-21：L2 后复权影子通道「候选新算法实验组」日志表（与对照组 l2_recon_log 并列）
-- 边界：只记录只读对拍与计时结果于独立 schema shadow_cl18；严禁写 l2_adj.*、严禁回填历史。
-- 门槛（方案一升级版）：连续 5 个交易日满足
--   ① 对照组 4 freq 全部 bitwise_equal；
--   ② 3 个候选实验组 × 4 freq = 12 项全部 bitwise_equal 且全部 speedup > 1（真提速）；
--   ③ 磁盘水位在显式容差内不异常膨胀（首日基线 + 1.0pp 容差，容差理由见脚本注释）；
-- 满门槛后由用户拍板是否另立 CL 修改生产 SP，绝不自动切换。

CREATE TABLE IF NOT EXISTS shadow_cl18.l2_recon_exp_log (
    id            bigserial PRIMARY KEY,
    as_of_date    date NOT NULL,
    exp_key       text NOT NULL CHECK (exp_key IN (
                      'E1_LATERAL_ONESHOT', 'E2_SET_META', 'E3_DELTA_WINDOW')),
    freq          text NOT NULL,
    checked_rows  bigint NOT NULL CHECK (checked_rows >= 0),
    diff_rows     bigint NOT NULL CHECK (diff_rows >= 0),
    control_ms    numeric NOT NULL CHECK (control_ms >= 0),
    cand_ms       numeric NOT NULL CHECK (cand_ms >= 0),
    speedup       numeric,
    bitwise_equal boolean NOT NULL,
    note          text,
    root_used_pct numeric,
    data_used_pct numeric,
    checked_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (as_of_date, exp_key, freq)
);

CREATE INDEX IF NOT EXISTS ix_shadow_l2_exp_date
    ON shadow_cl18.l2_recon_exp_log (as_of_date DESC, exp_key);

COMMENT ON TABLE shadow_cl18.l2_recon_exp_log IS
    'CL-20261226-21：L2 影子通道实验组证据——对照算法 vs 候选新算法同源只读计算的正确性(diff)与耗时中位数(speedup)';

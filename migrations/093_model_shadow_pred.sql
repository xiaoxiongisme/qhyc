-- 093_model_shadow_pred.sql
-- CL-20261129-10：门控模型漂移监控的**日频真 OOS**数据源。
--
-- 背景（2026-11-29 实证）
-- ---------------------------------------------------------------------------
-- CL-20261129-08 的 `_check_gate_model_drift` 读 `backtest_result.by_state.
-- recent60_dir_acc`，那是**周更回测**（backtest_weekly，周五 07:00）的产物，
-- 最迟滞后 7 天。更关键的是它衡量的是「回测窗口内的准确率」，不是「部署模型
-- 在当时的真实 OOS 表现」。
--
-- 生产实测（19:33 CU888）：`xgb_pool` 权重为 0，`_ensemble` 已把它排除出
-- `voting`，但它在 `_run_models` 里**仍然真的产出了 p_up**（`_meta.
-- zero_weight_signaled=['xgb_pool']`）—— 这份每日预测此前只存在于内存，
-- 落库时被丢弃。于是「零权重模型是否在漂移」只能靠一周一次的回测间接推断。
--
-- 本表把这份被丢弃的每日预测留下来，作为日频监控的单一真源。
--
-- 为什么不做历史回填
-- ---------------------------------------------------------------------------
-- 用当前部署的 pkl 回打历史会**含训练集重叠**，准确率系统性虚高，恰好会掩盖
-- 漂移（告警失效方向最坏的一种）。故本表**只记录发生时点的真实预测**，从接线
-- 之日起逐日累积；冷启动期（样本 < GATE_DRIFT_MIN_SAMPLES）由告警侧自动回落
-- 周更源，两源口径在告警文案里显式区分。
--
-- 口径约定
-- ---------------------------------------------------------------------------
--   as_of_date  预测所依据数据的截止交易日（= prediction_result.as_of_date）
--   target_date 预测目标交易日（= prediction_result.target_date）
--   结算        target_date 收盘 vs as_of_date 收盘的方向
-- 与实盘 predict 完全同源：写入点就在 `_ensemble` 落库分支内。

CREATE TABLE IF NOT EXISTS ops.model_shadow_pred (
    as_of_date  date        NOT NULL,
    target_date date        NOT NULL,
    symbol      text        NOT NULL,
    model       text        NOT NULL,
    p_up        numeric(6,4) NOT NULL,
    pred_dir    text        NOT NULL CHECK (pred_dir IN ('up', 'down')),
    run_id      text,
    caliber     text        NOT NULL DEFAULT 'close',
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (as_of_date, symbol, model)
);

COMMENT ON TABLE ops.model_shadow_pred IS
    'CL-20261129-10 零权重（veto）模型的每日真实预测；T+1 用 daily_bar 收盘结算，'
    '供 alerting._check_gate_model_drift 做日频漂移判定。禁止回填：回打历史含训练集重叠，'
    '会系统性高估准确率并掩盖漂移。';

-- 告警侧按 (model, as_of_date 倒序) 取最近 60 个交易日
CREATE INDEX IF NOT EXISTS ix_model_shadow_pred_model_asof
    ON ops.model_shadow_pred (model, as_of_date DESC);

-- 结算 join 走 (symbol, target_date)
CREATE INDEX IF NOT EXISTS ix_model_shadow_pred_sym_target
    ON ops.model_shadow_pred (symbol, target_date);


-- ---------------------------------------------------------------------------
-- 推送 spool 重放任务登记（CL-20261129-11）
-- ---------------------------------------------------------------------------
-- 背景：`fusion.fallback_webhook` 生产为空，pushplus 是唯一通道；11-06 曾因
-- 告警刷爆账号额度导致交易信号静默 2.5 天。用户 2026-11-29 决定不引入外部
-- webhook，改为「本地 spool 信箱 + 定期重放」：投递失败不再直接丢弃，而是落盘
-- 待重放，账号恢复后自动补发（把「静默丢失」降级为「延迟送达」）。
--
-- 如实边界：spool **只能**防投递丢失，防不了账号级封禁期间的持续失败；要真正
-- 消除单点仍需配置 fusion.fallback_webhook。守卫 detail 中保留此说明。
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc,
     target, location, enabled, expected_gap_days, owner, tags, meta)
VALUES (
    'push_spool_replay',
    '推送 spool 信箱重放（投递失败积压补发）',
    '扫描 runtime/push_spool/ 积压消息，逐条重试 pushplus（有 fallback_webhook 时再降级）；'
    '送达即删，超 72h 仍未送达移入 dead/ 留证。CL-20261129-11。',
    'apscheduler',
    '2,12,22,32,42,52 * * * *',
    '每小时 6 次（:02/:12/…），与 ops_alert_check（*/10）错开，避免同分钟争用推送额度',
    'runtime/push_spool',
    'cloud',
    true,
    3,
    'ops',
    ARRAY['ops', 'notify', 'degradation'],
    '{"source": "CL-20261129-11", "max_age_hours": 72, "max_pending": 500}'::jsonb
)
ON CONFLICT (task_id) DO UPDATE
SET name = EXCLUDED.name,
    purpose = EXCLUDED.purpose,
    executor = EXCLUDED.executor,
    schedule = EXCLUDED.schedule,
    schedule_desc = EXCLUDED.schedule_desc,
    target = EXCLUDED.target,
    expected_gap_days = EXCLUDED.expected_gap_days,
    tags = EXCLUDED.tags,
    meta = EXCLUDED.meta,
    updated_at = now();

-- 门控漂移监控（日频源）任务登记：与 predict 同链路，无需独立 cron，
-- 但需在字典里可见其数据源与新鲜度期望（守卫 ML-XGB-SHADOW-LOGGED 读它）。
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc,
     target, location, enabled, expected_gap_days, owner, tags, meta)
VALUES (
    'model_shadow_pred',
    '门控模型影子预测落库（随 predict 链路，非独立作业）',
    '零权重（veto）模型的每日 p_up 由 _ensemble 落库到 ops.model_shadow_pred，'
    '供日频漂移判定；不是独立调度作业，这里登记是为了让「谁写这张表」可查。',
    'manual',
    '随 predict 链路',
    'predict 每次运行即写（ingest → predict）',
    'ops.model_shadow_pred',
    'cloud',
    true,
    NULL,
    'ml',
    ARRAY['ml', 'monitor', 'shadow'],
    '{"source": "CL-20261129-10", "writer": "app/engine/service.py::_ensemble"}'::jsonb
)
ON CONFLICT (task_id) DO UPDATE
SET purpose = EXCLUDED.purpose,
    schedule = EXCLUDED.schedule,
    schedule_desc = EXCLUDED.schedule_desc,
    target = EXCLUDED.target,
    tags = EXCLUDED.tags,
    meta = EXCLUDED.meta,
    updated_at = now();

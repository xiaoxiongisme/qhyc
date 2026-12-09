-- =============================================================================
-- 107：六维优化 KPI 每日快照（CL-20261209-06）
--
-- 背景（2026-12-09 18:40 六维框架评审）：
--   用户原三维框架（策略 / 数据 / 系统架构）只描述「改进手段」，缺目标函数与裁判。
--   把 N1-N18 手工归类后：O1/S3/D5/E1/I5/G3，至少 9 条落在 G（验证治理）与 I，
--   唯一明确属于 E（执行交易）的 N1 恰好是 P1 阻塞项（滑点校准）。
--   ⇒ 必须把六层 KPI 落成每日可比对的事实，而不是每次讨论重新记忆。
--
-- 用户 18:45 确认的护栏阈值（写死在采集脚本常量，并由守卫钉住）：
--   * 最大回撤 <= 20%（S2 5 万本金口径当前 26.91%，超限）
--   * TOP5 品种净利占比 <= 50%（S2 当前 61.99%，超限）
--
-- 纪律：
--   * 每个 KPI 必须带 caliber（口径）与 source（事实来源）。没有真源的指标一律
--     写 state='unavailable'，禁止推算填充 —— P1 水单/净值缺失时尤其如此。
--   * 表按 (snapshot_date, layer, kpi_key) 幂等 upsert，重跑同一天安全。
--   * 本表必须被调度真实写入并被守卫真实读取，否则就是「表建了没人读」旧病复发。
-- =============================================================================
CREATE TABLE IF NOT EXISTS ops.optimization_kpi_snapshot (
    snapshot_date DATE        NOT NULL,
    layer         TEXT        NOT NULL CHECK (layer IN ('O', 'S', 'D', 'I', 'E', 'G')),
    kpi_key       TEXT        NOT NULL,
    kpi_value     NUMERIC,
    kpi_text      TEXT,
    unit          TEXT,
    caliber       TEXT        NOT NULL,
    state         TEXT        NOT NULL CHECK (state IN ('ok', 'warn', 'block', 'unavailable')),
    source        TEXT        NOT NULL,
    captured_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_date, layer, kpi_key)
);

CREATE INDEX IF NOT EXISTS idx_optimization_kpi_snapshot_captured
    ON ops.optimization_kpi_snapshot (captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_optimization_kpi_snapshot_layer_date
    ON ops.optimization_kpi_snapshot (layer, snapshot_date DESC);

COMMENT ON TABLE ops.optimization_kpi_snapshot IS
    '六维优化 KPI 每日快照（CL-20261209-06）。'
    'O=目标约束 S=策略 D=数据口径 I=系统架构 E=执行交易 G=验证治理。'
    '每行必带 caliber/source；无真源写 unavailable，禁止推算。';

-- 作业字典（频率单一真相；scheduler_resync 会用它覆盖内存 CronTrigger）
INSERT INTO ops.scheduled_task
    (task_id, name, purpose, executor, schedule, schedule_desc,
     target, location, enabled, tags, meta)
VALUES
    ('kpi_daily_snapshot', '六维优化 KPI 每日快照',
     '每日冻结 O/S/D/I/E/G 六层 KPI 基线，供优化假设卡前后对照（CL-20261209-06）',
     'apscheduler', '55 8 * * *', '每日 08:55（守卫 09:10 之前）',
     'scripts/ops/kpi_daily_snapshot.py --apply', 'cloud', true,
     ARRAY['ops', 'kpi', 'improve'],
     '{"cl": "CL-20261209-06", "layers": ["O", "S", "D", "I", "E", "G"]}'::jsonb)
ON CONFLICT (task_id) DO UPDATE SET
    name = EXCLUDED.name,
    purpose = EXCLUDED.purpose,
    executor = EXCLUDED.executor,
    schedule = EXCLUDED.schedule,
    schedule_desc = EXCLUDED.schedule_desc,
    target = EXCLUDED.target,
    enabled = true,
    tags = EXCLUDED.tags,
    meta = EXCLUDED.meta,
    updated_at = now();

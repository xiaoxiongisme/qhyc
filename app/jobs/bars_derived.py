"""连续缺口自愈、后复权重建与换月段构建 handler（含 SQL 口径常量）。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import time
from sqlalchemy import text
from app.core.db import session_scope
from app.core.logging import logger


def _back_adjusted_job() -> None:
    """P1-1：后复权物化 l2_adj.bar_*_ba 定期重建（工单 #8）。

    对 min5/min15/min30/min60 四个频率各调一次
    ``CALL l2_adj.sp_build_l2_back_adjusted(:f)``，由存储过程内部依据
    roll_segment 触发签名决定 full / incremental：

    * roll_segment 任一维度（price_shift / Σcum_offset / Σepoch(seg_start) / 段数）
      变化 ⇒ 全量重建该 symbol（覆盖 P0-5 等差改写、roll_segment 修正等所有口径变更）；
    * 否则仅增量补最新桶（廉价，一天三次无压力）。

    写入落 l2_adj.bar_*m_ba 并刷新 back_adjusted_meta.updated_at，供
    ``_check_freshness`` 的新鲜度告警监控。本作业依赖 ``_minute_and_bars_job``
    已把 l1_mkt.bar_* 落盘（错峰各整点 :55：02:55/11:55/15:55），且依赖 roll_segment 已是最新。
    若 roll_segment 不存在，存储过程会抛异常并由下方 except 记日志（不静默）。
    """
    logger.info("[scheduler] back_adjusted start")
    from app.ops.task_registry import record_start, record_finish, sp_enabled
    if not sp_enabled("sp_build_l2_back_adjusted"):
        logger.warning(
            "[scheduler] sp_build_l2_back_adjusted 被字典禁用"
            "（ops.scheduled_task.enabled=false），跳过后复权重建"
        )
        return
    run_id = record_start(
        "sp_build_l2_back_adjusted",
        trigger="auto",
        payload={"freqs": ["min5", "min15", "min30", "min60"]},
    )
    try:
        with session_scope() as s:
            # 2026-11-09 实测（CL-20261109-11）：连续调换月 CTE 时 PG 的 JIT 会把
            # 「5713 个函数」的计划编译成 32s Optimization + 25s Emission，占总耗时
            # 58/60 秒；关掉后单品种 min5 从 75s 降到 8.2s，**结果逐位不变**。
            # 本作业在 roll_segment 签名变化时会走全量重建，正是这条慢路径。
            s.execute(text("SET LOCAL jit = off"))
            for _f in ("min5", "min15", "min30", "min60"):
                s.execute(
                    text("CALL l2_adj.sp_build_l2_back_adjusted(:f)"), {"f": _f}
                )
            s.flush()
        # 溯源补强：本次运行刷新的符号数（区分"增量补桶"与"全量级联重锚"，
        # 回应 2026-10-15 溯源诉求——全量重建会刷新全部 228 个符号）。
        with session_scope() as s2:
            touched = s2.execute(
                text(
                    "SELECT count(*) FROM l2_adj.back_adjusted_meta "
                    "WHERE updated_at >= now() - interval '15 minutes'"
                )
            ).scalar() or 0
        record_finish(
            run_id,
            "success",
            payload={"freqs": ["min5", "min15", "min30", "min60"],
                      "touched_symbols": int(touched)},
        )
        logger.info(f"[scheduler] back_adjusted done; touched={touched} symbols")
    except Exception as e:  # noqa: BLE016
        record_finish(run_id, "failed", message=str(e)[:500])
        logger.exception(f"[scheduler] back_adjusted failed: {e}")


_ROLL_SEGMENT_FREQS = ("min5", "min15", "min30", "min60")


def _roll_segment_pending_candidates(s) -> list[str]:
    """存在「尚未落段的新换月事件」的白名单主连符号（轻量双门预检）。

    CL-20261216-09（P0-2）：与 ``sp_build_l2_roll_segment`` 的 anchor/ratio 双门
    **同式**（15m 锚点：``|cc| > amp + 1e-6`` 且 ``idx_delta < 0.40*|cc|``；
    ``cc`` = 本根 close − 前根 close，``amp`` = 本根 + 前根 (high−low)，
    ``idx_delta`` = 8888 同桶 |close − 前根 close|），只认每个符号 min15
    ``roll_segment`` 末段 ``seg_start`` 之后的新桶。

    为什么必须预检：存储过程单品种单频实测 ~5.5s（jit=off），38 品种 × 4 频
    全量跑 ~14 分钟；而换月事件稀疏（11-05~12-16 全白名单仅 26 次）。每 5 分钟
    全量调用既占满调度线程池又无收益。

    ⚠ 性能实测（2026-12-16）：直接 ``l1_mkt.bar_15m m LEFT JOIN bar_15m i ON
    i.bucket=m.bucket`` 会把 i 侧压缩块整块解压（缺独立 bucket 谓词、chunk 无法
    裁剪）并触发 JIT，38 品种 90 天窗耗时 10.6s；改为「先按固定时间窗物化
    888+8888 两支（chunk 可裁剪），再两条窗口各自求 lag、最后等桶 join」+ 关 JIT
    后实测 0.76s。仍限制 90 天窗：更早的未落事件已由 2026-12-16 一次性修复覆盖
    （仅对当时存在待落事件的 24 品种重建），周期作业只需覆盖新增事件，90 天
    冗余远大于 5 分钟调度周期。

    min15 的映射是 1:1（锚点桶即目标桶），故「事件桶 > 该符号 min15 末段起点」
    等价于「存储过程会插入新段」；min5 的首根映射会前移到桶内第一根（早 ≤10 分钟），
    命中后四频一起调用，不单独判断。
    """
    rows = s.execute(text("""
        WITH w AS (
            SELECT variety_code || '888' AS sym
            FROM l3_ref.tradable_variety
            WHERE effective_to IS NULL
        ), wm AS (
            SELECT w.sym,
                   coalesce((SELECT max(r.seg_start) FROM l2_adj.roll_segment r
                              WHERE r.symbol = w.sym AND r.freq = 'min15'),
                            '-infinity'::timestamptz) AS last_start
            FROM w
        ), recent AS MATERIALIZED (
            SELECT m.symbol, m.bucket, m.high, m.low, m.close
            FROM l1_mkt.bar_15m m
            WHERE m.bucket >= now() - interval '90 days'
              AND (m.symbol IN (SELECT sym FROM w)
                   OR m.symbol IN (SELECT replace(sym, '888', '8888') FROM w))
        ), cont AS (
            SELECT symbol, bucket,
                   (close - lag(close) OVER (
                        PARTITION BY symbol ORDER BY bucket)) AS cc,
                   ((high - low)
                    + coalesce(lag(high - low) OVER (
                        PARTITION BY symbol ORDER BY bucket), 0)) AS amp
            FROM recent
            WHERE symbol ~ '^[A-Za-z]+888$'
        ), idx AS (
            SELECT symbol, bucket,
                   abs(close - lag(close) OVER (
                        PARTITION BY symbol ORDER BY bucket)) AS idx_delta
            FROM recent
            WHERE symbol ~ '^[A-Za-z]+8888$'
        )
        SELECT DISTINCT c.symbol
        FROM cont c
        JOIN idx i ON i.symbol = replace(c.symbol, '888', '8888')
                  AND i.bucket = c.bucket
        JOIN wm ON wm.sym = c.symbol
        WHERE c.bucket > wm.last_start
          AND c.cc IS NOT NULL
          AND abs(c.cc) > c.amp + 1e-6
          AND coalesce(i.idx_delta, 1e9) < 0.40 * abs(c.cc)
        ORDER BY c.symbol
    """)).scalars().all()
    return [str(x) for x in rows]


def _roll_segment_build_job() -> None:
    """换月段增量构建 + 受影响品种 BA 级联重建（CL-20261216-09 / P0-2）。

    背景：``sp_build_l2_roll_segment`` 此前**无任何周期作业调用**（字典
    executor=stored_proc / schedule=按需），``l2_adj.roll_segment`` 全表停在
    2026-11-04 22:00 —— 之后 11-05~12-16 已检出 26 次换月事件全部不落段，
    ``l2_adj.bar_*_ba`` 跨换月沿用旧 cum_offset（复权价不连续、回测/指标失真）。

    为什么预检门控而不是每轮全量：见 :func:`_roll_segment_pending_candidates`
    （全量 ~14 分钟 vs 事件稀疏）。有候选时：
      1. 每品种一事务：jit=off / max_parallel_workers_per_gather=0 /
         work_mem=64MB / statement_timeout=0（与 rebuild_roll_all_freqs.py
         同款；JIT 关掉单频 5.5s vs 75s），四频
         ``CALL public.sp_build_l2_roll_segment(:f, false, :s)``（增量只追加）；
      2. 再对同品种四频 ``CALL l2_adj.sp_build_l2_back_adjusted(:f, :s, true)``
         立即物化 BA，不等 02:55/11:55/15:55 的整批 ``back_adjusted_rebuild``
         （后者会因 roll 签名变化走全量，先做完就能把 :55 那轮压回廉价增量）。
    任一环节失败向上抛（调度器事件监听记 failed + 告警），不静默。
    """
    from app.ops.task_registry import record_finish, record_start, sp_enabled

    if not sp_enabled("sp_build_l2_roll_segment"):
        logger.info("[scheduler] sp_build_l2_roll_segment 被字典禁用，跳过换月段构建")
        return
    with session_scope() as s:
        s.execute(text("SET LOCAL jit = off"))
        cands = _roll_segment_pending_candidates(s)
    if not cands:
        return
    run_id = record_start(
        "sp_build_l2_roll_segment",
        trigger="auto",
        payload={"symbols": cands, "freqs": list(_ROLL_SEGMENT_FREQS)},
    )
    try:
        for sym in cands:
            with session_scope() as s:
                s.execute(text("SET LOCAL jit = off"))
                s.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
                s.execute(text("SET LOCAL work_mem = '64MB'"))
                s.execute(text("SET LOCAL statement_timeout = 0"))
                for f in _ROLL_SEGMENT_FREQS:
                    s.execute(
                        text("CALL public.sp_build_l2_roll_segment(:f, false, :s)"),
                        {"f": f, "s": sym},
                    )
            # 段表已提交后再重建 BA：即便 BA 失败，段不会丢，:55 的
            # back_adjusted_rebuild 会凭签名变化补齐；反之同事务回滚会让
            # roll_segment 与 BA 一起回退、下轮重试（也可接受，但分段更好）。
            with session_scope() as s:
                s.execute(text("SET LOCAL jit = off"))
                s.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
                s.execute(text("SET LOCAL work_mem = '64MB'"))
                s.execute(text("SET LOCAL statement_timeout = 0"))
                for f in _ROLL_SEGMENT_FREQS:
                    s.execute(
                        text("CALL l2_adj.sp_build_l2_back_adjusted(:f, :s, true)"),
                        {"f": f, "s": sym},
                    )
            logger.info(
                f"[scheduler] roll_segment rebuilt + BA refreshed: {sym} "
                f"(freqs={','.join(_ROLL_SEGMENT_FREQS)})"
            )
        record_finish(
            run_id, "success",
            payload={"symbols": cands, "freqs": list(_ROLL_SEGMENT_FREQS)},
        )
    except Exception as exc:  # noqa: BLE001
        record_finish(run_id, "failed", message=str(exc)[:500],
                      payload={"symbols": cands})
        logger.exception(f"[scheduler] roll_segment_build failed (symbols={cands})")
        raise


_GAP_TS_WINDOW_CLAUSE = """
      -- CL-20261221-03: bar 自身时间戳必须在交易时段（dow 0=周日..6=周六）
      AND NOT (
            extract(dow FROM (ts AT TIME ZONE 'Asia/Shanghai')) = 0
         OR (extract(dow FROM (ts AT TIME ZONE 'Asia/Shanghai')) = 1
             AND (ts AT TIME ZONE 'Asia/Shanghai')::time < TIME '08:50')
         OR ((ts AT TIME ZONE 'Asia/Shanghai')::time > TIME '02:40'
             AND (ts AT TIME ZONE 'Asia/Shanghai')::time < TIME '08:50')
         OR ((ts AT TIME ZONE 'Asia/Shanghai')::time > TIME '15:20'
             AND (ts AT TIME ZONE 'Asia/Shanghai')::time < TIME '20:50')
      )
"""


_CONTINUOUS_GAP_DETECT_SQL = text(f"""
WITH w AS (
    SELECT regexp_replace(symbol, '888$', '') AS v
    FROM l3_ref.v_tradable_scope
    WHERE symbol LIKE '%888' AND symbol NOT LIKE '%8888'
), m AS (
    SELECT date_trunc('minute', ts) AS ts,
           CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                ELSE variety_code END AS v,
           bool_or(layer = 'contract') AS hc,
           bool_or(layer = 'continuous') AS h888
    FROM l0_raw.minute_bar
    WHERE ts >= now() - interval '1 day' AND ts < now()
      AND (CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                ELSE variety_code END) IN (SELECT v FROM w)
      {_GAP_TS_WINDOW_CLAUSE}
    GROUP BY 1, 2
)
SELECT 1 FROM m WHERE hc AND NOT h888 LIMIT 1
""")


_GAP_DETECT_TIMEOUT_SEC = 45


_GAP_BACKFILL_TIMEOUT_SEC = 90


_GAP_LOCK_WARN_SEC = 20


_CONTINUOUS_GAP_SQL = text(f"""
WITH w AS (
    SELECT regexp_replace(symbol, '888$', '') AS v
    FROM l3_ref.v_tradable_scope
    WHERE symbol LIKE '%888' AND symbol NOT LIKE '%8888'
), m AS (
    SELECT date_trunc('minute', ts) AS ts,
           CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                ELSE variety_code END AS v,
           bool_or(layer = 'contract') AS hc,
           bool_or(layer = 'continuous') AS h888
    FROM l0_raw.minute_bar
    WHERE ts >= now() - interval '1 day' AND ts < now()
      AND (CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                ELSE variety_code END) IN (SELECT v FROM w)
      {_GAP_TS_WINDOW_CLAUSE}
    GROUP BY 1, 2
), gaps AS (
    SELECT v, ts FROM m WHERE hc AND NOT h888
), ranked AS (
    -- CL-20261217-02：c 侧必须限定与 m 相同的时间窗，否则 contract 层全历史
    -- （数千万行）参与 JOIN + row_number，实测 120s 超时、每 5 分钟一轮全 failed
    -- 并持分钟管线锁 90s 堵住 minute_and_bars。ts 本就整分钟对齐，g.ts=c.ts
    -- 可直接等值走 ts 索引，无需 date_trunc(c.ts)（那会阻止索引下推）。
    SELECT c.variety_code AS v, c.ts AS ts,
           c.open, c.high, c.low, c.close, c.volume, c.open_interest,
           row_number() OVER (
               PARTITION BY c.variety_code, c.ts
               ORDER BY c.volume DESC NULLS LAST,
                        c.open_interest DESC NULLS LAST, c.symbol
           ) AS rn
    FROM l0_raw.minute_bar c
    JOIN gaps g ON g.v = c.variety_code AND g.ts = c.ts
    WHERE c.layer = 'contract'
      AND c.ts >= now() - interval '1 day' AND c.ts < now()
)
INSERT INTO l0_raw.minute_bar
    (symbol, ts, open, high, low, close, volume, amount, open_interest,
     high_limit, low_limit, pre_close, settle_price, contract, layer,
     variety_code, src)
SELECT (r.v || '888')::text, r.ts, r.open, r.high, r.low, r.close,
       coalesce(r.volume, 0), NULL, r.open_interest,
       NULL, NULL, NULL, NULL, NULL, 'continuous', NULL,
       'backfill_continuous_from_main'
FROM ranked r
WHERE r.rn = 1
ON CONFLICT (symbol, ts) DO NOTHING
""")


def _continuous_gap_backfill_job() -> None:
    """主连分钟缺口自愈（CL-20261216-12，加固 CL-20261216-21）。"""
    from app.ingest.trading_window import is_collection_window
    from app.ingest.synthesizer import minute_pipeline_lock
    from app.ops.task_registry import sp_enabled, record_start, record_finish

    if not is_collection_window():
        return
    if not sp_enabled("continuous_gap_backfill"):
        logger.debug("[scheduler] continuous_gap_backfill 被字典禁用，跳过")
        return
    run_id = None
    held_sec = 0.0
    t_lock = 0.0
    try:
        # ① 锁外同口径预检：无缺口直接返回；预检变慢也不占用全局管线锁。
        with session_scope() as s:
            s.execute(text(
                f"SET LOCAL statement_timeout = '{_GAP_DETECT_TIMEOUT_SEC}s'"))
            if s.execute(_CONTINUOUS_GAP_DETECT_SQL).first() is None:
                return

        # ② 仅确有缺口才加锁；锁内语句有 statement_timeout 硬兜底，
        #    超时抛错时 with 会释放锁，绝不留僵尸锁。
        t_lock = time.monotonic()
        with minute_pipeline_lock():
            with session_scope() as s:
                s.execute(text("SET LOCAL jit = off"))
                s.execute(text(
                    f"SET LOCAL statement_timeout = '{_GAP_BACKFILL_TIMEOUT_SEC}s'"))
                res = s.execute(_CONTINUOUS_GAP_SQL)
                n = res.rowcount or 0
            held_sec = time.monotonic() - t_lock

        # ③ 持锁时长可观测：超阈值告警并随流水留痕（不阻断业务）。
        if held_sec >= _GAP_LOCK_WARN_SEC:
            logger.warning(
                f"[scheduler] continuous_gap_backfill 持分钟管线锁 {held_sec:.1f}s"
                f"（阈值 {_GAP_LOCK_WARN_SEC}s，rows={n}），请检查慢查询/IO")
        if n <= 0:
            return
        run_id = record_start(
            "continuous_gap_backfill", trigger="auto",
            payload={"rows": n, "src": "backfill_continuous_from_main",
                     "lock_held_sec": round(held_sec, 2)},
        )
        record_finish(run_id, "success",
                      payload={"rows": n, "lock_held_sec": round(held_sec, 2)})
        logger.info(f"[scheduler] continuous_gap_backfill 补齐 {n} 根主连分钟"
                    f"（持锁 {held_sec:.1f}s）")
    except Exception as exc:  # noqa: BLE001
        if t_lock:
            held_sec = max(held_sec, time.monotonic() - t_lock)
        if run_id is not None:
            try:
                record_finish(run_id, "failed", payload={
                    "error": str(exc)[:200],
                    "lock_held_sec": round(held_sec, 2),
                })
            except Exception:  # noqa: BLE001
                pass
        logger.exception("[scheduler] continuous_gap_backfill failed")
        raise

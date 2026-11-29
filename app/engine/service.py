"""
预测服务（M2，PRD §5.3 / §5.4）

- Hurst 状态门控选择模型子集
- 方向加权投票（M2 等权起步；M3 起按 60 日回测准确率月更，⑳）
- 幅度分位融合（中位数点估计 + [P5, P95] 区间）
- 输出 §5.3 JSON 契约 v1，落库 prediction_result（同 as_of 多 run 可追溯）
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import logger
from app.features.pipeline import build_features
from app.ingest.calendar_infer import INF_EXCHANGE
from app.models import PredictionResult, TradeCalendar
from app.predictors import MODEL_REGISTRY, ModelOutput

TZ = ZoneInfo("Asia/Shanghai")


def next_trade_date(session: Session, after: date) -> date:
    """下一交易日（⑨）：官方/推断日历 → 兜底跳过周末"""
    row = session.execute(
        select(TradeCalendar.trade_date)
        .where(
            TradeCalendar.is_open.is_(True),
            TradeCalendar.trade_date > after,
        )
        .order_by(TradeCalendar.trade_date)
        .limit(1)
    ).first()
    if row:
        return row[0]
    d = after + timedelta(days=1)
    while d.weekday() >= 5:  # Sat/Sun
        d += timedelta(days=1)
    return d


def merge_model_weights(
    cfg_weights: dict[str, float],
    db_weights: dict[str, float] | None,
) -> dict[str, float]:
    """权重合并（CL-20261129-06）：DB 月更优先，但**不得给 config 明示 <=0 的模型提权**。

    背景：``config/cloud.yaml`` 用 ``xgb_pool: 0.0`` 表达"仅注册、不给权重"，
    但 ``model_weights`` 月更会对回测中出现过的每个模型回写权重（实测 xgb_pool=0.2333），
    而旧实现是无条件 ``weights.update(db_w)``，于是 config 的 0.0 被静默覆盖——
    "不给权重"的声明在生产上从未生效。

    规则：config 显式声明 ``<=0`` 视为**否决权（veto）**，DB 不得推翻；其余仍以 DB 为准。
    """
    merged = {k: float(v) for k, v in (cfg_weights or {}).items()}
    for name, w in (db_weights or {}).items():
        base = merged.get(name)
        if base is not None and float(base) <= 0.0:
            continue  # config 否决：保持 <=0，不采纳 DB 值
        merged[name] = float(w)
    return merged


def _log_shadow_predictions(
    session: Session,
    *,
    data_as_of: date | None,
    target_date: date,
    symbol: str,
    run_id: str,
    outputs: list[ModelOutput],
) -> list[str]:
    """把「有信号但不投票」模型的当日预测落 ``ops.model_shadow_pred``（CL-20261129-10）。

    为什么需要这张表：``xgb_pool`` 在 config 中以 ``0.0`` 仅注册（CL-20261129-06），
    ``_ensemble`` 已按 veto 把它排除出 ``voting``（CL-20261129-07），但它在
    ``_run_models`` 里**仍然真的算出了 p_up**。此前这份每日预测落库时被丢弃，
    「零权重模型是否在漂移」只能靠周更回测间接推断（最迟滞后 7 天）。

    这里只做一件事：把已经在内存里的结果留下来，供次日用真实收盘结算。
    **不回填历史**——用当前部署权重回打历史含训练集重叠，准确率系统性虚高，
    恰好会掩盖漂移（告警失效方向最坏的一种）。

    旁路语义：任何异常只记日志并回滚影子语句，绝不影响已提交的预测主记录。
    """
    if not outputs or data_as_of is None or session is None:
        return []
    rows = []
    for o in outputs:
        # p_up 优先用模型原始值；缺失时由 direction/prob 反推（精度略降但可用）
        p_up = o.p_up if o.p_up is not None else (
            float(o.prob) if o.direction == "up" else 1.0 - float(o.prob))
        rows.append({
            "as_of_date": data_as_of,
            "target_date": target_date,
            "symbol": symbol,
            "model": o.name,
            "p_up": round(float(p_up), 4),
            "pred_dir": o.direction,
            "run_id": run_id,
            "caliber": get_settings().yaml.backtest.label_metric,
        })
    try:
        session.execute(
            text(
                """
                INSERT INTO ops.model_shadow_pred
                    (as_of_date, target_date, symbol, model,
                     p_up, pred_dir, run_id, caliber)
                VALUES
                    (:as_of_date, :target_date, :symbol, :model,
                     :p_up, :pred_dir, :run_id, :caliber)
                ON CONFLICT (as_of_date, symbol, model) DO UPDATE
                   SET target_date = EXCLUDED.target_date,
                       p_up        = EXCLUDED.p_up,
                       pred_dir    = EXCLUDED.pred_dir,
                       run_id      = EXCLUDED.run_id,
                       caliber     = EXCLUDED.caliber,
                       created_at  = now()
                """
            ),
            rows,
        )
        session.commit()
        return [r["model"] for r in rows]
    except Exception as exc:  # noqa: BLE001 —— 监控旁路，不得影响预测主链路
        try:
            session.rollback()
        except Exception:  # noqa: BLE001, S110
            pass
        logger.warning(
            f"[predict] 影子预测落库失败（不影响预测）: "
            f"{type(exc).__name__}: {str(exc)[:200]}"
        )
        return []


def _ensemble(
    symbol: str,
    state: str,
    outputs: list[ModelOutput],
    weights: dict[str, float],
    run_id: str,
    target_date: date,
    as_of_ts: datetime,
    source: str,
    features: dict,
    hurst: float | None,
    sampen: float | None,
    model_errors: list[str],
    save: bool,
    session: Session | None,
    data_as_of: date | None = None,
) -> dict:
    """加权投票 + 分位融合 → §5.3 契约

    ``data_as_of``：预测所依据数据的**截止交易日**（= 特征快照最后一日）。
    与 ``as_of_ts.date()`` 不同——后者是"跑计算的墙钟日"，盘后或周末运行时会
    比数据截止日大 1~3 天。影子预测表按数据截止日结算，故必须显式传入；
    为 None 时跳过影子落库（宁缺不错）。
    """
    # §18.2（v1.3）：未发信号模型（如 reversal 门控内）不参与投票与幅度融合
    active = [o for o in outputs if o.signaled]
    if not active:
        raise ValueError(f"{symbol} 无可用模型输出: {model_errors}")

    # CL-20261129-07：权重 <=0 的模型不得参与**任何**融合。
    # 旧实现只按 signaled 过滤，权重 0 仅在方向投票里乘 0 失效，但仍以中位数
    # 污染 ret_point/ret_low/ret_high 与 vol 三件套（pooled 分类器恒返回
    # ret_point=0.0，会把幅度中位数系统性拉向 0）。
    voting = [o for o in active if float(weights.get(o.name, 1.0)) > 0.0]
    if not voting:
        raise ValueError(
            f"{symbol} 无正权重模型可融合: signaled={[o.name for o in active]}"
        )
    zero_weight = [o.name for o in active if o not in voting]

    # 方向加权投票（⑫ 涨/跌二分类）
    up_w = 0.0
    total_w = 0.0
    for o in voting:
        w = float(weights.get(o.name, 1.0))
        total_w += w
        up_w += w * (o.prob if o.direction == "up" else 1 - o.prob)
    p_up = up_w / total_w if total_w > 0 else 0.5
    direction = "up" if p_up >= 0.5 else "down"
    direction_prob = p_up if direction == "up" else 1 - p_up

    # 幅度分位融合：中位数点估计 + 中位数 P5/P95（仅 signaled 且正权重模型）
    points = sorted(o.ret_point for o in voting)
    lows = sorted(o.ret_low for o in voting)
    highs = sorted(o.ret_high for o in voting)
    ret_point = points[len(points) // 2]
    ret_low = lows[len(lows) // 2]
    ret_high = highs[len(highs) // 2]

    # §18.7（v1.3.2）M6c：波动率三件套——取有 vol_forecast 的模型中位数
    vols = [o for o in voting if o.vol_forecast is not None]
    vol_point = vol_low = vol_high = None
    if vols:
        vol_point = float(sorted(o.vol_forecast for o in vols)[len(vols) // 2])
        vol_low = float(sorted(o.vol_low for o in vols if o.vol_low is not None)[
            max(0, len([o for o in vols if o.vol_low is not None]) // 2)
        ]) if any(o.vol_low is not None for o in vols) else None
        vol_high = float(sorted(o.vol_high for o in vols if o.vol_high is not None)[
            max(0, len([o for o in vols if o.vol_high is not None]) // 2)
        ]) if any(o.vol_high is not None for o in vols) else None

    # 置信度：方向概率 + 样本熵修正（低熵更可信，M3 完整化）
    base_conf = (direction_prob - 0.5) * 2  # [0,1]
    conf = base_conf
    if sampen is not None:
        # 样本熵高（不可预测）→ 折减；样本熵范围经验 [0.2, 2.5]
        entropy_factor = max(0.5, 1.0 - max(0.0, sampen - 1.0) * 0.3)
        conf *= entropy_factor
    confidence = round(min(max(conf, 0.0), 0.99), 4)

    out = {
        "schema_version": 1,
        "symbol": symbol,
        "target_date": target_date.isoformat(),
        "as_of": as_of_ts.isoformat(),
        "run_id": run_id,
        "caliber": get_settings().yaml.backtest.label_metric,  # §17 工单①：口径声明
        "direction": direction,
        "direction_prob": round(float(direction_prob), 4),
        "ret_point": round(float(ret_point), 4),
        "ret_low": round(float(ret_low), 4),
        "ret_high": round(float(ret_high), 4),
        "confidence": confidence,
        # §18.7（v1.3.2）M6c：波动率预测（σ_t + |ret| P5/P95）；无 GARCH 时为 null
        "vol_point": round(vol_point, 4) if vol_point is not None else None,
        "vol_low": round(vol_low, 4) if vol_low is not None else None,
        "vol_high": round(vol_high, 4) if vol_high is not None else None,
        "participated_models": [o.name for o in voting],
        "signaled": {o.name: o.signaled for o in outputs if not o.signaled},  # §18.2 门控留痕
        "state": state,
        # 附加诊断（非契约字段，便于看板/排查）
        "_meta": {
            "source": source,
            "zero_weight_signaled": zero_weight,  # CL-20261129-07：信号有效但权重<=0，未参与融合
            "hurst": round(hurst, 4) if hurst is not None else None,
            "sample_entropy": round(sampen, 4) if sampen is not None else None,
            "model_errors": model_errors,
            "features": features,
            "shadow_logged": [],   # CL-20261129-10：实际写入影子表的模型（无则空）
        },
    }

    if save and session is not None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        values = {
            "run_id": run_id,
            "symbol": symbol,
            "target_date": target_date,
            "as_of_date": as_of_ts.date(),
            "as_of_ts": as_of_ts,
            "model_set": get_settings().yaml.predict.model_set,
            "direction": direction,
            "direction_prob": round(direction_prob, 4),
            "ret_point": round(ret_point, 4),
            "ret_low": round(ret_low, 4),
            "ret_high": round(ret_high, 4),
            "confidence": confidence,
            "vol_point": round(vol_point, 4) if vol_point is not None else None,   # §18.7
            "vol_low": round(vol_low, 4) if vol_low is not None else None,
            "vol_high": round(vol_high, 4) if vol_high is not None else None,
            "state": state,
            "participated_models": [o.name for o in voting],
            "schema_version": 1,
            "caliber": get_settings().yaml.backtest.label_metric,  # §17 工单①
        }
        stmt = pg_insert(PredictionResult).values(**values)
        # 2026-10-23 事故修复：run_id 的日期部分取自数据 as_of 日（sector 路径为
        # `as_of_date or dates[-1]`）。一旦该数据冻结（退役板块 financial 的指数停在
        # 2026-09-11），日期部分就恒为旧值，run_id 只剩"时刻"这一位唯一——每日同时刻
        # 开跑即跨天撞主键（UniqueViolation → 事务中止 → 同批 50 品种全灭）。
        # 改为冲突即更新：同 (run_id, symbol) 重跑是幂等覆盖，不再炸掉整批。
        stmt = stmt.on_conflict_do_update(
            index_elements=["run_id", "symbol"],
            set_={k: stmt.excluded[k] for k in values if k not in ("run_id", "symbol")},
        )
        session.execute(stmt)
        session.commit()

        # CL-20261129-10：影子预测（零权重但有信号的模型）。主记录已提交，
        # 这里失败只回滚影子语句，绝不连累预测落库。
        out["_meta"]["shadow_logged"] = _log_shadow_predictions(
            session,
            data_as_of=data_as_of,
            target_date=target_date,
            symbol=symbol,
            run_id=run_id,
            outputs=[o for o in active if o.name in zero_weight],
        )
    return out


def _run_models(
    symbol: str,
    state: str,
    rets,
    weights: dict,
    gate_models: dict[str, list[str]],
    dates=None,
    extra=None,
    eval_date=None,
    doi: float | None = None,
) -> tuple[list[ModelOutput], list[str]]:
    """按门控启用子集跑模型；单模型失败降级跳过"""
    enabled = gate_models.get(state) or list(MODEL_REGISTRY.keys())
    outputs: list[ModelOutput] = []
    errors: list[str] = []
    for name in enabled:
        cls = MODEL_REGISTRY.get(name)
        if cls is None:
            errors.append(f"unknown model {name}")
            continue
        try:
            m = cls()
            if name == "lstm":
                m.symbol = symbol       # LSTM 按品种加载周更权重
                m._dates = dates        # 多变量输入（§16.4 传导特征）
                m._extra = extra
                m._eval_date = eval_date  # 审计 P1：回测按 train_until<=评估日 选快照
            elif name in ("rf", "xgb", "gpr"):
                m._dates = dates        # sklearn 系特征集统一加入传导特征（§16.4）
            elif name == "reversal":
                m._doi = doi  # §18.2 Δoi 软上调（可 None）
            outputs.append(m.predict(rets, extra=extra))
        except Exception as e:
            errors.append(f"{name}: {e}")
            logger.warning(f"[predict] 模型 {name} 失败: {e}")
    return outputs, errors


def _ensemble_output(outputs: list[ModelOutput], weights: dict[str, float]) -> ModelOutput | None:
    """融合策略输出（与 §5.3 集成同规则），供回测作为 ensemble 基准"""
    # §18.2（v1.3）：仅 signaled 模型参与（reversal 门控内"无观点"被排除）
    # CL-20261129-07：权重 <=0 的模型同样排除，避免污染幅度中位数
    active = [o for o in outputs if o.signaled]
    active = [o for o in active if float(weights.get(o.name, 1.0)) > 0.0]
    if not active:
        return None
    up_w = total_w = 0.0
    for o in active:
        w = float(weights.get(o.name, 1.0))
        total_w += w
        up_w += w * (o.prob if o.direction == "up" else 1 - o.prob)
    p_up = up_w / total_w if total_w > 0 else 0.5
    direction = "up" if p_up >= 0.5 else "down"
    prob = p_up if direction == "up" else 1 - p_up
    points = sorted(o.ret_point for o in active)
    lows = sorted(o.ret_low for o in active)
    highs = sorted(o.ret_high for o in active)
    return ModelOutput(
        name="ensemble",
        direction=direction,
        prob=float(prob),
        ret_point=float(points[len(points) // 2]),
        ret_low=float(lows[len(lows) // 2]),
        ret_high=float(highs[len(highs) // 2]),
    )


def predict_symbol(
    session: Session,
    symbol: str,
    as_of_date: date | None = None,
    save: bool = True,
) -> dict:
    """单品种预测（§5.4 POST /predict + §16.3 传导特征注入）"""
    settings = get_settings()
    cfg = settings.yaml.predict

    snap = build_features(session, symbol)
    as_of_date = as_of_date or snap.last_date
    as_of_ts = datetime.now(TZ)
    run_id = f"{as_of_date:%Y%m%d}_{as_of_ts:%H%M%S}_{cfg.model_set}"
    target_date = next_trade_date(session, as_of_date)

    # ⑳ 权重来源：model_weights 表（月更）优先，回落 config 等权
    weights = dict(cfg.weights)
    try:
        from app.backtest.weights import get_model_weights

        db_w = get_model_weights(session)
        if db_w:
            # CL-20261129-06：DB 月更不得推翻 config 的 <=0 否决（xgb_pool 曾因此
            # 被静默提权至 0.2333 并参与方向投票）
            weights = merge_model_weights(weights, db_w)
    except Exception as e:
        logger.debug(f"[predict] DB 权重读取失败（回落 config）: {e}")

    # §16.3 传导特征 v1（全部滞后数据，防前视）
    tframe = pd.DataFrame()
    tmeta: dict = {}
    try:
        from app.features.transmission import build_transmission_frame, transmission_snapshot

        tframe = build_transmission_frame(session, symbol, end=as_of_date)
        tmeta = transmission_snapshot(session, symbol, end=as_of_date)
    except Exception as e:
        logger.warning(f"[predict] {symbol} 传导特征构建失败（跳过，仅用单品种特征）: {e}")

    outputs, errors = _run_models(
        symbol, snap.state, snap.rets, weights, cfg.gate_models,
        dates=snap.dates, extra=tframe, doi=snap.doi,
    )
    result = _ensemble(
        symbol=symbol,
        state=snap.state,
        outputs=outputs,
        weights=weights,
        run_id=run_id,
        target_date=target_date,
        as_of_ts=as_of_ts,
        source=snap.source,
        features=snap.features,
        hurst=snap.hurst,
        sampen=snap.sample_entropy,
        model_errors=errors,
        save=save,
        session=session,
        data_as_of=as_of_date,   # CL-20261129-10：影子表按数据截止日结算
    )
    # §16.6 v2 预留 drivers 字段（契约 v1 不变，向后兼容）
    result["drivers"] = tmeta
    result["_meta"]["transmission"] = tmeta
    logger.info(
        f"[predict] {symbol} -> {result['direction']} p={result['direction_prob']} "
        f"point={result['ret_point']} [{result['ret_low']},{result['ret_high']}] "
        f"models={result['participated_models']} state={snap.state} run={run_id}"
    )
    return result


def predict_symbols(
    session: Session,
    symbols: list[str] | None = None,
    as_of_date: date | None = None,
    save: bool = True,
) -> list[dict]:
    """批量预测（§5.4 POST /predict/batch，用于看板热力图）

    §16.1：金融期货（sector_map.active=false）默认不纳入预测范围。
    §16.2 第 3 层：先层级预测大类指数，结果作为品种级特征（sector_pred_prob）。
    """
    settings = get_settings()
    if not symbols:
        symbols = [s.symbol for s in settings.main_contracts]

    # 金融期货排除（§16.1 开关）
    from app.sectors.builder import predict_enabled_products

    allowed = set(predict_enabled_products(session))
    excluded = [s for s in symbols if s not in allowed]
    symbols = [s for s in symbols if s not in excluded]
    if excluded:
        logger.info(f"[predict] 排除非预测范围品种（§16.1）: {excluded}")

    # §16.2 第 3 层：层级预测（大类指数先行，落库 IDX:*，品种预测读取）
    try:
        predict_sector_indices(session, as_of_date=as_of_date)
    except Exception as e:
        logger.warning(f"[predict] 层级预测（大类指数）失败，sector_pred_prob 置空: {e}")

    results: list[dict] = []
    for sym in symbols:
        try:
            results.append(
                predict_symbol(session, sym, as_of_date=as_of_date, save=save)
            )
        except Exception as e:
            logger.warning(f"[predict] {sym} 失败: {e}")
            results.append({"symbol": sym, "error": str(e)})
    return results


def predict_sector_indices(session: Session, as_of_date: date | None = None) -> list[dict]:
    """§16.2 第 3 层：用同一模型库预测各大类指数

    - 输入：sector_index.ret_1d 序列（合成指数收益，天然平滑无换月跳空）
    - 输出：§5.3 结构，symbol='IDX:{sector}' 落库（同 as_of 可追溯）
    - 品种级预测通过 drivers.sector_pred_prob 引用（防前视：仅用 as_of 之前数据）
    """
    from app.models import SectorIndex

    cfg = get_settings().yaml.predict
    as_of_ts = datetime.now(TZ)

    # 2026-10-23 事故修复：板块清单必须来自 sector_map（当前有效分类），**不能**取
    # SectorIndex 的 distinct——后者含已退役板块。financial 的成员是中金所股指，
    # §16.1 起剔除出采集/预测范围，其指数永远停在 2026-09-11：run_id 的日期部分
    # 随之冻结，与每日同时刻的 run_id 撞 prediction_result 主键 → 整个 predict
    # 事务中止、50 个品种全部 InFailedSqlTransaction 失败。
    # 另加陈旧闸门：仍在谱系内但指数落后过多的板块同样跳过（等不出新数据，且会
    # 写出 target_date 是一个月前的过期预测，污染品种级 sector_pred_prob 特征）。
    from app.models import SectorMap

    sectors = session.execute(
        select(SectorMap.sector).distinct().order_by(SectorMap.sector)
    ).scalars().all()
    max_stale_days = int(getattr(cfg, "sector_max_stale_days", 10) or 10)

    outputs_all: list[dict] = []
    for sector in sectors:
        rows = session.execute(
            select(SectorIndex.trade_date, SectorIndex.ret_1d)
            .where(SectorIndex.sector == sector, SectorIndex.ret_1d.is_not(None))
            .order_by(SectorIndex.trade_date.desc())
            .limit(cfg.history_bars)
        ).all()
        if len(rows) < cfg.min_bars:
            logger.info(f"[sector-predict] {sector} 指数样本 {len(rows)} 不足，跳过")
            continue
        rows = rows[::-1]
        dates = pd.Index([r[0] for r in rows])
        rets = np.asarray([float(r[1]) for r in rows])

        # trade_date 可能是 date 或 datetime（视列类型/驱动而定），统一成 date 再比
        latest = dates[-1]
        if isinstance(latest, datetime):
            latest = latest.date()
        stale_days = (as_of_ts.date() - latest).days
        if stale_days > max_stale_days:
            logger.warning(
                f"[sector-predict] {sector} 指数最新 {latest} 落后 {stale_days} 天"
                f"（阈值 {max_stale_days}），跳过预测（疑似数据源停供或板块已退役）"
            )
            continue

        # Hurst 门控（与品种同一套规则）
        from app.features.complexity import hurst_exponent, market_state, sample_entropy

        h = hurst_exponent(rets[-cfg.hurst.window:])
        sampen = sample_entropy(rets[-cfg.hurst.window:])
        state = market_state(h, cfg.hurst.trend_threshold, cfg.hurst.mean_revert_threshold)

        symbol = f"IDX:{sector}"
        as_of_d = as_of_date or dates[-1]
        run_id = f"{as_of_d:%Y%m%d}_{as_of_ts:%H%M%S}_{cfg.model_set}_idx"
        target_date = next_trade_date(session, dates[-1])

        outputs, errors = _run_models(
            symbol, state, rets, cfg.weights, cfg.gate_models,
            dates=dates, extra=None,   # 指数层无自身上游（跨板块传导 M3+ 扩展）
        )
        if not outputs:
            logger.warning(f"[sector-predict] {sector} 无可用模型输出: {errors}")
            continue

        result = _ensemble(
            symbol=symbol,
            state=state,
            outputs=outputs,
            weights=cfg.weights,
            run_id=run_id,
            target_date=target_date,
            as_of_ts=as_of_ts,
            source="sector_index",
            features={"hurst": h, "sample_entropy": sampen},
            hurst=h,
            sampen=sampen,
            model_errors=errors,
            save=True,
            session=session,
            data_as_of=dates[-1],   # CL-20261129-10：指数层同样按数据截止日结算
        )
        outputs_all.append(result)
        logger.info(
            f"[sector-predict] {symbol} -> {result['direction']} p={result['direction_prob']} "
            f"state={state} target={target_date}"
        )
    return outputs_all


def latest_sector_prediction(session: Session, sector: str) -> dict | None:
    """读取某板块最新的指数预测结果（品种级 sector_pred_prob 特征来源）"""
    symbol = f"IDX:{sector}"
    row = session.execute(
        select(PredictionResult)
        .where(PredictionResult.symbol == symbol)
        .order_by(PredictionResult.as_of_ts.desc())
        .limit(1)
    ).scalar()
    if not row:
        return None
    return {
        "direction": row.direction,
        "direction_prob": float(row.direction_prob) if row.direction_prob is not None else None,
        "target_date": row.target_date.isoformat(),
        "run_id": row.run_id,
        "state": row.state,
    }

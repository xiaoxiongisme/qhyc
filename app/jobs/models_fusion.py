"""模型重训/传导/回测/权重与 fusion 参数解析（fusion 调度本体已退役删除）。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import os
from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import logger
from app.repositories.task_repo import TaskRepository


def _fusion_params(base, key: str = "fusion_v34"):
    """把**策略注册表/config** 的 params 覆盖落到 FusionConfig 上。

    ★ 2026-11-06 接线（此前 `params_for` 生产零调用方，注册表参数无处可施）。

    口径（保证**默认逐位不变**）：
      · `params_for(key)` 默认返回 ``{}``（注册表 default_params 为空 + config 无
        `strategies` 段）→ 原样返回 `base`，生产行为与改动前**完全一致**；
      · 只有当 config 显式写了 ``strategies.<key>.params`` 才会覆盖；
      · 覆盖项必须是 FusionConfig **已有字段**（未知字段丢弃并记 error，
        避免 pydantic 静默接受拼错的参数名）；
      · 任何**非默认值**的覆盖都记 warning：融合参数是回测定稿口径，
        线上偏离必须由人确认已过回测闸门（"改配置即调参"≠"可以随便改"）。
    """
    from app.strategies.registry import params_for

    overrides = params_for(key)
    if not overrides:
        return base
    known = set()
    try:
        known = set(type(base).model_fields.keys())  # pydantic v2
    except Exception:  # noqa: BLE001 —— 非 pydantic 对象则退回 dir()
        known = {a for a in dir(base) if not a.startswith("_")}
    unknown = sorted(k for k in overrides if k not in known)
    if unknown:
        logger.error(
            f"[scheduler] strategies.{key}.params 含 FusionConfig **不存在**的字段 {unknown}"
            " → 已丢弃（防拼错参数名被静默忽略）")
        overrides = {k: v for k, v in overrides.items() if k in known}
    if not overrides:
        return base
    changed = {k: {"now": getattr(base, k, None), "new": v}
               for k, v in overrides.items() if getattr(base, k, None) != v}
    if changed:
        logger.warning(
            f"[scheduler] 融合参数被 config 覆盖：{changed} —— **已偏离回测定稿口径**，"
            "须自行确认已过回测闸门")
    try:
        return base.model_copy(update=overrides)
    except Exception:  # noqa: BLE001 —— 非 pydantic 对象则逐属性兜底
        for k, v in overrides.items():
            try:
                setattr(base, k, v)
            except Exception:  # noqa: BLE001
                logger.warning(f"[scheduler] 参数 {k} 覆盖失败（不可写）")
        return base


def _backtest_weekly_job() -> None:
    """M4 周度回测：全品种逐评估点预测 vs 真实"""
    logger.info("[scheduler] weekly backtest start")
    try:
        with session_scope() as s:
            repo = TaskRepository(s)
            run = repo.start("backtest", label="weekly")
            try:
                from app.backtest.engine import BacktestParams, backtest_symbols

                out = backtest_symbols(s, params=BacktestParams())
                ok = sum(1 for r in out if "error" not in r and "skipped" not in r)
                repo.finish(run, "success", f"{ok}/{len(out)} symbols")
                logger.info(f"[scheduler] weekly backtest done {ok}/{len(out)}")
            except Exception as e:
                repo.finish(run, "failed", str(e))
                logger.exception(f"[scheduler] weekly backtest failed: {e}")
    except Exception as e:
        logger.exception(f"[scheduler] backtest weekly job error: {e}")


def _weights_monthly_job() -> None:
    """⑳ 权重月更：按最近回测的近 60 日准确率更新 model_weights"""
    logger.info("[scheduler] monthly weight update start")
    try:
        with session_scope() as s:
            repo = TaskRepository(s)
            run = repo.start("weights_update", label="monthly")
            try:
                from app.backtest.weights import update_model_weights

                res = update_model_weights(s)
                repo.finish(run, "success", str(res))
                logger.info(f"[scheduler] weight update done: {res}")
            except Exception as e:
                repo.finish(run, "failed", str(e))
                logger.exception(f"[scheduler] weight update failed: {e}")
    except Exception as e:
        logger.exception(f"[scheduler] weights monthly job error: {e}")


def _transmission_weekly_job() -> None:
    """§16.2 第 2 层：数据驱动动态权重每周重算（corr/granger/te/var/blend）"""
    logger.info("[scheduler] transmission weekly recalc start")
    try:
        with session_scope() as s:
            repo = TaskRepository(s)
            run = repo.start("transmission_calc", label="weekly")
            try:
                from app.sectors.dynamic_weights import calc_dynamic_weights

                stats = calc_dynamic_weights(s)
                repo.finish(run, "success", str(stats)[:400])
                logger.info(f"[scheduler] transmission recalc done: {stats}")
            except Exception as e:
                repo.finish(run, "failed", str(e))
                logger.exception(f"[scheduler] transmission recalc failed: {e}")
    except Exception as e:
        logger.exception(f"[scheduler] transmission weekly job error: {e}")


def _lstm_weekly_job() -> None:
    """⑱ LSTM 周度重训：全部主连品种，权重落 /app/runtime/lstm"""
    logger.info("[scheduler] lstm weekly retrain start")
    try:
        with session_scope() as s:
            repo = TaskRepository(s)
            run = repo.start("lstm_train", label="weekly")
            try:
                from app.features.pipeline import build_features
                from app.predictors.lstm_train import _ensure_torch, train_symbol

                torch = _ensure_torch()
                settings = get_settings()
                seq_len = settings.yaml.predict.lstm.seq_len
                epochs = settings.yaml.predict.lstm.epochs
                os.environ.setdefault("LSTM_WEIGHT_DIR", settings.yaml.predict.lstm.weight_dir)

                ok, total = 0, 0
                for spec in settings.main_contracts:
                    total += 1
                    try:
                        snap = build_features(s, spec.symbol)
                        # §16.4 多变量：附加传导特征 v1
                        from app.features.transmission import build_transmission_frame

                        tframe = build_transmission_frame(s, spec.symbol, end=snap.last_date)
                        r = train_symbol(
                            torch, spec.symbol, snap.rets,
                            dates=snap.dates, extra=tframe,
                            seq_len=seq_len, epochs=epochs,
                        )
                        ok += 1 if "error" not in r and "skipped" not in r else 0
                    except Exception as e:
                        logger.warning(f"[lstm] {spec.symbol} 训练失败: {e}")
                repo.finish(run, "success", f"{ok}/{total} symbols")
                logger.info(f"[scheduler] lstm weekly retrain done {ok}/{total}")
            except Exception as e:
                repo.finish(run, "failed", str(e))
                logger.exception(f"[scheduler] lstm weekly retrain failed: {e}")
    except Exception as e:
        logger.exception(f"[scheduler] lstm weekly job error: {e}")

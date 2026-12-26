"""S2 人工信号独立账本 tick/plan/review handler。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


from datetime import datetime
from app.core.db import session_scope
from app.core.logging import logger
from app.jobs.notify_format import (
    is_trading_day,
)
from app.jobs.runtime import (
    _SH_TZ,
)


def _s2_manual_tick_job() -> None:
    """CL-20261206-07：人工信号5分钟主循环；不写task_run、不接券商、不碰SIM。"""
    from app.strategies.five_min import manual

    with session_scope() as s:
        cfg = manual.get_setting(s)
        if not cfg["enabled"]:
            logger.debug("[scheduler] S2人工信号未启用 → 跳过")
            return
        if not manual.valid_base_url(cfg["public_base_url"]):
            raise RuntimeError("[fail-loud] S2人工信号已启用但回执地址非法")
        res = manual.scan_and_notify(s, now=datetime.now(_SH_TZ))
    logger.info(f"[scheduler] S2人工信号 tick={res}")


def _s2_manual_plan_job() -> None:
    """CL-20261206-07：20:45夜盘前/08:45日盘前候选计划，不是下单指令。"""
    from app.strategies.five_min import manual

    now = datetime.now(_SH_TZ)
    if now.weekday() >= 5:
        return
    if not is_trading_day(now):
        return
    try:
        with session_scope() as s:
            res = manual.build_plan(s, now=now)
    except Exception as exc:  # noqa: BLE001 —— 真实失败必须冒泡，禁止假绿
        logger.exception(f"[scheduler] S2人工盘前计划失败: {exc}")
        raise
    logger.info(f"[scheduler] S2人工盘前计划={res}")
    if not res.get("sent") and res.get("via") == "none":
        raise RuntimeError("[fail-loud] S2人工盘前计划未送达")


def _s2_manual_review_job() -> None:
    """CL-20261206-07：收盘复盘与记录上传提醒。"""
    from app.strategies.five_min import manual

    now = datetime.now(_SH_TZ)
    if now.weekday() >= 5 or not is_trading_day(now):
        return
    try:
        with session_scope() as s:
            res = manual.build_review(s, now=now)
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[scheduler] S2人工复盘失败: {exc}")
        raise
    logger.info(f"[scheduler] S2人工复盘={res}")
    if not res.get("sent") and res.get("via") == "none":
        raise RuntimeError("[fail-loud] S2人工复盘未送达")

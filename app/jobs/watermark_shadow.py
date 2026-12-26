# -*- coding: utf-8 -*-
"""S5 · 5m 数据水位触发影子实验组（CL-20261226-41，旁路落库，绝不替换生产 job）。

边界（总方案 §1.4 / §1.5 S5 硬约束）：
  1. 影子实验组只写 ``ops.shadow_watermark_log``（触发时刻、覆盖率、产出信号快照），
     **不替换**生产 ``five_min_s2_scan`` 等墙钟 job、**绝不调用** ``submit_sim_order``
     或 ``_submit_five_min_sim_order`` 下单、**绝不反写**生产信号/计划表；
  2. 状态机 IDLE → WATCHING：
     - IDLE 态（非目标桶刚闭合窗口 / 已完成桶）纯内存判断，**零 SQL**；
     - 仅当 ``is_trading_bucket(t_close)`` 为 True 才进 WATCHING：
       排除 ``is_session_close_boundary``（10:15 / 11:30 / 15:00 / 02:30），
       因此 11:30–13:30 午休、02:30 夜盘收盘后等非交易段根本不会进 WATCHING；
     - WATCHING 态由 2s ``IntervalTrigger`` 驱动：每 2s 一次轻探针
       （单行 ``ops.bar_synth_watermark`` 主键查水位 + 目标桶 ``l1_mkt.bar_5m``
       符号覆盖数），带 1s ``statement_timeout``；探针超时/DB 异常只记 warning
       等下一拍，绝不抛 ``failed`` 污染策略扫描失败率；
     - 覆盖率 ≥ ``EXPECTED_RATIO``（0.95）且合成水位 ``covered_until >= t_close``
       → 立即落 ``status='triggered', reason='watermark_ready'``，并在白盘 S2 时段
       用只读 ``scan_once`` 产出信号摘要快照（不下单）；
     - 到 ``deadline_s``（日盘 90s、夜盘 120s）仍未达标 → 落 ``status='skipped'``、
       ``reason='watermark_timeout'``（不写 ``failed``）；同一 ``session_kind``
       连续 3 桶超时写结构化 warning 日志与 ``meta.consecutive_timeouts``；
  3. 进程重启防补跑：只观察刚闭合 ``t_close`` 后 ``[0, deadline+5s]`` 内的活桶，
     重启后不会回头补跑陈旧桶；同一 ``(job_id, t_close)`` 由表级 UNIQUE 约束幂等。

样本门槛：连续 **10 个交易日**（覆盖 11:30 午休边界、夜盘跨午夜、周一开盘）影子数据
收集满后，由用户拍板是否切换生产触发器（本 CL 不含任何生产触发器切换代码）。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.db import session_scope
from app.core.logging import logger
from app.jobs.runtime import _switch_on

JOB_ID = "five_min_s2_watermark_shadow"
SWITCH_KEY = "five_min_s2_watermark_shadow_enabled"
ENV_SWITCH = "QHYC_WM_SHADOW_ENABLED"
DAY_DEADLINE_S = 90.0
NIGHT_DEADLINE_S = 120.0
EXPECTED_RATIO = 0.95
PROBE_TIMEOUT_SQL = "SET LOCAL statement_timeout = '1s'"
SH_TZ = ZoneInfo("Asia/Shanghai")

#: 非阻塞执行锁：APScheduler 2s 触发若遇上一轮影子扫描未结束，本拍直接让位不堆积。
_RUN_LOCK = threading.Lock()
#: 已落库完成的桶缓存（有界），完成后本桶后续 2s tick 零 SQL 直接返回。
_DONE_BUCKETS: set[str] = set()

_PROBE_SQL = text("""
SELECT
  (SELECT covered_until FROM ops.bar_synth_watermark WHERE key = 'l1_bar_synth') AS covered_until,
  (SELECT count(DISTINCT symbol) FROM l1_mkt.bar_5m
    WHERE bucket = :tb AND symbol = ANY(:syms)) AS ready_syms
""")


def is_trading_bucket(t_close: datetime) -> bool:
    """该 5m 桶终点是否为真实交易中的闭合桶（休市/午休/收盘边界返回 False）。"""
    from app.ingest.trading_window import (
        is_bucket_close_boundary, is_session_close_boundary,
    )
    if t_close is None or t_close.minute % 5 != 0 or t_close.second != 0:
        return False
    tb = t_close if t_close.tzinfo is not None else t_close.replace(tzinfo=SH_TZ)
    tb = tb.astimezone(SH_TZ)
    if not is_bucket_close_boundary(tb):
        return False
    # 10:15 小节休市、11:30 午休收盘、15:00 日盘收盘、02:30 夜盘收盘：不进 WATCHING
    if is_session_close_boundary(tb):
        return False
    try:
        from app.jobs.notify_format import is_trading_day
        return bool(is_trading_day(tb))
    except Exception as exc:  # noqa: BLE001 —— 日历不可用时影子按工作日兜底并留痕
        logger.warning(f"[S5-SHADOW] 交易日历查询异常退化为星期判断: {type(exc).__name__}: {exc}")
        return tb.weekday() < 5


def session_kind_of(tb: datetime) -> str:
    return "night" if (tb.hour >= 21 or tb.hour < 3) else "day"


def deadline_for(tb: datetime) -> float:
    return NIGHT_DEADLINE_S if session_kind_of(tb) == "night" else DAY_DEADLINE_S


def probe_watermark(session, tb: datetime, symbols: list[str]) -> dict[str, Any]:
    """在调用方事务内设置 1s 超时后执行轻探针（纯 SELECT，不写任何表）。"""
    session.execute(text(PROBE_TIMEOUT_SQL))
    t0 = time.perf_counter()
    row = session.execute(_PROBE_SQL, {"tb": tb, "syms": list(symbols)}).first()
    probe_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    cov_dt = row[0] if row is not None else None
    ready_syms = int(row[1] or 0) if row is not None else 0
    n_exp = max(1, len(symbols))
    coverage = round(min(1.0, ready_syms / n_exp), 4)
    wm_reach = bool(cov_dt is not None and cov_dt >= tb)
    return {
        "probe_ms": probe_ms,
        "ready_syms": ready_syms,
        "expected_syms": len(symbols),
        "coverage": coverage,
        "watermark_reached": wm_reach,
        "covered_until": cov_dt.isoformat() if cov_dt is not None else None,
        "ready": wm_reach and coverage >= EXPECTED_RATIO,
    }


def _shadow_scan_snapshot(tb: datetime, now: datetime) -> dict[str, Any]:
    """白盘 S2 时段内调用只读 ``scan_once`` 提取信号摘要；绝不下单、绝不写生产表。"""
    from app.ingest.trading_window import is_hourly_collection_allowed
    from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS
    from app.strategies.five_min.runner import scan_once, session_now_ok

    if not (is_hourly_collection_allowed(now) and session_now_ok(now, S2_PRESET)):
        return {"mode": "coverage_only_non_s2_session", "intents": []}
    with session_scope() as s:
        intents = scan_once(
            s, symbols=S2_SYMBOLS, cfg=S2_PRESET,
            pool_id="5m-s2-shadow", now=now,
        ) or []
    items = []
    for it in intents[:100]:
        sig = it.get("signal") or {}
        items.append({
            "symbol_continuous": it.get("symbol_continuous"),
            "status": it.get("status"),
            "side": sig.get("side"),
            "dt": str(sig.get("dt") or ""),
            "entry_px": it.get("entry_px"),
        })
    return {"mode": "s2_readonly_scan", "count": len(intents), "intents": items}


def _record_result(tb: datetime, now: datetime, status: str, reason: str,
                   probe: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """写旁路表 ops.shadow_watermark_log（唯一写库动作，ON CONFLICT 幂等）。"""
    sk = session_kind_of(tb)
    lag_ms = max(0, int(round((now - tb).total_seconds() * 1000.0)))
    extra: dict[str, Any] = {
        "probe_seq_interval_s": 2,
        "expected_ratio": EXPECTED_RATIO,
        "tr_ver": "s5_watermark_shadow",
    }
    if status == "skipped" and reason == "watermark_timeout":
        # 同一 session_kind 最近已完成桶的连续超时数（含本次，由调用方查最近 2 条 + 本次）
        with session_scope() as s:
            recent = s.execute(text(
                "SELECT reason FROM ops.shadow_watermark_log "
                "WHERE job_id = :jid AND session_kind = :sk AND t_close < :tb "
                "ORDER BY t_close DESC LIMIT 2"
            ), {"jid": JOB_ID, "sk": sk, "tb": tb}).all()
        streak = 1
        for (r,) in recent:
            if r == "watermark_timeout":
                streak += 1
            else:
                break
        extra["consecutive_timeouts"] = streak
        if streak >= 3:
            logger.warning(
                f"[S5-WATERMARK-TIMEOUT-STREAK] session_kind={sk} 连续 {streak} 桶 "
                f"watermark_timeout（最近桶 {tb:%F %T} coverage={probe['coverage']}）"
            )
    meta = {**probe, **extra}
    with session_scope() as s:
        s.execute(text("""
            INSERT INTO ops.shadow_watermark_log
                (job_id, t_close, detected_at, elapsed_from_close_ms, probe_ms,
                 status, reason, coverage, session_kind, signal_snapshot, meta)
            VALUES
                (:jid, :tb, :det, :lag_ms, :pms, :st, :rs, :cov, :sk,
                 CAST(:snap AS jsonb), CAST(:meta AS jsonb))
            ON CONFLICT (job_id, t_close) DO NOTHING
        """), {
            "jid": JOB_ID, "tb": tb, "det": now, "lag_ms": lag_ms,
            "pms": probe["probe_ms"], "st": status, "rs": reason,
            "cov": probe["coverage"], "sk": sk,
            "snap": json.dumps(snapshot, ensure_ascii=False, default=str),
            "meta": json.dumps(meta, ensure_ascii=False, default=str),
        })


def _mark_done(key: str) -> None:
    _DONE_BUCKETS.add(key)
    if len(_DONE_BUCKETS) > 512:
        for k in sorted(_DONE_BUCKETS)[:256]:
            _DONE_BUCKETS.discard(k)


def run_shadow_tick(now: datetime | None = None) -> str:
    """执行一次 2s 心跳；返回状态标签供单测与日志观测（APScheduler 入口不带参调用）。"""
    if not _switch_on(SWITCH_KEY, ENV_SWITCH, default=True):
        return "switch_off"
    if not _RUN_LOCK.acquire(blocking=False):
        return "locked_skip"
    try:
        now = now or datetime.now(SH_TZ)
        if now.tzinfo is None:
            now = now.replace(tzinfo=SH_TZ)
        now = now.astimezone(SH_TZ)
        from app.data.bar5m_gate import floor_5m
        tb = floor_5m(now)
        if tb.tzinfo is None:
            tb = tb.replace(tzinfo=SH_TZ)
        tb_key = tb.isoformat()
        if tb_key in _DONE_BUCKETS:
            return "already_done"
        if not is_trading_bucket(tb):
            return "idle_non_trading_bucket"
        lag_s = (now - tb).total_seconds()
        deadline = deadline_for(tb)
        # 只观察刚闭合窗口内的活桶，重启后绝不回头补跑陈旧桶
        if lag_s < 0 or lag_s > deadline + 5.0:
            return "idle_outside_window"

        from app.strategies.five_min.indicators import S2_SYMBOLS
        try:
            with session_scope() as s:
                probe = probe_watermark(s, tb, list(S2_SYMBOLS))
        except Exception as exc:  # noqa: BLE001 —— 1s 超时/瞬断不记 failed，下一拍重试
            logger.warning(f"[S5-SHADOW] 水位轻探针异常（下拍重试）: {type(exc).__name__}: {exc}")
            return "probe_error_retry"

        if probe["ready"]:
            try:
                snapshot = _shadow_scan_snapshot(tb, now)
            except Exception as exc:  # noqa: BLE001 —— 影子扫描异常只入快照，绝不抛 failed
                logger.warning(f"[S5-SHADOW] 影子 scan_once 异常（仅记快照）: {type(exc).__name__}: {exc}")
                snapshot = {"mode": "s2_readonly_scan", "scan_error": f"{type(exc).__name__}: {str(exc)[:200]}",
                            "intents": []}
            _record_result(tb, now, "triggered", "watermark_ready", probe, snapshot)
            _mark_done(tb_key)
            return "triggered_watermark_ready"

        if lag_s >= deadline:
            _record_result(tb, now, "skipped", "watermark_timeout", probe, {"intents": []})
            _mark_done(tb_key)
            return "skipped_watermark_timeout"

        return "watching"  # WATCHING 中未达标也未到 deadline → 等 2s 后下一拍
    finally:
        _RUN_LOCK.release()


def _five_min_s2_watermark_shadow_job() -> None:
    """APScheduler 入口（JobCatalog job_id='five_min_s2_watermark_shadow'）。"""
    run_shadow_tick()

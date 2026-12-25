# -*- coding: utf-8 -*-
"""采集侧取数元数据旁路记录器（CL-20261226-06）。

背景
----
盘立方单组回测响应披露 ``history_exhaustion`` / ``correction_count`` /
``data_range_policy`` 三个取数元数据；qhyc 采集侧此前只有
``ops.l0_ingest_audit`` 的候选/写入/跨源跳过计数，没有「窗口是否耗尽、
同源修订了多少行、用的是实际 K 线还是交易日历」的机器证据。

本模块把这三个字段以**qhyc 原生口径**落到旁路表
``ops.collect_range_metadata``：

* ``history_exhaustion``：源窗口是否触顶（如 akshare 1min 硬上限 1024 根）；
  0=未触顶，>=1=触顶或显式标记的耗尽窗口数；
* ``correction_count``：同源近 7 天 ``ON CONFLICT DO UPDATE`` 实际修订行数
  （新浪 1min 非落定数据会被后续拉取修订，CL-20261215-17）；
* ``data_range_policy``：``actual_bars``（按实际返回 K 线、不造日历）/
  ``calendar_forced``（显式按日历补齐）/ ``unknown``。

边界
----
* 与盘立方账号权限零耦合：qhyc 采集主源为 akshare，无智策权限照常运行；
* 独立事务、写失败只记日志，绝不改变主采集链返回值或异常语义；
* 只写 ``ops.collect_range_metadata``，不反写任何行情或交易主表。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from app.core.logging import logger

_INSERT = text(
    "INSERT INTO ops.collect_range_metadata "
    " (chain, collect_key, source, symbol, requested_lo, requested_hi, "
    "  actual_lo, actual_hi, bar_count, completed_windows, "
    "  history_exhaustion, correction_count, data_range_policy, extra) "
    "VALUES (:chain, :collect_key, :source, :symbol, :requested_lo, "
    "        :requested_hi, :actual_lo, :actual_hi, :bar_count, "
    "        :completed_windows, :history_exhaustion, :correction_count, "
    "        :data_range_policy, CAST(:extra AS jsonb))"
)

POLICY_ACTUAL_BARS = "actual_bars"
POLICY_CALENDAR_FORCED = "calendar_forced"
POLICY_UNKNOWN = "unknown"
VALID_POLICIES = frozenset(
    (POLICY_ACTUAL_BARS, POLICY_CALENDAR_FORCED, POLICY_UNKNOWN)
)


def infer_exhaustion(bar_count: int, source_cap: int | None) -> int:
    """源窗口触顶判定（宽松，仅作披露，不阻断采集）。

    ``source_cap`` 未知时返回 0；已知且实际根数达到 98% 上限时记 1。
    """
    if not source_cap or source_cap <= 0:
        return 0
    return 1 if int(bar_count) >= int(source_cap * 0.98) else 0


def record_range_meta(
    *,
    chain: str,
    collect_key: str,
    source: str | None = None,
    symbol: str | None = None,
    requested_lo: Any = None,
    requested_hi: Any = None,
    actual_lo: Any = None,
    actual_hi: Any = None,
    bar_count: int = 0,
    completed_windows: int = 0,
    history_exhaustion: int = 0,
    correction_count: int = 0,
    data_range_policy: str = POLICY_ACTUAL_BARS,
    extra: dict[str, Any] | None = None,
) -> bool:
    """写一条取数元数据（独立事务，失败只记日志，返回是否写入成功）。"""
    policy = data_range_policy if data_range_policy in VALID_POLICIES else POLICY_UNKNOWN
    try:
        from app.core.db import get_engine

        with get_engine().begin() as conn:
            conn.execute(
                _INSERT,
                {
                    "chain": str(chain),
                    "collect_key": str(collect_key),
                    "source": source,
                    "symbol": symbol,
                    "requested_lo": requested_lo,
                    "requested_hi": requested_hi,
                    "actual_lo": actual_lo,
                    "actual_hi": actual_hi,
                    "bar_count": int(bar_count or 0),
                    "completed_windows": int(completed_windows or 0),
                    "history_exhaustion": max(0, int(history_exhaustion or 0)),
                    "correction_count": max(0, int(correction_count or 0)),
                    "data_range_policy": policy,
                    "extra": json.dumps(extra or {}, ensure_ascii=False, default=str),
                },
            )
        return True
    except Exception as e:  # noqa: BLE001 —— 旁路元数据失败不得影响行情采集
        logger.warning(
            f"[collect_meta] 写 ops.collect_range_metadata 失败（不影响采集）: "
            f"{type(e).__name__}: {e}"
        )
        return False


__all__ = [
    "POLICY_ACTUAL_BARS", "POLICY_CALENDAR_FORCED", "POLICY_UNKNOWN",
    "VALID_POLICIES", "infer_exhaustion", "record_range_meta",
]

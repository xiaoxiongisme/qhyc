# -*- coding: utf-8 -*-
"""CL-20261206-03 · 真实合约 5m 参考价。

连续合约价只能用于策略触发判定；给真实合约下 MARKET/LIMIT 前必须读取 contract 层，
不得把 888 连续价声明成真实合约 raw 价格。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text


def load_contract_5m_close(session, real_symbol: str, *, bar_ts: datetime) -> float:
    """读取真实合约完整 5m 桶末分钟收盘价；缺根/无数据 fail-loud。"""
    rows = session.execute(text(
        """
        SELECT DISTINCT ts, close FROM l0_raw.minute_bar
         WHERE layer='contract' AND symbol=:symbol
           AND ts > :lo AND ts <= :hi
         ORDER BY ts
        """), {"symbol": real_symbol, "lo": bar_ts - timedelta(minutes=5),
               "hi": bar_ts}).all()
    if len(rows) != 5:
        raise ValueError(
            f"[fail-loud] {real_symbol} contract 5m 桶不完整：{bar_ts} 仅 {len(rows)}/5 根")
    px = float(rows[-1][1])
    if px <= 0:
        raise ValueError(f"[fail-loud] {real_symbol} contract 5m 收盘价非法：{px}")
    return px

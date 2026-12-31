# -*- coding: utf-8 -*-
"""CL-20261206-03 · 真实合约 5m 参考价。

连续合约价只能用于策略触发判定；给真实合约下 MARKET/LIMIT 前必须读取 contract 层，
不得把 888 连续价声明成真实合约 raw 价格。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text


def candidate_contract_buckets(latest_dt: datetime, *, max_buckets: int = 6) -> list[datetime]:
    """返回与 latest_dt 同会话的真实交易 5m 桶终点（最多 max_buckets 个）。

    CL-20261231-01：旧实现按自然时间 ``latest_dt - 5*back`` 回退 6 桶，
    在午后首桶 13:35 时 13:30/13:25/.../13:10 全部落在 11:30~13:30 午休，
    既把休市空桶误计为「合约桶不完整」，又可能跨休市取 2 小时前的陈旧价
    发平仓单。本函数按 :func:`app.ingest.trading_window.is_bucket_close_boundary`
    枚举真实交易桶，遇到休市桶即止，绝不跨会话回看。
    """
    from app.ingest.trading_window import is_bucket_close_boundary

    out: list[datetime] = []
    cur = latest_dt
    for _ in range(max(1, int(max_buckets))):
        if not is_bucket_close_boundary(cur):
            break
        out.append(cur)
        cur = cur - timedelta(minutes=5)
    return out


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

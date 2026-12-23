# -*- coding: utf-8 -*-
"""流畅趋势策略的数据读取层（唯一碰数据库的模块，CL-20261223-05）。

口径真源
--------
* 保证金率：``l3_ref.flow_margin_snapshot``（用户桌面 xlsx 快照，38 品种）；
  缺失即 fail-loud，禁止回退统一 10% 或数据库多空分开均值。
* 换月事件：``l3_ref.v_plf_mi_roll_events``（真实引用 ``plf_mi_map``，vol_max K=2）；
  新旧合约收盘价取 ``l0_raw.contract_daily``（按 version/created_at 取最新）。
* 分档画像：``l3_ref.flow_roll_gap_profile``（38 品种 gap_p90 与建议 W）。
* 小时线：``l1_mkt.bar_60m`` 会话网格；**禁止** ``date_trunc('hour', ...)`` 现算。
* 交易日序列：``l3_ref.plf_mi_map`` 的 distinct trade_date（窗口化，不碰大表全表扫）。

所有查询窗口化，禁止对 ``l0_raw.minute_bar`` 做全表 GROUP BY（历史 OOM 事故）。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Sequence

import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.strategies.flow.roll_overlay import RollEvent


def load_margin_rates(session: Session, products: Iterable[str] | None = None) -> dict[str, float]:
    """从用户快照表读保证金率；缺品种 fail-loud。"""
    sql = "SELECT variety_code, margin_rate FROM l3_ref.flow_margin_snapshot"
    params: dict[str, Any] = {}
    if products is not None:
        prods = sorted(set(products))
        if not prods:
            return {}
        sql += " WHERE variety_code = ANY(:prods)"
        params["prods"] = prods
    rows = session.execute(text(sql), params).fetchall()
    return {str(p): float(v) for p, v in rows}


def load_gap_profile(session: Session, products: Iterable[str] | None = None) -> dict[str, float]:
    """读品种换月价差 90 分位（小数）。"""
    sql = "SELECT product, gap_p90 FROM l3_ref.flow_roll_gap_profile"
    params: dict[str, Any] = {}
    if products is not None:
        prods = sorted(set(products))
        if not prods:
            return {}
        sql += " WHERE product = ANY(:prods)"
        params["prods"] = prods
    rows = session.execute(text(sql), params).fetchall()
    return {str(p): float(v) for p, v in rows if v is not None}


def load_trading_days(
    session: Session,
    start: date | None = None,
    end: date | None = None,
) -> list[date]:
    """交易日全集（由影子映射表派生，窗口化查询）。"""
    sql = "SELECT DISTINCT trade_date FROM l3_ref.plf_mi_map WHERE 1=1"
    params: dict[str, Any] = {}
    if start is not None:
        sql += " AND trade_date >= :s"
        params["s"] = start
    if end is not None:
        sql += " AND trade_date <= :e"
        params["e"] = end
    sql += " ORDER BY 1"
    return [r[0] for r in session.execute(text(sql), params).fetchall()]


def load_roll_events(
    session: Session,
    products: Iterable[str],
    start: date | None = None,
    end: date | None = None,
) -> dict[str, list[RollEvent]]:
    """读盘立方影子换月事件并关联新旧合约当日收盘价（路径 A 必需）。"""
    prods = sorted(set(products))
    if not prods:
        return {}
    sql = """
        WITH cd AS (
            SELECT DISTINCT ON (symbol, trade_date)
                   symbol, trade_date, close
            FROM l0_raw.contract_daily
            WHERE product = ANY(:prods)
              AND (:start IS NULL OR trade_date >= :start)
              AND (:end IS NULL OR trade_date <= :end)
            ORDER BY symbol, trade_date, version DESC, created_at DESC
        )
        SELECT ev.trade_date, ev.product, ev.from_contract, ev.to_contract,
               fc.close AS from_close, tc.close AS to_close, ev.rule_version
        FROM l3_ref.v_plf_mi_roll_events ev
        LEFT JOIN cd fc ON fc.symbol = ev.from_contract AND fc.trade_date = ev.trade_date
        LEFT JOIN cd tc ON tc.symbol = ev.to_contract   AND tc.trade_date = ev.trade_date
        WHERE ev.product = ANY(:prods)
          AND (:start IS NULL OR ev.trade_date >= :start)
          AND (:end IS NULL OR ev.trade_date <= :end)
        ORDER BY ev.product, ev.trade_date
    """
    rows = session.execute(text(sql), {
        "prods": prods, "start": start, "end": end,
    }).fetchall()
    out: dict[str, list[RollEvent]] = {p: [] for p in prods}
    for dt, prod, frm, to, fc, tc, ver in rows:
        out[str(prod)].append(RollEvent(
            trade_date=dt, product=str(prod),
            from_contract=str(frm), to_contract=str(to),
            from_close=(float(fc) if fc is not None else None),
            to_close=(float(tc) if tc is not None else None),
            rule_version=str(ver or ""),
        ))
    return out


def load_hourly_bars(
    session: Session,
    symbol: str,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """读 ``l1_mkt.bar_60m`` 会话网格原始行（按 bucket 升序）。

    返回列 ``bucket, open, high, low, close, volume``；
    ``bucket`` 是**收盘时刻标签**，不是自然整点桶。
    """
    sql = """
        SELECT bucket, open, high, low, close, volume
        FROM l1_mkt.bar_60m
        WHERE symbol = :sym
          AND close IS NOT NULL
    """
    params: dict[str, Any] = {"sym": symbol}
    if start is not None:
        sql += " AND bucket >= CAST(:s AS timestamp)"
        params["s"] = start.isoformat()
    if end is not None:
        # end 当日最后一个夜盘桶可到次日 02:30，故上界放宽 1 天
        sql += " AND bucket < (CAST(:e AS date) + interval '2 days')"
        params["e"] = end.isoformat()
    sql += " ORDER BY bucket"
    df = pd.read_sql(text(sql), session.bind, params=params)
    if not df.empty:
        df["close"] = df["close"].astype(float)
        df["bucket"] = pd.to_datetime(df["bucket"])
    return df


def load_whitelist(session: Session) -> list[str]:
    """当前生效白名单品种。"""
    rows = session.execute(text(
        "SELECT variety_code FROM l3_ref.tradable_variety "
        "WHERE effective_to IS NULL ORDER BY 1")).fetchall()
    return [str(r[0]) for r in rows]

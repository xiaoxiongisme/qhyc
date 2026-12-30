# -*- coding: utf-8 -*-
"""基本面记录模块只读区间 API（CL-20261230-03 / Phase 1 影子）。

只读取 ``fund_shadow``，不写任何表、不进入实盘信号链；
所有端点经 ``FundamentalsStore`` / ``FundArchiveStore`` 统一入口，禁拼裸 SQL。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.db import session_scope
from app.data.fundamentals_store import FundamentalsStore, FundArchiveStore

router = APIRouter()


@router.get("/factors")
def get_factors(
    variety: str = Query(..., min_length=1, max_length=12),
    factor_code: str | None = None,
    as_of: str | None = None,
    start: str | None = None,
    end: str | None = None,
    mode: str = Query("backtest", pattern="^(backtest|live)$"),
):
    """按 ``as_of`` 读取已生效因子（PIT 双锁 + 回填隔离）。"""
    with session_scope() as s:
        return {
            "variety": variety,
            "as_of": as_of,
            "mode": mode,
            "rows": FundamentalsStore.load(
                s, variety, factor_code=factor_code, as_of=as_of,
                start=start, end=end, mode=mode,
            ),
        }


@router.get("/timeline")
def get_timeline(
    variety: str = Query(..., min_length=1, max_length=12),
    start: str | None = None,
    end: str | None = None,
    as_of: str | None = None,
):
    """返回区间基本面剖面时间轴（文档 + 事件卡，按 published_at 过滤）。"""
    with session_scope() as s:
        return {
            "variety": variety,
            "rows": FundArchiveStore.timeline(s, variety, start=start, end=end, as_of=as_of),
        }


@router.get("/attribute")
def get_attribute(event_ids: str = Query(..., min_length=1)):
    """导出归因卡三段（事实→机制推断→未解释残差）。"""
    ids = [x.strip() for x in event_ids.split(",") if x.strip()]
    with session_scope() as s:
        return {"rows": FundArchiveStore.attribute(s, ids)}


@router.get("/coverage")
def get_coverage():
    """导出覆盖矩阵账（含 NO_COVERAGE 显式行）。"""
    with session_scope() as s:
        return {"rows": FundArchiveStore.coverage_matrix(s)}


@router.get("/sources")
def get_sources():
    """导出来源注册表（A/B/C 分级与发布日历规则）。"""
    with session_scope() as s:
        rows = s.execute(text(
            "SELECT source_code, source_name, publisher, source_grade, url, "
            "publish_lag_default_days, publish_rule FROM fund_shadow.fund_source_registry "
            "ORDER BY source_code"
        )).mappings().all()
        return {"rows": [dict(r) for r in rows]}

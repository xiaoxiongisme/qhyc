# -*- coding: utf-8 -*-
"""基本面记录模块 · L3 唯一取数入口（CL-20261230-03 / Phase 1 影子）。

根因背景
========
PRD ``docs/期货量化交易系统PRD.md:51,56`` 已定义 ``FundamentalsStore.load`` 为
上层取基本面的唯一入口（含 T+1 前视锁与 ``as_of`` 评审建议），但 ``app/data/``
此前无实现。若由策略直接拼 SQL 读 ``inventory`` / ``spot_basis``，会因这些表
只有 ``report_date``、无 ``published_at`` 而把报告期当发布日，产生未来函数。

本模块补上该缺位，且**只读取影子 schema ``fund_shadow``**：
  · 不触碰生产主表，不进入实盘信号链；
  · PIT 双锁：``published_at <= as_of`` 且 ``effective_at <= as_of``；
  · ``effective_at = published_at + lag_days``（``lag_days >= 1``，库层 CHECK 兜底）；
  · ``backfill_flag=1`` 的历史回填记录在 ``mode='backtest'`` 下强制排除；
  · 区间对齐复用 ``app.factor.asof.asof_join``（``lag_days=0``，因 effective_at
    已含 lag，避免二次加天），不另起平行口径。
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.factor.asof import asof_join

SH_TZ = ZoneInfo("Asia/Shanghai")
SHADOW_SCHEMA = "fund_shadow"


def _as_of_bound(as_of: date | datetime | str | None) -> datetime:
    """把 ``as_of`` 归一为北京时区当日 00:00:00（截至该日开盘前已发布）。

    传 ``None`` 视为 live 模式，取当前时刻；传 date/ISO 字符串取该日零点。
    """
    if as_of is None:
        return datetime.now(SH_TZ)
    if isinstance(as_of, datetime):
        return as_of.astimezone(SH_TZ) if as_of.tzinfo else as_of.replace(tzinfo=SH_TZ)
    if isinstance(as_of, date):
        return datetime.combine(as_of, time.min, tzinfo=SH_TZ)
    s = str(as_of)[:10]
    return datetime.combine(date.fromisoformat(s), time.min, tzinfo=SH_TZ)


class FundamentalsStore:
    """L1-F 因子层唯一读取入口（PIT 对齐 + 回填隔离）。"""

    @staticmethod
    def load(
        session: Any,
        variety: str,
        factor_code: str | None = None,
        as_of: date | datetime | str | None = None,
        start: date | str | None = None,
        end: date | str | None = None,
        lag_days: int = 1,
        mode: str = "backtest",
    ) -> list[dict[str, Any]]:
        """按 ``as_of`` 读取已生效的因子观测。

        Parameters
        ----------
        session : SQLAlchemy Session
        variety : 品种代码（如 ``MA`` / ``EG`` / ``CU``）
        factor_code : 可选，限定单个因子；None 表示全部
        as_of : 时点（date / ISO 日期 / datetime / None=live）
        start, end : 可选 ``report_period`` 区间过滤
        lag_days : 要求的最小滞后天数，必须 >= 1
        mode : ``backtest`` 排除 backfill_flag=1；``live`` 允许读回填标注记录
        """
        if lag_days < 1:
            raise ValueError("lag_days must be >= 1 (PIT T+1 red line)")
        if mode not in ("backtest", "live"):
            raise ValueError("mode must be 'backtest' or 'live'")
        bound = _as_of_bound(as_of)
        clauses = [
            "variety = :variety",
            "published_at <= :bound",
            "effective_at <= :bound",
            "lag_days >= :lag",
        ]
        params: dict[str, Any] = {
            "variety": variety,
            "bound": bound,
            "lag": max(int(lag_days), 1),
        }
        if factor_code is not None:
            clauses.append("factor_code = :fc")
            params["fc"] = factor_code
        if start is not None:
            clauses.append("report_period >= CAST(:st AS date)")
            params["st"] = str(start)[:10]
        if end is not None:
            clauses.append("report_period <= CAST(:en AS date)")
            params["en"] = str(end)[:10]
        if mode == "backtest":
            clauses.append("backfill_flag = false")
        sql = f"""
            SELECT variety, factor_code, report_period, published_at, effective_at,
                   lag_days, value, unit, source_code, source_grade, backfill_flag
            FROM {SHADOW_SCHEMA}.fund_factor_daily
            WHERE {' AND '.join(clauses)}
            ORDER BY factor_code, effective_at, published_at
        """
        rows = session.execute(text(sql), params).mappings().all()
        return [dict(r) for r in rows]

    @staticmethod
    def load_range(
        session: Any,
        variety: str,
        factor_code: str,
        start: date | str,
        end: date | str,
        as_of: date | datetime | str | None = None,
        lag_days: int = 1,
        mode: str = "backtest",
        include_calendar: bool = False,
    ):
        """返回按交易日历 ``asof_join`` 对齐后的因子区间序列（DataFrame）。

        ``effective_at`` 已含 lag，故 ``asof_join`` 传 ``lag_days=0`` 避免二次加天。
        ``as_of`` 非空时，所有 ``effective_at`` 严格不超过该上界。
        """
        import pandas as pd

        bound = _as_of_bound(as_of) if as_of is not None else None
        clauses = [
            "variety = :variety",
            "factor_code = :fc",
            "lag_days >= :lag",
        ]
        params: dict[str, Any] = {
            "variety": variety, "fc": factor_code, "lag": max(int(lag_days), 1),
        }
        if bound is not None:
            clauses.append("published_at <= :bound")
            clauses.append("effective_at <= :bound")
            params["bound"] = bound
        if mode == "backtest":
            clauses.append("backfill_flag = false")
        sql = f"""
            SELECT (effective_at AT TIME ZONE 'Asia/Shanghai')::date AS trade_date,
                   variety AS symbol, value, published_at, effective_at, source_grade
            FROM {SHADOW_SCHEMA}.fund_factor_daily
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_at
        """
        f = pd.read_sql(text(sql), session.connection(), params=params)
        if include_calendar:
            cal = pd.read_sql(
                text("SELECT trade_date FROM futures_rule "
                     "WHERE trade_date >= CAST(:st AS date) AND trade_date <= CAST(:en AS date) "
                     "ORDER BY trade_date"),
                session.connection(),
                params={"st": str(start)[:10], "en": str(end)[:10]},
            )
        else:
            cal = pd.DataFrame({"trade_date": pd.date_range(str(start)[:10], str(end)[:10], freq="D")})
        return asof_join(f, cal, lag_days=0)

    @staticmethod
    def load_event_flags(
        session: Any,
        variety: str,
        as_of: date | datetime | str | None = None,
        mode: str = "backtest",
    ) -> list[dict[str, Any]]:
        """事件标记因子（同样受 PIT 双锁与回填隔离）。"""
        bound = _as_of_bound(as_of)
        clauses = ["variety = :variety", "published_at <= :bound", "effective_at <= :bound"]
        params: dict[str, Any] = {"variety": variety, "bound": bound}
        if mode == "backtest":
            clauses.append("backfill_flag = false")
        sql = f"""
            SELECT variety, event_code, event_date, published_at, effective_at,
                   flag_value, source_code, backfill_flag
            FROM {SHADOW_SCHEMA}.fund_factor_event_flag
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_at
        """
        return [dict(r) for r in session.execute(text(sql), params).mappings().all()]


class FundArchiveStore:
    """L0-F 事实档案层读取入口（区间剖面 / 归因卡）。"""

    @staticmethod
    def timeline(
        session: Any,
        variety: str,
        start: date | str | None = None,
        end: date | str | None = None,
        as_of: date | datetime | str | None = None,
        include_backfill: bool = False,
    ) -> list[dict[str, Any]]:
        """按 ``published_at`` 返回时间轴（文档 + 事件卡，PIT 过滤）。"""
        bound = _as_of_bound(as_of) if as_of is not None else None
        clauses: list[str] = ["u.variety = :variety"]
        params: dict[str, Any] = {"variety": variety}
        if start is not None:
            clauses.append("u.biz_date >= CAST(:st AS date)")
            params["st"] = str(start)[:10]
        if end is not None:
            clauses.append("u.biz_date <= CAST(:en AS date)")
            params["en"] = str(end)[:10]
        if bound is not None:
            clauses.append("u.published_at <= :bound")
            params["bound"] = bound
        if not include_backfill:
            clauses.append("u.backfill_flag = false")
        sql = f"""
            SELECT * FROM (
                SELECT doc_id AS record_id, 'doc' AS record_kind, variety,
                       report_period AS biz_date, title AS headline, published_at,
                       source_code, source_grade, content_sha256, backfill_flag
                FROM {SHADOW_SCHEMA}.fund_archive_doc
                UNION ALL
                SELECT event_id, 'event', variety, event_date, headline, published_at,
                       source_code, source_grade, content_sha256, backfill_flag
                FROM {SHADOW_SCHEMA}.fund_archive_event
            ) u
            WHERE {' AND '.join(clauses)}
            ORDER BY u.published_at, u.record_id
        """
        return [dict(r) for r in session.execute(text(sql), params).mappings().all()]

    @staticmethod
    def attribute(session: Any, event_ids: list[str]) -> list[dict[str, Any]]:
        """导出归因卡三段（事实→机制推断→未解释残差），供证据表复核。"""
        if not event_ids:
            return []
        sql = f"""
            SELECT event_id, variety, event_date, headline, fact_a, mechanism_c,
                   unexplained_residual, source_grade, published_at, url, content_sha256,
                   event_kind, backfill_flag
            FROM {SHADOW_SCHEMA}.fund_archive_event
            WHERE event_id = ANY(:ids)
            ORDER BY event_date
        """
        return [dict(r) for r in session.execute(text(sql), {"ids": event_ids}).mappings().all()]

    @staticmethod
    def coverage_matrix(session: Any) -> list[dict[str, Any]]:
        """导出覆盖矩阵账（分母非空校验）。"""
        sql = f"""
            SELECT variety, year, source_code, factor_family, expected_docs,
                   actual_docs, coverage_status, reason
            FROM {SHADOW_SCHEMA}.fund_archive_coverage
            ORDER BY variety, year, source_code, factor_family
        """
        return [dict(r) for r in session.execute(text(sql)).mappings().all()]

    @staticmethod
    def sources(session: Any) -> list[dict[str, Any]]:
        """导出来源注册表（A/B/C 分级与首次可得日规则）。"""
        sql = f"""
            SELECT source_code, source_name, publisher, source_grade, url,
                   publish_lag_default_days, publish_rule
            FROM {SHADOW_SCHEMA}.fund_source_registry
            ORDER BY source_code
        """
        return [dict(r) for r in session.execute(text(sql)).mappings().all()]

    @staticmethod
    def publish_calendar(
        session: Any,
        source_code: str | None = None,
        series_code: str | None = None,
        as_of: Any = None,
    ) -> list[dict[str, Any]]:
        """导出经官方原文核验的首次可得日日历（PIT 锚，禁未核验默认值）。"""
        clauses = ["verified = true", "evidence_url <> ''", "published_at::date > report_period"]
        params: dict[str, Any] = {}
        if source_code:
            clauses.append("source_code = :source_code")
            params["source_code"] = source_code
        if series_code:
            clauses.append("series_code = :series_code")
            params["series_code"] = series_code
        if as_of is not None:
            clauses.append("published_at <= :bound")
            params["bound"] = _as_of_bound(as_of)
        sql = f"""
            SELECT source_code, series_code, report_period, published_at,
                   effective_at, evidence_url, content_sha256
            FROM {SHADOW_SCHEMA}.fund_publish_calendar
            WHERE {' AND '.join(clauses)}
            ORDER BY source_code, series_code, report_period
        """
        return [dict(r) for r in session.execute(text(sql), params).mappings().all()]

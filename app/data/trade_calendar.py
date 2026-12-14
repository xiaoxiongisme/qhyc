# -*- coding: utf-8 -*-
"""G4 · 期货官方交易日历（唯一权威入口，替代股票日历 tool_trade_date_hist_sina）。

tool_trade_date_hist_sina 是 A 股日历，与期货作息不同（中金所 09:15 开盘、股指/国债无夜盘、
节前各所提前收盘、夜盘时段各所不一），套用会系统性错并污染护栏与门禁的时间边界。

三级真源（全部「有行=交易日」语义）：
  ① `futures_rule`（akshare futures_rule(date=)，迁移 026 + seed_futures_rule.py 播种）
     —— 实测只覆盖到「当天+1」，该接口对未来日期一律返回 No tables found；
  ② `l3_ref.trade_date_calendar`（sina 交易日历 + 年度节假日派生，迁移 106 / CL-20261208-09）
     —— 承担「未来日期存在性」；
  ③ `l3_ref.calendar_holiday`（国务院办公厅年度节假日安排，迁移 110 / CL-20261214-11）
     —— 显式排除法定节假日，替代「无行就猜周一~周五」。

覆盖边界 fail-loud：日历表只记**交易日**，故「无行」二义（休市 or 未来未播种）。
本模块配合 `cfg_calendar_seed_meta` 两个边界键：
  * `seeded_through`   —— 规则表实际播种到的最后交易日（seed_futures_rule.py 回写）；
  * `calendar_through` —— 独立日历 + 年度节假日已确认到的日期（迁移 110 写入）。
判定三分：有行=交易日；无行且 <= 覆盖截止日=**确定的非交易日**（休市/周末/法定假日）；
无行且 > 截止日=真未知（strict 抛错 / 否则告警后按工作日兜底）。

为什么必须有 ③（2026-12-14 实证）：`futures_rule` max(trade_date)=2026-12-15、
`seeded_through`=2026-12-15，而 akshare 对 2026-12-16 及以后**一律无表**——即
「无行且 > seeded_through」对任何未来日期恒成立。旧逻辑因此把 2027-01-01（元旦·周五）
判成交易日，节假日会继续跑盘前计划/复盘/扫描并推送无行情计划。CL-20261214-11 起用
`calendar_through` + 显式节假日表把「未来确认区」补到 2027-12-31，并由
CALENDAR-COVERAGE-HORIZON 守卫防再次跨年失守。
"""
from __future__ import annotations

import datetime as _dt
import threading
import time as _time

from sqlalchemy import text

from app.core.db import session_scope
from app.core.logging import logger

_TTL = 3600.0
_lock = threading.Lock()
_cache: dict = {"ts": 0.0, "days": None, "min": None, "coverage": None,
                "holidays": None}
_warned: set = set()


class CalendarCoverageError(RuntimeError):
    """日期超出已确认范围且无法确认（fail-loud，绝不用「周一~周五」静默兜底）。"""


def _load():
    """返回 (交易日集合, 最早交易日, 覆盖截止日, 法定节假日集合)。

    ⚠ 日历表**只记交易日**，故「无行」二义（休市 or 未来未播种）。必须配合
    `cfg_calendar_seed_meta` 的边界才能区分，见 is_futures_trading_day。

    CL-20261214-11：不再只读 `futures_rule`。该接口对未来日期恒无表，单靠它
    `seeded_through` 永远停在「今天+1」，任何跨日/跨年判定都会退化为「周一~周五」。
    现改为并集 `trade_date_calendar`（未来存在性）+ `calendar_holiday`（显式节假日），
    覆盖截止日取 `seeded_through` / `calendar_through` / 各表最大值 的最大者。
    """
    with _lock:
        if (_cache["days"] is not None
                and (_time.time() - float(_cache["ts"])) < _TTL):
            return (_cache["days"], _cache["min"], _cache["coverage"],
                    _cache["holidays"])
    with session_scope() as s:
        rows = s.execute(text("SELECT DISTINCT trade_date FROM futures_rule")).fetchall()
        try:
            cal_rows = s.execute(
                text("SELECT trade_date FROM l3_ref.trade_date_calendar")).fetchall()
        except Exception:  # noqa: BLE001 —— 迁移 106 未应用时退回单源
            cal_rows = []
        try:
            hol_rows = s.execute(
                text("SELECT holiday_date FROM l3_ref.calendar_holiday")).fetchall()
        except Exception:  # noqa: BLE001 —— 迁移 110 未应用时退回无假日表
            hol_rows = []
        try:
            meta = dict(s.execute(text(
                "SELECT key, value FROM cfg_calendar_seed_meta "
                "WHERE key IN ('seeded_through', 'calendar_through')"
            )).fetchall())
        except Exception:  # noqa: BLE001 —— 元数据表可能尚未应用(031)
            meta = {}
    days = {r[0] for r in rows if r[0] is not None}
    days |= {r[0] for r in cal_rows if r[0] is not None}
    holidays = {r[0] for r in hol_rows if r[0] is not None}

    def _as_date(v):
        try:
            return _dt.date.fromisoformat(str(v)[:10]) if v else None
        except ValueError:
            return None

    seeded_through = _as_date(meta.get("seeded_through"))
    calendar_through = _as_date(meta.get("calendar_through"))
    marks = [x for x in (seeded_through, calendar_through,
                         (max(days) if days else None)) if x is not None]
    coverage = max(marks) if marks else None
    if not days:
        logger.warning(
            "[calendar] futures_rule 无数据，G4 官方日历不可用；"
            "请先跑 scripts/seed_futures_rule.py（勿退回股票日历）")
    elif coverage is None:
        logger.warning(
            "[calendar] cfg_calendar_seed_meta 无边界记录，无法区分"
            "「已确认休市」与「未来未播种」；请重跑 seed_futures_rule.py 或应用迁移 031/110")
    lo = min(days) if days else None
    with _lock:
        _cache.update({"ts": _time.time(), "days": days, "min": lo,
                       "coverage": coverage, "holidays": holidays})
    return days, lo, coverage, holidays


def calendar_coverage():
    """返回 (最早交易日, 覆盖截止日)。无数据时 (None, None)。

    「覆盖截止日」才是真正的判定边界：<= 它的「无行」= 确定的非交易日（休市/周末/假日）。
    """
    _, lo, coverage, _ = _load()
    return lo, coverage


def futures_trading_days(start=None, end=None) -> list:
    """[start, end] 区间内期货交易日（升序）。区间在覆盖外返回空列表（不用股票日历补齐）。"""
    days, _, _, _ = _load()
    if start is None:
        return sorted(days)
    if end is None:
        end = _dt.date.max
    return sorted(d for d in days if start <= d <= end)


def is_futures_trading_day(d, *, strict: bool = False) -> bool:
    """是否期货交易日（G4 官方源 + 独立日历 + 年度节假日）。

    判定顺序（缺行不再二义）：
      ① 日历并集内有该日                     → True  （权威交易日）
      ② 显式节假日表命中                      → False （法定假日，优先于一切兜底）
      ③ 无行 且 <= 覆盖截止日                → False （确定的非交易日：休市/周末）
      ④ 无行 且 >  覆盖截止日                → 未知：strict=True 抛错；
                                               否则告警后退化为「周一~周五」

    ② 是本轮（CL-20261214-11）新增的关键一层：`futures_rule` 对未来日期恒无表，
    「未来」永远走不到 ③，旧的 ④ 兜底会把 2027-01-01（元旦·周五）当交易日。
    现在 2027 全年由 `l3_ref.trade_date_calendar`(source=gov_holiday_2027) 逐日覆盖，
    `l3_ref.calendar_holiday` 再显式兜一层，覆盖截止日 2027-12-31。
    """
    d = _dt.date.fromisoformat(str(d)[:10])
    days, _, coverage, holidays = _load()

    if not days:
        if strict:
            raise CalendarCoverageError("[fail-loud] futures_rule 无数据，无法判定期货交易日")
        if str(d) not in _warned:
            _warned.add(str(d))
            logger.warning(f"[calendar] futures_rule 无数据，{d} 退化为「周一~周五」（G4 缺口）")
        return d.weekday() < 5

    if d in days:
        return True

    # ② 法定节假日：显式排除，绝不因「明天之后没有规则行」而落回工作日兜底
    if d in holidays:
        return False

    # ③ 已确认范围内无记录 = 确定的非交易日（休市/周末），无需任何兜底
    if coverage is not None and d <= coverage:
        return False

    # ④ 真正的未来/未确认：拒绝猜测
    if strict:
        raise CalendarCoverageError(
            f"[fail-loud] {d} 超出已确认截止日 {coverage}，无法确认（拒绝猜测）")
    if str(d) not in _warned:
        _warned.add(str(d))
        logger.warning(
            f"[calendar] {d} 超出已确认截止日 {coverage}，退化为「周一~周五」（G4 缺口）")
    return d.weekday() < 5

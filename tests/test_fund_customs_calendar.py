# -*- coding: utf-8 -*-
"""CL-20261231-07：海关总署公告2025年第240号发布日历逐条核验与守卫防伪。

一手依据：海关总署公告2025年第240号《2026年中国海关统计数据公布时间表》，
发布于 2026-03-11 16:09，落款 2025-12-05，现行有效（2026年度）：
http://www.customs.gov.cn/customs/2026-03/11/article_2026031116150585435.html
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from app.data.fund_publish_calendar import (
    CUSTOMS_2026_ANNOUNCEMENT,
    CUSTOMS_2026_WEEKDAYS,
    CUSTOMS_OFFICIAL_SAMPLE,
    CUSTOMS_2026_PERIOD_NOTES,
    NBS_CAL_2027_ANNOUNCEMENT,
    NBS_2027_WEEKDAYS,
    NBS_CAL_2026,
    NBS_CAL_2027,
    NBS_CAL_LATEST,
    NBS_OFFICIAL_SAMPLE,
    OFFICIAL_CALENDAR_LOCK,
    OFFICIAL_RULE_BY_SERIES,
    RULES,
    derive,
)
from scripts.ops.fund_publish_calendar_verify import _expected_tuple, verify
from scripts.ops.guard_invariants import Ctx, _c_fund_publish_calendar_verified

_WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def _expected_rows():
    return list({_expected_tuple(r) for r in OFFICIAL_CALENDAR_LOCK})


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalar(self):
        return self._rows[0][0] if self._rows else 0

    def fetchall(self):
        return self._rows


class _CalendarSession:
    """按 SQL 分支返回内存表，用于守卫干净/篡改/漏写三态对拍。"""

    def __init__(self, rows):
        self.rows = list(rows)

    def execute(self, sql, params=None):
        if "count(DISTINCT source_code)" in str(sql):
            n = len(self.rows)
            bad = sum(
                1 for r in self.rows
                if r[7] is not True or not r[5] or not r[6]
                or datetime.fromisoformat(str(r[3])[:10]).date() <= datetime.fromisoformat(r[2]).date()
                or datetime.fromisoformat(str(r[4]).replace(" ", "T")[:19])
                != datetime.fromisoformat(str(r[3]).replace(" ", "T")[:19]) + timedelta(days=1)
            )
            return _FakeResult([(n, bad, len({r[1] for r in self.rows}),
                                 len({r[2] for r in self.rows}),
                                 len({r[0] for r in self.rows}))])
        return _FakeResult([tuple(r[:7]) for r in self.rows])


def _as_db_row(t):
    return (t[0], t[1], t[2], t[3].replace("T", " "), t[4].replace("T", " "),
            t[5], t[6], True)


def test_customs_announcement_33_monthly_plus_1_yearbook():
    assert len(NBS_OFFICIAL_SAMPLE) == 65  # CL-20270101-05：补 2027 CPI/PPI 24 期
    assert len(CUSTOMS_OFFICIAL_SAMPLE) == 34
    assert len(OFFICIAL_CALENDAR_LOCK) == 99
    assert len({r["published_at"][:10] for r in CUSTOMS_OFFICIAL_SAMPLE
                if r["series_code"] != "CUSTOMS_YEARBOOK"}) == 33
    assert all("2026-02-" not in r["published_at"] for r in CUSTOMS_OFFICIAL_SAMPLE)
    assert sum(r["series_code"] == "CUSTOMS_YEARBOOK" for r in CUSTOMS_OFFICIAL_SAMPLE) == 1
    assert CUSTOMS_2026_ANNOUNCEMENT["doc_no"] == "海关总署公告2025年第240号"
    assert CUSTOMS_2026_ANNOUNCEMENT["url"].startswith("http://www.customs.gov.cn/")
    # 公告注七：3 月行公布 1 月和 2 月合计
    march = [r for r in CUSTOMS_OFFICIAL_SAMPLE if r["report_period"] == "2026-02"]
    assert len(march) == 3
    assert {r["published_at"][:10] for r in march} == {"2026-03-10", "2026-03-18", "2026-03-20"}
    assert set(CUSTOMS_2026_PERIOD_NOTES) >= {
        ("2026-02", "CUSTOMS_FLASH"), ("2026-02", "CUSTOMS_MONTHLY"),
        ("2026-02", "CUSTOMS_ONLINE"), ("2025-01", "CUSTOMS_YEARBOOK")}


def test_customs_weekdays_cross_check_against_announcement():
    """逐条核对公告中文星期，防止日期抄录错位。"""
    customs_days = {r["published_at"][:10] for r in CUSTOMS_OFFICIAL_SAMPLE}
    assert customs_days == set(CUSTOMS_2026_WEEKDAYS)
    for day, want in CUSTOMS_2026_WEEKDAYS.items():
        assert _WEEKDAY_CN[datetime.fromisoformat(day).weekday()] == want
    v = verify()
    assert v["passed"] is True
    assert v["weekday_violations"] == []
    assert v["pit_violations"] == []
    assert v["by_source"] == {"STATS_GOV": 65, "CUSTOMS_GOV": 34}
    assert v["default_rule_mismatch"] == len(OFFICIAL_CALENDAR_LOCK)
    assert v["default_rule_mismatch_by_source"] == {"STATS_GOV": 65, "CUSTOMS_GOV": 34}
    assert v["nbs_2027_days_covered"] == len(NBS_2027_WEEKDAYS) == 12


def test_nbs_2027_calendar_locked_and_weekday_cross_checked():
    """CL-20270101-05：2027 年 CPI/PPI 逐月同日 09:30，公告中文星期逐条对拍。"""
    assert NBS_CAL_2027 != NBS_CAL_LATEST and NBS_CAL_2027 != NBS_CAL_2026
    assert "t20261227_1966161.html" in NBS_CAL_2027
    assert "t20261229_1966201.html" in NBS_CAL_2027_ANNOUNCEMENT["cross_check_url"]
    rows_2027 = [r for r in NBS_OFFICIAL_SAMPLE if r["published_at"].startswith("2027-")]
    assert len(rows_2027) == 24
    cpi = {r["report_period"]: r["published_at"] for r in rows_2027
           if r["series_code"] == "NBS_CPI"}
    ppi = {r["report_period"]: r["published_at"] for r in rows_2027
           if r["series_code"] == "NBS_PPI"}
    assert len(cpi) == len(ppi) == 12 and cpi == ppi
    # 公告注2：N 月行发布上月数据，1/9 对应 report_period=2026-12
    assert cpi["2026-12"] == "2027-01-09 09:30"
    assert cpi["2027-11"] == "2027-12-09 09:30"
    assert {r["published_at"][:10] for r in rows_2027} == set(NBS_2027_WEEKDAYS)
    assert all(r["evidence_url"] == NBS_CAL_2027 for r in rows_2027)
    for day, want in NBS_2027_WEEKDAYS.items():
        assert _WEEKDAY_CN[datetime.fromisoformat(day).weekday()] == want
    # 默认规则对 2027 全部不匹配，禁直接入库
    assert all(derive("STATS_GOV", r["report_period"] + "-01",
                      rule=OFFICIAL_RULE_BY_SERIES[r["series_code"]])["published_at"][:19]
               != r["published_at"] for r in rows_2027)


def test_customs_default_rules_are_drafts_forbidden_to_store():
    assert RULES["customs_monthly"]["verified_by_default"] is False
    assert RULES["customs_annual"]["verified_by_default"] is False
    for row in CUSTOMS_OFFICIAL_SAMPLE:
        rp = row["report_period"] + "-01"
        d = derive(row["source_code"], rp, rule=OFFICIAL_RULE_BY_SERIES[row["series_code"]])
        assert d["verified"] is False
        assert d["published_at"][:19] != row["published_at"]
        o = derive(row["source_code"], rp, rule=OFFICIAL_RULE_BY_SERIES[row["series_code"]],
                   override={"published_at": row["published_at"],
                             "evidence_url": row["evidence_url"]})
        want_pub = datetime.fromisoformat(row["published_at"]).isoformat()
        assert o["verified"] is True
        assert o["published_at"][:19] == want_pub
        assert o["effective_at"][:19] == (
            datetime.fromisoformat(row["published_at"]) + timedelta(days=1)).isoformat()


def test_guard_pinpoints_full_lock_and_detects_tamper_or_missing():
    clean = [_as_db_row(t) for t in _expected_rows()]
    ok, _, obs, _ = _c_fund_publish_calendar_verified(
        Ctx(session=_CalendarSession(clean)))
    assert ok, obs
    assert "lock_missing=0 lock_extra=0" in obs and "src_ok=True" in obs

    # 漏写一条海关快讯 → 守卫必须 FAIL
    missing = [r for r in clean if not (r[0] == "CUSTOMS_GOV" and r[1] == "CUSTOMS_FLASH")]
    ok_m, _, obs_m, _ = _c_fund_publish_calendar_verified(
        Ctx(session=_CalendarSession(missing)))
    assert not ok_m and "lock_missing=11" in obs_m

    # 篡改一条发布日期但保留合法 sha → 逐位对拍必须 FAIL
    tampered = [list(r) for r in clean]
    for r in tampered:
        if r[0] == "CUSTOMS_GOV" and r[1] == "CUSTOMS_YEARBOOK":
            r[3] = "2026-09-29 15:00:00"
            break
    ok_t, _, obs_t, _ = _c_fund_publish_calendar_verified(
        Ctx(session=_CalendarSession([tuple(r) for r in tampered])))
    assert not ok_t and "lock_missing=1 lock_extra=1" in obs_t

    # 全部海关来源缺失 → 双来源断言 FAIL
    ok_s, _, obs_s, _ = _c_fund_publish_calendar_verified(
        Ctx(session=_CalendarSession([r for r in clean if r[0] == "STATS_GOV"])))
    assert not ok_s and "src_ok=False" in obs_s

    # CL-20270101-05：漏写 2027 年任一条 CPI / 篡改 2027 发布日期 → 守卫必须 FAIL
    missing_2027 = [r for r in clean
                    if not (r[0] == "STATS_GOV" and r[1] == "NBS_CPI"
                            and r[3].startswith("2027-01-09"))]
    ok_27m, _, obs_27m, _ = _c_fund_publish_calendar_verified(
        Ctx(session=_CalendarSession(missing_2027)))
    assert not ok_27m and "lock_missing=1 lock_extra=0" in obs_27m
    tampered_2027 = [list(r) for r in clean]
    for r in tampered_2027:
        if r[0] == "STATS_GOV" and r[1] == "NBS_PPI" and r[3].startswith("2027-12-09"):
            r[3] = "2027-12-10 09:30:00"
            break
    ok_27t, _, obs_27t, _ = _c_fund_publish_calendar_verified(
        Ctx(session=_CalendarSession([tuple(r) for r in tampered_2027])))
    assert not ok_27t and "lock_missing=1 lock_extra=1" in obs_27t


def test_sha_payload_uses_exact_five_keys():
    """content_sha256 必须与写入/守卫使用同一 5 键 payload，避免假等价。"""
    for row in OFFICIAL_CALENDAR_LOCK:
        assert set(row) == {"source_code", "series_code", "report_period",
                            "published_at", "evidence_url"}
        sha = hashlib.sha256(json.dumps(
            row, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        assert len(sha) == 64

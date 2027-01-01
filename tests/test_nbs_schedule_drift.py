# -*- coding: utf-8 -*-
"""CL-20270101-08：统计局日程表页面变更 vs 锁定清单哈希巡检的行为级单测。

一手依据（A 级）：
  2026 年日程表 https://www.stats.gov.cn/xxgk/sjfb/fbrcb/202512/t20251224_1962137.html
  2027 年日程表 https://www.stats.gov.cn/xw/tjxw/tzgg/202612/t20261227_1966161.html
"""
from __future__ import annotations

import datetime as dt

from app.data.fund_publish_calendar import NBS_CAL_2026, NBS_CAL_2027
from app.data.nbs_schedule_drift import (
    NBS_DRIFT_TARGETS,
    canonical_calendar_sha256,
    compare_schedule_to_lock,
    evaluate_page,
    lock_expectation,
    parse_nbs_schedule_html,
)
from scripts.ops.guard_invariants import Ctx
from scripts.ops.guards.fund import _c_fund_nbs_schedule_drift_checked

_WD = "一二三四五六日"
# 公告原文第 5/6 行逐月日期（硬编码，不从锁定清单派生，避免同源假绿）
NBS_2026_DAYS = [9, 11, 9, 10, 11, 10, 9, 9, 9, 14, 9, 9]
NBS_2027_DAYS = [9, 16, 10, 9, 12, 9, 9, 9, 9, 14, 10, 9]


def _html_table(year: int, days: list[int], times: list[str] | None = None) -> str:
    times = times or ["9:30"] * 12
    cells = []
    for m, d in enumerate(days, 1):
        wd = _WD[dt.date(year, m, d).weekday()]
        cells.append(f"<td>{d}/{wd}</td>")
    day_row = "<tr><td>5</td><td>居民消费价格指数月度报告</td>" + "".join(cells) + "</tr>"
    time_row = "<tr>" + "".join(f"<td>{t}</td>" for t in times) + "</tr>"
    ppi_row = day_row.replace("居民消费价格指数月度报告", "工业生产者价格指数月度报告")
    return "<html><body><table>" + day_row + time_row + ppi_row + time_row + "</table></body></html>"


def test_parse_real_2026_2027_announcements_match_lock():
    for year, url, days in ((2026, NBS_CAL_2026, NBS_2026_DAYS),
                            (2027, NBS_CAL_2027, NBS_2027_DAYS)):
        parsed = parse_nbs_schedule_html(_html_table(year, days), year, url)
        assert parsed["parse_errors"] == []
        assert len(parsed["entries"]) == 24
        assert parsed["calendar_sha256"] == canonical_calendar_sha256(lock_expectation(url))
        result = evaluate_page(_html_table(year, days), url)
        assert result["status"] == "DRIFT_NONE"
        assert result["calendar_hash_equal"] is True
        assert result["rescheduled"] == result["added"] == result["removed"] == []
        assert len(result["page_sha256"]) == 64


def test_wd_and_time_match_official_announcement_text():
    p = parse_nbs_schedule_html(_html_table(2027, NBS_2027_DAYS), 2027, NBS_CAL_2027)
    cpi = [e for e in p["entries"] if e["series_code"] == "NBS_CPI"]
    assert [e["published_at"][:10] for e in cpi] == [
        "2027-01-09", "2027-02-16", "2027-03-10", "2027-04-09",
        "2027-05-12", "2027-06-09", "2027-07-09", "2027-08-09",
        "2027-09-09", "2027-10-14", "2027-11-10", "2027-12-09",
    ]
    assert all(e["published_at"][11:] == "09:30" for e in cpi)
    assert cpi[0]["report_period"] == "2026-12"
    assert cpi[-1]["report_period"] == "2027-11"


def test_rescheduled_date_detected_by_hash_and_diff():
    # 2027 年 2 月 CPI/PPI 由 16/二 改到 17/三（星期自洽），模拟官方临时改期
    days = list(NBS_2027_DAYS)
    days[1] = 17
    result = evaluate_page(_html_table(2027, days), NBS_CAL_2027)
    assert result["status"] == "DRIFT_DETECTED"
    assert result["calendar_hash_equal"] is False
    assert len(result["rescheduled"]) == 2
    assert {r["report_period"] for r in result["rescheduled"]} == {"2027-01"}
    assert all(r["lock"] == "2027-02-16 09:30" and r["page"] == "2027-02-17 09:30"
               for r in result["rescheduled"])


def test_time_change_detected():
    result = evaluate_page(
        _html_table(2027, NBS_2027_DAYS, ["10:00"] + ["9:30"] * 11), NBS_CAL_2027)
    assert result["status"] == "DRIFT_DETECTED"
    assert len(result["rescheduled"]) == 2


def test_empty_html_fail_loud_not_no_drift():
    result = evaluate_page("<html><body><p>维护中</p></body></html>", NBS_CAL_2027)
    assert result["status"] == "DRIFT_CHECK_FAILED"
    assert result["calendar_hash_equal"] is False
    assert any("空集" in e for e in result["parse_errors"])


def test_weekday_mismatch_fail_loud():
    # 日期改到 17 日但星期仍写「二」，必须检出抄录/表格错位
    html = _html_table(2027, NBS_2027_DAYS).replace("16/二", "16/三")
    result = evaluate_page(html, NBS_CAL_2027)
    assert result["status"] == "DRIFT_CHECK_FAILED"
    assert any("公告星期" in e for e in result["parse_errors"])


def test_duplicate_identical_render_is_deduped():
    # 2027 静态公告页面重复渲染同一张表，必须去重而非误报矛盾
    html = _html_table(2027, NBS_2027_DAYS) * 2
    result = evaluate_page(html, NBS_CAL_2027)
    assert result["status"] == "DRIFT_NONE"
    assert result["n_page"] == 24


def test_duplicate_conflicting_tables_fail_loud():
    html = _html_table(2027, NBS_2027_DAYS) + _html_table(2027, [10] + NBS_2027_DAYS[1:])
    result = evaluate_page(html, NBS_CAL_2027)
    assert result["status"] == "DRIFT_CHECK_FAILED"
    assert any("重复表格互相矛盾" in e for e in result["parse_errors"])


class _CtxRows:
    def __init__(self, rows_by_url):
        self._m = rows_by_url

    def execute(self, sql, params=None):
        for url, rows in self._m.items():
            if f"'{url}'" in str(sql):
                return self._Result(rows)
        return self._Result([])

    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows


def _clean_row(url: str, status: str = "DRIFT_NONE", fresh: bool = True):
    sha = canonical_calendar_sha256(lock_expectation(url))
    return (status, "a" * 64, sha, sha, 24, 24, fresh)


def test_guard_clean_dirty_missing_expired():
    clean = {u: [_clean_row(u)] for u in NBS_DRIFT_TARGETS}
    ok, _, obs, _ = _c_fund_nbs_schedule_drift_checked(Ctx(session=_CtxRows(clean)))
    assert ok and "hash_eq=True" in obs

    # 实验组：篡改 2027 日历哈希（模拟官方改期已检出但未人工确认）
    dirty = dict(clean)
    dirty[NBS_CAL_2027] = [_clean_row(NBS_CAL_2027, status="DRIFT_DETECTED")]
    ok_d, _, obs_d, _ = _c_fund_nbs_schedule_drift_checked(Ctx(session=_CtxRows(dirty)))
    assert not ok_d and "DRIFT_DETECTED" in obs_d

    # 篡改哈希但 status 仍写 DRIFT_NONE（防止只改状态字段骗过守卫）
    tampered = dict(clean)
    r = _clean_row(NBS_CAL_2027)
    tampered[NBS_CAL_2027] = [(r[0], r[1], "b" * 64, r[3], 24, 24, True)]
    ok_t, _, obs_t, _ = _c_fund_nbs_schedule_drift_checked(Ctx(session=_CtxRows(tampered)))
    assert not ok_t and "hash_eq=False" in obs_t

    # 空集（从未巡检）不得判通过
    missing = {u: [] for u in NBS_DRIFT_TARGETS}
    ok_m, _, obs_m, _ = _c_fund_nbs_schedule_drift_checked(Ctx(session=_CtxRows(missing)))
    assert not ok_m and "MISSING" in obs_m

    # 过期（>10 天）不得判通过
    expired = {u: [_clean_row(u, fresh=False)] for u in NBS_DRIFT_TARGETS}
    ok_e, _, _, _ = _c_fund_nbs_schedule_drift_checked(Ctx(session=_CtxRows(expired)))
    assert not ok_e

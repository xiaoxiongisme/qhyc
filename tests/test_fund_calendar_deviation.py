# -*- coding: utf-8 -*-
"""CL-20270101-01 / CL-20270101-04：实际首次出现日 vs 官方日历偏差判据与防伪。

实验组（非空集、含候选新判据，非仅复现旧逻辑）：
  1. EARLY_LEAK：非基线观测早于官方日历日 → 必须检出；
  2. VENDOR_LAG：实测 Wind updateDate 晚于官方日历日 10 天 → 记滞后不判官方异常；
  3. BASELINE：首次接入历史期即使"看似提前"也不参与判定；
  4. 模拟官方改期：把官方日历日从 12-08 推后到 12-20 → 已观测期变 EARLY_LEAK；
  5. 空集保护：无非基线新期时状态显式 BASELINE_ONLY_NO_DECIDABLE_SAMPLE；
  6. 多主线隔离（CL-20270101-04）：CPI 主线提前泄露不得被 PPI/海关主线掩盖；
  7. Wind 统计局 updateDate=20261209 与官方 12-09 同日 → ON_TIME 零误报。
"""
from __future__ import annotations

import json
import re
from datetime import datetime

import pytest

from app.data.fund_calendar_deviation import (
    OBSERVED_SOURCES,
    TRACKS,
    classify_deviation,
    upsert_observation,
)
from app.data.fund_publish_calendar import (
    NBS_CAL_2026,
    NBS_CAL_LATEST,
    OFFICIAL_CALENDAR_LOCK,
)
from scripts.ops.fund_calendar_deviation_audit import _load_observations
from scripts.ops.guard_invariants import Ctx, _c_fund_calendar_deviation_checked

CAL = [
    {"source_code": "CUSTOMS_GOV", "series_code": "CUSTOMS_FLASH",
     "report_period": "2026-10-01", "published_at": "2026-11-08 15:00"},
    {"source_code": "CUSTOMS_GOV", "series_code": "CUSTOMS_FLASH",
     "report_period": "2026-11-01", "published_at": "2026-12-08 15:00"},
    {"source_code": "CUSTOMS_GOV", "series_code": "CUSTOMS_FLASH",
     "report_period": "2026-12-01", "published_at": "2027-01-14 15:00"},
    {"source_code": "STATS_GOV", "series_code": "NBS_CPI",
     "report_period": "2026-10-01", "published_at": "2026-11-09 09:30"},
    {"source_code": "STATS_GOV", "series_code": "NBS_CPI",
     "report_period": "2026-11-01", "published_at": "2026-12-09 09:30"},
    {"source_code": "STATS_GOV", "series_code": "NBS_PPI",
     "report_period": "2026-10-01", "published_at": "2026-11-09 09:30"},
    {"source_code": "STATS_GOV", "series_code": "NBS_PPI",
     "report_period": "2026-11-01", "published_at": "2026-12-09 09:30"},
]
NOW = datetime(2027, 1, 15, 10, 0)


def _obs(day: str, baseline: bool = False, code: str = "M0000604",
         rp: str = "2026-11-30") -> dict:
    spec = next(s for s in OBSERVED_SOURCES if s["vendor_code"] == code)
    return {"vendor": spec["vendor"], "vendor_code": code,
            "report_period": rp,
            "first_observed_at": f"{day} 10:00:00", "baseline": baseline}


def test_no_decidable_sample_never_claims_no_deviation():
    obs = [_obs("2027-01-01", baseline=True)]
    res = classify_deviation(obs, CAL, now=NOW)
    assert res["status"] == "BASELINE_ONLY_NO_DECIDABLE_SAMPLE"
    assert res["decidable_new_periods"] == 0
    assert res["passed"] is True


def test_early_leak_detected_and_vendor_lag_not_false_positive():
    obs = [_obs("2027-01-01", baseline=True, rp="2026-10-31"),
           _obs("2026-12-07", baseline=False, code="M0000604"),
           _obs("2026-12-18", baseline=False, code="M006701958"),
           _obs("2026-12-08", baseline=False, code="S005915532")]
    res = classify_deviation(obs, CAL, now=NOW)
    assert res["passed"] is False
    assert len(res["early_leaks"]) == 1
    assert res["early_leaks"][0]["delta_days"] == -1
    assert len(res["vendor_lags"]) == 1
    assert res["vendor_lags"][0]["delta_days"] == 10
    assert len(res["on_time"]) == 1
    assert res["ignored_baseline_rows"] == 1


def test_baseline_and_calendar_shift_counterfactual():
    # 基线期即使 first_observed 早于官方日也不得判异常
    base = classify_deviation([_obs("2026-12-01", baseline=True)], CAL, now=NOW)
    assert base["passed"] is True and base["early_leaks"] == []
    # 模拟临时改期：官方日历日从 12-08 后移到 12-20，已观测 12-08 变提前泄露
    shifted = [{"source_code": "CUSTOMS_GOV", "series_code": "CUSTOMS_FLASH",
                "report_period": "2026-11-01", "published_at": "2026-12-20 15:00"}]
    res = classify_deviation([_obs("2026-12-08", baseline=False)], shifted, now=NOW)
    assert res["passed"] is False and res["early_leaks"][0]["delta_days"] == -12


def test_calendar_ahead_unconfirmed_only_after_baseline():
    obs = [_obs("2026-12-08", baseline=True, rp="2026-10-31"),
           _obs("2026-12-08", baseline=False, code="M0000604"),
           _obs("2026-12-08", baseline=False, code="M006701958"),
           _obs("2026-12-08", baseline=False, code="S005915532")]
    res = classify_deviation(obs, CAL, now=NOW)
    assert res["passed"] is True
    assert len(res["calendar_ahead_unconfirmed"]) == 1
    assert res["calendar_ahead_unconfirmed"][0]["report_period"] == "2026-12"


def test_observation_json_registration_and_upsert():
    import tempfile
    from pathlib import Path
    payload = [
        {"vendor": "WINDS", "vendor_code": "M0000604",
         "report_period": "2026-11-30", "value_text": "7418.965149",
         "series_update_date": "20261218"},
        {"vendor": "IFIND", "vendor_code": "M006701958",
         "report_period": "2026-11-30", "value_text": "1.4066亿"},
        {"vendor": "IFIND", "vendor_code": "S005915532",
         "report_period": "2026-11-30", "value_text": "224.5999万"},
        {"vendor": "WINDS", "vendor_code": "M0000612",
         "report_period": "2026-11-30", "value_text": "0.6",
         "series_update_date": "20261209"},
        {"vendor": "IFIND", "vendor_code": "M002826730",
         "report_period": "2026-11-30", "value_text": "0.6"},
        {"vendor": "WINDS", "vendor_code": "M0001227",
         "report_period": "2026-11-30", "value_text": "5.3",
         "series_update_date": "20261209"},
        {"vendor": "IFIND", "vendor_code": "M002826865",
         "report_period": "2026-11-30", "value_text": "5.3"},
    ]
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "obs.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        got = _load_observations(str(p))
        assert len(got) == 7
        assert all(g["vendor_name"] for g in got)
        bad = Path(d) / "bad.json"
        bad.write_text(json.dumps([{**payload[0], "vendor": "IFIND"}]), encoding="utf-8")
        with pytest.raises(ValueError):
            _load_observations(str(bad))

    class _Sess:
        def __init__(self):
            self.store = {}

        def execute(self, sql, params=None):
            self.sql, self.params = str(sql), params
            return self

        def first(self):
            key = (self.params["vendor"], self.params["code"], self.params["rp"])
            row = self.store.get(key)
            return (row["first"], row["last"], row["n"], row["baseline"]) if row else None

    sess = _Sess()
    rec = {"vendor": "WINDS", "vendor_code": "M0000604", "vendor_name": "x",
           "report_period": "2026-11-30", "value_text": "1"}
    t0 = datetime(2027, 1, 1, 10, 0)
    assert upsert_observation(sess, rec, t0, baseline=True)["action"] == "insert"
    sess.store[("WINDS", "M0000604", "2026-11-30")] = dict(
        first=t0, last=t0, n=1, baseline=True)
    t1 = datetime(2027, 1, 4, 9, 0)
    assert upsert_observation(sess, rec, t1, baseline=False)["baseline"] is True
    assert "LEAST(first_observed_at" in sess.sql and "GREATEST(last_observed_at" in sess.sql


def test_three_tracks_seven_sources_registered_and_calendar_lock_covers_nbs_cpi_2026():
    assert len(OBSERVED_SOURCES) == 7
    assert TRACKS == (("CUSTOMS_GOV", "CUSTOMS_FLASH"),
                      ("STATS_GOV", "NBS_CPI"), ("STATS_GOV", "NBS_PPI"))
    # 2026 官方日程表 CPI/PPI 同日 09:30，静态 URL 留证（非动态首页）
    assert NBS_CAL_2026 != NBS_CAL_LATEST
    assert "t20251224_1962137.html" in NBS_CAL_2026
    cpi_2026 = [r for r in OFFICIAL_CALENDAR_LOCK
                if r["series_code"] == "NBS_CPI" and r["published_at"].startswith("2026")]
    ppi_2026 = {r["report_period"]: r["published_at"] for r in OFFICIAL_CALENDAR_LOCK
                if r["series_code"] == "NBS_PPI" and r["published_at"].startswith("2026")}
    assert len(cpi_2026) == 12
    assert all(r["published_at"] == ppi_2026[r["report_period"]]
               and r["evidence_url"] == NBS_CAL_2026 for r in cpi_2026)
    res = classify_deviation([], CAL, now=NOW)
    assert res["n_tracks"] == 3
    assert set(res["by_track"]) == {"CUSTOMS_GOV:CUSTOMS_FLASH",
                                    "STATS_GOV:NBS_CPI", "STATS_GOV:NBS_PPI"}


def test_nbs_tracks_isolated_and_wind_on_time_not_false_positive():
    obs = [
        _obs("2026-12-08", baseline=True, rp="2026-10-31"),
        # Wind CPI/PPI updateDate=20261209，与官方 2026-12-09 09:30 同日
        _obs("2026-12-09", baseline=False, code="M0000612"),
        _obs("2026-12-09", baseline=False, code="M002826730"),
        _obs("2026-12-09", baseline=False, code="M0001227"),
        _obs("2026-12-09", baseline=False, code="M002826865"),
    ]
    res = classify_deviation(obs, CAL, now=NOW)
    assert res["passed"] is True
    assert len(res["on_time"]) == 4
    assert res["by_track"]["STATS_GOV:NBS_CPI"]["decidable_new_periods"] == 2
    assert res["by_track"]["STATS_GOV:NBS_PPI"]["decidable_new_periods"] == 2
    # CPI 主线提前泄露不能被 PPI 与海关主线的 ON_TIME 掩盖
    # 用同一 (vendor, code, report_period) 唯一键上的提前观测替换 Wind CPI 原 ON_TIME 行
    obs_leak = ([o for o in obs if not (o["vendor_code"] == "M0000612"
                                       and o["report_period"] == "2026-11-30")]
                + [_obs("2026-12-08", baseline=False, code="M0000612")])
    bad = classify_deviation(obs_leak, CAL, now=NOW)
    assert bad["passed"] is False and len(bad["early_leaks"]) == 1
    assert bad["early_leaks"][0]["track"] == "STATS_GOV:NBS_CPI"
    assert bad["early_leaks"][0]["delta_days"] == -1
    assert bad["by_track"]["STATS_GOV:NBS_PPI"]["passed"] is True


class _DevCtx:
    """守卫三态对拍：按主线的内存观测台账 + 官方日历，验证早泄与空集。"""

    def __init__(self, obs_rows):
        self.obs = obs_rows

    def rows(self, sql, **params):
        if "count(DISTINCT o.vendor_code)" not in str(sql):
            raise AssertionError("unexpected SQL")
        src = re.search(r"c\.source_code = '([^']+)'", str(sql)).group(1)
        ser = re.search(r"c\.series_code = '([^']+)'", str(sql)).group(1)
        codes = set(re.search(r"o\.vendor_code IN \(([^)]+)\)", str(sql)).group(1)
                    .replace("'", "").replace(" ", "").split(","))
        matched = [o for o in self.obs
                   if o["code"] in codes
                   and (src, ser) == o["track_tuple"]]
        n_base = sum(1 for o in matched if o["baseline"])
        n_leak = sum(1 for o in matched if not o["baseline"]
                     and o["seen"] < o["pub"])
        return [(len(matched), n_base,
                 len({o["code"] for o in matched}), n_leak)]


def _dev_row(code, seen, baseline, pub="2026-12-08",
             track=("CUSTOMS_GOV", "CUSTOMS_FLASH")):
    return {"code": code, "seen": seen, "baseline": baseline, "pub": pub,
            "track_tuple": track}


def test_guard_deviation_three_states():
    clean = [_dev_row("M0000604", "2026-12-08", True),
             _dev_row("M006701958", "2026-12-18", False),
             _dev_row("S005915532", "2026-12-08", False),
             _dev_row("M0000612", "2026-11-09", True,
                      pub="2026-11-09", track=("STATS_GOV", "NBS_CPI")),
             _dev_row("M0000612", "2026-12-09", True,
                      pub="2026-12-09", track=("STATS_GOV", "NBS_CPI")),
             _dev_row("M002826730", "2026-12-09", False,
                      pub="2026-12-09", track=("STATS_GOV", "NBS_CPI")),
             _dev_row("M0001227", "2026-11-09", True,
                      pub="2026-11-09", track=("STATS_GOV", "NBS_PPI")),
             _dev_row("M0001227", "2026-12-09", True,
                      pub="2026-12-09", track=("STATS_GOV", "NBS_PPI")),
             _dev_row("M002826865", "2026-12-09", False,
                      pub="2026-12-09", track=("STATS_GOV", "NBS_PPI"))]
    ok, _, obs, _ = _c_fund_calendar_deviation_checked(_DevCtx(clean))
    assert ok, obs
    assert "early_leak=0" in obs and "matched=9" in obs and "decidable=4" in obs
    assert "STATS_GOV:NBS_CPI" in obs and "STATS_GOV:NBS_PPI" in obs
    leak = ([_dev_row("M0000604", "2026-12-07", False, pub="2026-12-08")]
            + [r for r in clean if r["code"] != "M0000604"])
    ok_l, _, obs_l, _ = _c_fund_calendar_deviation_checked(_DevCtx(leak))
    assert not ok_l and "early_leak=1" in obs_l
    ok_e, _, obs_e, _ = _c_fund_calendar_deviation_checked(_DevCtx([]))
    assert not ok_e and "matched=0" in obs_e

# -*- coding: utf-8 -*-
"""CL-20270101-01：实际海关序列首次出现日 vs 官方日历偏差判据与防伪。

实验组（非空集、含候选新判据，非仅复现旧逻辑）：
  1. EARLY_LEAK：非基线观测早于官方日历日 → 必须检出；
  2. VENDOR_LAG：实测 Wind updateDate 晚于官方日历日 10 天 → 记滞后不判官方异常；
  3. BASELINE：首次接入历史期即使"看似提前"也不参与判定；
  4. 模拟官方改期：把官方日历日从 12-08 推后到 12-20 → 已观测期变 EARLY_LEAK；
  5. 空集保护：无非基线新期时状态显式 BASELINE_ONLY_NO_DECIDABLE_SAMPLE。
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from app.data.fund_calendar_deviation import (
    OBSERVED_SOURCES,
    classify_deviation,
    upsert_observation,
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
]
NOW = datetime(2027, 1, 15, 10, 0)


def _obs(day: str, baseline: bool = False, code: str = "M0000604",
         rp: str = "2026-11-30") -> dict:
    return {"vendor": "WINDS" if code == "M0000604" else "IFIND",
            "vendor_code": code, "report_period": rp,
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
    ]
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "obs.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        got = _load_observations(str(p))
        assert len(got) == 3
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


class _DevCtx:
    """守卫三态对拍：内存观测台账 + 官方日历，验证早泄与空集。"""

    def __init__(self, obs_rows):
        self.obs = obs_rows

    def rows(self, sql, **params):
        if "count(DISTINCT o.vendor_code)" in str(sql):
            matched = [o for o in self.obs if o["code"] in
                       ("M0000604", "M006701958", "S005915532")]
            n_base = sum(1 for o in matched if o["baseline"])
            n_leak = sum(1 for o in matched if not o["baseline"]
                         and o["seen"] < o["pub"])
            return [(len(matched), n_base,
                     len({o["code"] for o in matched}), n_leak)]
        raise AssertionError("unexpected SQL")


def _dev_row(code, seen, baseline, pub="2026-12-08"):
    return {"code": code, "seen": seen, "baseline": baseline, "pub": pub}


def test_guard_deviation_three_states():
    clean = [_dev_row("M0000604", "2026-12-08", True),
             _dev_row("M006701958", "2026-12-18", False),
             _dev_row("S005915532", "2026-12-08", False)]
    ok, _, obs, _ = _c_fund_calendar_deviation_checked(_DevCtx(clean))
    assert ok, obs
    assert "early_leak=0" in obs and "decidable=2" in obs
    leak = [_dev_row("M0000604", "2026-12-07", False, pub="2026-12-08")] + clean[1:]
    ok_l, _, obs_l, _ = _c_fund_calendar_deviation_checked(_DevCtx(leak))
    assert not ok_l and "early_leak=1" in obs_l
    ok_e, _, obs_e, _ = _c_fund_calendar_deviation_checked(_DevCtx([]))
    assert not ok_e and "matched=0" in obs_e

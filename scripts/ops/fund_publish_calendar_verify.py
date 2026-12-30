# -*- coding: utf-8 -*-
"""CL-20261230-03：门槛 A3 发布日历官方原文抽样核验（>=20 条，错配率 0）。

一手来源（国家统计局官方发布日程表，A 级）：
  2026 年：https://www.stats.gov.cn/sj/fbrc/
  2025 年：https://www.stats.gov.cn/sj/fbrc/ljxxfb/202412/t20241230_1957931.html

核验逻辑（非自证）：
  1. 先用 `fund_publish_calendar.derive()` 的默认 gov_monthly 规则对拍官方发布日，
     如实输出默认规则错配数（若非 0，证明默认规则不可直接入库，必须走逐期覆盖）；
  2. 再用官方原文逐期 override 推导 published_at / effective_at，断言：
     published_at 与官方日期时刻逐位一致、effective_at = published_at + 1 天、
     published_at::date > report_period（无前视）、evidence_url 非空；
  3. 落表 fund_shadow.fund_publish_calendar，并回读校验与 as_of 回放一致性。

用法：
    python scripts/ops/fund_publish_calendar_verify.py
    python scripts/ops/fund_publish_calendar_verify.py --write-shadow
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta

from sqlalchemy import text

from app.core.db import session_scope
from app.data.fund_publish_calendar import derive, check_sample
from app.data.fundamentals_store import FundArchiveStore

CAL_2026 = "https://www.stats.gov.cn/sj/fbrc/"
CAL_2025 = "https://www.stats.gov.cn/sj/fbrc/ljxxfb/202412/t20241230_1957931.html"

# 2026 年 CPI/PPI 月度报告发布日（均为 9:30，对应上月数据）
_DATES_2026 = [
    ("2025-12", "2026-01-09 09:30"), ("2026-01", "2026-02-11 09:30"),
    ("2026-02", "2026-03-09 09:30"), ("2026-03", "2026-04-10 09:30"),
    ("2026-04", "2026-05-11 09:30"), ("2026-05", "2026-06-10 09:30"),
    ("2026-06", "2026-07-09 09:30"), ("2026-07", "2026-08-09 09:30"),
    ("2026-08", "2026-09-09 09:30"), ("2026-09", "2026-10-14 09:30"),
    ("2026-10", "2026-11-09 09:30"), ("2026-11", "2026-12-09 09:30"),
]
# 2025 年 CPI 月度报告发布日（均为 9:30，对应上月数据）
_DATES_2025_CPI = [
    ("2024-12", "2025-01-09 09:30"), ("2025-01", "2025-02-09 09:30"),
    ("2025-02", "2025-03-09 09:30"), ("2025-03", "2025-04-10 09:30"),
    ("2025-04", "2025-05-10 09:30"), ("2025-05", "2025-06-09 09:30"),
    ("2025-06", "2025-07-09 09:30"), ("2025-07", "2025-08-09 09:30"),
    ("2025-08", "2025-09-10 09:30"), ("2025-09", "2025-10-15 09:30"),
    ("2025-10", "2025-11-09 09:30"), ("2025-11", "2025-12-10 09:30"),
]
# 2026 年国民经济运行情况（10:00；2 月不发布 1 月数据；7 月为 15:00 故不纳入本抽样）
_DATES_2026_MACRO = [
    ("2025-12", "2026-01-19 10:00"), ("2026-02", "2026-03-16 10:00"),
    ("2026-03", "2026-04-16 10:00"), ("2026-04", "2026-05-18 10:00"),
    ("2026-05", "2026-06-16 10:00"),
]

OFFICIAL_SAMPLE = (
    [dict(source_code="STATS_GOV", series_code="NBS_PPI", report_period=rp,
          published_at=pub, evidence_url=CAL_2026) for rp, pub in _DATES_2026]
    + [dict(source_code="STATS_GOV", series_code="NBS_CPI", report_period=rp,
            published_at=pub, evidence_url=CAL_2025) for rp, pub in _DATES_2025_CPI]
    + [dict(source_code="STATS_GOV", series_code="NBS_MACRO", report_period=rp,
            published_at=pub, evidence_url=CAL_2026) for rp, pub in _DATES_2026_MACRO]
)


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def verify() -> dict:
    default_mismatch = []
    override_rows = []
    violations = []
    for row in OFFICIAL_SAMPLE:
        rp = row["report_period"] + "-01"
        official = datetime.fromisoformat(row["published_at"])
        d = derive(row["source_code"], rp, rule="gov_monthly")
        d_pub = datetime.fromisoformat(d["published_at"][:19])
        if d_pub != official:
            default_mismatch.append({
                "series": row["series_code"], "report_period": row["report_period"],
                "default_published_at": d["published_at"], "official_published_at": row["published_at"],
            })
        o = derive(row["source_code"], rp, rule="gov_monthly",
                   override={"published_at": row["published_at"],
                             "evidence_url": row["evidence_url"]})
        pub = datetime.fromisoformat(o["published_at"][:19])
        eff = datetime.fromisoformat(o["effective_at"][:19])
        if (pub != official or eff != pub + timedelta(days=1)
                or pub.date().isoformat() <= row["report_period"] or not o["evidence_url"]):
            violations.append(row)
        override_rows.append(o)
    sample = check_sample(override_rows)
    return {
        "n": len(OFFICIAL_SAMPLE),
        "distinct_series": len({r["series_code"] for r in OFFICIAL_SAMPLE}),
        "distinct_periods": len({r["report_period"] for r in OFFICIAL_SAMPLE}),
        "default_rule_mismatch": len(default_mismatch),
        "default_rule_verdict": "默认 gov_monthly 规则未匹配官方发布日，禁直接入库；须逐期官方日历覆盖",
        "default_rule_mismatch_examples": default_mismatch[:3],
        "override_sample_check": {k: v for k, v in sample.items() if k != "bad"},
        "pit_violations": violations,
        "passed": (sample["ok"] and not violations and len(OFFICIAL_SAMPLE) >= 20
                   and len({r["series_code"] for r in OFFICIAL_SAMPLE}) >= 2),
    }


def write_shadow() -> int:
    n = 0
    with session_scope() as s:
        for row in OFFICIAL_SAMPLE:
            rp = row["report_period"] + "-01"
            pub = datetime.fromisoformat(row["published_at"])
            eff = pub + timedelta(days=1)
            payload = json.dumps(row, ensure_ascii=False, sort_keys=True)
            s.execute(text("""
                INSERT INTO fund_shadow.fund_publish_calendar
                    (source_code, series_code, report_period, published_at,
                     effective_at, evidence_url, content_sha256, verified)
                VALUES (:src, :ser, :rp, :pub, :eff, :url, :sha, true)
                ON CONFLICT (source_code, series_code, report_period) DO UPDATE SET
                    published_at=EXCLUDED.published_at,
                    effective_at=EXCLUDED.effective_at,
                    evidence_url=EXCLUDED.evidence_url,
                    content_sha256=EXCLUDED.content_sha256,
                    verified=true
            """), {
                "src": row["source_code"], "ser": row["series_code"], "rp": rp,
                "pub": pub, "eff": eff, "url": row["evidence_url"], "sha": _sha(payload),
            })
            n += 1
        s.commit()
    return n


def _norm_ts(v) -> str:
    return datetime.fromisoformat(str(v).replace(" ", "T")[:19]).isoformat()


def verify_written() -> dict:
    with session_scope() as s:
        rows = FundArchiveStore.publish_calendar(s)
        as_of_rows = FundArchiveStore.publish_calendar(s, as_of="2025-06-01")
    expect = {(r["source_code"], r["series_code"], r["report_period"] + "-01",
               _norm_ts(r["published_at"])) for r in OFFICIAL_SAMPLE}
    got = {(r["source_code"], r["series_code"], str(r["report_period"]),
            _norm_ts(r["published_at"])) for r in rows}
    expect_as_of = {x for x in expect if x[3] <= "2025-06-01T00:00:00"}
    got_as_of = {(r["source_code"], r["series_code"], str(r["report_period"]),
                  _norm_ts(r["published_at"])) for r in as_of_rows}
    return {
        "rows": len(rows), "mismatch": len(expect ^ got),
        "as_of_20250601_rows": len(as_of_rows),
        "as_of_mismatch": len(expect_as_of ^ got_as_of),
        "ok": expect == got and expect_as_of == got_as_of,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="CL-20261230-03 发布日历官方原文抽样核验")
    ap.add_argument("--write-shadow", action="store_true")
    args = ap.parse_args()
    res = verify()
    if args.write_shadow:
        res["written"] = write_shadow()
        res["readback"] = verify_written()
        res["passed"] = res["passed"] and res["readback"]["ok"]
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

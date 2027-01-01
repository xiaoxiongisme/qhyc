# -*- coding: utf-8 -*-
"""CL-20261230-03 / CL-20261231-07：官方发布日历原文核验、写入与定期巡检。

一手来源（A 级，单一事实源见 app.data.fund_publish_calendar.OFFICIAL_CALENDAR_LOCK）：
  1. 国家统计局官方发布日程表（65 条，含 CL-20270101-05 新增 2027 年 CPI/PPI 24 条）：
     2027 年 https://www.stats.gov.cn/xw/tjxw/tzgg/202612/t20261227_1966161.html
     （2026-12-28 09:30 发布；英文版 t20261229_1966201.html 双源逐位交叉核对）
     2026 年 https://www.stats.gov.cn/xxgk/sjfb/fbrcb/202512/t20251224_1962137.html
     （2026年主要统计信息发布日程表，成文 2025-12-25，索引号 410A04-0401-202512-0001）
     2025 年 https://www.stats.gov.cn/sj/fbrc/ljxxfb/202412/t20241230_1957931.html
  2. 海关总署公告2025年第240号《2026年中国海关统计数据公布时间表》（34 条）：
     http://www.customs.gov.cn/customs/2026-03/11/article_2026031116150585435.html
     发布时间 2026-03-11 16:09，落款 2025-12-05，现行有效（2026年度）；
     33 个月度快讯/月刊/在线查询日期 + 1 个 2025 年度年鉴日期。
  星期交叉字典：海关 2026（34 日）+ 统计局 2027（12 日）逐条对拍公告中文星期。

核验逻辑（非自证）：
  1. 先用各来源默认规则（gov_monthly / customs_monthly / customs_annual）对拍官方日，
     如实输出默认规则错配数（若非 0，证明默认规则不可直接入库，必须逐期覆盖）；
  2. 用官方原文逐期 override 推导 published_at / effective_at，断言：
     published_at 与官方日期时刻逐位一致、海关日期与公告中文星期逐条一致、
     effective_at = published_at + 1 天、published_at::date > report_period（无前视）、
     evidence_url 非空；
  3. 落表 fund_shadow.fund_publish_calendar，并回读逐条全字段对拍与 as_of 回放一致性；
  4. --check 只读巡检模式：供每周定期检查调用，测 DB 与锁定清单逐位一致、
     双来源覆盖与零前视，任何篡改/漏写/多写均 FAIL。

用法：
    python scripts/ops/fund_publish_calendar_verify.py            # 只校验清单，不写库
    python scripts/ops/fund_publish_calendar_verify.py --write-shadow
    python scripts/ops/fund_publish_calendar_verify.py --check    # 只读生产巡检
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import text

from app.core.db import session_scope
from app.data.fund_publish_calendar import (
    CUSTOMS_2026_ANNOUNCEMENT,
    CUSTOMS_2026_WEEKDAYS,
    NBS_CAL_2027_ANNOUNCEMENT,
    NBS_2027_WEEKDAYS,
    OFFICIAL_CALENDAR_LOCK,
    OFFICIAL_RULE_BY_SERIES,
    check_sample,
    derive,
)
from app.data.fundamentals_store import FundArchiveStore

_WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
CAL_2026 = "https://www.stats.gov.cn/xxgk/sjfb/fbrcb/202512/t20251224_1962137.html"
CAL_2025 = "https://www.stats.gov.cn/sj/fbrc/ljxxfb/202412/t20241230_1957931.html"
CAL_2027 = NBS_CAL_2027_ANNOUNCEMENT["url"]
CUSTOMS_CAL_2026 = CUSTOMS_2026_ANNOUNCEMENT["url"]
OFFICIAL_SAMPLE = OFFICIAL_CALENDAR_LOCK
# 公告原文中文星期交叉字典：海关 2026（34 日）+ 统计局 2027（12 日）
OFFICIAL_WEEKDAYS: dict[str, str] = {**CUSTOMS_2026_WEEKDAYS, **NBS_2027_WEEKDAYS}
NBS_2027_DAYS = set(NBS_2027_WEEKDAYS)


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _norm_ts(v) -> str:
    return datetime.fromisoformat(str(v).replace(" ", "T")[:19]).isoformat()


def _expected_tuple(row: dict) -> tuple[str, ...]:
    rp = row["report_period"] + "-01"
    pub = datetime.fromisoformat(row["published_at"])
    eff = pub + timedelta(days=1)
    return (row["source_code"], row["series_code"], rp,
            _norm_ts(pub), _norm_ts(eff), row["evidence_url"], _sha(json.dumps(
                row, ensure_ascii=False, sort_keys=True)))


def verify() -> dict:
    default_mismatch = []
    override_rows = []
    violations = []
    weekday_violations = []
    nbs_2027_seen: set[str] = set()
    for row in OFFICIAL_CALENDAR_LOCK:
        rp = row["report_period"] + "-01"
        official = datetime.fromisoformat(row["published_at"])
        rule = OFFICIAL_RULE_BY_SERIES[row["series_code"]]
        d = derive(row["source_code"], rp, rule=rule)
        d_pub = datetime.fromisoformat(d["published_at"][:19])
        if d_pub != official:
            default_mismatch.append({
                "source": row["source_code"], "series": row["series_code"],
                "report_period": row["report_period"],
                "rule": rule, "default_published_at": d["published_at"],
                "official_published_at": row["published_at"],
            })
        day = official.date().isoformat()
        if (row["source_code"] == "CUSTOMS_GOV" and day in CUSTOMS_2026_WEEKDAYS) or (
            row["source_code"] == "STATS_GOV" and day in NBS_2027_WEEKDAYS
        ):
            want_wd = OFFICIAL_WEEKDAYS.get(day)
            got_wd = _WEEKDAY_CN[official.weekday()]
            if want_wd != got_wd:
                weekday_violations.append({
                    "day": day, "expected_from_announcement": want_wd,
                    "computed": got_wd, "source": row["source_code"],
                })
        if row["source_code"] == "STATS_GOV" and day in NBS_2027_DAYS:
            nbs_2027_seen.add(day)
        o = derive(row["source_code"], rp, rule=rule,
                   override={"published_at": row["published_at"],
                             "evidence_url": row["evidence_url"]})
        pub = datetime.fromisoformat(o["published_at"][:19])
        eff = datetime.fromisoformat(o["effective_at"][:19])
        if (pub != official or eff != pub + timedelta(days=1)
                or pub.date().isoformat() <= row["report_period"] or not o["evidence_url"]):
            violations.append(row)
        override_rows.append(o)
    sample = check_sample(override_rows)
    by_source = dict(Counter(r["source_code"] for r in OFFICIAL_CALENDAR_LOCK))
    by_series = dict(Counter(r["series_code"] for r in OFFICIAL_CALENDAR_LOCK))
    default_by_source = dict(Counter(x["source"] for x in default_mismatch))
    return {
        "n": len(OFFICIAL_CALENDAR_LOCK),
        "lock_sha256": _sha(json.dumps(
            [dict(r) for r in OFFICIAL_CALENDAR_LOCK], ensure_ascii=False, sort_keys=True)),
        "by_source": by_source,
        "by_series": by_series,
        "distinct_series": len(by_series),
        "distinct_periods": len({r["report_period"] for r in OFFICIAL_CALENDAR_LOCK}),
        "default_rule_mismatch": len(default_mismatch),
        "default_rule_mismatch_by_source": default_by_source,
        "default_rule_verdict": "默认规则未匹配官方发布日，禁直接入库；须逐期官方日历覆盖",
        "default_rule_mismatch_examples": default_mismatch[:3],
        "weekday_violations": weekday_violations,
        "nbs_2027_days_covered": len(nbs_2027_seen),
        "override_sample_check": {k: v for k, v in sample.items() if k != "bad"},
        "pit_violations": violations,
        "passed": (sample["ok"] and not violations and not weekday_violations
                   and len(OFFICIAL_CALENDAR_LOCK) >= 20
                   and len(by_series) >= 2
                   and by_source.get("STATS_GOV", 0) >= 20
                   and by_source.get("CUSTOMS_GOV", 0) >= 20
                   and nbs_2027_seen == NBS_2027_DAYS),
    }


def write_shadow() -> int:
    n = 0
    with session_scope() as s:
        for row in OFFICIAL_CALENDAR_LOCK:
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


def verify_written() -> dict:
    """全字段逐条对拍（不经 Store 过滤，防违规行被静默忽略）＋ as_of 回放。"""
    expect = {_expected_tuple(r) for r in OFFICIAL_CALENDAR_LOCK}
    with session_scope() as s:
        raw = [tuple(r) for r in s.execute(text("""
            SELECT source_code, series_code, report_period::text,
                   published_at, effective_at, evidence_url, content_sha256
            FROM fund_shadow.fund_publish_calendar
        """)).all()]
        got = {(r[0], r[1], r[2], _norm_ts(r[3]), _norm_ts(r[4]), r[5], r[6])
               for r in raw}
        as_of_rows = FundArchiveStore.publish_calendar(s, as_of="2025-06-01")
    expect_as_of = {x for x in expect if x[3] <= "2025-06-01T00:00:00"}
    got_as_of = {(r["source_code"], r["series_code"], str(r["report_period"]),
                  _norm_ts(r["published_at"])) for r in as_of_rows}
    expect_as_of_4 = {(x[0], x[1], x[2], x[3]) for x in expect_as_of}
    missing = sorted(expect - got)
    extra = sorted(got - expect)
    return {
        "rows": len(raw),
        "expected": len(expect),
        "mismatch": len(missing) + len(extra),
        "missing": missing[:10],
        "extra": extra[:10],
        "as_of_20250601_rows": len(as_of_rows),
        "as_of_mismatch": len(expect_as_of_4 ^ got_as_of),
        "ok": expect == got and expect_as_of_4 == got_as_of,
    }


def check_only() -> dict:
    """CL-20261231-07：只读定期巡检，不写库。"""
    v = verify()
    rb = verify_written()
    return {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "mode": "read_only_check",
        "lock_sha256": v["lock_sha256"],
        "by_source": v["by_source"],
        "by_series": v["by_series"],
        "default_rule_mismatch": v["default_rule_mismatch"],
        "weekday_violations": v["weekday_violations"],
        "pit_violations": v["pit_violations"],
        "readback": rb,
        "passed": bool(v["passed"] and rb["ok"]),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="CL-20261231-07 官方发布日历核验/写入/巡检")
    ap.add_argument("--write-shadow", action="store_true")
    ap.add_argument("--check", action="store_true",
                    help="只读巡检：DB 与锁定清单逐条全字段对拍，不写库")
    args = ap.parse_args()
    if args.check:
        res = check_only()
    else:
        res = verify()
        if args.write_shadow:
            res["written"] = write_shadow()
            res["readback"] = verify_written()
            res["passed"] = res["passed"] and res["readback"]["ok"]
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

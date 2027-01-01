"""CL-20270101-08：国家统计局日程表页面变更与锁定清单哈希每周巡检。

用法：
  python scripts/ops/nbs_schedule_drift_check.py                 # 联网抓取两页，只读输出 JSON
  python scripts/ops/nbs_schedule_drift_check.py --record        # 联网抓取并写巡检台账
  python scripts/ops/nbs_schedule_drift_check.py --html-file P --url U  # 离线留证回放

严格禁止：自动改写 fund_shadow.fund_publish_calendar 或 OFFICIAL_CALENDAR_LOCK。
官方改期属 A 级一手事实，仅报告结构化 diff，等待人工核认后更新锁定清单。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request

from sqlalchemy import text

from app.core.db import session_scope
from app.data.nbs_schedule_drift import NBS_DRIFT_TARGETS, evaluate_page

_UA = {"User-Agent": "Mozilla/5.0 (compatible; qhyc-calendar-audit/1.0)"}
_TIMEOUT = 20


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        return resp.read().decode("utf-8", "replace")


def _prev_page_sha(session, url: str) -> str:
    row = session.execute(text("""
        SELECT page_sha256 FROM fund_shadow.fund_nbs_schedule_audit
         WHERE url = :url
         ORDER BY checked_at DESC, check_id DESC LIMIT 1
    """), {"url": url}).first()
    return str(row[0]) if row else ""


def _record(session, url: str, result: dict) -> dict:
    prev = _prev_page_sha(session, url)
    status = result["status"]
    diff = {
        "rescheduled": result["rescheduled"],
        "added": result["added"],
        "removed": result["removed"],
        "parse_errors": result["parse_errors"],
        "prev_page_sha256": prev,
    }
    if (status == "DRIFT_NONE" and prev
            and prev != result["page_sha256"]):
        status = "PAGE_CHANGED_CALENDAR_STABLE"
        diff["page_changed"] = True
    session.execute(text("""
        INSERT INTO fund_shadow.fund_nbs_schedule_audit
            (url, year, page_sha256, page_calendar_sha256, lock_calendar_sha256,
             status, n_page, n_lock, diff_json)
        VALUES
            (:url, :year, :page_sha256, :page_calendar_sha256, :lock_calendar_sha256,
             :status, :n_page, :n_lock, CAST(:diff_json AS jsonb))
    """), {
        "url": url,
        "year": result["year"],
        "page_sha256": result["page_sha256"],
        "page_calendar_sha256": result["page_calendar_sha256"],
        "lock_calendar_sha256": result["lock_calendar_sha256"],
        "status": status,
        "n_page": result["n_page"],
        "n_lock": result["n_lock"],
        "diff_json": json.dumps(diff, ensure_ascii=False),
    })
    result["status"] = status
    result["diff"] = diff
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--record", action="store_true", help="写入 fund_shadow.fund_nbs_schedule_audit")
    ap.add_argument("--url", default="", help="仅巡检指定静态公告 URL")
    ap.add_argument("--html-file", default="", help="离线 HTML 留证文件（配 --url 使用）")
    args = ap.parse_args()

    urls = [args.url] if args.url else list(NBS_DRIFT_TARGETS)
    if args.html_file and len(urls) != 1:
        raise ValueError("--html-file 必须与单个 --url 同时使用")

    results = []
    for url in urls:
        try:
            html_text = (open(args.html_file, encoding="utf-8").read()
                         if args.html_file else _fetch(url))
            res = evaluate_page(html_text, url)
        except Exception as exc:  # noqa: BLE001 - 抓取失败必须 fail-loud
            res = {
                "status": "DRIFT_CHECK_FAILED", "url": url,
                "year": NBS_DRIFT_TARGETS.get(url, {}).get("year", "0"),
                "page_sha256": "", "page_calendar_sha256": "",
                "lock_calendar_sha256": "", "calendar_hash_equal": False,
                "n_page": 0, "n_lock": 0, "rescheduled": [], "added": [],
                "removed": [], "parse_errors": [f"FETCH_FAILED: {type(exc).__name__}: {exc}"],
            }
        if args.record:
            with session_scope() as s:
                res = _record(s, url, res)
        results.append(res)

    bad = any(r["status"] in ("DRIFT_DETECTED", "DRIFT_CHECK_FAILED") for r in results)
    out = {
        "passed": not bad,
        "n_urls": len(results),
        "recorded": args.record,
        "results": results,
    }
    print("NBS_DRIFT_RESULT " + json.dumps(out, ensure_ascii=False))
    return 0 if not bad else 2


if __name__ == "__main__":
    sys.exit(main())

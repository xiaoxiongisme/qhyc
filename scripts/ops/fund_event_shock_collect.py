"""CL-20270102-01：L0-F 突发事件采集与 2 小时入档闭环。

模式：
  --dry-run               只读抓取与分类，输出 FUND_EVENT_SHOCK_RESULT JSON，不写库
  --write                 抓取权威页面，命中 HIGH/MEDIUM 写监测台账；HIGH 生成 shock_event 事件卡
  --ingest-json <path>    注入会话侧 MCP/人工核认的候选事件 JSON（含 backfill 标记）
  --check                 只读巡检：台账非空、HIT_HIGH 全入档、非回填 SLA 零违例

严禁：用采集时刻冒充 published_at；把未证实战果写入 fact_a；自动改写既有事件卡。
"""
from __future__ import annotations

import argparse
import hashlib
import html as _html
import json
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.core.db import session_scope
from app.data.fund_event_shock import (
    SHOCK_SLA_SECONDS,
    TZ_CN,
    build_event_card,
    classify_shock,
    content_sha256,
    parse_published_at,
    sla_lag_seconds,
)

UA = {"User-Agent": "Mozilla/5.0 (compatible; qhyc-fund-event-watch/1.0)"}

# 权威页面：生产容器已实测直连 HTTP 200
ARTICLE_FEEDS = [
    ("CHINANEWS", "https://www.chinanews.com/gj/2027/01-02/10758823.shtml"),
    ("STCN", "https://www.stcn.com/article/detail/4404888.html"),
]
LISTING_FEEDS = [
    ("CHINANEWS", "https://www.chinanews.com.cn/scroll-news/news1.html"),
]
_LINK_RE = re.compile(
    r"<a\s+[^>]*href=[\"']((?:https?:)?//[^\"']+\.shtml)[\"'][^>]*>([^<]{8,160})</a>", re.I
)


def fetch(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")


def _meta_title(html_text: str) -> str:
    m = re.search(r"<title>(.*?)</title>", html_text, re.I | re.S)
    return _html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""


def _body_text(html_text: str, limit: int = 4000) -> str:
    clean = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text, flags=re.I | re.S)
    clean = re.sub(r"<[^>]+>", " ", clean)
    return _html.unescape(re.sub(r"\s+", " ", clean)).strip()[:limit]


def collect_candidates() -> list[dict]:
    """抓取配置页面，产出候选事件；published_at 解析失败显式标 PARSE_FAILED。"""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for source_code, url in ARTICLE_FEEDS:
        try:
            page = fetch(url)
        except Exception as exc:  # noqa: BLE001
            out.append({"source_code": source_code, "url": url, "status": "PARSE_FAILED",
                        "error": f"fetch:{type(exc).__name__}:{str(exc)[:120]}"})
            continue
        title = _meta_title(page)
        body = _body_text(page)
        pub = parse_published_at(page)
        cls = classify_shock(title, body, source_code)
        sha = content_sha256(title, body, url)
        if (source_code, sha) in seen:
            continue
        seen.add((source_code, sha))
        out.append({
            "title": title, "body": body[:800], "url": url, "source_code": source_code,
            "published_at": pub, "content_sha256": sha,
            "status": ("PARSE_FAILED" if pub is None else
                       ("HIT_HIGH" if cls["sla_required"] else
                        ("HIT_MEDIUM" if cls["hit"] else "NO_HIT"))),
            "severity": cls["severity"], "rule_ids": cls["rule_ids"],
            "varieties": cls["varieties"], "source_grade": cls["source_grade"],
        })
    for source_code, url in LISTING_FEEDS:
        try:
            page = fetch(url)
        except Exception as exc:  # noqa: BLE001
            out.append({"source_code": source_code, "url": url, "status": "PARSE_FAILED",
                        "error": f"fetch:{type(exc).__name__}:{str(exc)[:120]}"})
            continue
        for href, title in _LINK_RE.findall(page):
            title = _html.unescape(re.sub(r"\s+", " ", title)).strip()
            cls = classify_shock(title, "", source_code)
            if not cls["sla_required"]:
                continue
            full_url = ("https:" + href) if href.startswith("//") else href
            try:
                art = fetch(full_url)
            except Exception as exc:  # noqa: BLE001
                out.append({"source_code": source_code, "url": full_url, "title": title,
                            "status": "PARSE_FAILED",
                            "error": f"article_fetch:{type(exc).__name__}"})
                continue
            pub = parse_published_at(art)
            body = _body_text(art)
            sha = content_sha256(title, body, full_url)
            if (source_code, sha) in seen:
                continue
            seen.add((source_code, sha))
            out.append({
                "title": title, "body": body[:800], "url": full_url, "source_code": source_code,
                "published_at": pub, "content_sha256": sha,
                "status": ("PARSE_FAILED" if pub is None else "HIT_HIGH"),
                "severity": cls["severity"], "rule_ids": cls["rule_ids"],
                "varieties": cls["varieties"], "source_grade": cls["source_grade"],
            })
    return out


def write_candidates(cands: list[dict], mode: str = "collect") -> dict:
    """幂等写监测台账；HIT_HIGH 同步生成事件卡（首次发现即入库）。"""
    n_watch = n_card = n_skip = 0
    now_iso = datetime.now(TZ_CN).isoformat(timespec="seconds")
    with session_scope() as s:
        from sqlalchemy import text
        for c in cands:
            status = c.get("status", "NO_HIT")
            pub = c.get("published_at")
            if status == "PARSE_FAILED" or not pub:
                n_skip += 1
                continue
            cls = classify_shock(c.get("title", ""), c.get("body", ""), c.get("source_code", ""))
            card = build_event_card(
                title=c.get("title", ""), body=c.get("body", ""), url=c.get("url", ""),
                source_code=c.get("source_code", ""), published_at=pub,
                varieties=c.get("varieties") or cls["varieties"] or ["MA"],
                event_date=c.get("event_date"),
                fact_a=c.get("fact_a") or c.get("title", ""),
                mechanism_c=c.get("mechanism_c", ""),
                unexplained_residual=c.get("unexplained_residual", ""),
                backfill=bool(c.get("backfill", False)),
                ingested_at=now_iso,
                source_grade=c.get("source_grade"),
            )
            is_high = status == "HIT_HIGH"
            s.execute(text("""
                INSERT INTO fund_shadow.fund_event_watch
                    (event_id, source_code, url, headline, published_at,
                     first_detected_at, last_detected_at, severity, rule_ids, varieties,
                     status, ingested_at, lag_seconds, backfill_flag, content_sha256, run_mode)
                VALUES
                    (:event_id, :source_code, :url, :headline, :published_at,
                     :detected_at, :detected_at, :severity, :rule_ids, :varieties,
                     :status, :ingested_at, :lag_seconds, :backfill_flag, :sha, :run_mode)
                ON CONFLICT (source_code, content_sha256) DO NOTHING
            """), {
                "event_id": card["event_id"],
                "source_code": c.get("source_code", ""),
                "url": c.get("url", ""),
                "headline": c.get("title", ""),
                "published_at": pub,
                "detected_at": now_iso,
                "severity": c.get("severity", cls["severity"]),
                "rule_ids": ",".join(c.get("rule_ids") or cls["rule_ids"]),
                "varieties": ",".join(card["varieties_all"]),
                "status": status,
                "ingested_at": now_iso if is_high else None,
                "lag_seconds": sla_lag_seconds(pub, now_iso) if is_high else None,
                "backfill_flag": bool(c.get("backfill", False)),
                "sha": c.get("content_sha256") or card["content_sha256"],
                "run_mode": mode,
            })
            n_watch += 1
            if is_high:
                s.execute(text("""
                    INSERT INTO fund_shadow.fund_archive_event
                        (event_id, variety, event_date, event_type, headline, fact_a,
                         mechanism_c, unexplained_residual, source_grade, published_at,
                         collected_at, ingested_at, source_code, url, content_sha256,
                         backfill_flag, event_kind)
                    VALUES
                        (:event_id, :variety, :event_date, :event_type, :headline, :fact_a,
                         :mechanism_c, :unexplained_residual, :source_grade, :published_at,
                         :collected_at, :ingested_at, :source_code, :url, :content_sha256,
                         :backfill_flag, :event_kind)
                    ON CONFLICT (event_id) DO NOTHING
                """), {k: v for k, v in card.items() if k != "varieties_all"})
                n_card += 1
    return {"n_watch": n_watch, "n_card": n_card, "n_skip": n_skip}


def check_state() -> dict:
    with session_scope() as s:
        from sqlalchemy import text
        rows = s.execute(text("""
            SELECT w.event_id, w.source_code, w.headline, w.published_at,
                   w.ingested_at, w.lag_seconds, w.backfill_flag, w.status,
                   (e.event_id IS NOT NULL) AS archived
              FROM fund_shadow.fund_event_watch w
              LEFT JOIN fund_shadow.fund_archive_event e ON e.event_id = w.event_id
             WHERE w.status = 'HIT_HIGH'
        """)).mappings().all()
        hi = [dict(r) for r in rows]
        missing = [r for r in hi if not r["archived"]]
        breaches = [r for r in hi if not r["backfill_flag"] and (
            r["ingested_at"] is None or r["lag_seconds"] is None
            or float(r["lag_seconds"]) > SHOCK_SLA_SECONDS or float(r["lag_seconds"]) < 0)]
        n_watch = s.execute(text("SELECT count(*) FROM fund_shadow.fund_event_watch")).scalar()
        n_shock = s.execute(text(
            "SELECT count(*) FROM fund_shadow.fund_archive_event WHERE event_kind='shock_event'"
        )).scalar()
    return {
        "n_watch": int(n_watch), "n_shock_events": int(n_shock),
        "n_high": len(hi), "n_missing_archive": len(missing),
        "n_sla_breach": len(breaches), "sla_seconds": SHOCK_SLA_SECONDS,
        "missing": missing[:5], "breaches": breaches[:5],
        "passed": int(n_watch) > 0 and int(n_shock) > 0 and not missing and not breaches,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--ingest-json", type=str, default="")
    ap.add_argument("--backfill-before", type=str, default="",
                    help="仅首次接入存量事件时使用：此 ISO 时刻前公开的候选按 backfill 入账；"
                         "运行期禁止使用，以免真实超时逃过 2h SLA 断言")
    args = ap.parse_args()
    if args.check:
        print("FUND_EVENT_SHOCK_RESULT " + json.dumps(check_state(), ensure_ascii=False))
        return 0 if check_state()["passed"] else 1
    if args.ingest_json:
        cands = json.loads(Path(args.ingest_json).read_text(encoding="utf-8"))
        for c in cands:
            cls = classify_shock(c.get("title", ""), c.get("body", ""), c.get("source_code", ""))
            c.setdefault("severity", cls["severity"])
            c.setdefault("rule_ids", cls["rule_ids"])
            c.setdefault("varieties", cls["varieties"])
            c.setdefault("status", "HIT_HIGH" if cls["sla_required"] else
                         ("HIT_MEDIUM" if cls["hit"] else "NO_HIT"))
            c.setdefault("content_sha256",
                         content_sha256(c.get("title", ""), c.get("body", ""), c.get("url", "")))
        res = write_candidates(cands, mode="ingest_json")
        print("FUND_EVENT_SHOCK_RESULT " + json.dumps(
            {"mode": "ingest_json", **res, **check_state()}, ensure_ascii=False))
        return 0
    cands = collect_candidates()
    if args.dry_run:
        print("FUND_EVENT_SHOCK_RESULT " + json.dumps(
            {"mode": "dry_run",
             "candidates": [{k: v for k, v in c.items() if k != "body"} for c in cands]},
            ensure_ascii=False, indent=2))
        return 0
    cutoff = args.backfill_before
    if cutoff:
        datetime.fromisoformat(cutoff)  # 非法时间直接 fail-loud
        for c in cands:
            if c.get("published_at") and c["published_at"] <= cutoff:
                c["backfill"] = True
    res = write_candidates(cands, mode=("collect" + (f":backfill_before={cutoff}" if cutoff else "")))
    state = check_state()
    print("FUND_EVENT_SHOCK_RESULT " + json.dumps(
        {"mode": "collect", "backfill_before": cutoff or None, **res, **state}, ensure_ascii=False))
    return 0 if res["n_watch"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

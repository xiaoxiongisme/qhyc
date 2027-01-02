# -*- coding: utf-8 -*-
"""CL-20261230-03 / CL-20270101-01/04：基本面记录模块守卫（6 条，全部 block）。

对应《Phase 1 双门槛验收契约》门槛 A：
  · FUND-PIT-NO-LOOKAHEAD  PIT 双锁 + effective_at 一致性 + 回填隔离
  · FUND-ARCHIVE-WIRED     7 张影子表被 FundamentalsStore/FundArchiveStore 真实引用
  · FUND-COVERAGE-DENOM    覆盖矩阵分母非空（120 格）且缺年显式 NO_COVERAGE
  · FUND-SOURCE-GRADE      每条档案四时点/source_grade/快照哈希齐全且非空表
  · FUND-PUBLISH-CALENDAR  官方发布日历 >=20 条原文核验且零前视/零错配
  · FUND-CALENDAR-DEVIATION-CHECKED  3 主线×7 源实际首次出现日 vs 官方日历零提前泄露
"""
from __future__ import annotations

import ast
from pathlib import Path

__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")
from .common import *  # noqa: F401,F403

from sqlalchemy import text

_ROOT = Path(__file__).resolve().parents[2]
_STORE_REL = "app/data/fundamentals_store.py"
_SHADOW_TABLES = (
    "fund_source_registry",
    "fund_archive_doc",
    "fund_archive_event",
    "fund_archive_coverage",
    "fund_factor_daily",
    "fund_factor_event_flag",
    "fund_publish_calendar",
)


def _store_src() -> str:
    p = _ROOT / _STORE_REL
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def _c_fund_pit_no_lookahead(c: Ctx) -> tuple[bool, str, str, str]:
    """因子层 PIT 锁：lag_days>=1、effective_at=published_at+lag_days、空集/回填隔离。"""
    bad_daily, bad_flag = c.rows("""
        SELECT
          (SELECT count(*) FROM fund_shadow.fund_factor_daily
           WHERE lag_days < 1
              OR effective_at <> published_at + (lag_days || ' days')::interval),
          (SELECT count(*) FROM fund_shadow.fund_factor_event_flag
           WHERE lag_days < 1
              OR effective_at <> published_at + (lag_days || ' days')::interval)
    """)[0]
    src = _store_src()
    tree = ast.parse(src) if src else ast.parse("")
    consts = {
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    has_pub_lock = "published_at <= :bound" in consts
    has_eff_lock = "effective_at <= :bound" in consts
    has_lag_guard = "lag_days must be >= 1 (PIT T+1 red line)" in consts
    has_backfill_excl = "backfill_flag = false" in consts
    ok = (int(bad_daily) == 0 and int(bad_flag) == 0
          and has_pub_lock and has_eff_lock and has_lag_guard and has_backfill_excl)
    exp = "0 条 PIT 错位；Store 双锁 + lag>=1 + backfill 排除齐全"
    obs = (f"bad_daily={bad_daily} bad_flag={bad_flag} "
           f"pub_lock={has_pub_lock} eff_lock={has_eff_lock} "
           f"lag_guard={has_lag_guard} backfill_excl={has_backfill_excl}")
    return ok, exp, obs, "CL-20261230-03 门槛 A2"


def _c_fund_archive_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """真实引用断言：6 张影子表均被 Store 引用，且 asof_join 复用既有口径。"""
    src = _store_src()
    tree = ast.parse(src) if src else ast.parse("")
    consts = {
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    missing = [t for t in _SHADOW_TABLES if not any(t in s for s in consts)]
    defs = {
        n.name for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    need_defs = {"load", "load_range", "load_event_flags", "timeline", "attribute",
                 "coverage_matrix", "sources", "publish_calendar"}
    miss_defs = sorted(need_defs - defs)
    calls = [
        (getattr(n.func, "id", None) or getattr(n.func, "attr", None))
        for n in ast.walk(tree) if isinstance(n, ast.Call)
    ]
    asof_wired = "asof_join" in calls
    api_src = (_ROOT / "app/api/routers/fundamentals.py")
    api_wired = api_src.exists() and "FundamentalsStore" in api_src.read_text(encoding="utf-8", errors="replace")
    ok = not missing and not miss_defs and asof_wired and api_wired
    exp = "7 表 + 8 方法 + asof_join + 只读区间 API 全部真实引用（API 禁裸 SQL）"
    obs = f"missing_tables={missing} missing_defs={miss_defs} asof_join={asof_wired} api_wired={api_wired}"
    return ok, exp, obs, "CL-20261230-03 真实引用（防表建了没人读）"


def _c_fund_coverage_denom(c: Ctx) -> tuple[bool, str, str, str]:
    """覆盖矩阵分母非空：120 格、OK+PARTIAL>=72、NO_COVERAGE 显式入账。"""
    rows = c.rows("""
        SELECT count(*) AS n,
               count(*) FILTER (WHERE coverage_status IN ('OK','PARTIAL')) AS ok_part,
               count(*) FILTER (WHERE coverage_status = 'NO_COVERAGE') AS no_cov,
               count(*) FILTER (WHERE coverage_status = 'NOT_APPLICABLE') AS na
        FROM fund_shadow.fund_archive_coverage
    """)[0]
    n, ok_part, no_cov, na = (int(x) for x in rows)
    ok = n >= 120 and ok_part >= 72 and no_cov >= 1 and (ok_part + no_cov + na == n)
    exp = "n>=120, OK+PARTIAL>=72, NO_COVERAGE>=1, 状态全集无 NULL"
    obs = f"n={n} ok_part={ok_part} no_cov={no_cov} na={na}"
    return ok, exp, obs, "CL-20261230-03 门槛 A1 分母非空（防空集假等价）"


def _c_fund_source_grade(c: Ctx) -> tuple[bool, str, str, str]:
    """档案四时点/source_grade/快照哈希齐全，且档案非空（禁真空通过）。"""
    bad_doc, n_doc, bad_evt, n_evt, bad_reg = c.rows("""
        SELECT
          (SELECT count(*) FROM fund_shadow.fund_archive_doc
           WHERE source_grade IS NULL OR published_at IS NULL OR content_sha256 = ''),
          (SELECT count(*) FROM fund_shadow.fund_archive_doc),
          (SELECT count(*) FROM fund_shadow.fund_archive_event
           WHERE source_grade IS NULL OR published_at IS NULL OR content_sha256 = ''),
          (SELECT count(*) FROM fund_shadow.fund_archive_event),
          (SELECT count(*) FROM fund_shadow.fund_source_registry
           WHERE source_grade IS NULL OR source_name = '')
    """)[0]
    ok = (int(bad_doc) == 0 and int(bad_evt) == 0 and int(bad_reg) == 0
          and int(n_doc) >= 1 and int(n_evt) >= 1)
    exp = "0 条缺级/缺时点/缺哈希；doc>=1 且 event>=1（禁空表真空通过）"
    obs = f"bad_doc={bad_doc} n_doc={n_doc} bad_evt={bad_evt} n_evt={n_evt} bad_reg={bad_reg}"
    return ok, exp, obs, "CL-20261230-03 门槛 A1 来源分级与血缘"


def _c_fund_publish_calendar_verified(c: Ctx) -> tuple[bool, str, str, str]:
    """A3：官方发布日历 >=20 条、多序列多期、零前视、零缺证、T+1 一致，
    且与一手公告锁定清单逐条全字段哈希对拍（CL-20261231-07）。
    """
    import hashlib
    import importlib.util as _ilu
    import json as _json
    from datetime import datetime as _dt, timedelta as _td

    n, bad, series, periods, sources = c.rows("""
        SELECT count(*),
               count(*) FILTER (
                   WHERE verified IS NOT TRUE OR evidence_url = ''
                      OR content_sha256 = ''
                      OR published_at::date <= report_period
                      OR effective_at <> published_at + interval '1 day'),
               count(DISTINCT series_code),
               count(DISTINCT report_period),
               count(DISTINCT source_code)
          FROM fund_shadow.fund_publish_calendar
    """)[0]
    n, bad, series, periods, sources = (int(x) for x in (n, bad, series, periods, sources))
    # 单一事实源：直接 import 纯标准库模块级对象，禁脆弱字符串切割
    spec = _ilu.spec_from_file_location(
        "_fund_cal_lock", str(_ROOT / "app/data/fund_publish_calendar.py"))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    expect = set()
    nbs_2027_cpi = nbs_2027_ppi = 0
    nbs_2027_days = set()
    for row in mod.OFFICIAL_CALENDAR_LOCK:
        rp = row["report_period"] + "-01"
        pub = _dt.fromisoformat(row["published_at"])
        eff = pub + _td(days=1)
        sha = hashlib.sha256(_json.dumps(
            row, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        expect.add((row["source_code"], row["series_code"], rp,
                    pub.isoformat(timespec="seconds"), eff.isoformat(timespec="seconds"),
                    row["evidence_url"], sha))
        if row["source_code"] == "STATS_GOV" and row["published_at"].startswith("2027-"):
            nbs_2027_days.add(row["published_at"][:10])
            if row["series_code"] == "NBS_CPI":
                nbs_2027_cpi += 1
            elif row["series_code"] == "NBS_PPI":
                nbs_2027_ppi += 1
    raw = c.rows("""
        SELECT source_code, series_code, report_period::text,
               published_at, effective_at, evidence_url, content_sha256
          FROM fund_shadow.fund_publish_calendar
    """) or []
    def _norm(v):
        return _dt.fromisoformat(str(v).replace(" ", "T")[:19]).isoformat(timespec="seconds")
    got = {(r[0], r[1], r[2], _norm(r[3]), _norm(r[4]), r[5], r[6]) for r in raw}
    missing = len(expect - got)
    extra = len(got - expect)
    src_set = {r[0] for r in raw}
    need_src = {"STATS_GOV", "CUSTOMS_GOV"}
    src_ok = need_src <= src_set
    # CL-20270101-05：2027 年逐期 CPI/PPI 12 日双序列锁定，防止跨年后无 A 级 override
    nbs_2027_ok = (nbs_2027_cpi == 12 and nbs_2027_ppi == 12
                   and nbs_2027_days == set(mod.NBS_2027_WEEKDAYS))
    ok = (n >= 20 and bad == 0 and series >= 2 and periods >= 12
          and sources >= 2 and src_ok and missing == 0 and extra == 0 and nbs_2027_ok)
    exp = ("n>=20, series>=2, periods>=12, bad=0（verified/URL/哈希/无前视/T+1）, "
           "STATS_GOV+CUSTOMS_GOV 双来源, 2027 CPI/PPI 各 12 期且与公告 12 日期一致, "
           "与一手公告锁定清单逐条全字段一致")
    obs = (f"n={n} bad={bad} series={series} periods={periods} sources={sources} "
           f"lock_missing={missing} lock_extra={extra} src_ok={src_ok} "
           f"nbs_2027_cpi={nbs_2027_cpi} nbs_2027_ppi={nbs_2027_ppi} "
           f"nbs_2027_days={len(nbs_2027_days)} nbs_2027_ok={nbs_2027_ok}")
    return ok, exp, obs, "CL-20261230-03/CL-20261231-07/CL-20270101-05 门槛 A3 官方发布日历逐条零错配"


def _c_fund_calendar_deviation_checked(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20270101-01/04：3 主线 × 7 源实际观测已接线、分线非空且无 EARLY_LEAK。"""
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location(
        "_fund_cal_dev", str(_ROOT / "app/data/fund_calendar_deviation.py"))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sources = mod.OBSERVED_SOURCES
    tracks = mod.TRACKS
    codes = {s["vendor_code"] for s in sources}
    audit_src = (_ROOT / "scripts/ops/fund_calendar_deviation_audit.py").read_text(
        encoding="utf-8", errors="replace")
    wired = ("classify_deviation" in audit_src and "upsert_observation" in audit_src
             and "OBSERVED_SOURCES" in audit_src and "TRACKS" in audit_src)

    track_obs = []
    for src, ser in tracks:
        t_codes = sorted(s["vendor_code"] for s in sources
                         if (s["calendar_source"], s["calendar_series"]) == (src, ser))
        in_list = ", ".join("'" + x + "'" for x in t_codes)
        row = c.rows(f"""
            SELECT count(*),
                   count(*) FILTER (WHERE o.baseline),
                   count(DISTINCT o.vendor_code),
                   count(*) FILTER (
                       WHERE NOT o.baseline
                         AND (o.first_observed_at AT TIME ZONE 'Asia/Shanghai')::date
                             < (c.published_at AT TIME ZONE 'Asia/Shanghai')::date)
              FROM fund_shadow.fund_calendar_observation o
              JOIN fund_shadow.fund_publish_calendar c
                ON c.source_code = '{src}'
               AND c.series_code = '{ser}'
               AND c.report_period = date_trunc('month', o.report_period)::date
             WHERE o.vendor_code IN ({in_list})
        """)[0]
        n_match, n_base, n_sources, n_leak = (int(x) for x in row)
        track_obs.append({
            "track": f"{src}:{ser}", "matched": n_match, "baseline": n_base,
            "decidable": n_match - n_base, "sources": n_sources, "leak": n_leak,
        })
    n_match = sum(t["matched"] for t in track_obs)
    n_base = sum(t["baseline"] for t in track_obs)
    n_leak = sum(t["leak"] for t in track_obs)
    n_sources = len({s["vendor_code"] for s in mod.OBSERVED_SOURCES})
    need_tracks = {"CUSTOMS_GOV:CUSTOMS_FLASH", "STATS_GOV:NBS_CPI", "STATS_GOV:NBS_PPI"}
    got_tracks = {t["track"] for t in track_obs}
    all_tracks_ok = all(t["matched"] >= 3 and t["sources"] >= 1 and t["leak"] == 0
                        for t in track_obs)
    ok = (len(codes) >= 7 and wired and need_tracks <= got_tracks
          and all_tracks_ok and n_match >= 3 and n_leak == 0)
    exp = ("3 主线(CUSTOMS_FLASH/NBS_CPI/NBS_PPI)×7 源观测接线、每主线对拍行>=3、"
           "每主线至少 1 源、EARLY_LEAK=0（主线隔离，禁跨主线掩盖）；基线期显式标注")
    detail = " | ".join(
        f"{t['track']}(n={t['matched']},base={t['baseline']},"
        f"decidable={t['decidable']},src={t['sources']},leak={t['leak']})"
        for t in track_obs)
    obs = (f"sources={n_sources} matched={n_match} baseline={n_base} "
           f"decidable={n_match - n_base} early_leak={n_leak} wired={wired} "
           f"tracks={detail}")
    return ok, exp, obs, "CL-20270101-01/04 多主线实际首次出现日 vs 官方日历偏差守卫"


def _c_fund_nbs_schedule_drift_checked(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20270101-08：近 10 天内统计局两页均已巡检，结构化日历哈希与锁定清单逐位一致。"""
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location(
        "_nbs_schedule_drift", str(_ROOT / "app/data/nbs_schedule_drift.py"))
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    targets = mod.NBS_DRIFT_TARGETS
    audit_src = (_ROOT / "scripts/ops/nbs_schedule_drift_check.py").read_text(
        encoding="utf-8", errors="replace")
    wired = ("evaluate_page" in audit_src
             and "INSERT INTO fund_shadow.fund_nbs_schedule_audit" in audit_src
             and "UPDATE fund_shadow.fund_publish_calendar" not in audit_src
             and "DELETE FROM fund_shadow.fund_publish_calendar" not in audit_src)

    details = []
    all_ok = bool(wired and len(targets) >= 2)
    for url, meta in sorted(targets.items()):
        u_lit = "'" + url.replace("'", "''") + "'"
        row = c.rows(f"""
            SELECT status, page_sha256, page_calendar_sha256,
                   lock_calendar_sha256, n_page, n_lock,
                   (checked_at > now() - interval '10 days') AS fresh
              FROM fund_shadow.fund_nbs_schedule_audit
             WHERE url = {u_lit}
             ORDER BY checked_at DESC, check_id DESC LIMIT 1
        """)
        if not row:
            details.append(f"{meta['year']}:MISSING")
            all_ok = False
            continue
        status, page_sha, cal_sha, lock_sha, n_page, n_lock, fresh = row[0]
        ok_row = (status in ("DRIFT_NONE", "PAGE_CHANGED_CALENDAR_STABLE")
                  and bool(fresh) and bool(cal_sha) and cal_sha == lock_sha
                  and int(n_page) == 24 and int(n_lock) == 24)
        all_ok = all_ok and ok_row
        details.append(
            f"{meta['year']}:{status}(fresh={bool(fresh)},"
            f"hash_eq={cal_sha == lock_sha},n={n_page}/{n_lock},"
            f"page_sha={str(page_sha)[:12]})")
    exp = ("统计局 2026+2027 静态公告近 10 天内巡检各 >=1 条，"
           "status∈{DRIFT_NONE,PAGE_CHANGED_CALENDAR_STABLE}，"
           "结构化日历 SHA256 与 OFFICIAL_CALENDAR_LOCK 逐位一致，"
           "24 期齐全；巡检脚本禁自动改写锁定清单")
    obs = f"wired={wired} " + " | ".join(details)
    return all_ok, exp, obs, "CL-20270101-08 统计局日程表页面变更 vs 锁定清单哈希守卫"


def _c_fund_event_shock_ingest_sla(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20270102-01：L0-F 突发事件监测台账非空、HIT_HIGH 全入档且非回填 2h SLA 零违例。"""
    from app.data.fund_event_shock import SHOCK_SLA_SECONDS, WATCH_FRESH_HOURS

    src = (_ROOT / "scripts/ops/fund_event_shock_collect.py").read_text(
        encoding="utf-8", errors="replace")
    wired = ("fund_shadow.fund_event_watch" in src
             and "fund_shadow.fund_archive_event" in src
             and "build_event_card" in src
             and "parse_published_at" in src
             and "UPDATE fund_shadow.fund_archive_event" not in src
             and "DELETE FROM fund_shadow.fund_archive_event" not in src)

    (n_watch, n_high, n_missing, n_badkind, n_sla, n_badcard) = c.rows("""
        SELECT count(*),
               count(*) FILTER (WHERE w.status = 'HIT_HIGH'),
               count(*) FILTER (WHERE w.status = 'HIT_HIGH' AND e.event_id IS NULL),
               count(*) FILTER (WHERE w.status = 'HIT_HIGH'
                    AND e.event_id IS NOT NULL AND e.event_kind <> 'shock_event'),
               count(*) FILTER (WHERE w.status = 'HIT_HIGH' AND NOT w.backfill_flag
                    AND (w.lag_seconds IS NULL OR w.lag_seconds < 0
                         OR w.lag_seconds > :sla)),
               count(*) FILTER (WHERE w.status = 'HIT_HIGH' AND e.event_id IS NOT NULL
                    AND (e.source_grade IS NULL OR e.content_sha256 = ''
                         OR e.published_at IS NULL OR e.collected_at IS NULL
                         OR e.ingested_at IS NULL))
          FROM fund_shadow.fund_event_watch w
          LEFT JOIN fund_shadow.fund_archive_event e ON e.event_id = w.event_id
    """, sla=SHOCK_SLA_SECONDS)[0]
    n_shock, n_recent_run = c.rows("""
        SELECT (SELECT count(*) FROM fund_shadow.fund_archive_event
                 WHERE event_kind = 'shock_event'),
               (SELECT count(*) FROM ops.scheduled_task_run
                 WHERE task_id = 'cron_fund_event_shock_collect'
                   AND status = 'success'
                   AND started_at > now() - make_interval(hours => :fresh))
    """, fresh=WATCH_FRESH_HOURS)[0]
    ok = (wired and int(n_watch) > 0 and int(n_shock) > 0 and int(n_high) > 0
          and int(n_missing) == 0 and int(n_badkind) == 0 and int(n_sla) == 0
          and int(n_badcard) == 0 and int(n_recent_run) > 0)
    exp = ("L0-F 采集链路接线且监测台账/真实 shock_event/HIT_HIGH 均非空（防空集假等价）；"
           "HIT_HIGH 100% 入档且四时点/分级/哈希齐全；非回填入档滞后 ∈ [0,7200s]；"
           "近 2h cron_fund_event_shock_collect 成功运行 >=1")
    obs = (f"wired={wired} watch={n_watch} shock={n_shock} high={n_high} "
           f"missing={n_missing} badkind={n_badkind} sla_breach={n_sla} "
           f"badcard={n_badcard} recent_run={n_recent_run}")
    return ok, exp, obs, "CL-20270102-01 重大供给冲击 2 小时入档守卫"

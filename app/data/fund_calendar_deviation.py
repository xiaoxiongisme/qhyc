# -*- coding: utf-8 -*-
"""CL-20270101-01 / CL-20270101-04：实际序列首次出现日 vs 官方发布日历偏差判定。

根因与口径：
  · Wind / iFinD 结构化 EDB 序列均无逐条 published_at（Wind 仅序列级
    meta.updateDate；海关 M0000604=20261218 比官方 11 月快讯日晚 10 天，
    统计局 M0000612/M0001227=20261209 与官方 11 月 CPI/PPI 发布日同日）；
  · 因此不可把「数据源首次观测日」当官方发布日，也不可把「终端滞后」误报为改期；
  · 必须由持续观测台账 fund_shadow.fund_calendar_observation 沉淀首次出现日，
    首次接入的历史期标 baseline=True（仅供基线，不参与偏差判定），
    之后新出现的期标 baseline=False，方可判定 EARLY_LEAK / VENDOR_LAG / ON_TIME；
  · 空集保护：每主线 decidable_new_periods=0 时状态显式为
    BASELINE_ONLY_NO_DECIDABLE_SAMPLE，严禁宣称「无偏差」（空集假等价）。

多主线泛化（CL-20270101-04）：
  · 每条观测源显式绑定 (calendar_source, calendar_series) 官方 A 级锚；
  · 主线隔离：海关 CUSTOMS_FLASH、统计局 NBS_CPI、统计局 NBS_PPI 各自
    独立计算基线与到期未观测，任何一条主线出现 EARLY_LEAK 即全局 FAIL，
    不得由其他主线的 ON_TIME 掩盖。

判据分类（官方日历 published_at 为 A 级锚，数据源观测日为 L1 事实）：
  EARLY_LEAK                  baseline=False 且 first_observed_at.date() < published_at.date()
                              → 提前泄露或日历滞后，PIT 风险，fail-loud
  ON_TIME                     first_observed_at.date() == published_at.date()
  VENDOR_LAG                  first_observed_at.date() > published_at.date()
                              → 商业终端采集滞后，量化 lag_days，不判官方异常
  CALENDAR_AHEAD_UNCONFIRMED  基线建立后已到期的日历期在数据源仍未出现
                              → 可能临时改期或终端滞后，须查官网确认，不擅自改日历
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

SH_TZ = ZoneInfo("Asia/Shanghai")

# ---------------------------------------------------------------------------
# CL-20270101-04：多主线观测源注册表（3 主线 × 7 源）
# calendar_source / calendar_series 必须与 fund_shadow.fund_publish_calendar
# 的 A 级锁定清单逐位对应；新增观测源只允许在此登记，禁止散落硬编码。
# ---------------------------------------------------------------------------
OBSERVED_SOURCES: tuple[dict[str, str], ...] = (
    dict(vendor="WINDS", vendor_code="M0000604",
         vendor_name="Wind 中国:进出口金额:当月值(海关总署,美元)",
         calendar_source="CUSTOMS_GOV", calendar_series="CUSTOMS_FLASH"),
    dict(vendor="IFIND", vendor_code="M006701958",
         vendor_name="iFinD 进出口金额(人民币计价):中国:累计值(海关总署)",
         calendar_source="CUSTOMS_GOV", calendar_series="CUSTOMS_FLASH"),
    dict(vendor="IFIND", vendor_code="S005915532",
         vendor_name="iFinD 铜矿砂及其精矿(26030000):进口数量:中国:当月值(海关总署)",
         calendar_source="CUSTOMS_GOV", calendar_series="CUSTOMS_FLASH"),
    dict(vendor="WINDS", vendor_code="M0000612",
         vendor_name="Wind 中国:CPI:当月同比(国家统计局)",
         calendar_source="STATS_GOV", calendar_series="NBS_CPI"),
    dict(vendor="IFIND", vendor_code="M002826730",
         vendor_name="iFinD CPI:当月同比(国家统计局)",
         calendar_source="STATS_GOV", calendar_series="NBS_CPI"),
    dict(vendor="WINDS", vendor_code="M0001227",
         vendor_name="Wind 中国:PPI:当月同比(国家统计局)",
         calendar_source="STATS_GOV", calendar_series="NBS_PPI"),
    dict(vendor="IFIND", vendor_code="M002826865",
         vendor_name="iFinD PPI:当月同比(国家统计局)",
         calendar_source="STATS_GOV", calendar_series="NBS_PPI"),
)

TRACKS: tuple[tuple[str, str], ...] = tuple(dict.fromkeys(
    (s["calendar_source"], s["calendar_series"]) for s in OBSERVED_SOURCES
))


def track_key(source_code: str, series_code: str) -> str:
    return f"{source_code}:{series_code}"


def _d(v: Any) -> date:
    if isinstance(v, datetime):
        return v.astimezone(SH_TZ).date() if v.tzinfo else v.date()
    if isinstance(v, date):
        return v
    return datetime.fromisoformat(str(v).replace(" ", "T")[:19]).date()


def _classify_one_track(
    track: tuple[str, str],
    observations: list[dict[str, Any]],
    cal: dict[tuple[str, str, str], date],
    now_d: date,
) -> dict[str, Any]:
    src, ser = track
    codes = {s["vendor_code"] for s in OBSERVED_SOURCES
             if (s["calendar_source"], s["calendar_series"]) == track}
    scoped = [o for o in observations if o.get("vendor_code") in codes]
    baseline_days = [_d(o["first_observed_at"]) for o in scoped if o.get("baseline")]
    baseline_since = min(baseline_days) if baseline_days else None

    early_leaks, vendor_lags, on_time, ignored_baseline = [], [], [], 0
    for o in scoped:
        rp = str(o["report_period"])[:7]
        pub = cal.get((src, ser, rp))
        if pub is None:
            continue
        if o.get("baseline"):
            ignored_baseline += 1
            continue
        seen = _d(o["first_observed_at"])
        delta = (seen - pub).days
        item = {
            "track": track_key(src, ser),
            "vendor": o["vendor"], "vendor_code": o["vendor_code"],
            "report_period": rp, "official_published_at": pub.isoformat(),
            "first_observed_at": seen.isoformat(), "delta_days": delta,
        }
        if delta < 0:
            early_leaks.append(item)
        elif delta > 0:
            vendor_lags.append(item)
        else:
            on_time.append(item)

    observed_periods = {str(o["report_period"])[:7] for o in scoped}
    ahead_unconfirmed = []
    if baseline_since is not None:
        for (c_src, c_ser, rp), pub in sorted(cal.items()):
            if (c_src, c_ser) != track:
                continue
            # 仅检视基线建立当日及之后到期的日历期；基线之前的历史期不追溯
            if pub >= baseline_since and pub < now_d and rp not in observed_periods:
                ahead_unconfirmed.append({
                    "track": track_key(src, ser),
                    "report_period": rp, "official_published_at": pub.isoformat(),
                    "note": "日历已到期但本主线各源均未观测到该期，须查官网是否改期或为终端滞后",
                })

    decidable = len(on_time) + len(vendor_lags) + len(early_leaks)
    return {
        "track": track_key(src, ser),
        "calendar_source": src, "calendar_series": ser,
        "n_observations": len(scoped),
        "n_sources": len({o["vendor_code"] for o in scoped}),
        "expected_sources": len(codes),
        "baseline_periods": len({str(o["report_period"])[:7] for o in scoped if o.get("baseline")}),
        "ignored_baseline_rows": ignored_baseline,
        "decidable_new_periods": decidable,
        "status": "DECIDABLE" if decidable > 0 else "BASELINE_ONLY_NO_DECIDABLE_SAMPLE",
        "early_leaks": early_leaks,
        "on_time": on_time,
        "vendor_lags": vendor_lags,
        "calendar_ahead_unconfirmed": ahead_unconfirmed,
        "passed": len(early_leaks) == 0,
    }


def classify_deviation(
    observations: list[dict[str, Any]],
    calendar_rows: list[dict[str, Any]],
    now: Any = None,
) -> dict[str, Any]:
    """纯函数：观测台账 × 官方日历 → 按主线隔离的偏差分类（不依赖 DB）。"""
    now_d = _d(now) if now is not None else datetime.now(SH_TZ).date()
    cal: dict[tuple[str, str, str], date] = {}
    for r in calendar_rows:
        cal[(r.get("source_code"), r.get("series_code"),
             str(r.get("report_period"))[:7])] = _d(r["published_at"])

    by_track = {track_key(*t): _classify_one_track(t, observations, cal, now_d)
                for t in TRACKS}
    source_codes = {s["vendor_code"] for s in OBSERVED_SOURCES}
    scoped = [o for o in observations if o.get("vendor_code") in source_codes]
    early_leaks = [x for r in by_track.values() for x in r["early_leaks"]]
    vendor_lags = [x for r in by_track.values() for x in r["vendor_lags"]]
    on_time = [x for r in by_track.values() for x in r["on_time"]]
    ahead = [x for r in by_track.values() for x in r["calendar_ahead_unconfirmed"]]
    decidable = sum(r["decidable_new_periods"] for r in by_track.values())
    baseline_periods = len({str(o["report_period"])[:7] for o in scoped if o.get("baseline")})
    return {
        "n_observations": len(scoped),
        "n_sources": len({o["vendor_code"] for o in scoped}),
        "expected_sources": len(source_codes),
        "n_tracks": len(TRACKS),
        "tracks": [track_key(*t) for t in TRACKS],
        "by_track": by_track,
        "baseline_periods": baseline_periods,
        "ignored_baseline_rows": sum(r["ignored_baseline_rows"] for r in by_track.values()),
        "decidable_new_periods": decidable,
        "status": "DECIDABLE" if decidable > 0 else "BASELINE_ONLY_NO_DECIDABLE_SAMPLE",
        "early_leaks": early_leaks,
        "on_time": on_time,
        "vendor_lags": vendor_lags,
        "calendar_ahead_unconfirmed": ahead,
        "passed": len(early_leaks) == 0,
    }


def upsert_observation(
    session: Any,
    rec: dict[str, Any],
    observed_at: datetime,
    baseline: bool = False,
    baseline_reason: str = "",
) -> dict[str, Any]:
    """幂等写入观测台账；保留最早首次观测日，不把已判定的非基线行改回基线。"""
    row = session.execute(text("""
        SELECT first_observed_at, last_observed_at, n_observations, baseline
          FROM fund_shadow.fund_calendar_observation
         WHERE vendor = :vendor AND vendor_code = :code AND report_period = :rp
    """), {"vendor": rec["vendor"], "code": rec["vendor_code"],
           "rp": rec["report_period"]}).first()
    if row is None:
        session.execute(text("""
            INSERT INTO fund_shadow.fund_calendar_observation
                (vendor, vendor_code, vendor_name, report_period,
                 first_observed_at, last_observed_at, n_observations,
                 value_text, series_update_date, baseline, baseline_reason)
            VALUES (:vendor, :code, :name, :rp,
                    :obs, :obs, 1, :val, :upd, :base, :reason)
        """), {
            "vendor": rec["vendor"], "code": rec["vendor_code"],
            "name": rec.get("vendor_name", ""), "rp": rec["report_period"],
            "obs": observed_at, "val": str(rec.get("value_text", "")),
            "upd": str(rec.get("series_update_date", "")),
            "base": bool(baseline), "reason": baseline_reason,
        })
        return {"action": "insert", "baseline": bool(baseline)}
    # 一旦标为基线永远保持基线；非基线行不会被后续误传 baseline=True 洗回基线
    keep_baseline = bool(row[3]) or bool(baseline)
    session.execute(text("""
        UPDATE fund_shadow.fund_calendar_observation
           SET first_observed_at = LEAST(first_observed_at, :obs),
               last_observed_at = GREATEST(last_observed_at, :obs),
               n_observations = n_observations + 1,
               value_text = :val,
               series_update_date = :upd,
               baseline = :base
         WHERE vendor = :vendor AND vendor_code = :code AND report_period = :rp
    """), {
        "vendor": rec["vendor"], "code": rec["vendor_code"], "rp": rec["report_period"],
        "obs": observed_at, "val": str(rec.get("value_text", "")),
        "upd": str(rec.get("series_update_date", "")), "base": keep_baseline,
    })
    return {"action": "update", "baseline": keep_baseline}

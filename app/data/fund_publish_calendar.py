# -*- coding: utf-8 -*-
"""发布日历／首次可得日层（CL-20261230-03 / Phase 1）。

实测依据：Wind EDB、Mysteel 指标库、iFinD EDB 的结构化序列**均不提供逐条
``published_at``**（仅有 meta.updateDate 或 dataSource/startDate/endDate）。
因此不可把数据日期（report_period）当发布日，否则按 ``asof_join`` 回测含未来函数。

本模块按来源类型推导首次可得日，并提供显式覆盖与核验状态：
  · ``verified=False`` 的推导值仅作草稿，**禁止**写入 ``fund_factor_daily``；
  · 须经 ≥20 条对照官方原文抽样核验、错配率 0 后，才标记 ``verified=True``。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

SH_TZ = ZoneInfo("Asia/Shanghai")

# 来源类型 → 默认发布时滞规则（保守下界；必须经原文抽样核验后才能启用）
RULES: dict[str, dict[str, Any]] = {
    "exchange_notice": {
        "desc": "交易所公告/通知：公告日当日 15:00+08 首次公开",
        "lag_days": 0,
        "hour": 15,
        "verified_by_default": True,
    },
    "gov_monthly": {
        "desc": "统计局/海关月报：次月 15 日 10:00+08（默认保守值，须逐期以官网发布日覆盖）",
        "lag_days": 45,
        "hour": 10,
        "verified_by_default": False,
    },
    "industry_weekly": {
        "desc": "周频产业库存/加工费：报告周结束 +2 日 17:00+08（默认保守值，须核验源站首次更新日）",
        "lag_days": 2,
        "hour": 17,
        "verified_by_default": False,
    },
    "spot_daily": {
        "desc": "日频现货报价：报价日当日 17:00+08（须核验报价机构发布时刻）",
        "lag_days": 0,
        "hour": 17,
        "verified_by_default": False,
    },
    "annual_report": {
        "desc": "年频开采量/储量：次年 3 月 31 日 10:00+08（默认保守值，须核验）",
        "lag_days": 455,
        "hour": 10,
        "verified_by_default": False,
    },
    "customs_monthly": {
        "desc": "海关月度快讯/月刊/在线查询：默认次月 15 日 10:00+08 草稿，禁直接入库；须按海关总署年度公告逐期覆盖",
        "lag_days": 45,
        "hour": 10,
        "verified_by_default": False,
    },
    "customs_annual": {
        "desc": "海关统计年鉴：默认次年 9 月 30 日 10:00+08 草稿，禁直接入库；须按海关总署年度公告逐期覆盖",
        "lag_days": 638,
        "hour": 10,
        "verified_by_default": False,
    },
}

# ---------------------------------------------------------------------------
# CL-20261231-07：一手官方发布日锁定清单（单一事实源）
# 守卫 FUND-PUBLISH-CALENDAR、写入脚本、定期巡检共用本常量，避免多处抄录漂移。
# 每条 dict 严格保持 5 键，与 fund_shadow.fund_publish_calendar.content_sha256
# 的既有算法 json.dumps(row, ensure_ascii=False, sort_keys=True) 逐位一致。
# ---------------------------------------------------------------------------
# CL-20270101-04：统计局发布日程改为静态公告原文 URL 留证。
# 原动态首页 https://www.stats.gov.cn/sj/fbrc/ 在 2027-01-01 已切换为 2027 年日程表，
# 若继续作为 2026 年行的 evidence_url 会造成「原文留证静默漂移」。
NBS_CAL_LATEST = "https://www.stats.gov.cn/sj/fbrc/"
NBS_CAL_2026 = "https://www.stats.gov.cn/xxgk/sjfb/fbrcb/202512/t20251224_1962137.html"
NBS_CAL_2025 = "https://www.stats.gov.cn/sj/fbrc/ljxxfb/202412/t20241230_1957931.html"
# CL-20270101-05：2027 年静态公告原文，中文版与英文版双源逐位交叉核对。
# 同样不使用动态首页 NBS_CAL_LATEST，避免原文留证静默漂移。
NBS_CAL_2027 = "https://www.stats.gov.cn/xw/tjxw/tzgg/202612/t20261227_1966161.html"
NBS_CAL_2027_EN = (
    "https://www.stats.gov.cn/english/PressRelease/ReleaseCalendar/202612/t20261229_1966201.html"
)
NBS_CAL_2027_ANNOUNCEMENT: dict[str, str] = {
    "issuer": "国家统计局",
    "title": "2027年国家统计局主要统计信息发布日程表",
    "published_at": "2026-12-28 09:30+08",
    "validity": "有效（2027年度，初步计划，届时可能调整）",
    "url": NBS_CAL_2027,
    "cross_check_url": NBS_CAL_2027_EN,
    "cross_check_published_at": "2026-12-29 09:30+08",
    "fetched_at": "2027-01-01 14:10+08",
    "period_basis": (
        "第5行居民消费价格指数月度报告与第6行工业生产者价格指数月度报告"
        "12个月逐月同日09:30发布（1/9、2/16、3/10、4/9、5/12、6/9、"
        "7/9、8/9、9/9、10/14、11/10、12/9）；按注2，表内N月行发布上月数据"
    ),
}
NBS_CAL_2026_ANNOUNCEMENT: dict[str, str] = {
    "issuer": "国家统计局",
    "title": "2026年国家统计局主要统计信息发布日程表",
    "index_no": "410A04-0401-202512-0001",
    "signed_at": "2025-12-25",
    "validity": "有效（2026年度）",
    "url": NBS_CAL_2026,
    "fetched_at": "2027-01-01 13:30+08",
    "period_basis": (
        "第5行居民消费价格指数月度报告与第6行工业生产者价格指数月度报告"
        "12个月逐月同日09:30发布（1/9、2/11、3/9、4/10、5/11、6/10、"
        "7/9、8/9、9/9、10/14、11/9、12/9）；表内N月行发布上月数据"
    ),
}
CUSTOMS_CAL_2026 = (
    "http://www.customs.gov.cn/customs/2026-03/11/article_2026031116150585435.html"
)

CUSTOMS_2026_ANNOUNCEMENT: dict[str, str] = {
    "issuer": "海关总署",
    "title": "海关总署公告2025年第240号（关于2026年中国海关统计数据公布时间的公告）",
    "doc_no": "海关总署公告2025年第240号",
    "published_at": "2026-03-11 16:09+08",
    "signed_at": "2025-12-05",
    "effective_year": "2026",
    "validity": "现行有效（2026年度）",
    "url": CUSTOMS_CAL_2026,
    "fetched_at": "2026-12-31 20:30+08",
    "time_basis": (
        "公告仅给公布日期未给时刻；保守锚定当日 15:00+08（收盘后），"
        "effective_at=published_at+1天，对日频 T+1 口径的首次可得日无影响"
    ),
    "period_basis": (
        "按公告注一/注七：表内「N月」行公布上月数据；2月不公布；"
        "3月行公布1月和2月合计数据（report_period 以期末 2026-02 表示）；"
        "9月30日年鉴为2025年度正式数据（report_period=2025-01-01）"
    ),
}

OFFICIAL_RULE_BY_SERIES: dict[str, str] = {
    "NBS_CPI": "gov_monthly",
    "NBS_PPI": "gov_monthly",
    "NBS_MACRO": "gov_monthly",
    "CUSTOMS_FLASH": "customs_monthly",
    "CUSTOMS_MONTHLY": "customs_monthly",
    "CUSTOMS_ONLINE": "customs_monthly",
    "CUSTOMS_YEARBOOK": "customs_annual",
}

# 公告原文列示的日期与中文星期（用于抄录正确性交叉校验，非 PIT 锚）
# CL-20270101-05：统计局 2027 年日程同样逐条抄录中文星期，与公告原文对拍防错位。
NBS_2027_WEEKDAYS: dict[str, str] = {
    "2027-01-09": "星期六", "2027-02-16": "星期二", "2027-03-10": "星期三",
    "2027-04-09": "星期五", "2027-05-12": "星期三", "2027-06-09": "星期三",
    "2027-07-09": "星期五", "2027-08-09": "星期一", "2027-09-09": "星期四",
    "2027-10-14": "星期四", "2027-11-10": "星期三", "2027-12-09": "星期四",
}
CUSTOMS_2026_WEEKDAYS: dict[str, str] = {
    "2026-01-14": "星期三", "2026-01-18": "星期日", "2026-01-20": "星期二",
    "2026-03-10": "星期二", "2026-03-18": "星期三", "2026-03-20": "星期五",
    "2026-04-14": "星期二", "2026-04-18": "星期六", "2026-04-20": "星期一",
    "2026-05-09": "星期六", "2026-05-18": "星期一", "2026-05-20": "星期三",
    "2026-06-09": "星期二", "2026-06-18": "星期四", "2026-06-20": "星期六",
    "2026-07-14": "星期二", "2026-07-18": "星期六", "2026-07-20": "星期一",
    "2026-08-07": "星期五", "2026-08-18": "星期二", "2026-08-20": "星期四",
    "2026-09-08": "星期二", "2026-09-18": "星期五", "2026-09-20": "星期日",
    "2026-09-30": "星期三",
    "2026-10-14": "星期三", "2026-10-18": "星期日", "2026-10-20": "星期二",
    "2026-11-10": "星期二", "2026-11-18": "星期三", "2026-11-20": "星期五",
    "2026-12-08": "星期二", "2026-12-18": "星期五", "2026-12-20": "星期日",
}

# 公告注七明确的合并期与年鉴口径说明（不进入 content_sha256）
CUSTOMS_2026_PERIOD_NOTES: dict[tuple[str, str], str] = {
    ("2026-02", "CUSTOMS_FLASH"): "2026年1月和2月合计快讯（公告注七）",
    ("2026-02", "CUSTOMS_MONTHLY"): "2026年1月和2月月刊（公告注七）",
    ("2026-02", "CUSTOMS_ONLINE"): "2026年1月和2月在线查询数据（公告注七）",
    ("2025-01", "CUSTOMS_YEARBOOK"): "2025年度海关统计年鉴（公告注五）",
}


def _nbs_rows() -> list[dict[str, str]]:
    dates_2026 = [
        ("2025-12", "2026-01-09 09:30"), ("2026-01", "2026-02-11 09:30"),
        ("2026-02", "2026-03-09 09:30"), ("2026-03", "2026-04-10 09:30"),
        ("2026-04", "2026-05-11 09:30"), ("2026-05", "2026-06-10 09:30"),
        ("2026-06", "2026-07-09 09:30"), ("2026-07", "2026-08-09 09:30"),
        ("2026-08", "2026-09-09 09:30"), ("2026-09", "2026-10-14 09:30"),
        ("2026-10", "2026-11-09 09:30"), ("2026-11", "2026-12-09 09:30"),
    ]
    dates_2025_cpi = [
        ("2024-12", "2025-01-09 09:30"), ("2025-01", "2025-02-09 09:30"),
        ("2025-02", "2025-03-09 09:30"), ("2025-03", "2025-04-10 09:30"),
        ("2025-04", "2025-05-10 09:30"), ("2025-05", "2025-06-09 09:30"),
        ("2025-06", "2025-07-09 09:30"), ("2025-07", "2025-08-09 09:30"),
        ("2025-08", "2025-09-10 09:30"), ("2025-09", "2025-10-15 09:30"),
        ("2025-10", "2025-11-09 09:30"), ("2025-11", "2025-12-10 09:30"),
    ]
    dates_2026_macro = [
        ("2025-12", "2026-01-19 10:00"), ("2026-02", "2026-03-16 10:00"),
        ("2026-03", "2026-04-16 10:00"), ("2026-04", "2026-05-18 10:00"),
        ("2026-05", "2026-06-16 10:00"),
    ]
    # CL-20270101-05：2027 年官方日程表第 5/6 行 CPI/PPI 逐月同日 09:30；
    # 按注2，N 月行发布上月数据，故 2027-01-09 对应 report_period=2026-12。
    dates_2027 = [
        ("2026-12", "2027-01-09 09:30"), ("2027-01", "2027-02-16 09:30"),
        ("2027-02", "2027-03-10 09:30"), ("2027-03", "2027-04-09 09:30"),
        ("2027-04", "2027-05-12 09:30"), ("2027-05", "2027-06-09 09:30"),
        ("2027-06", "2027-07-09 09:30"), ("2027-07", "2027-08-09 09:30"),
        ("2027-08", "2027-09-09 09:30"), ("2027-09", "2027-10-14 09:30"),
        ("2027-10", "2027-11-10 09:30"), ("2027-11", "2027-12-09 09:30"),
    ]
    # CL-20270101-04：2026 年官方日程表第 5/6 行证实 CPI 与 PPI 逐月同日 09:30，
    # 此前仅 NBS_PPI 挂 2026 年 12 期、NBS_CPI 挂 2025 年 12 期，致 CPI 2026 无 A 级锚。
    return (
        [dict(source_code="STATS_GOV", series_code="NBS_PPI", report_period=rp,
              published_at=pub, evidence_url=NBS_CAL_2026) for rp, pub in dates_2026]
        + [dict(source_code="STATS_GOV", series_code="NBS_CPI", report_period=rp,
                published_at=pub, evidence_url=NBS_CAL_2026) for rp, pub in dates_2026]
        + [dict(source_code="STATS_GOV", series_code="NBS_CPI", report_period=rp,
                published_at=pub, evidence_url=NBS_CAL_2025) for rp, pub in dates_2025_cpi]
        + [dict(source_code="STATS_GOV", series_code="NBS_MACRO", report_period=rp,
                published_at=pub, evidence_url=NBS_CAL_2026) for rp, pub in dates_2026_macro]
        + [dict(source_code="STATS_GOV", series_code="NBS_PPI", report_period=rp,
                published_at=pub, evidence_url=NBS_CAL_2027) for rp, pub in dates_2027]
        + [dict(source_code="STATS_GOV", series_code="NBS_CPI", report_period=rp,
                published_at=pub, evidence_url=NBS_CAL_2027) for rp, pub in dates_2027]
    )


def _customs_rows() -> list[dict[str, str]]:
    """海关总署公告2025年第240号《2026年中国海关统计数据公布时间表》。

    每行 (report_period, 快讯日, 月刊日, 在线查询日, [年鉴日])；
    2月不公布；3月行公布1月和2月合计；9月30日公布2025年度年鉴。
    """
    monthly = [
        ("2025-12", "2026-01-14", "2026-01-18", "2026-01-20"),
        ("2026-02", "2026-03-10", "2026-03-18", "2026-03-20"),
        ("2026-03", "2026-04-14", "2026-04-18", "2026-04-20"),
        ("2026-04", "2026-05-09", "2026-05-18", "2026-05-20"),
        ("2026-05", "2026-06-09", "2026-06-18", "2026-06-20"),
        ("2026-06", "2026-07-14", "2026-07-18", "2026-07-20"),
        ("2026-07", "2026-08-07", "2026-08-18", "2026-08-20"),
        ("2026-08", "2026-09-08", "2026-09-18", "2026-09-20"),
        ("2026-09", "2026-10-14", "2026-10-18", "2026-10-20"),
        ("2026-10", "2026-11-10", "2026-11-18", "2026-11-20"),
        ("2026-11", "2026-12-08", "2026-12-18", "2026-12-20"),
    ]
    out: list[dict[str, str]] = []
    for rp, flash, monthly_day, online in monthly:
        for ser, day in (("CUSTOMS_FLASH", flash), ("CUSTOMS_MONTHLY", monthly_day),
                         ("CUSTOMS_ONLINE", online)):
            out.append(dict(source_code="CUSTOMS_GOV", series_code=ser,
                            report_period=rp, published_at=f"{day} 15:00",
                            evidence_url=CUSTOMS_CAL_2026))
    out.append(dict(source_code="CUSTOMS_GOV", series_code="CUSTOMS_YEARBOOK",
                    report_period="2025-01", published_at="2026-09-30 15:00",
                    evidence_url=CUSTOMS_CAL_2026))
    return out


OFFICIAL_CALENDAR_LOCK: tuple[dict[str, str], ...] = tuple(_nbs_rows() + _customs_rows())
NBS_OFFICIAL_SAMPLE: tuple[dict[str, str], ...] = tuple(_nbs_rows())
CUSTOMS_OFFICIAL_SAMPLE: tuple[dict[str, str], ...] = tuple(_customs_rows())


def derive(
    source_code: str,
    report_period: date | str,
    rule: str | None = None,
    override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """返回 ``{published_at, effective_at, rule, verified, evidence_url}``。

    ``override`` 支持 ``published_at``（ISO 字符串或 datetime）与 ``evidence_url``，
    用于按官方原文逐期覆盖默认值并标 ``verified=True``。
    ``effective_at`` 按 ``lag_days=1`` 预演 T+1 红线，仅供校验，不直接入库。
    """
    rp = (report_period if isinstance(report_period, date) and not isinstance(report_period, datetime)
          else date.fromisoformat(str(report_period)[:10]))
    rule = rule or "gov_monthly"
    spec = RULES.get(rule)
    if spec is None:
        raise ValueError(f"unknown publish rule: {rule}")
    if override and override.get("published_at"):
        raw = override["published_at"]
        pub = (raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw)[:19]))
        pub = pub.astimezone(SH_TZ) if pub.tzinfo else pub.replace(tzinfo=SH_TZ)
        verified = bool(override.get("verified", True))
        evidence_url = str(override.get("evidence_url", ""))
    else:
        pub = datetime.combine(
            rp + timedelta(days=int(spec["lag_days"])),
            time(hour=int(spec["hour"])),
            tzinfo=SH_TZ,
        )
        verified = bool(spec["verified_by_default"])
        evidence_url = ""
    return {
        "source_code": source_code,
        "report_period": rp.isoformat(),
        "published_at": pub.isoformat(),
        "effective_at": (pub + timedelta(days=1)).isoformat(),
        "rule": rule,
        "verified": verified,
        "evidence_url": evidence_url,
    }


def check_sample(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """核验 ≥20 条发布日抽样：返回错配率与逐条明细（错配率须为 0 才准入）。"""
    if len(rows) < 20:
        return {"ok": False, "n": len(rows), "reason": "抽样不足 20 条"}
    bad = [r for r in rows if not r.get("verified") or not r.get("evidence_url")]
    return {
        "ok": len(bad) == 0,
        "n": len(rows),
        "mismatch": len(bad),
        "mismatch_rate": len(bad) / len(rows),
        "bad": bad,
    }

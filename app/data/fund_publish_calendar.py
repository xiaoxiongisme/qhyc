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
}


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

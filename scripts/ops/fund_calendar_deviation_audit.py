# -*- coding: utf-8 -*-
"""CL-20270101-01 / CL-20270101-04：实际序列首次出现日 vs 官方发布日历偏差巡检。

覆盖 3 条主线（CUSTOMS_GOV:CUSTOMS_FLASH、STATS_GOV:NBS_CPI、STATS_GOV:NBS_PPI）
共 7 个 Wind/iFinD 源；数据源取数由 WorkBuddy 会话侧 MCP 工具完成，本脚本消费
标准化观测 JSON 并落库到 fund_shadow.fund_calendar_observation，再与
fund_shadow.fund_publish_calendar 按主线对拍分类。

观测 JSON 格式（list）：
    [
      {"vendor": "WINDS", "vendor_code": "M0000604",
       "report_period": "2026-11-30", "value_text": "7418.965149",
       "series_update_date": "20261218"},
      ...
    ]

用法：
    python scripts/ops/fund_calendar_deviation_audit.py --init-baseline --observations obs.json
    python scripts/ops/fund_calendar_deviation_audit.py --write --observations obs.json
    python scripts/ops/fund_calendar_deviation_audit.py --check
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from app.core.db import session_scope
from app.data.fund_calendar_deviation import (
    OBSERVED_SOURCES,
    TRACKS,
    classify_deviation,
    upsert_observation,
)
from app.data.fundamentals_store import FundArchiveStore

SH_TZ = __import__("zoneinfo").ZoneInfo("Asia/Shanghai")
_SOURCE_BY_CODE = {s["vendor_code"]: s for s in OBSERVED_SOURCES}


def _load_observations(path: str) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = raw.get("observations", raw) if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or not rows:
        raise ValueError("观测 JSON 必须是非空 list 或含 observations 非空数组的 dict")
    out = []
    for r in rows:
        code = str(r["vendor_code"])
        spec = _SOURCE_BY_CODE.get(code)
        if spec is None:
            raise ValueError(f"未注册的观测源 vendor_code={code}")
        if str(r["vendor"]) != spec["vendor"]:
            raise ValueError(f"vendor 与注册源不符：{r['vendor']} vs {spec['vendor']}")
        out.append({
            "vendor": spec["vendor"], "vendor_code": code,
            "vendor_name": spec["vendor_name"],
            "report_period": str(r["report_period"])[:10],
            "value_text": str(r.get("value_text", "")),
            "series_update_date": str(r.get("series_update_date", "")),
        })
    return out


def _read_state(session) -> tuple[list[dict], list[dict]]:
    obs = [dict(r) for r in session.execute(text("""
        SELECT vendor, vendor_code, vendor_name, report_period::text,
               first_observed_at, last_observed_at, n_observations,
               value_text, series_update_date, baseline
          FROM fund_shadow.fund_calendar_observation
    """)).mappings().all()]
    # CL-20270101-04：多主线全量日历（含 STATS_GOV NBS_CPI/NBS_PPI 与 CUSTOMS_GOV），
    # 按 (source_code, series_code, report_period) 在 classify_deviation 内部分线对拍。
    cal = FundArchiveStore.publish_calendar(session)
    return obs, cal


def check_only() -> dict:
    with session_scope() as s:
        obs, cal = _read_state(s)
    res = classify_deviation(obs, cal)
    res["mode"] = "read_only_check"
    res["checked_at"] = datetime.now(SH_TZ).isoformat(timespec="seconds")
    res["n_calendar_rows"] = len(cal)
    res["registered_tracks"] = [f"{s}:{ser}" for s, ser in TRACKS]
    return res


def write_observations(path: str, init_baseline: bool = False,
                       observed_at: datetime | None = None) -> dict:
    rows = _load_observations(path)
    obs_at = observed_at or datetime.now(SH_TZ)
    with session_scope() as s:
        if init_baseline:
            codes = {r["vendor_code"] for r in rows}
            existing_codes = {r[0] for r in s.execute(text(
                "SELECT DISTINCT vendor_code FROM fund_shadow.fund_calendar_observation"
            )).all()}
            overlap = codes & existing_codes
            if overlap:
                raise ValueError(
                    "--init-baseline 仅允许初始化尚未接入的新源；已有源禁止重标基线："
                    + ",".join(sorted(overlap)))
        actions = []
        for rec in rows:
            a = upsert_observation(
                s, rec, obs_at, baseline=init_baseline,
                baseline_reason=("init_baseline_at_first_observation"
                                 if init_baseline else ""))
            actions.append({**rec, **a})
        s.commit()
        obs, cal = _read_state(s)
    res = classify_deviation(obs, cal)
    res["mode"] = "init_baseline" if init_baseline else "write"
    res["observed_at"] = obs_at.isoformat(timespec="seconds")
    res["written"] = len(actions)
    res["actions"] = actions
    res["n_calendar_rows"] = len(cal)
    res["registered_tracks"] = [f"{s}:{ser}" for s, ser in TRACKS]
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="CL-20270101-04 多主线实际序列偏差巡检")
    ap.add_argument("--observations", help="MCP 取数生成的观测 JSON 路径")
    ap.add_argument("--init-baseline", action="store_true",
                    help="首次接入基线（仅允许未接入的新源；历史期不参与偏差判定）")
    ap.add_argument("--write", action="store_true", help="写入观测并输出偏差判定")
    ap.add_argument("--check", action="store_true", help="只读输出偏差判定")
    args = ap.parse_args()
    if args.check:
        res = check_only()
    elif args.write or args.init_baseline:
        if not args.observations:
            ap.error("--write/--init-baseline 必须提供 --observations")
        res = write_observations(args.observations, init_baseline=args.init_baseline)
    else:
        ap.error("必须指定 --check 或 --write/--init-baseline")
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

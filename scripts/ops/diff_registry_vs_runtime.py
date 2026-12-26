#!/usr/bin/env python3
"""S1 只读观察报告：JobCatalog 声明 vs DB 字典 ops.scheduled_task 差异对拍（不阻断）。

用法：
  python scripts/ops/diff_registry_vs_runtime.py [--json]
退出码恒 0（S1 观察期 3 天不阻断，仅输出结构化 diff；S3 切换控制面后再转门禁）。
"""
from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    from sqlalchemy import text

    from app.core.db import get_engine
    from app.jobs.catalog import build_job_catalog

    catalog = build_job_catalog()
    cat_ids = catalog.job_ids
    # 记录代码内部开关条件：build_job_catalog 默认按当前开关过滤注册项
    with get_engine().connect() as conn:
        rows = conn.execute(text(
            "SELECT task_id, executor, enabled, schedule FROM ops.scheduled_task"
        )).fetchall()
    db = {str(r[0]): {"executor": str(r[1]), "enabled": bool(r[2]), "schedule": str(r[3] or "")} for r in rows}

    apsched_db = {k for k, v in db.items() if v["executor"] == "apscheduler"}
    in_cat_not_dict = sorted(cat_ids - set(db))
    in_cat_not_apsched_dict = sorted(cat_ids - apsched_db)
    apsched_dict_not_in_cat = sorted(apsched_db - cat_ids)
    non_aps_executor_but_catalog = sorted(
        jid for jid in cat_ids if jid in db and db[jid]["executor"] != "apscheduler"
    )
    non_cron_schedule_but_catalog = sorted(
        jid for jid in cat_ids
        if jid in db and len(db[jid]["schedule"].split()) != 5
    )
    out = {
        "report": "s1_catalog_vs_dict_diff_observation",
        "non_blocking": True,
        "catalog_count": len(cat_ids),
        "dict_apscheduler_count": len(apsched_db),
        "in_catalog_not_in_dict": in_cat_not_dict,
        "in_catalog_not_apscheduler_dict": in_cat_not_apsched_dict,
        "apscheduler_dict_not_in_catalog": apsched_dict_not_in_cat,
        "in_catalog_but_executor_not_apscheduler": non_aps_executor_but_catalog,
        "in_catalog_but_schedule_not_5field_cron": non_cron_schedule_but_catalog,
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for k, v in out.items():
            print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""S3 迁移后 3 守卫对齐的行为级单测（纯本地，不连生产 DB）。"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger

from app.jobs.catalog import build_job_catalog
from app.ops.task_registry import _parse_db_trigger


def test_non_cron_token_never_parsed_into_trigger():
    tz = ZoneInfo("Asia/Shanghai")
    assert _parse_db_trigger("non-cron:or_trigger", tz) is None
    assert _parse_db_trigger("non-cron:or_trigger", "Asia/Shanghai") is None
    assert _parse_db_trigger("interval:1800", tz) is not None


def test_v5x_snapshot_cron_dow_matches_code_mon_fri():
    tz = ZoneInfo("Asia/Shanghai")
    code_trig = next(jd.trigger for jd in build_job_catalog() if jd.job_id == "v5x_snapshot")
    db_trig = CronTrigger.from_crontab("20 15 * * 0-4", timezone=tz)
    now = datetime(2026, 12, 25, 12, 0, tzinfo=tz)  # 周五中午固定基准

    def seq(tr):
        out, prev, cur = [], None, now
        for _ in range(6):
            nxt = tr.get_next_fire_time(prev, cur)
            out.append(nxt)
            prev = cur = nxt
        return out

    sa, sb = seq(code_trig), seq(db_trig)
    assert sa == sb
    # 相邻两笔之间没有周日混入：周五后下一笔必须是周一
    assert [d.weekday() for d in sa[:5]] == [4, 0, 1, 2, 3]

# -*- coding: utf-8 -*-
"""CL-20261231-01：离场合约参考价按交易会话回看，不跨休市空桶计数。"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from app.data.contract_price import candidate_contract_buckets
from app.jobs.source_tree import get_function_source

SH = ZoneInfo("Asia/Shanghai")


def _dt(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=SH)


def _fmt(dts: list[datetime]) -> list[str]:
    return [d.strftime("%H:%M") for d in dts]


def test_session_open_first_bucket_never_crosses_lunch_break():
    """13:35 午后首桶只保留 13:35，13:30~13:10 午休空桶不得占用回看名额。"""
    assert _fmt(candidate_contract_buckets(_dt("2026-12-30 13:35"))) == ["13:35"]


def test_intraday_break_boundary():
    """10:15 小节休市后首桶 10:35 不跨节回看 10:15 及之前。"""
    assert _fmt(candidate_contract_buckets(_dt("2026-12-30 10:35"))) == ["10:35"]


def test_continuous_day_and_night_sessions():
    """连续交易段保留 6 个真实交易桶，夜盘跨午夜连续。"""
    assert _fmt(candidate_contract_buckets(_dt("2026-12-30 14:05"))) == [
        "14:05", "14:00", "13:55", "13:50", "13:45", "13:40"]
    assert _fmt(candidate_contract_buckets(_dt("2026-12-30 23:00"))) == [
        "23:00", "22:55", "22:50", "22:45", "22:40", "22:35"]


def test_exit_job_wired_to_session_aware_buckets():
    """离场作业真实接线会话感知回看，且保留 5/5 完整性门与 fail-loud。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    seg = get_function_source(root, "_five_min_exit_job")
    assert "candidate_contract_buckets(" in seg
    assert "range(1, 6)" not in seg
    assert "load_contract_5m_close(" in seg
    assert "fail-loud" in seg

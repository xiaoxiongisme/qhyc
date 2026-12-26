# -*- coding: utf-8 -*-
"""CL-20261206-07：人工信号纯函数/隔离/回执状态机回归。"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.strategies.five_min import manual

CST = timezone(timedelta(hours=8))


def test_size_matches_risk_budget_including_fees_and_two_slips():
    out = manual.size_lots(risk_budget=1000, atr=2, multiplier=10, tick=1,
                           entry_px=4000, side=1, margin_rate=.15,
                           margin_cap=20000, fee_open=3, fee_close=5, slip_ticks=1)
    # 1R=35; 每手总风险=35+2跳+开3+平5=45；风险允许22手，但保证金只允许3手。
    assert out["lots"] == 3
    assert out["r_unit"] == 35
    assert out["planned_risk"] == 3 * 45
    assert out["margin_estimate"] == 18000


def test_risk_budget_can_bind_before_margin():
    out = manual.size_lots(risk_budget=100, atr=2, multiplier=10, tick=1,
                           entry_px=3000, side=-1, margin_rate=.1,
                           margin_cap=20000, fee_open=1, fee_close=1, slip_ticks=0)
    assert out["lots"] == 2
    assert out["stop_px"] > 3000


def test_no_forced_one_lot_when_budget_or_margin_insufficient():
    base = dict(risk_budget=10, atr=2, multiplier=10, tick=1, entry_px=4000,
                side=1, margin_rate=.15, margin_cap=20, fee_open=3, fee_close=5)
    assert manual.size_lots(**base)["lots"] == 0
    base.update(risk_budget=1000, margin_cap=10000)
    assert manual.size_lots(**base)["lots"] == 1


@pytest.mark.parametrize("kwargs", [
    {"side": 0}, {"atr": 0}, {"tick": -1}, {"margin_rate": 2},
    {"fee_open": -1}, {"slip_ticks": -1}, {"entry_px": float("nan")},
])
def test_invalid_sizing_fails_loud(kwargs):
    args = dict(risk_budget=1000, atr=2, multiplier=10, tick=1, entry_px=4000,
                side=1, margin_rate=.15, margin_cap=20000, fee_open=3, fee_close=5)
    args.update(kwargs)
    with pytest.raises(ValueError):
        manual.size_lots(**args)


def test_continuous_day_sessions_and_no_cross_break_execution():
    assert manual.active_session(datetime(2026, 12, 7, 9, 0, tzinfo=CST))
    assert manual.active_session(datetime(2026, 12, 7, 14, 59, tzinfo=CST))
    for hm in ((10, 15), (11, 30), (12, 0), (13, 29), (15, 0), (20, 0)):
        assert not manual.active_session(datetime(2026, 12, 7, *hm, tzinfo=CST))


def test_signal_window_accepts_only_fresh_closed_bar_and_expires():
    bar = datetime(2026, 12, 7, 9, 0, tzinfo=CST)
    # dt是5m桶起点；09:00桶要到09:05收盘完整，09:01读取的是未收盘桶。
    assert not manual.signal_window(bar, bar + timedelta(minutes=1))
    assert manual.signal_window(bar, bar + timedelta(minutes=5))
    assert manual.signal_window(bar, bar + timedelta(minutes=6))
    assert not manual.signal_window(bar, bar + timedelta(minutes=10))
    assert not manual.signal_window(bar, bar + timedelta(minutes=11))
    assert not manual.signal_window(bar, bar + timedelta(minutes=2, seconds=1))


def test_no_cross_session_even_when_bar_is_fresh():
    bar = datetime(2026, 12, 7, 11, 25, tzinfo=CST)
    assert not manual.signal_window(bar, datetime(2026, 12, 7, 13, 31, tzinfo=CST))
    bar = datetime(2026, 12, 7, 10, 10, tzinfo=CST)
    assert not manual.signal_window(bar, datetime(2026, 12, 7, 10, 31, tzinfo=CST))


def test_only_https_public_base_url_can_enable_reply():
    assert manual.valid_base_url("https://trade.example.com")
    assert manual.valid_base_url("https://trade.example.com/")
    for bad in ("", "http://trade.example.com", "ftp://x", "https://user:pw@x",
                "https://x/?token=a", "https://x/#frag", "not a url"):
        assert not manual.valid_base_url(bad)


def test_capability_token_is_hashed_not_reversible():
    token = "A" * 43
    assert manual.token_hash(token) == manual.token_hash(token)
    assert len(manual.token_hash(token)) == 64
    assert token not in manual.token_hash(token)


def test_manual_module_has_no_sim_or_broker_write_calls():
    src = Path(manual.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    sql = " ".join(n.value for n in ast.walk(tree)
                   if isinstance(n, ast.Constant) and isinstance(n.value, str))
    for forbidden in ("INSERT INTO execution_order", "INSERT INTO execution_position",
                      "INSERT INTO five_min_exit_plan", "submit_sim_order", "place_order("):
        assert forbidden not in src
    assert "INSERT INTO manual_trading.signal" in src
    assert "INSERT INTO manual_trading.position" in src
    assert "INSERT INTO manual_trading.execution_report" in sql


def test_scheduler_and_registry_wire_three_independent_jobs():
    root = Path(manual.__file__).resolve().parents[3]
    from app.jobs.source_tree import get_job_decl_source, has_registered_job, read_scheduler_sources
    sched = read_scheduler_sources(root)
    from app.scheduler_jobs import build_job_registry
    jobs = {j.job_id for j in build_job_registry()}
    for name in ("tick", "plan", "review"):
        assert f"def _s2_manual_{name}_job(" in sched
        assert has_registered_job(root, f"s2_manual_{name}")
        assert f"s2_manual_{name}" in jobs
    assert 'minute="*/5"' in get_job_decl_source(root, "s2_manual_tick")
    assert 'hour="8,20"' in sched
    migration = (root / "migrations/104_s2_manual_signals.sql").read_text(encoding="utf-8")
    assert "45 8,20 * * 0-4" in migration and "15 15 * * 0-4" in migration
    from scripts.ops.guard_invariants import EXPECTED_CRON_DOW
    assert EXPECTED_CRON_DOW["s2_manual_plan"] == "mon-fri"
    assert EXPECTED_CRON_DOW["s2_manual_review"] == "mon-fri"


def test_public_reply_route_is_registered_without_global_api_key():
    from app.api import api_router

    # CL-20261213-05：fastapi 0.141+ 的 include_router 产生延迟展开的
    # _IncludedRouter（无 .path），0.115.x 则直接展开为 APIRoute。递归收集
    # 两种结构，断言才能跨版本成立（CI 锁 0.115.5，本地可能更新）。
    def _collect(router):
        out = {}
        for r in router.routes:
            sub = getattr(r, "original_router", None) or getattr(r, "router", None)
            if sub is not None:
                out.update(_collect(sub))
            elif getattr(r, "path", None):
                out[r.path] = r
        return out

    paths = _collect(api_router)
    assert "/manual/reply/{token}" in paths
    assert "/manual/setting" in paths
    assert "/manual/records/upload" in paths
    # 公开路由自身不挂verify_api_key；全局聚合器只给protected router加依赖。
    assert not paths["/manual/reply/{token}"].dependencies
    assert paths["/manual/setting"].dependencies


def test_render_marks_proxy_and_never_claims_automatic_fill():
    row = {"id": 1, "symbol": "RB888", "real_symbol": "RB2701", "side": 1,
           "lots": 3, "entry_px": 4000, "stop_px": 3965, "r_unit": 35,
           "margin_estimate": 18000, "atr": 2,
           "bar_ts": datetime(2026, 12, 7, 9, tzinfo=CST),
           "expires_at": datetime(2026, 12, 7, 9, 10, tzinfo=CST)}
    title, body = manual.render_signal(row, base_url="https://x.example", token="T" * 43)
    assert "不是自动成交" in body
    assert "https://x.example/manual/reply/" in body
    assert "超过预算" in body
    assert "已挂单" in body and "已成交" in body and "未看到" in body

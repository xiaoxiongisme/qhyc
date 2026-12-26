# -*- coding: utf-8 -*-
"""CL-20261205-09：重复编排、EVX 状态机与指标原语回归。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.research.ab_framework import summarize_trades
from app.research.trade_metrics import max_drawdown, max_drawdown_pct, profit_factor, win_rate

_ROOT = Path(__file__).resolve().parents[1]


def test_shared_metric_primitives():
    pnl = [100.0, -50.0, 25.0, -25.0]
    assert profit_factor(pnl) == pytest.approx(125.0 / 75.0)
    assert win_rate(pnl) == pytest.approx(0.5)
    assert max_drawdown([0, 100, 70, 90, 40]) == pytest.approx(60)
    assert max_drawdown_pct([1.0, 1.2, 0.9, 1.1]) == pytest.approx(25.0)
    assert profit_factor([1, 2, 3]) is None
    assert win_rate([]) is None


def test_ab_summary_keeps_business_schema_with_shared_metrics():
    trades = [
        {"net": 100.0, "xdt": "2026-01-01", "lots": 1, "r": 1.0},
        {"net": -50.0, "xdt": "2026-01-02", "lots": 1, "r": -0.5},
    ]
    out = summarize_trades(trades)
    assert out["n"] == 2 and out["net"] == 50.0
    assert out["win"] == 0.5 and out["pf"] == 2.0 and out["dd"] == 50.0


def test_scheduler_has_single_sim_submit_implementation():
    from app.jobs.source_tree import get_function_source, read_scheduler_sources
    src = read_scheduler_sources(_ROOT)
    open_scan_src = get_function_source(_ROOT, "_submit_five_min_sim_order")
    assert open_scan_src.count("submit_sim_order(req)") == 1
    assert "def _submit_five_min_sim_order(" in src
    assert 'it, pool_id="5m-sim", signal_prefix="5M:", s2_caliber=False' in get_function_source(_ROOT, "_five_min_scan_job")
    assert 'it, pool_id="5m-s2-sim", signal_prefix="5M-S2:", s2_caliber=True' in get_function_source(_ROOT, "_five_min_s2_scan_job")


def test_engine_reuses_evx_state_machine():
    src = (_ROOT / "app" / "strategies" / "five_min" / "engine.py").read_text(encoding="utf-8")
    assert "update_evx_stop(evx_plan" in src
    assert "decide_evx(" in src and "bars_held=k - fill_i)" in src
    assert '"max_bars": cap_bars' in src
    assert "fav = (px - fill_px)" not in src
    assert "trail = (peak - trail_atr * a)" not in src


def test_research_modules_import_shared_metrics():
    for rel in ("app/research/ab_framework.py", "app/backtest/fusion_backtest.py",
                "app/backtest/v5x_backtest.py"):
        assert "from app.research.trade_metrics import" in (_ROOT / rel).read_text(encoding="utf-8")

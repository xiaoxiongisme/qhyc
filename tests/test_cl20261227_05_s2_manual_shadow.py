# -*- coding: utf-8 -*-
"""CL-20261227-05：S2 人工闭环影子验证对照组/实验组与隔离性单测。"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from scripts.ops.s2_manual_shadow_verify import _coerce_date, build_cases, evaluate_case

ROOT = Path(__file__).resolve().parents[1]


def _sig(**kw):
    base = dict(id=62, symbol="C888", real_symbol="C2703", side=-1, lots=6,
                entry_px=2141.0, stop_px=2144.661427, r_unit=36.614275,
                fee_open=1.21, trade_date="2026-12-23")
    base.update(kw)
    return base


def test_case_kinds_cover_accept_warn_and_reject():
    cases = dict(build_cases(_sig()))
    assert set(cases) == {"EXACT", "WARN_BAND", "REJECT_BAND"}
    e = _sig()["entry_px"]
    r = _sig()["r_unit"]
    assert abs(cases["EXACT"] - e) < 1e-9
    assert 0 < cases["WARN_BAND"] - e <= min(0.005 * e, 0.4 * r)
    assert cases["REJECT_BAND"] - e > max(0.015 * e, 0.6 * r)


def test_control_reproduces_current_unit_mismatch_and_stale_fee():
    sig = _sig()
    for kind, px in build_cases(sig):
        row = evaluate_case(sig=sig, case_kind=kind, reported_px=px,
                            group_name="CONTROL", fee_open_reported_per_lot=1.35)
        dev = abs(px - sig["entry_px"])
        want = ("REJECT" if dev > 0.5 * sig["r_unit"]
                else "WARN_ACCEPT" if dev > 0.01 * sig["entry_px"] else "ACCEPT")
        assert row["decision"] == want
        assert abs(row["fee_delta_yuan"]) < 1e-9   # 对照组不随上报价重算开仓费
        assert abs(row["stop_px_reported"] - (px - sig["side"] * sig["r_unit"])) < 1e-9
        assert row["stop_displacement"] > 0.5 * sig["r_unit"]  # 0.9R 单位错配，复现真实缺陷


def test_experiment_fixes_stop_unit_and_fee_recalc_without_relaxing_reject_line():
    sig = _sig()
    dist = abs(sig["entry_px"] - sig["stop_px"])
    for kind, px in build_cases(sig):
        ctl = evaluate_case(sig=sig, case_kind=kind, reported_px=px,
                            group_name="CONTROL", fee_open_reported_per_lot=1.35)
        exp = evaluate_case(sig=sig, case_kind=kind, reported_px=px,
                            group_name="EXPERIMENT", fee_open_reported_per_lot=1.35)
        assert exp["decision"] == ctl["decision"]      # 0.5R/1% 拒绝告警线未放宽
        assert abs(exp["stop_px_reported"] - (px - sig["side"] * dist)) < 1e-9
        assert exp["stop_bound_ok"] == (exp["decision"] != "REJECT")  # 放行样本止损位移 <=0.5R
        assert abs(exp["fee_delta_yuan"] - (1.35 - sig["fee_open"]) * sig["lots"]) < 1e-6


def test_coerce_date_accepts_db_date_and_iso_string():
    assert _coerce_date("2026-12-23") == _coerce_date(date(2026, 12, 23))
    assert hasattr(_coerce_date("2026-12-23"), "isoformat")


def test_shadow_script_isolation_static_contract():
    src = (ROOT / "scripts/ops/s2_manual_shadow_verify.py").read_text(encoding="utf-8")
    assert "SET TRANSACTION READ ONLY" in src
    assert "ops.s2_manual_shadow_verify" in src
    for forbidden in ("INSERT INTO manual_trading", "UPDATE manual_trading",
                      "DELETE FROM manual_trading", "TRUNCATE manual_trading"):
        assert forbidden not in src.upper()
    assert "if not sigs:" in src and "反证失败" in src

# -*- coding: utf-8 -*-
"""A/B 四关框架回归测试（CL-20261130-01）。

重点不是「报告能生成」，而是**错误结论必须被挡住**：pilot、头部品种撑起
全部增量、参数一动就反号、没有数据版本，都不允许给出 PASS。
"""
from __future__ import annotations

import json

import pytest

from app.research.ab_framework import (
    ACCEPT,
    FAIL,
    INCOMPLETE,
    REJECT,
    REQUIRED_GATES,
    SKIP,
    VariantRun,
    evaluate,
    report_dict,
    summarize_trades,
    verify_bundle,
    write_bundle,
)

SYMBOLS = [f"S{i:02d}" for i in range(24)]
YEARS = [str(y) for y in range(2016, 2026)]


def _stats(n: int, net: float, dd: float = 100.0, npr: float = 1.0) -> dict:
    return {"n": n, "net": net, "dd": dd, "net_per_risk": npr,
            "win": 0.5, "pf": 1.2, "risk": net / npr if npr else 0.0}


def _run(name: str, params: dict, net: float, *, per_symbol: dict | None = None,
         yearly: dict | None = None, dd: float = 100.0, npr: float = 1.0) -> VariantRun:
    per = per_symbol if per_symbol is not None else {s: 100.0 for s in SYMBOLS}
    yr = yearly if yearly is not None else {y: {"net": 100.0, "n": 20} for y in YEARS}
    return VariantRun(name=name, params=params, stats=_stats(1000, net, dd, npr),
                      per_symbol=dict(per), yearly=dict(yr))


def _clean(step: float = 100.0):
    base = _run("base", {}, 10000.0)
    per = {s: 100.0 + i * step / len(SYMBOLS) for i, s in enumerate(SYMBOLS)}
    cands = [
        _run(f"lb={v}", {"STRUCT_LB": v}, 10000.0 + v * step,
             per_symbol=per,
             yearly={y: {"net": 1000.0 + v * 10, "n": 20} for y in YEARS},
             npr=1.0 + v * 0.01)
        for v in (10, 20, 30)
    ]
    return base, cands


def _dv() -> dict:
    return {"git_sha": "abc123", "data_asof": "2026-11-07 15:00:00",
            "source": "bar_60m_ba"}


def _evaluate(base, cands, **kw):
    opts = {"tuned_param": "STRUCT_LB", "pool_size": 24, "data_version": _dv()}
    opts.update(kw)
    return evaluate("unit", {"start": "2015-01-01", "end": "2026-11-07"},
                    baseline=base, candidates=cands, **opts)


def test_required_gates_are_pinned():
    assert REQUIRED_GATES == (
        "full_pool", "concentration", "parameter_sensitivity", "yearly")


def test_summarize_trades_risk_and_dd():
    trades = [
        {"net": 100.0, "r": 1.0, "lots": 2, "xdt": "2026-01-01", "stop_kind": "be"},
        {"net": -50.0, "r": -0.5, "lots": 1, "xdt": "2026-01-02", "stop_kind": "initial"},
    ]
    st = summarize_trades(trades)
    assert st["n"] == 2 and st["net"] == 50.0
    assert st["dd"] == 50.0
    # 风险分母 = 2*(100/1) + 1*(-50/-0.5) = 300
    assert st["risk"] == pytest.approx(300.0)
    assert st["net_per_risk"] == pytest.approx(0.1667, abs=1e-4)
    assert st["kinds"] == {"be": 1, "initial": 1}


def test_clean_synthetic_passes_and_bundle_verifies(tmp_path):
    base, cands = _clean()
    report = _evaluate(base, cands)
    assert report.verdict == ACCEPT
    assert all(r.status == "PASS" for row in report.gates.values()
               for r in row.values())
    bundle = write_bundle(report, tmp_path / "b1")
    ok, msg = verify_bundle(bundle)
    assert ok, msg
    assert json.loads((bundle / "gates.json").read_text(encoding="utf-8"))


def test_pilot_is_rejected_not_accepted():
    base, cands = _clean()
    report = _evaluate(base, cands, pool_size=8)
    assert report.verdict != ACCEPT
    assert report.gates[cands[0].name]["full_pool"].status == FAIL


def test_head_concentration_is_rejected():
    base, cands = _clean()
    per = {s: 100.0 for s in SYMBOLS}
    per[SYMBOLS[0]] += 1000.0
    cands = [_run(f"lb={v}", {"STRUCT_LB": v}, 10000.0 + v * 100, per_symbol=per)
             for v in (10, 20, 30)]
    report = _evaluate(base, cands)
    assert report.gates[cands[0].name]["concentration"].status == FAIL
    assert report.verdict == REJECT


def test_parameter_sign_flip_is_rejected():
    base, cands = _clean()
    cands[2] = _run("lb=30", {"STRUCT_LB": 30}, 9000.0,
                    per_symbol=cands[2].per_symbol, yearly=cands[2].yearly)
    report = _evaluate(base, cands)
    assert report.gates["lb=30"]["parameter_sensitivity"].status == FAIL
    assert report.verdict == REJECT


def test_single_parameter_point_is_incomplete():
    base, cands = _clean()
    report = _evaluate(base, cands[:1])
    assert report.verdict == INCOMPLETE
    assert report.gates[cands[0].name]["parameter_sensitivity"].status == SKIP


def test_missing_data_version_cannot_pass():
    base, cands = _clean()
    report = _evaluate(base, cands, data_version={"git_sha": "", "data_asof": ""})
    assert report.verdict == INCOMPLETE
    assert report.notes


def test_diagnostic_notes_do_not_downgrade_verdict():
    base, cands = _clean()
    report = _evaluate(base, cands, notes=["design=basic", "pilot=no"])
    assert report.verdict == ACCEPT  # 备注不是 INCOMPLETE 的理由


def test_two_tuned_params_cannot_pass():
    base, cands = _clean()
    cands[1] = VariantRun(name=cands[1].name,
                          params={"STRUCT_LB": 20, "BE_R": 99.0},
                          stats=cands[1].stats, per_symbol=cands[1].per_symbol,
                          yearly=cands[1].yearly)
    report = _evaluate(base, cands)
    assert report.gates[cands[1].name]["parameter_sensitivity"].status == SKIP
    assert report.verdict == INCOMPLETE


def test_verify_bundle_detects_tampered_gate(tmp_path):
    base, cands = _clean()
    bundle = write_bundle(_evaluate(base, cands), tmp_path / "b2")
    gates_path = bundle / "gates.json"
    gates = json.loads(gates_path.read_text(encoding="utf-8"))
    gates["lb=10"]["yearly"]["status"] = FAIL
    gates_path.write_text(json.dumps(gates), encoding="utf-8")
    ok, msg = verify_bundle(bundle)
    assert not ok and "yearly" in msg


def test_report_dict_is_json_serializable():
    base, cands = _clean()
    payload = report_dict(_evaluate(base, cands))
    json.dumps(payload, ensure_ascii=False)
    assert payload["verdict"] == ACCEPT

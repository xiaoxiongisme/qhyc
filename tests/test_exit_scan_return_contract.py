"""CL-20261231-03：five_min_exit_scan 返回值契约与记账层空返回值单测。

根因：2026-12-31 08:00~08:45 非交易时段裸 return None 被 task_registry
用 repr(retval) 写成字符串 'None'，使 OPS-EXIT-SCAN-FAIL 误记最近失败。
"""
from __future__ import annotations

from app.jobs.five_min_exit import _skip_result
from scripts.ops.guards.ops import (
    _c_exit_scan_return_contract,
    _exit_scan_return_violations,
)

REASONS = ("switch_off", "non_trading_session", "not_bucket_close_boundary",
           "round_done", "session_close_boundary")


def test_skip_result_structured_for_all_reasons():
    for reason in REASONS:
        d = _skip_result(reason)
        assert isinstance(d, dict)
        assert d["exit_plan_failed"] == 0
        assert d["exit_plan_ok"] == 0
        assert d["exit_plan_eval"] == 0
        assert d["exit_plan_failed_detail"] == []
        assert d["skipped"] == reason
        assert repr(d) != "None"


def test_current_job_ast_all_returns_structured():
    from app.jobs.source_tree import get_function_source
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    seg = get_function_source(root, "_five_min_exit_job")
    bad, n_rets, reasons = _exit_scan_return_violations(seg)
    assert bad == [], bad
    assert n_rets >= 5
    assert {"switch_off", "non_trading_session"} <= set(reasons)


def test_falsification_old_bare_return_detected():
    """反向证伪：旧代码含裸 return 与 return None，新 AST 判据必给出违规。"""
    old = '''def _five_min_exit_job():
    if not switch_on:
        return
    if not allowed:
        return {"exit_plan_failed": 0, "skipped": "not_bucket_close_boundary"}
    return None
'''
    bad, n_rets, reasons = _exit_scan_return_violations(old)
    assert n_rets == 3
    assert any("裸 return" in b for b in bad)
    assert "缺关键跳过原因" in " ".join(bad)


def test_guard_contract_passes_on_current_repo():
    ok, label, obs, det = _c_exit_scan_return_contract(None)
    assert ok is True, det
    assert "registry_null_guard=True" in obs
    assert "non_trading_session" in obs

# -*- coding: utf-8 -*-
"""CL-20261226-30：豁免裸跑审计纯函数分类与聚合契约测试。"""
from __future__ import annotations

from scripts.ops.waiver_bare_audit import summarize_bare_results


def test_summarize_dedup_and_classify():
    by_cl = [
        {"change_id": "CL-1", "checks": [
            {"key": "K-PASS", "bare_status": "would_pass"},
            {"key": "K-FAIL", "bare_status": "still_failing"},
            {"key": "K-ERR", "bare_status": "error"},
        ]},
        {"change_id": "CL-2", "checks": [
            # 同一 key 被多条 CL 重复豁免（现实 ML-XGB-* 存在），应去重且归类一致
            {"key": "K-PASS", "bare_status": "would_pass"},
            {"key": "K-ERR", "bare_status": "still_failing"},  # 同轮结论冲突→归 error
            {"key": "K-STALE", "bare_status": "stale_key"},
        ]},
        {"change_id": "CL-3", "checks": [
            {"key": "K-STALE", "bare_status": "stale_key"},
        ]},
    ]
    s = summarize_bare_results(by_cl)
    assert s["would_pass_keys"] == ["K-PASS"]
    assert s["still_failing_keys"] == ["K-FAIL"]
    assert s["stale_keys"] == ["K-STALE"] and s["stale_count"] == 1
    assert "K-ERR" in s["error_keys"]
    assert s["would_pass_count"] == 1 and s["still_failing_count"] == 1
    assert s["error_count"] == 1


def test_summarize_empty():
    s = summarize_bare_results([])
    assert s["would_pass_count"] == 0 and s["still_failing_count"] == 0
    assert s["stale_count"] == 0 and s["error_count"] == 0

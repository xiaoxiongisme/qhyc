"""CL-20261231-02：OPS-EXIT-SCAN-FAIL 当下可判定断言的行为级单测与反向证伪。

钉住「最近失败后已连续成功 >=6 次 + 最新运行距今 <=15min」，
并反向证伪旧「24h 滚动零失败」口径的停摆空集假绿与历史窗口衰减。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scripts.ops.guards.ops import (
    EXIT_SCAN_MAX_STALE_MIN,
    EXIT_SCAN_MIN_CONSEC_OK,
    _exit_scan_consecutive_ok,
)

NOW = datetime.now(timezone.utc)
OK = "{'exit_plan_failed': 0, 'exit_plan_ok': 1, 'exit_plan_eval': 1}"
BAD = "{'exit_plan_failed': 1, 'exit_plan_ok': 0, 'exit_plan_failed_detail': ['[fail-loud] test']}"


def _rows(spec: list[tuple[int, str, str]]) -> list[tuple]:
    """spec: (minutes_ago, status, message)，按时间升序返回。"""
    ordered = sorted(spec, key=lambda x: -x[0])
    return [(NOW - timedelta(minutes=m), st, msg) for m, st, msg in ordered]


def test_empty_rows_fail_no_false_green():
    ok, _, obs, _ = _exit_scan_consecutive_ok([], NOW)
    assert ok is False and "空集" in obs


def test_six_consecutive_ok_recent_passes():
    rows = _rows([(30 - 5 * i, "success", OK) for i in range(EXIT_SCAN_MIN_CONSEC_OK)])
    ok, _, obs, _ = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is True, obs
    assert f"连续成功={EXIT_SCAN_MIN_CONSEC_OK}" in obs


def test_last_failure_then_five_ok_fails():
    rows = _rows([(35, "success", BAD)] + [(30 - 5 * i, "success", OK) for i in range(5)])
    ok, _, obs, det = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is False and "连续成功仅 5" in det


def test_last_failure_then_six_ok_passes():
    """根因修复后：历史失败不再无限期阻断，但必须有 6 次真实连续成功。"""
    rows = _rows([(40, "success", BAD)] + [(30 - 5 * i, "success", OK) for i in range(6)])
    ok, _, obs, _ = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is True, obs
    assert "最近失败" in obs and "连续成功=6" in obs


def test_stalled_job_fails_even_with_history_of_success():
    """反向证伪旧 24h 滚动口径：作业停摆 30min 仍有 6 条成功 → 新口径必 FAIL。"""
    rows = _rows([(60 + 5 * i, "success", OK) for i in range(6)])
    ok, _, obs, det = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is False and "停摆" in det
    assert EXIT_SCAN_MAX_STALE_MIN == 15


def test_status_not_success_breaks_streak():
    rows = _rows([(40, "success", BAD)]
                 + [(30 - 5 * i, "success", OK) for i in range(5)]
                 + [(2, "error", OK)])
    ok, _, _, det = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is False and "连续成功仅 0" in det


def test_missing_failed_counter_breaks_streak():
    rows = _rows([(40, "success", BAD)]
                 + [(30 - 5 * i, "success", OK) for i in range(5)]
                 + [(2, "success", "{'skipped': 'not_bucket_close_boundary'}")])
    ok, _, _, det = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is False and "连续成功仅 0" in det


def test_failure_inside_success_run_resets_streak():
    rows = _rows([(40, "success", BAD)]
                 + [(35 - 5 * i, "success", OK) for i in range(6)]
                 + [(3, "success", BAD)]
                 + [(2, "success", OK), (1, "success", OK)])
    ok, _, _, det = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is False and "连续成功仅 2" in det


def test_no_failure_but_too_few_successes_fails():
    rows = _rows([(15, "success", OK), (10, "success", OK), (5, "success", OK)])
    ok, _, _, det = _exit_scan_consecutive_ok(rows, NOW)
    assert ok is False and "连续成功仅 3" in det

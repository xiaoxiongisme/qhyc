# -*- coding: utf-8 -*-
"""CL-20261129-08：门控漂移监控判据契约。

``_check_gate_model_drift`` 只做**告警**，不干预交易（把它当交易开关在
CL-20261129-05 未过成本闸门）。因此判据本身的误报/漏报必须被钉住：

  · 单周抖动 不报（否则每周一次无意义告警，且 pushplus 额度与交易信号共用）
  · 最新一期恢复 不报
  · 数据陈旧 不报（回测停更由 ``_check_job_heartbeat`` 负责，不重复报）
  · 样本不足 不报
  · 持续 2 期低于随机线 + 样本达标 → WARN

⚠ 零 DB：用桩 session 提供背板行。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.ops import alerting

CST = timezone(timedelta(hours=8))


class _StubResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _StubSession:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, *args, **kwargs):
        return _StubResult(self._rows)


class _StubCfg:
    enabled = True


def _rows(accs, *, n=100, age_days=1):
    """构造 rows：每个 run 2 个品种，recent60 取目标 acc。"""
    out = []
    now = datetime.now(CST)
    for i, acc in enumerate(accs):
        ts = now - timedelta(days=age_days + i * 7)
        run_id = f"run{i}"
        for sym in ("CU888", "RB888"):
            out.append((run_id, sym, n, acc, acc, ts))
    return out


def _run(rows):
    return alerting._check_gate_model_drift(_StubSession(rows), _StubCfg())


def test_persistent_low_accuracy_alerts():
    """连续 3 期低于 50% 且样本充足 → WARN。"""
    f = _run(_rows([0.47, 0.48, 0.49]))
    assert len(f) == 1
    assert f[0]["key"] == "gate_drift" and f[0]["level"] == "WARN"
    assert "xgb_pool" in f[0]["msg"]


def test_single_bad_week_is_silent():
    """只有 1 期低于 50%，其余正常 → 不报（避免单周噪声）。"""
    assert _run(_rows([0.47, 0.54, 0.56])) == []


def test_latest_recovered_is_silent():
    """历史差但最新恢复 → 不报（监控的是"当前是否失效"）。"""
    assert _run(_rows([0.54, 0.46, 0.47])) == []


def test_stale_backtest_is_silent():
    """最新 run 超过陈旧门槛 → 不报（交给作业心跳，避免双重告警）。"""
    rows = _rows([0.47, 0.47, 0.47], age_days=alerting.GATE_DRIFT_STALE_DAYS + 5)
    assert _run(rows) == []


def test_small_sample_is_silent():
    """样本不足不下结论。"""
    rows = _rows([0.45, 0.45, 0.45], n=5)
    assert _run(rows) == []


def test_empty_history_is_silent():
    assert _run([]) == []


def test_recent60_preferred_over_full_window():
    """acc 取 by_state.recent60_dir_acc 优先（短窗更敏感），而非整窗 dir_acc。"""
    now = datetime.now(CST)
    rows = [
        # dir_acc 很高但 recent60 很差 → 应按 recent60 判为失效
        ("r0", "CU888", 200, 0.62, 0.44, now),
        ("r1", "CU888", 200, 0.62, 0.45, now - timedelta(days=7)),
    ]
    f = _run(rows)
    assert len(f) == 1
    assert "0.4" in f[0]["msg"]

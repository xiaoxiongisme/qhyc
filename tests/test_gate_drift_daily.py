# -*- coding: utf-8 -*-
"""CL-20261129-10：门控漂移监控「日频真 OOS 源」判据契约。

升级前的周更源有两个结构性缺点（CL-20261129-08）：
  · 最迟滞后 7 天；
  · 衡量的是"回测窗口内准确率"，不是"部署模型当时的真实 OOS"。

日频源（``ops.model_shadow_pred``）解决这两点，但也带来新的误报风险，因此
判据被设计成**三条同时满足才报**：

  1. 最近一个 20 日段 < 随机线（当前仍在劣化）
  2. 60 日窗口整体 < 随机线（不是短窗噪声）
  3. 3 段中 ≥2 段 < 随机线（"持续"而非单段抖动）

本文件钉住这些边界，以及双源回落不会把两种口径混读。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.ops import alerting

CST = alerting.CST


def _series(seg_accs, *, n_per_day=100, days_ago_latest=1):
    """构造日频序列 ``[(as_of_date, n, hits), ...]``（倒序）。

    ``seg_accs`` 每段 20 天，按"最新段在前"给出；每段内日均样本 ``n_per_day``，
    命中数 = round(acc * n_per_day)。``n_per_day`` 必须足够大才谈得上"精确
    低于 0.50"——取 4 时颗粒度是 0.25，acc=0.45 会被舍成 0.50，测出来的边界
    不是真边界。
    """
    today = datetime.now(CST).date()
    out = []
    for seg_i, acc in enumerate(seg_accs):
        for d in range(20):
            idx = seg_i * 20 + d
            as_of = today - timedelta(days=days_ago_latest + idx)
            hits = int(round(acc * n_per_day))
            out.append((as_of, n_per_day, hits))
    return out


# ------------------------------------------------------------ 判据边界


def test_insufficient_history_silent():
    """不足 60 个交易日（刚接线）→ 不下结论。"""
    s = _series([0.40, 0.40])
    assert alerting._judge_gate_drift_daily("xgb_pool", s) == []


def test_stale_data_silent():
    """影子表停更超过 STALE_DAYS → 交给心跳守卫，不重复报警。"""
    s = _series([0.40, 0.40, 0.40], days_ago_latest=alerting.GATE_DRIFT_STALE_DAYS + 5)
    assert alerting._judge_gate_drift_daily("xgb_pool", s) == []


def test_small_sample_silent():
    """总样本不足 MIN_SAMPLES → 不下结论。"""
    s = _series([0.30, 0.30, 0.30], n_per_day=1)   # 60 天 × 1 = 60 < 200
    assert alerting._judge_gate_drift_daily("xgb_pool", s) == []


def test_persistent_underperformance_fires():
    """三段全低 + 窗口整体低 + 样本达标 → WARN，文案标注日频源。"""
    s = _series([0.45, 0.47, 0.48])
    out = alerting._judge_gate_drift_daily("xgb_pool", s)
    assert len(out) == 1
    assert out[0]["level"] == "WARN"
    assert out[0]["key"] == "gate_drift"
    assert "日频影子OOS" in out[0]["msg"]
    assert "xgb_pool" in out[0]["msg"]


def test_recent_recovered_silent():
    """最近一段已恢复到随机线之上 → 不报（避免"已经好了还在喊"）。"""
    s = _series([0.52, 0.44, 0.45])
    assert alerting._judge_gate_drift_daily("xgb_pool", s) == []


def test_window_overall_ok_silent():
    """窗口整体仍高于随机线（短段抖动而已）→ 不报。"""
    # 最新段 0.48（低），但另两段很高 → 60 日整体 > 0.5
    s = _series([0.48, 0.56, 0.56])
    assert alerting._judge_gate_drift_daily("xgb_pool", s) == []


def test_single_bad_segment_silent():
    """只有 1 段低 → 判为单段抖动，不报。"""
    # 0.45 / 0.45 两段低才是"持续"；这里只有最新一段低
    s = _series([0.45, 0.52, 0.53])
    out = alerting._judge_gate_drift_daily("xgb_pool", s)
    assert out == []


def test_boundary_exactly_at_threshold_silent():
    """恰好等于 0.50 不算"低于随机"（严格 `<` 才报）。"""
    # 每段 20 天 × 100 样本，acc=0.49 → 980/2000，低于阈值
    low = _series([0.49, 0.49, 0.49])
    assert len(alerting._judge_gate_drift_daily("xgb_pool", low)) == 1
    # 恰好 0.50 → 不报
    exact = _series([0.50, 0.50, 0.50])
    assert alerting._judge_gate_drift_daily("xgb_pool", exact) == []


# ------------------------------------------------------------ 双源回落


class _StubResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def fetchall(self):
        return self._rows


class _StubSession:
    """按 SQL 文本分流：日频查询返回给定 3 元组，周更查询返回 6 元组。"""

    def __init__(self, daily_rows=None, weekly_rows=None, daily_exc=None):
        self.daily_rows = daily_rows or []
        self.weekly_rows = weekly_rows or []
        self.daily_exc = daily_exc

    def execute(self, sql, params=None):
        s = str(sql)
        if "model_shadow_pred" in s:
            if self.daily_exc:
                raise self.daily_exc
            return _StubResult(self.daily_rows)
        return _StubResult(self.weekly_rows)


def _weekly_rows(accs, *, n=100, age_days=1):
    now = datetime.now(CST)
    out = []
    for i, acc in enumerate(accs):
        ts = now - timedelta(days=age_days + i * 7)
        for sym in ("CU888", "RB888"):
            out.append((f"run{i}", sym, n, acc, acc, ts))
    return out


def _cfg():
    class C:
        enabled = True
    return C()


def test_uses_daily_source_when_available():
    daily = _series([0.44, 0.46, 0.47])
    sess = _StubSession(daily_rows=daily, weekly_rows=_weekly_rows([0.55, 0.55, 0.55]))
    out = alerting._check_gate_model_drift(sess, _cfg())
    assert len(out) == 1
    assert "日频影子OOS" in out[0]["msg"]


def test_falls_back_to_weekly_when_daily_short():
    """冷启动期（日频不足 60 天）→ 回落周更，文案标注周更源。"""
    daily = _series([0.40])                    # 只有 20 天
    sess = _StubSession(daily_rows=daily,
                        weekly_rows=_weekly_rows([0.44, 0.45, 0.46]))
    out = alerting._check_gate_model_drift(sess, _cfg())
    assert len(out) == 1
    assert "周更回测" in out[0]["msg"]


def test_falls_back_when_daily_query_fails():
    """影子表不存在/查询报错 → 不得阻断判定，回落周更。"""
    sess = _StubSession(daily_exc=RuntimeError("relation does not exist"),
                        weekly_rows=_weekly_rows([0.44, 0.45, 0.46]))
    out = alerting._check_gate_model_drift(sess, _cfg())
    assert len(out) == 1
    assert "周更回测" in out[0]["msg"]


def test_daily_stale_falls_back_to_weekly():
    """日频够 60 天但已超期 → 回落周更（而不是直接静默）。"""
    daily = _series([0.40, 0.40, 0.40],
                    days_ago_latest=alerting.GATE_DRIFT_STALE_DAYS + 3)
    sess = _StubSession(daily_rows=daily,
                        weekly_rows=_weekly_rows([0.44, 0.45, 0.46]))
    out = alerting._check_gate_model_drift(sess, _cfg())
    assert len(out) == 1
    assert "周更回测" in out[0]["msg"]


def test_daily_healthy_yields_no_alert():
    """日频源样本充足且正常 → 零告警（不回落到周更去"找点事报"）。"""
    daily = _series([0.53, 0.54, 0.52])
    sess = _StubSession(daily_rows=daily,
                        weekly_rows=_weekly_rows([0.44, 0.45, 0.46]))
    assert alerting._check_gate_model_drift(sess, _cfg()) == []


def test_constants_pinned():
    """参数被钉住：改阈值必须是有意识的决定，不能顺手调。"""
    assert alerting.GATE_DRIFT_WINDOW_DAYS == 60
    assert alerting.GATE_DRIFT_SUBWIN_DAYS == 20
    assert alerting.GATE_DRIFT_LOOKBACK_DAYS == 200
    assert alerting.GATE_DRIFT_MIN_ACC == 0.50
    assert alerting.GATE_DRIFT_MIN_SAMPLES == 200
    assert alerting.GATE_DRIFT_STALE_DAYS == 21

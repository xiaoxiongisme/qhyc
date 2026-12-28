# -*- coding: utf-8 -*-
"""CL-20261228-17/18：推送客户端请求预算 + 优先级分级 + 非紧急消息收盘一次汇总。

背景（12-28 一手数据）：pushplus 微信服务号渠道按「账号 + 请求次数」计日额度
（实名 200 次/日，失败请求也计次）。当日 315 次中 qhyc 仅 37 次，其余 278 次
来自同账号外部调用方。旧实现无客户端请求上限、交易信号与告警共用额度池。

本测试钉住契约：
  1. 优先级判定：交易信号 / CRIT 标题 = critical；mkt_temp、WARN 等 = normal；
  2. 非紧急消息在交易时段内或非紧急预算耗尽时**不发起请求**，入收盘汇总队列；
  3. 交易信号与 CRIT 始终实时（仅在客户端总上限处落 spool 待重放）；
  4. 每次真实 pushplus HTTP 请求前计数 +1（含重试/失败）；
  5. 收盘汇总：非交易时段 + 有积压 + 窗口未用 → 合并成一条；否则 0 请求；
  6. 降级：入队失败退回直接发送，不静默吞消息；state 抑制语义保持兼容。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.notify import pushplus

ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))


@pytest.fixture()
def clean(monkeypatch):
    """隔离所有外部副作用（DB/账本/真实 HTTP）。"""
    monkeypatch.setattr(pushplus, "_ledger", lambda *a, **k: None)
    monkeypatch.setattr(pushplus, "_state_suppressed_now", lambda: False)
    monkeypatch.setattr(pushplus, "_budget_used", lambda: 0)
    monkeypatch.setattr(pushplus, "_budget_consume", lambda: 1)
    # CL-20261229-02：通道状态机（DB 门控/写库）在单测里旁路为恒放行
    monkeypatch.setattr(pushplus, "_channel_try_reserve", lambda limit=None: (True, ""))
    monkeypatch.setattr(pushplus, "_channel_record_result",
                        lambda ok, code="", detail="": None)
    return monkeypatch


# ---------------------------------------------------------------- 1) 优先级
@pytest.mark.parametrize("category,source,title,expect", [
    ("", "", "[qhyc] CRIT 调度作业失败: x", pushplus.PRIORITY_CRITICAL),
    ("", "", "[qhyc] CRIT 告警汇总 2 项", pushplus.PRIORITY_CRITICAL),
    (pushplus.CAT_SIGNAL, "", "融合策略 10:00 信号1", pushplus.PRIORITY_CRITICAL),
    (pushplus.CAT_SIGNAL, "five_min_s2", "5m 融合 信号", pushplus.PRIORITY_CRITICAL),
    (pushplus.CAT_SIGNAL, "mkt_temp", "🌡 温度 10:00 熄火 0.78%", pushplus.PRIORITY_NORMAL),
    (pushplus.CAT_ALERT, "alert", "[qhyc] WARN 告警汇总 2 项", pushplus.PRIORITY_NORMAL),
    (pushplus.CAT_STATE, "", "小时简报", pushplus.PRIORITY_NORMAL),
    ("", "mkt_temp", "🌡 温度", pushplus.PRIORITY_NORMAL),
])
def test_resolve_priority(category, source, title, expect):
    assert pushplus._resolve_priority(category, source, title, "") == expect


def test_explicit_priority_wins():
    assert pushplus._resolve_priority(
        pushplus.CAT_SIGNAL, "five_min_s2", "x", pushplus.PRIORITY_NORMAL
    ) == pushplus.PRIORITY_NORMAL
    assert pushplus._resolve_priority(
        "", "", "[qhyc] WARN", pushplus.PRIORITY_NORMAL
    ) == pushplus.PRIORITY_NORMAL


# ------------------------------------------------- 2) 非紧急：盘中入队不请求
def test_normal_in_session_deferred_no_request(clean):
    calls = []
    clean.setattr(pushplus, "_state_suppressed_now", lambda: True)
    clean.setattr(pushplus, "deferred_enqueue",
                  lambda title, content, source="": calls.append((title, source)) or True)

    def _boom(*a, **k):
        raise AssertionError("非紧急消息盘中不应发起 pushplus 请求")

    clean.setattr(pushplus, "send_pushplus", _boom)
    ok, via = pushplus.send_notify("[qhyc] WARN 告警汇总 1 项", "body",
                                   source="alert", category=pushplus.CAT_ALERT)
    assert ok is True
    assert via == "deferred:in-session"
    assert calls == [("[qhyc] WARN 告警汇总 1 项", "alert")]


def test_normal_budget_exhausted_deferred(clean):
    calls = []
    clean.setattr(pushplus, "_budget_used", lambda: pushplus.daily_request_limit())
    clean.setattr(pushplus, "deferred_enqueue",
                  lambda title, content, source="": calls.append(title) or True)
    clean.setattr(pushplus, "send_pushplus",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应请求")))
    ok, via = pushplus.send_notify("🌡 温度 10:00", "x", source="mkt_temp",
                                   category=pushplus.CAT_SIGNAL,
                                   priority=pushplus.PRIORITY_NORMAL)
    assert ok and via == "deferred:daily-budget" and calls


def test_normal_off_session_with_budget_sends(clean):
    sent = []
    clean.setattr(pushplus, "send_pushplus", lambda t, c, **k: sent.append(t) or True)
    ok, via = pushplus.send_notify("[qhyc] WARN 告警汇总 1 项", "x",
                                   source="alert", category=pushplus.CAT_ALERT)
    assert ok and via == "pushplus" and sent == ["[qhyc] WARN 告警汇总 1 项"]


def test_enqueue_failure_falls_back_to_send(clean):
    sent = []
    clean.setattr(pushplus, "_state_suppressed_now", lambda: True)
    clean.setattr(pushplus, "deferred_enqueue", lambda *a, **k: False)
    clean.setattr(pushplus, "send_pushplus", lambda t, c, **k: sent.append(t) or True)
    ok, via = pushplus.send_notify("WARN 项", "x", source="alert",
                                   category=pushplus.CAT_ALERT)
    assert ok and via == "pushplus" and sent == ["WARN 项"]


# --------------------------------------------- 3) 交易信号 / CRIT 始终实时
def test_trade_signal_sent_in_session(clean):
    sent = []
    clean.setattr(pushplus, "_state_suppressed_now", lambda: True)
    clean.setattr(pushplus, "send_pushplus", lambda t, c, **k: sent.append(t) or True)
    clean.setattr(pushplus, "deferred_enqueue",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("交易信号不得入队")))
    ok, via = pushplus.send_notify("融合策略 10:00 信号1", "x",
                                   source="five_min_s2", category=pushplus.CAT_SIGNAL)
    assert ok and via == "pushplus" and sent == ["融合策略 10:00 信号1"]


def test_crit_title_legacy_call_sent(clean):
    sent = []
    clean.setattr(pushplus, "_state_suppressed_now", lambda: True)
    clean.setattr(pushplus, "send_pushplus", lambda t, c, **k: sent.append(t) or True)
    ok, via = pushplus.send_notify("[qhyc] CRIT 备份失败", "x")
    assert ok and via == "pushplus" and sent


def test_critical_hard_cap_spools(clean, tmp_path):
    clean.setattr(pushplus, "_budget_used", lambda: pushplus.daily_request_limit())
    clean.setattr(pushplus, "SPOOL_DIR", tmp_path / "spool")
    clean.setattr(pushplus, "send_pushplus",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("超上限不得请求")))
    ok, via = pushplus.send_notify("融合策略 10:00 信号1", "x",
                                   source="five_min_s2", category=pushplus.CAT_SIGNAL)
    assert ok is False and via == "spool"
    assert list((tmp_path / "spool").glob("*.json"))


# --------------------------------------------- 4) 每次真实请求前计数
def test_budget_consume_before_each_http_attempt(clean):
    seq = []
    clean.setattr(pushplus, "_budget_consume", lambda: seq.append("count") or 1)
    clean.setattr(pushplus, "_post_json",
                  lambda url, payload, timeout=10: (seq.append("http") or (False, "502")))
    ok = pushplus.send_pushplus("t", "c", token="tok", retries=1)
    assert ok is False
    # 重试 1 次 = 2 次 HTTP 尝试 = 2 次计次，且每次计次都在 HTTP 之前
    assert seq == ["count", "http", "count", "http"]


# --------------------------------------------- 5) 收盘汇总
def _rows():
    return [
        {"id": 11, "source": "alert", "title": "[qhyc] WARN 告警汇总 2 项",
         "content": "line1\nline2"},
        {"id": 12, "source": "mkt_temp", "title": "🌡 温度 10:00", "content": "熄火 0.78%"},
    ]


def test_flush_merges_into_single_message(clean):
    sent, marked = [], []
    clean.setattr(pushplus, "_state_suppressed_now", lambda: False)
    clean.setattr(pushplus, "deferred_pending", lambda: _rows())
    clean.setattr(pushplus, "_flush_claim", lambda k: True)
    clean.setattr(pushplus, "deferred_mark_sent",
                  lambda ids, batch: marked.append((list(ids), batch)))
    clean.setattr(pushplus, "send_notify",
                  lambda t, c, fb="", **k: sent.append((t, c, k)) or (True, "pushplus"))
    rep = pushplus.flush_deferred_digest(now=datetime(2026, 12, 28, 15, 10, tzinfo=CST))
    assert rep["flushed"] is True and rep["items"] == 2
    assert len(sent) == 1, "多条积压必须合并为一条请求"
    title, content, kw = sent[0]
    assert title == "[qhyc] 收盘汇总 2 条"
    assert kw.get("priority") == pushplus.PRIORITY_CRITICAL
    assert "`alert`" in content and "`mkt_temp`" in content
    assert marked == [([11, 12], "2026-12-28:dayclose")]


def test_flush_no_pending_zero_request(clean):
    clean.setattr(pushplus, "_state_suppressed_now", lambda: False)
    clean.setattr(pushplus, "deferred_pending", lambda: [])
    clean.setattr(pushplus, "send_notify",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("无积压不得发")))
    rep = pushplus.flush_deferred_digest(now=datetime(2026, 12, 28, 15, 10, tzinfo=CST))
    assert rep["flushed"] is False and rep["reason"] == "empty"
    assert rep["items"] == 0


def test_flush_in_session_zero_request(clean):
    clean.setattr(pushplus, "_state_suppressed_now", lambda: True)
    clean.setattr(pushplus, "deferred_pending", lambda: _rows())
    clean.setattr(pushplus, "send_notify",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("交易时段不得汇总")))
    rep = pushplus.flush_deferred_digest()
    assert rep["flushed"] is False and rep["reason"] == "in-session"


def test_flush_window_claimed_once(clean):
    clean.setattr(pushplus, "_state_suppressed_now", lambda: False)
    clean.setattr(pushplus, "deferred_pending", lambda: _rows())
    clean.setattr(pushplus, "_flush_claim", lambda k: False)
    clean.setattr(pushplus, "send_notify",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("窗口已用不得重发")))
    rep = pushplus.flush_deferred_digest(now=datetime(2026, 12, 28, 15, 40, tzinfo=CST))
    assert rep["flushed"] is False and rep["reason"] == "already-flushed"


def test_flush_failure_releases_window(clean):
    released = []
    clean.setattr(pushplus, "_state_suppressed_now", lambda: False)
    clean.setattr(pushplus, "deferred_pending", lambda: _rows())
    clean.setattr(pushplus, "_flush_claim", lambda k: True)
    clean.setattr(pushplus, "_flush_release", lambda k: released.append(k))
    clean.setattr(pushplus, "deferred_mark_sent",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("失败不得标记已发")))
    clean.setattr(pushplus, "send_notify",
                  lambda *a, **k: (False, "none"))
    rep = pushplus.flush_deferred_digest(now=datetime(2026, 12, 28, 15, 10, tzinfo=CST))
    assert rep["flushed"] is False and released == ["2026-12-28:dayclose"]


def test_flush_window_key_day_and_night():
    assert pushplus._flush_window_key(
        datetime(2026, 12, 28, 15, 5, tzinfo=CST)) == "2026-12-28:dayclose"
    assert pushplus._flush_window_key(
        datetime(2026, 12, 28, 23, 30, tzinfo=CST)) == "2026-12-28:nightclose"
    assert pushplus._flush_window_key(
        datetime(2026, 12, 29, 6, 0, tzinfo=CST)) == "2026-12-28:nightclose"


# --------------------------------------------- 6) 兼容：state 抑制语义不变
def test_state_suppressed_semantics_unchanged(clean):
    clean.setattr(pushplus, "_state_suppressed_now", lambda: True)
    clean.setattr(pushplus, "send_pushplus",
                  lambda *a, **k: (_ for _ in ()).throw(AssertionError("state 不应发送")))
    ok, via = pushplus.send_notify("小时简报", "x", source="v5x_brief",
                                   category=pushplus.CAT_STATE)
    assert ok is True and via == "suppressed:state-in-session"


def test_legacy_bare_call_untouched(clean):
    """无 source/category/priority、标题也不带标记的裸调用保持旧语义（不读预算库）。"""
    clean.setattr(pushplus, "_budget_used",
                  lambda: (_ for _ in ()).throw(AssertionError("裸调用不应读预算")))
    clean.setattr(pushplus, "send_pushplus", lambda t, c, **k: True)
    ok, via = pushplus.send_notify("T", "C")
    assert ok and via == "pushplus"


# --------------------------------------------- 7) 静态接线
def test_static_wiring():
    src = (ROOT / "app" / "notify" / "pushplus.py").read_text(encoding="utf-8")
    assert "ops.push_request_budget" in src
    assert "ops.push_deferred" in src
    assert src.index("_budget_consume()") < src.index("ok, body = _post_json(_ENDPOINT, payload)")

    ro = (ROOT / "app" / "jobs" / "risk_ops.py").read_text(encoding="utf-8")
    assert "flush_deferred_digest" in ro, "收盘汇总必须在既有巡检作业里触发（不新增常驻任务）"

    mt = (ROOT / "scripts" / "ops" / "mkt_temp_signal.py").read_text(encoding="utf-8")
    assert 'priority="normal"' in mt, "温度计属观察/状态类，必须显式非紧急"

    mig = (ROOT / "migrations" / "148_push_budget_deferred_digest.sql").read_text(
        encoding="utf-8")
    assert "ops.push_request_budget" in mig and "ops.push_deferred" in mig
    assert "ux_push_deferred_pending_fp" in mig

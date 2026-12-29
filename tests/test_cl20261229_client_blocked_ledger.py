# -*- coding: utf-8 -*-
"""CL-20261229-06：客户端限流拦截与真实投递失败分账（A）+ ops_monitor 走统一通道（B）。

背景（12-29 00:40 / 01:40 两次误报实证）：
  · 12-28 22:02 客户端请求预算用满 150 后，22:32–23:52 每 10 分钟重放 17 条全部
    被预算硬上限拦截（0 次 HTTP），却按 channel='spool', ok=false 记账 153 条；
  · ops_monitor（宿主 crontab 每 10 分钟）SQL 只按 ok IS NOT TRUE 计数，00:40 把
    136 条预算拦截 + 19 条真实 999 失败合成「近 2h 155 条推送发送失败」直推微信，
    01:40 冷却到期又推一条「53 条」；
  · ops_monitor.push() 自己 urllib 直连 pushplus，绕过预算/状态机/台账（这条
    「额度耗尽」告警本身就没进 ledger、没扣预算）。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from app.notify import pushplus as pp
from scripts.ops.guards.aggregate import guard_source

_REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "ops_monitor_ab_under_test",
    _REPO / "scripts" / "ops" / "ops_monitor.py",
)
ops_monitor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ops_monitor)


@pytest.fixture()
def ledger_spy(monkeypatch, tmp_path):
    rows: list[tuple] = []
    monkeypatch.setattr(pp, "SPOOL_DIR", tmp_path / "spool")
    monkeypatch.setattr(pp, "_ledger",
                        lambda s, ch, ok, t: rows.append((s, ch, ok, t)))
    # 隔离真实门控/预算/HTTP（各用例按需覆盖）
    monkeypatch.setattr(pp, "_channel_try_reserve", lambda: (True, ""))
    monkeypatch.setattr(pp, "_channel_record_result", lambda *a, **k: None)
    monkeypatch.setattr(pp, "_budget_consume", lambda: 1)
    monkeypatch.setattr(pp, "_budget_used", lambda: 10)
    monkeypatch.setattr(pp, "daily_request_limit", lambda: 150)
    monkeypatch.setattr(pp.time, "sleep", lambda *_: None)
    return rows


def test_critical_hard_cap_records_client_blocked(ledger_spy, monkeypatch):
    monkeypatch.setattr(pp, "_budget_used", lambda: pp.daily_request_limit())

    def _no_http(*a, **k):  # pragma: no cover - 被调用即失败
        raise AssertionError("预算硬上限下绝不应发起 HTTP")

    monkeypatch.setattr(pp, "_post_json", _no_http)
    ok, via = pp.send_notify("[qhyc] CRIT 测试预算拦截", "正文", source="alert",
                             category="alert", priority="critical")
    assert (ok, via) == (False, "spool")
    assert ledger_spy == [("alert", pp.CHANNEL_CLIENT_BLOCKED, False,
                           "[qhyc] CRIT 测试预算拦截")]
    assert len(pp.spool_pending()) == 1  # 消息仍保留待重放，未丢


def test_channel_gate_denied_records_client_blocked(ledger_spy, monkeypatch):
    # 不走 send_notify 的硬上限预检（预算未超），走到 send_pushplus 内的门控拦截
    monkeypatch.setattr(pp, "_channel_try_reserve", lambda: (False, "paused"))

    def _no_http(*a, **k):  # pragma: no cover
        raise AssertionError("通道门控拒绝后绝不应发起 HTTP")

    monkeypatch.setattr(pp, "_post_json", _no_http)
    ok, via = pp.send_notify("门控拦截测试", "正文", source="ops_monitor",
                             category="alert", priority="critical")
    assert (ok, via) == (False, "spool")
    assert ledger_spy[0][1] == pp.CHANNEL_CLIENT_BLOCKED
    assert ledger_spy[0][2] is False


def test_platform_999_still_records_real_failure(ledger_spy, monkeypatch):
    monkeypatch.setattr(
        pp, "_send_pushplus_once",
        lambda *a, **k: (False, "999", "服务端验证错误", False))
    ok, via = pp.send_notify("真实999失败", "正文", source="alert",
                             category="alert", priority="critical")
    assert (ok, via) == (False, "spool")
    assert ledger_spy == [("alert", "spool", False, "真实999失败")]


def test_client_blocked_spool_write_failure_still_none(ledger_spy, monkeypatch):
    """预算拦截但落盘失败 → channel='none'，绝不能借 client_blocked 豁免丢失检查。"""
    monkeypatch.setattr(pp, "_budget_used", lambda: pp.daily_request_limit())
    monkeypatch.setattr(pp, "spool_write", lambda *a, **k: None)
    ok, via = pp.send_notify("落盘也失败", "正文", source="alert",
                             category="alert", priority="critical")
    assert (ok, via) == (False, "none")
    assert ledger_spy == [("alert", "none", False, "落盘也失败")]


# ---------------------------------------------------------------------------
# B：ops_monitor 走统一 send_notify + SQL 排除客户端拦截
# ---------------------------------------------------------------------------

def test_ops_monitor_sql_excludes_client_blocked():
    src = (_REPO / "scripts" / "ops" / "ops_monitor.py").read_text(encoding="utf-8")
    assert "AND channel NOT IN ('client_blocked', 'suppressed')" in src


class _FakeResp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b'{"code":200,"msg":"ok"}'


def test_push_primary_uses_send_notify_no_direct_bypass(monkeypatch):
    calls: list = []
    monkeypatch.setattr(ops_monitor, "_push_via_api",
                        lambda t, c: (calls.append((t, c)) or (True, True, "pushplus")))

    def _urlopen_boom(*a, **k):  # pragma: no cover
        raise AssertionError("容器可达且 send_notify 成功时不允许 urllib 直连")

    monkeypatch.setattr(ops_monitor.urllib.request, "urlopen", _urlopen_boom)
    assert ops_monitor.push("t", "c", token="tok") is True
    assert calls == [("t", "c")]


def test_push_spooled_result_never_replayed_via_bypass(monkeypatch):
    """send_notify 已把消息入 spool（被限流）→ 绝不回退直连重发（防绕过治理）。"""
    monkeypatch.setattr(ops_monitor, "_push_via_api",
                        lambda t, c: (True, False, "spool"))

    def _urlopen_boom(*a, **k):  # pragma: no cover
        raise AssertionError("被通道治理拦下的消息不得回退直连强发")

    monkeypatch.setattr(ops_monitor.urllib.request, "urlopen", _urlopen_boom)
    assert ops_monitor.push("t", "c", token="tok") is False


def test_push_falls_back_to_direct_only_when_container_down(monkeypatch):
    monkeypatch.setattr(ops_monitor, "_push_via_api",
                        lambda t, c: (False, False, "rc=1 container stopped"))
    opened: list = []
    monkeypatch.setattr(ops_monitor.urllib.request, "urlopen",
                        lambda req, timeout=0: (opened.append(req) or _FakeResp()))
    assert ops_monitor.push("容器挂了保底告警", "正文", token="tok") is True
    assert len(opened) == 1


def test_push_via_api_invokes_docker_stdin_and_parses(monkeypatch):
    seen: dict = {}

    class _P:
        returncode = 0
        stdout = 'noise\nRESULT:{"ok": true, "via": "pushplus"}\n'
        stderr = ""

    def _run(cmd, **kw):
        seen["cmd"] = cmd
        seen["input"] = kw.get("input")
        return _P()

    monkeypatch.setattr(ops_monitor.subprocess, "run", _run)
    executed, ok, via = ops_monitor._push_via_api("标题\"带引号", "正文\n换行")
    assert (executed, ok, via) == (True, True, "pushplus")
    assert "exec" in seen["cmd"] and "-i" in seen["cmd"]
    payload = json.loads(seen["input"])
    assert payload == {"title": "标题\"带引号", "content": "正文\n换行"}

    class _P1:
        returncode = 1
        stdout = ""
        stderr = "No such container"

    monkeypatch.setattr(ops_monitor.subprocess, "run", lambda *a, **k: _P1())
    executed, ok, _ = ops_monitor._push_via_api("t", "c")
    assert (executed, ok) == (False, False)


def test_guard_excludes_client_blocked_from_delivery_failure():
    src = guard_source()
    assert "WHERE channel NOT IN ('suppressed', 'client_blocked')" in src
    assert "AND channel <> 'client_blocked'" in src


def _run_guard_with(monkeypatch, summary_row, last_rows):
    from scripts.ops.guards.ops_alert import _c_push_delivery_healthy

    class _Ctx:
        def rows(self, sql):
            if "FILTER (WHERE sent_at" in sql:
                return [summary_row]
            if "SELECT ok FROM ops.push_send_ledger" in sql:
                return last_rows
            return []

        def scalar(self, sql):
            return 0

    monkeypatch.setattr(pp, "spool_stats",
                        lambda: {"pending": 0, "oldest_hours": 0, "dead": 0})
    return _c_push_delivery_healthy(_Ctx())


def test_guard_ignores_client_blocked_volume_but_shows_observed(monkeypatch):
    # f2=0（12 条 client_blocked 已被 SQL 排除在分子外），观测展示 12
    ok, _, obs, err = _run_guard_with(
        monkeypatch, (0, 0, 10, 0, 12), [(True,)] * 3)
    assert ok is True and err == "" and "2h客户端拦截=12" in obs


def test_guard_still_fails_on_real_failures_and_streak(monkeypatch):
    # 真实 2h 失败 8 条 > 5 → FAIL
    ok, _, _, err = _run_guard_with(
        monkeypatch, (8, 8, 20, 0, 0), [(True,)] * 3)
    assert ok is False and "失败 8 条" in err
    # 客户端拦截与真失败之间不再混算连败；真实连败 3 条 → 仍 FAIL
    ok2, _, _, err2 = _run_guard_with(
        monkeypatch, (0, 0, 20, 0, 12),
        [(False,), (False,), (False,)])
    assert ok2 is False and "连续 3 条" in err2

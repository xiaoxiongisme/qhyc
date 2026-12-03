"""盘前门下单拦截契约测试（CL-20261203-05）。

锁定 ``execution._preopen_gate_block`` 的语义：
  1. 开关默认关闭 → 永不拦（保持向后兼容，可回滚）；
  2. 只拦 OPEN，平仓/减仓（CLOSE*）永远放行（「只减不增」）；
  3. 开关打开后：RED/UNKNOWN/YELLOW 拒绝开新仓，GREEN 放行；
  4. 读不到 verdict / 读取异常 → fail-closed 拒绝开新仓（不静默放行）。
"""
from __future__ import annotations

from app.api.routers import execution as ex
from app.core import feature_switch, db
from app.risk import preopen_gate as pg


class _FakeSessionCtx:
    def __init__(self, verdict):
        self.verdict = verdict

    def __enter__(self):
        return object()

    def __exit__(self, *a):
        return False


def _patch(monkeypatch, *, enabled, verdict):
    monkeypatch.setattr(feature_switch, "is_enabled", lambda key, default=False: enabled)
    monkeypatch.setattr(db, "session_scope", lambda: _FakeSessionCtx(verdict))
    monkeypatch.setattr(pg, "read_today_verdict", lambda s, account: verdict)


def test_disabled_never_blocks(monkeypatch):
    """开关关闭（默认）→ 即使 verdict 是 RED 也不拦。"""
    _patch(monkeypatch, enabled=False, verdict="RED")
    assert ex._preopen_gate_block("acct", "OPEN") is None


def test_close_never_blocked(monkeypatch):
    """平仓/减仓永远放行，即使开关打开且 verdict=RED。"""
    _patch(monkeypatch, enabled=True, verdict="RED")
    for action in ("CLOSE", "CLOSE_TODAY", "CLOSE_YEST"):
        assert ex._preopen_gate_block("acct", action) is None


def test_red_blocks_open(monkeypatch):
    _patch(monkeypatch, enabled=True, verdict="RED")
    r = ex._preopen_gate_block("acct", "OPEN")
    assert r["state"] == "PREOPEN_GATE_BLOCKED"
    assert "RED" in r["reason"]


def test_unknown_blocks_open(monkeypatch):
    _patch(monkeypatch, enabled=True, verdict="UNKNOWN")
    assert ex._preopen_gate_block("acct", "OPEN")["verdict"] == "UNKNOWN"


def test_yellow_blocks_open(monkeypatch):
    """YELLOW = 只减不增，开新仓也要拦。"""
    _patch(monkeypatch, enabled=True, verdict="YELLOW")
    assert ex._preopen_gate_block("acct", "OPEN")["state"] == "PREOPEN_GATE_BLOCKED"


def test_green_allows_open(monkeypatch):
    _patch(monkeypatch, enabled=True, verdict="GREEN")
    assert ex._preopen_gate_block("acct", "OPEN") is None


def test_no_verdict_fails_closed(monkeypatch):
    """盘前门作业没跑 → verdict=None → 拒绝开新仓（fail-closed）。"""
    _patch(monkeypatch, enabled=True, verdict=None)
    r = ex._preopen_gate_block("acct", "OPEN")
    assert r["state"] == "PREOPEN_GATE_BLOCKED"
    assert "尚未产出" in r["reason"]


def test_read_error_fails_closed(monkeypatch):
    """读 verdict 抛异常 → 拒绝开新仓（fail-closed），不把下单打崩。"""
    monkeypatch.setattr(feature_switch, "is_enabled", lambda key, default=False: True)

    def _boom():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(db, "session_scope", _boom)
    r = ex._preopen_gate_block("acct", "OPEN")
    assert r["state"] == "PREOPEN_GATE_BLOCKED"
    assert "读取失败" in r["reason"]

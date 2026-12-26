# -*- coding: utf-8 -*-
"""CL-20261226-20：digest 反乒乓消抖单测（纯内存模拟，不连 DB、不发推送）。"""
from __future__ import annotations

from app.ops import alerting as a


class _MemDedup:
    def __init__(self, last_fp: str | None):
        self.last_fp = last_fp
        self.pending: str | None = None

    def get_last(self):
        from datetime import datetime
        return self.last_fp, (datetime.now(a.CST) if self.last_fp else None)

    def confirm(self, fp: str):
        if self.pending == fp:
            self.pending = None
            return True, True
        self.pending = fp
        return True, False

    def clear(self):
        self.pending = None


def _patch(monkeypatch, last_fp: str | None):
    m = _MemDedup(last_fp)
    monkeypatch.setattr(a, "_digest_last_state", m.get_last)
    monkeypatch.setattr(a, "_digest_pending_confirm", m.confirm)
    monkeypatch.setattr(a, "_digest_pending_clear", m.clear)
    return m


def test_warn_flap_one_round_is_not_pushed(monkeypatch):
    """A→B(1轮)→A：B 只出现一轮，绝不推送；回到 A 也无需再推 → 零刷屏。"""
    m2 = _patch(monkeypatch, "A_fp")
    cfg = a.AlertConfig()
    b_warn = [{"key": "tmp_warn", "level": "WARN"}]
    a_warn = [{"key": "fixed_warn", "level": "WARN"}]
    seq2 = iter(["B_fp", "A_fp", "A_fp"])
    monkeypatch.setattr(a, "_digest_fingerprint", lambda f: next(seq2))
    r1 = a._should_send_digest(b_warn, cfg)  # B 第 1 轮 → 不推
    r2 = a._should_send_digest(a_warn, cfg)  # 回到 A_fp == last_fp → 不推
    r3 = a._should_send_digest(a_warn, cfg)  # A 持续 → 不推
    assert (r1[0], r2[0], r3[0]) == (False, False, False)
    assert m2.pending is None  # 残留 pending 已清理


def test_warn_persistent_two_rounds_pushed_once(monkeypatch):
    m = _patch(monkeypatch, "A_fp")
    cfg = a.AlertConfig()
    monkeypatch.setattr(a, "_digest_fingerprint", lambda f: "B_fp")
    r1 = a._should_send_digest([{"key": "w", "level": "WARN"}], cfg)
    r2 = a._should_send_digest([{"key": "w", "level": "WARN"}], cfg)
    assert r1[0] is False and r2[0] is True
    # 推送后调用方 _dedup_write 把 last_fp 更新为 B_fp，第 3 轮同状态不再推
    m.last_fp = "B_fp"
    r3 = a._should_send_digest([{"key": "w", "level": "WARN"}], cfg)
    assert r3[0] is False


def test_new_crit_is_never_delayed_by_flap_guard(monkeypatch):
    _patch(monkeypatch, "A_fp")
    cfg = a.AlertConfig()
    monkeypatch.setattr(a, "_digest_fingerprint", lambda f: "C_fp_crit")
    s = a._should_send_digest([{"key": "crit_x", "level": "CRIT"}], cfg)
    assert s[0] is True and "CRIT" in s[2]

# -*- coding: utf-8 -*-
"""CL-20261229-04：告警紧急级分层 + 过期积压告警折叠 + 重放保留交易信号优先级。

00:02 现场：12-29 00:00 额度重置后用户连收 10 条告警（00:02 五条 + 00:12 五条），
全部是 20:10–23:52 通道受限期间积压的告警快照被逐条实时补发，其中 7 条是同标题
CRIT 告警汇总。根因三层：
  1) 所有带 CRIT 字样的告警（含运维 jobfail 自指告警）都即时推送，无「紧急」分层；
  2) spool 重放不看过期时间，数小时前的告警仍按实时 CRIT 逐条补发；
  3) 重放把 source 改写成 spool_replay:<orig> 且不落盘 category/priority，交易信号
     （如 s2_manual_plan）被误判为 normal 进收盘汇总。
本测试用实验组逐条钉死修复后的行为，并保留反向证伪（非紧急作业不得 CRIT、
过期告警不得逐条发、交易信号不得被降级）。
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.notify import pushplus
from app.ops import alerting

ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))


# ------------------------------------------------------ A. 优先级判定/重放透传
@pytest.mark.parametrize("category,source,title,expect", [
    ("", "spool_replay:s2_manual_plan", "S2人工盘前计划 12-28｜候选27",
     pushplus.PRIORITY_CRITICAL),
    ("", "spool_replay:five_min_s2", "5m S2 盘前清单 12-28", pushplus.PRIORITY_CRITICAL),
    ("", "spool_replay:v5x_live", "V5X 信号", pushplus.PRIORITY_CRITICAL),
    (pushplus.CAT_SIGNAL, "spool_replay", "signal", pushplus.PRIORITY_CRITICAL),
    ("", "spool_replay:mkt_temp", "🌡 温度 12-28 22:00", pushplus.PRIORITY_NORMAL),
    (pushplus.CAT_SIGNAL, "spool_replay:mkt_temp", "🌡 温度", pushplus.PRIORITY_NORMAL),
    ("", "spool_replay:alert", "[qhyc] CRIT 告警汇总 3 项", pushplus.PRIORITY_CRITICAL),
])
def test_resolve_priority_strips_replay_prefix(category, source, title, expect):
    assert pushplus._resolve_priority(category, source, title, "") == expect


def test_spool_write_persists_category_and_priority(tmp_path, monkeypatch):
    monkeypatch.setattr(pushplus, "SPOOL_DIR", tmp_path / "spool")
    p = pushplus.spool_write("V5X 信号", "body", source="",
                             category=pushplus.CAT_SIGNAL,
                             priority=pushplus.PRIORITY_CRITICAL)
    rec = json.loads(p.read_text(encoding="utf-8"))
    assert rec["category"] == pushplus.CAT_SIGNAL
    assert rec["priority"] == pushplus.PRIORITY_CRITICAL
    # 同指纹再次落盘时补齐（兼容升级前缺少字段的旧文件）
    p.write_text(json.dumps({"title": "V5X 信号", "content": "body",
                             "source": "", "attempts": 0}), encoding="utf-8")
    p2 = pushplus.spool_write("V5X 信号", "body", source="", category="signal",
                              priority="critical")
    rec2 = json.loads(p2.read_text(encoding="utf-8"))
    assert rec2["category"] == "signal" and rec2["priority"] == "critical"
    assert rec2["attempts"] == 1


def test_send_notify_spool_records_resolved_priority(tmp_path, monkeypatch):
    monkeypatch.setattr(pushplus, "SPOOL_DIR", tmp_path / "spool")
    monkeypatch.setattr(pushplus, "_policy_applies",
                        lambda *a, **k: True)
    monkeypatch.setattr(pushplus, "_resolve_priority",
                        lambda *a, **k: pushplus.PRIORITY_CRITICAL)
    monkeypatch.setattr(pushplus, "_budget_used", lambda: 0)
    monkeypatch.setattr(pushplus, "_state_suppressed_now", lambda: False)
    monkeypatch.setattr(pushplus, "send_pushplus", lambda *a, **k: False)
    monkeypatch.setattr(pushplus, "_ledger", lambda *a, **k: None)
    ok, via = pushplus.send_notify("x", "y", source="s", category="signal")
    assert ok is False and via == "spool"
    files = list((tmp_path / "spool").glob("*.json"))
    assert len(files) == 1
    rec = json.loads(files[0].read_text(encoding="utf-8"))
    assert rec["priority"] == "critical" and rec["category"] == "signal"


# ------------------------------------------------------ B. 紧急级分层（作业）
def test_is_urgent_job_only_trading_path():
    assert alerting.is_urgent_job("five_min_s2_scan") is True
    assert alerting.is_urgent_job("five_min_exit_scan") is True
    assert alerting.is_urgent_job("s2_manual_plan") is True
    assert alerting.is_urgent_job("minute_and_bars") is True
    for ops_job in ("push_spool_replay", "warehouse_receipt", "ops_alert_check",
                    "ops_backup_daily", "cron_manual_tunnel_url_sync"):
        assert alerting.is_urgent_job(ops_job) is False


def test_jobfail_level_only_urgent_jobs_raise_crit():
    # 17 次 push_spool_replay 失败 → WARN（旧版 CRIT 是 00:02/00:12 刷屏的直接来源）
    ops_rows = [("push_spool_replay", "failed", 17)]
    assert alerting._jobfail_level(ops_rows, 5) == "WARN"
    # 交易链路作业累计 ≥5 → CRIT
    assert alerting._jobfail_level([("five_min_s2_scan", "failed", 5)], 5) == "CRIT"
    # 非交易作业再多也不 CRIT；交易作业不足阈值仍是 WARN
    mixed = [("push_spool_replay", "failed", 60),
             ("five_min_exit_scan", "failed", 4)]
    assert alerting._jobfail_level(mixed, 5) == "WARN"
    mixed2 = [("push_spool_replay", "failed", 60),
              ("five_min_exit_scan", "failed", 5)]
    assert alerting._jobfail_level(mixed2, 5) == "CRIT"


def test_scheduler_listener_downgrades_non_trading_jobs(monkeypatch):
    captured = []
    monkeypatch.setattr(alerting, "send_alert",
                        lambda title, content, cfg=None, key="": captured.append(
                            (title, key)) or (True, "pushplus"))
    callbacks = []

    class _Sched:
        def add_listener(self, fn, mask):
            callbacks.append(fn)

    assert alerting.install_scheduler_listener(_Sched(), alerting.AlertConfig()) is True
    assert len(callbacks) == 2

    class _Ev:
        def __init__(self, job_id):
            self.job_id = job_id
            self.traceback = ""
            self.exception = RuntimeError("boom")
            self.scheduled_run_time = "2026-12-29 00:00:00"

    on_error, on_missed = callbacks
    on_error(_Ev("warehouse_receipt"))
    on_error(_Ev("five_min_s2_scan"))
    on_missed(_Ev("push_spool_replay"))
    on_missed(_Ev("five_min_exit_scan"))
    titles = [t for t, _ in captured]
    assert titles == [
        "[qhyc] WARN 调度作业失败: warehouse_receipt",
        "[qhyc] CRIT 调度作业失败: five_min_s2_scan",
        "[qhyc] WARN 调度作业错过执行: push_spool_replay",
        "[qhyc] CRIT 调度作业错过执行: five_min_exit_scan",
    ]
    # WARN 标题不含 CRIT → _resolve_priority 判 normal → 交易时段进收盘汇总
    assert pushplus._resolve_priority(
        pushplus.CAT_ALERT, "alert",
        "[qhyc] WARN 调度作业失败: warehouse_receipt", "") == pushplus.PRIORITY_NORMAL


# ------------------------------------------------------ C. 过期告警折叠重放
def _load_replay_module():
    path = ROOT / "scripts" / "ops" / "push_spool_replay.py"
    spec = importlib.util.spec_from_file_location("_replay_cl20261229_04", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_rec(spool: Path, title: str, content: str, *, source: str = "alert",
               first_seen: str | None = None, category: str = "",
               priority: str = "") -> Path:
    spool.mkdir(parents=True, exist_ok=True)
    p = spool / f"{pushplus._spool_id(title, content)}.json"
    fs = first_seen or datetime.now(CST).isoformat()
    p.write_text(json.dumps({"title": title, "content": content, "source": source,
                             "category": category, "priority": priority,
                             "first_seen": fs, "last_seen": fs,
                             "attempts": 0}, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.fixture()
def replay_env(tmp_path, monkeypatch):
    spool = tmp_path / "push_spool"
    spool.mkdir()
    monkeypatch.setattr(pushplus, "SPOOL_DIR", spool)
    monkeypatch.setattr(pushplus, "SPOOL_MAX_AGE_HOURS", 72.0)
    state = {"sends": []}

    def _notify(title, content, fallback="", source="", **kw):
        state["sends"].append({"title": title, "source": source, **kw})
        return (True, "pushplus")

    monkeypatch.setattr(pushplus, "channel_status",
                        lambda: {"paused": False, "reason": ""})
    monkeypatch.setattr(pushplus, "send_notify", _notify)
    return spool, state


def test_stale_alert_backlog_folds_into_single_message(replay_env):
    """00:02/00:12 场景复现：3 份不同标题的过期告警必须只补发 1 条。"""
    spool, state = replay_env
    old = (datetime.now(CST) - timedelta(hours=2, minutes=30)).isoformat()
    _write_rec(spool, "[qhyc] CRIT 告警汇总 3 项", "digest body", first_seen=old)
    _write_rec(spool, "[qhyc] CRIT 调度作业失败: push_spool_replay", "r",
               first_seen=old)
    _write_rec(spool, "[qhyc] CRIT 调度作业失败: warehouse_receipt", "w",
               first_seen=old)
    mod = _load_replay_module()
    stat = mod.replay()
    assert stat["folded"] == 3 and stat["sent"] == 1 and stat["failed"] == 0
    assert len(state["sends"]) == 1
    msg = state["sends"][0]
    assert msg["title"] == "[qhyc] 历史告警补发 3 条（通道已恢复）"
    assert msg["source"] == "spool_replay:alert_digest"
    assert msg["priority"] == pushplus.PRIORITY_CRITICAL
    assert "00:02" not in msg["title"]
    folded = list((spool / "dead" / "folded").glob("*.json"))
    assert len(folded) == 3                      # 原文件留证而非删除
    assert not list(spool.glob("*.json"))        # 待发目录清空


def test_fresh_alert_still_sent_individually(replay_env):
    spool, state = replay_env
    recent = (datetime.now(CST) - timedelta(minutes=2)).isoformat()
    _write_rec(spool, "[qhyc] CRIT 告警汇总 1 项", "fresh", first_seen=recent)
    mod = _load_replay_module()
    stat = mod.replay()
    assert stat["folded"] == 0 and stat["sent"] == 1
    assert [s["title"] for s in state["sends"]] == ["[qhyc] CRIT 告警汇总 1 项"]


def test_replay_preserves_trade_signal_priority_via_category(replay_env):
    """v5x live 等 source 为空、靠 category=CAT_SIGNAL 判紧急的信号不得降级。"""
    spool, state = replay_env
    recent = (datetime.now(CST) - timedelta(minutes=2)).isoformat()
    _write_rec(spool, "V5X 融合信号 10:00", "body", source="",
               first_seen=recent, category=pushplus.CAT_SIGNAL,
               priority=pushplus.PRIORITY_CRITICAL)
    mod = _load_replay_module()
    mod.replay()
    msg = state["sends"][0]
    assert msg["title"] == "V5X 融合信号 10:00"
    assert msg["category"] == pushplus.CAT_SIGNAL
    assert msg["priority"] == pushplus.PRIORITY_CRITICAL
    assert msg["source"] == "spool_replay"


def test_alert_age_uses_first_seen_not_mtime(replay_env, monkeypatch):
    """重放失败重写文件会刷新 mtime；年龄必须按 first_seen 才不会伪装成新鲜。"""
    spool, state = replay_env
    old = (datetime.now(CST) - timedelta(hours=3)).isoformat()
    p = _write_rec(spool, "[qhyc] CRIT 告警汇总 3 项", "stale", first_seen=old)
    mod = _load_replay_module()
    # mtime 是刚刚（甚至未来），first_seen 是 3 小时前 → 必须判过期
    assert mod._message_age_minutes({"first_seen": old}, p) > 170
    # 旧文件无 first_seen 才回退 mtime
    assert mod._message_age_minutes({}, p) < 1


# ------------------------------------------------------ D. 收盘汇总快照去重
def test_render_deferred_digest_coalesces_snapshot_sources():
    rows = [
        {"id": 1, "source": "mkt_temp", "title": "🌡 温度 21:10", "content": "a"},
        {"id": 2, "source": "mkt_temp", "title": "🌡 温度 21:15", "content": "b"},
        {"id": 3, "source": "mkt_temp", "title": "🌡 温度 21:20", "content": "c"},
        {"id": 4, "source": "alert", "title": "[qhyc] WARN 告警汇总 1 项",
         "content": "warn"},
    ]
    title, content, ids = pushplus._render_deferred_digest(rows)
    assert title == "[qhyc] 收盘汇总 4 条"
    assert ids == [1, 2, 3, 4]
    # 30 条温度快照只展示最新一条 + 总数
    assert content.count("🌡 温度") == 1
    assert "🌡 温度 21:20" in content and "🌡 温度 21:10" not in content
    assert "同源共 3 条快照" in content
    assert "[qhyc] WARN 告警汇总 1 项" in content

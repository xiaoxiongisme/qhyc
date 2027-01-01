# -*- coding: utf-8 -*-
"""CL-20261229-02/03：pushplus 通道状态机 + spool 重放治理 + 域名守护告警限频。

事故链（12-28/29 一手证据）：
  1) 12-28 14:00–18:20 回执域名不可达，manual_tunnel_url_sync.sh 每分钟失败并
     直调 send_pushplus 告警 ≈261 次/4.3h → 击穿 pushplus 账号 200 次/日额度；
  2) 20:10 起全部推送 code=900 → 告警落 spool；
  3) push_spool_replay 每 10 分钟逐条重放全部积压（每条最多 2 次请求）+ exit 1
     → 调度流水记 failed → CRIT「调度作业失败」→ 再落 spool 的正反馈（17 次 jobfail）；
  4) 00:02 额度重置后 3 秒内连发 17 条 → 第 6 条起 code=999（平台每分钟 5 次）。

本测试钉住的契约：
  A. 返回码分类：900 暂停到次日 00:00:30；999 频率/相同内容暂停 60s；瞬态连续
     失败 ≥2 次才熔断并指数退避；成功清零。
  B. 门控：暂停中 / 60s 滑窗已满 / 达每日上限 → 0 请求（不调用 _post_json）。
  C. 平台业务错误不重试；瞬态错误才重试。
  D. spool 重放：通道暂停中 0 请求；同标题 alert 快照折叠归档；失败即 fail-fast；
     main() 恒返回 0（通道状态不伪装成 cron 作业失败）。
  E. 域名守护脚本：改走 send_notify + 冷却状态文件（不再逐分钟直调推送）。
  F. 告警摘要落 spool/deferred 也写指纹（不每轮生成新快照）；通道暂停 finding。
"""

from __future__ import annotations

import importlib.util
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.notify import pushplus

ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))


# ------------------------------------------------------- A. 返回码分类（纯函数）
def test_pause_plan_900_until_next_cst_midnight():
    now = datetime(2026, 12, 28, 20, 10, 0, tzinfo=CST)
    secs, reason = pushplus._pause_plan("900", "请求次数过多", 0, now=now)
    assert reason.startswith("code=900")
    nxt = now + timedelta(seconds=secs)
    assert (nxt.date().isoformat(), nxt.hour, nxt.minute, nxt.second) == (
        "2026-12-29", 0, 0, 30)


def test_pause_plan_999_rate_vs_other():
    s_rate, r_rate = pushplus._pause_plan("999", "服务端验证错误|推送频率过快", 0)
    assert s_rate == 60 and "限频" in r_rate
    s_dup, _ = pushplus._pause_plan("999", "服务端验证错误|请勿频繁推送相同内容", 0)
    assert s_dup == 60
    s_other, _ = pushplus._pause_plan("999", "服务端验证错误|", 0)
    assert s_other == 600


def test_pause_plan_token_errors_pause_6h():
    for code in ("903", "905"):
        secs, reason = pushplus._pause_plan(code, "", 0)
        assert secs == 6 * 3600 and code in reason


def test_pause_plan_transient_backoff_only_after_second_failure():
    assert pushplus._pause_plan("net", "timeout", 0)[0] == 0
    assert pushplus._pause_plan("net", "timeout", 1)[0] == 60
    assert pushplus._pause_plan("net", "timeout", 2)[0] == 120
    assert pushplus._pause_plan("net", "timeout", 20)[0] == 1800  # 上限


# --------------------------------------------------- B/C. 发送路径与门控/重试
@pytest.fixture()
def iso(monkeypatch):
    """隔离所有外部副作用（DB 门控/账本/预算/真实 HTTP）。"""
    state = {"reserve": (True, ""), "records": []}
    monkeypatch.setattr(pushplus, "_budget_used", lambda: 0)
    monkeypatch.setattr(pushplus, "_budget_consume", lambda: 1)
    monkeypatch.setattr(pushplus, "_channel_try_reserve",
                        lambda limit=None: state["reserve"])
    monkeypatch.setattr(pushplus, "_channel_record_result",
                        lambda ok, code="", detail="": state["records"].append(
                            (ok, code)))
    return state


def test_send_pushplus_900_recorded_no_retry(iso, monkeypatch):
    calls = []

    def _post(url, payload, timeout=10):
        calls.append(payload["title"])
        return True, json.dumps({"code": 900, "msg": "用户账号使用受限",
                                 "data": "请求次数过多"}, ensure_ascii=False)

    monkeypatch.setattr(pushplus, "_post_json", _post)
    monkeypatch.setattr(pushplus.time, "sleep", lambda s: None)
    ok = pushplus.send_pushplus("标题", "正文", token="tok", retries=1)
    assert ok is False
    assert len(calls) == 1           # 平台业务错误不重试
    assert iso["records"] == [(False, "900")]


def test_send_pushplus_gate_denied_zero_http(iso, monkeypatch):
    iso["reserve"] = (False, "，通道暂停中（code=900）")
    called = []
    monkeypatch.setattr(pushplus, "_post_json",
                        lambda *a, **k: called.append(1) or (True, '{"code":200}'))
    ok = pushplus.send_pushplus("标题", "正文", token="tok", retries=1)
    assert ok is False and called == []


def test_send_pushplus_daily_cap_zero_http(iso, monkeypatch):
    monkeypatch.setattr(pushplus, "_budget_used",
                        lambda: pushplus.daily_request_limit())
    called = []
    monkeypatch.setattr(pushplus, "_post_json",
                        lambda *a, **k: called.append(1) or (True, '{"code":200}'))
    ok = pushplus.send_pushplus("标题", "正文", token="tok", retries=1)
    assert ok is False and called == []


def test_send_pushplus_transient_retries_once(iso, monkeypatch):
    calls = []
    monkeypatch.setattr(pushplus, "_post_json",
                        lambda *a, **k: calls.append(1) or (False, "timeout"))
    monkeypatch.setattr(pushplus.time, "sleep", lambda s: None)
    ok = pushplus.send_pushplus("标题", "正文", token="tok", retries=1)
    assert ok is False and len(calls) == 2
    assert all(rec == (False, "net") for rec in iso["records"])


# ------------------------------------------------------- D. spool 重放治理
def _load_replay_module():
    path = ROOT / "scripts" / "ops" / "push_spool_replay.py"
    spec = importlib.util.spec_from_file_location("_replay_cl20261229", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_spool(spool_dir: Path, title: str, content: str, source: str = "alert",
                 first_seen: str | None = None) -> Path:
    # CL-20270101-02：相对当前时间生成，避免硬编码历史时刻跨过 SPOOL_MAX_AGE_HOURS
    if first_seen is None:
        first_seen = (datetime.now(CST) - timedelta(hours=2)).isoformat(timespec="seconds")
    spool_dir.mkdir(parents=True, exist_ok=True)
    p = spool_dir / f"{pushplus._spool_id(title, content)}.json"
    p.write_text(json.dumps({"title": title, "content": content, "source": source,
                             "first_seen": first_seen, "last_seen": first_seen,
                             "attempts": 0}, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.fixture()
def replay_env(tmp_path, monkeypatch):
    spool = tmp_path / "push_spool"
    spool.mkdir()
    monkeypatch.setattr(pushplus, "SPOOL_DIR", spool)
    monkeypatch.setattr(pushplus, "SPOOL_MAX_AGE_HOURS", 72.0)
    monkeypatch.setattr(pushplus, "_state_suppressed_now", lambda: False)
    monkeypatch.setattr(pushplus, "_budget_used", lambda: 0)
    state = {"paused": False, "reason": "", "sends": []}

    def _status():
        return {"paused": state["paused"], "reason": state["reason"]}

    def _notify(title, content, fallback="", source="", **kw):
        state["sends"].append((title, source))
        return (True, "pushplus")

    monkeypatch.setattr(pushplus, "channel_status", _status)
    monkeypatch.setattr(pushplus, "send_notify", _notify)
    return spool, state


def test_replay_paused_zero_sends(replay_env, monkeypatch):
    spool, state = replay_env
    _write_spool(spool, "[qhyc] CRIT 告警汇总 1 项", "body", source="alert")
    state.update(paused=True, reason="code=900 账号请求受限")
    mod = _load_replay_module()
    stat = mod.replay()
    assert stat["sent"] == 0 and stat["failed"] == 0 and stat["status"] == "paused"
    assert state["sends"] == []
    monkeypatch.setattr(mod.sys, "argv", ["push_spool_replay.py"])
    assert mod.main() == 0


def test_replay_supersedes_same_title_alert_snapshots(replay_env):
    spool, state = replay_env
    t0 = datetime.now(CST) - timedelta(hours=2)
    _write_spool(spool, "[qhyc] CRIT 告警汇总 3 项", "old-1", source="alert",
                 first_seen=(t0 - timedelta(minutes=10)).isoformat(timespec="seconds"))
    _write_spool(spool, "[qhyc] CRIT 告警汇总 3 项", "old-2", source="alert",
                 first_seen=(t0 - timedelta(minutes=5)).isoformat(timespec="seconds"))
    newest = _write_spool(spool, "[qhyc] CRIT 告警汇总 3 项", "new-3", source="alert",
                          first_seen=(t0 - timedelta(minutes=1)).isoformat(timespec="seconds"))
    _write_spool(spool, "融合策略 10:00 信号1", "sig", source="s5",
                 first_seen=(t0 - timedelta(minutes=3)).isoformat(timespec="seconds"))
    mod = _load_replay_module()
    stat = mod.replay()
    # CL-20261229-04：同标题旧快照归档 + 剩余过期告警折叠为一条历史补发汇总
    assert stat["superseded"] == 2 and stat["folded"] == 1
    assert stat["sent"] == 2 and stat["failed"] == 0
    titles = sorted(t for t, _ in state["sends"])
    assert titles == ["[qhyc] 历史告警补发 1 条（通道已恢复）", "融合策略 10:00 信号1"]
    assert not newest.exists()           # 已折叠归档而非逐条补发
    archived = list((spool / "dead" / "superseded").glob("*.json"))
    assert len(archived) == 2            # 旧快照留证而非删除
    folded = list((spool / "dead" / "folded").glob("*.json"))
    assert len(folded) == 1              # 过期告警折叠留证


def test_replay_fail_fast_stops_after_first_failure(replay_env, monkeypatch):
    spool, state = replay_env
    for i in range(3):
        _write_spool(spool, f"[qhyc] CRIT 告警汇总 {i} 项", f"b{i}", source="alert",
                     first_seen=(datetime.now(CST) - timedelta(hours=2, minutes=i * 10))
                     .isoformat(timespec="seconds"))
    calls = []
    monkeypatch.setattr(pushplus, "send_notify",
                        lambda *a, **k: calls.append(1) or (False, "spool"))
    mod = _load_replay_module()
    stat = mod.replay()
    assert len(calls) == 1 and stat["failed"] == 1 and stat["status"] == "blocked"


def test_replay_main_returns_zero_when_blocked(replay_env, monkeypatch):
    spool, state = replay_env
    _write_spool(spool, "[qhyc] CRIT 告警汇总 1 项", "b", source="alert")
    monkeypatch.setattr(pushplus, "send_notify", lambda *a, **k: (False, "spool"))
    mod = _load_replay_module()
    monkeypatch.setattr(mod.sys, "argv", ["push_spool_replay.py"])
    assert mod.main() == 0               # 通道受限不伪装成 cron 作业失败


# ------------------------------------------------- E. 域名守护脚本接线
def test_tunnel_script_uses_governed_notify_and_cooldown():
    src = (ROOT / "scripts" / "ops" / "manual_tunnel_url_sync.sh").read_text(
        encoding="utf-8")
    assert "S2回执域名已变更" in src
    assert "send_notify(" in src and "priority='critical'" in src
    assert "send_pushplus(" not in src          # 不再绕过统一治理直调
    assert "ALERT_COOLDOWN_SEC" in src and "ALERT_STATE_FILE" in src
    # 探测失败仍 exit 1（真故障照常计数/汇总），恢复清理状态
    assert "exit 1" in src and "rm -f \"$ALERT_STATE_FILE\"" in src


# ------------------------------------------------------ F. 告警摘要与巡检
def test_digest_queued_counts_spool_and_deferred():
    from app.ops.alerting import _digest_queued
    assert _digest_queued(True, "pushplus") is True
    assert _digest_queued(False, "spool") is True
    assert _digest_queued(False, "deferred:in-session") is True
    assert _digest_queued(False, "deferred:daily-budget") is True
    assert _digest_queued(False, "suppressed:state-in-session") is True
    assert _digest_queued(False, "none") is False
    assert _digest_queued(False, "日推送配额已用尽") is False


def test_check_push_channel_reports_single_finding(monkeypatch):
    from app.ops import alerting

    until = datetime.now(CST) + timedelta(hours=4)
    row = (until, "code=900 账号请求受限(当日额度用尽)", True)
    monkeypatch.setattr(pushplus, "spool_stats",
                        lambda: {"pending": 12, "dead": 0, "oldest_hours": 1.0})

    class _Res:
        def first(self):
            return row

    class _Sess:
        def execute(self, *a, **k):
            return _Res()

    out = alerting._check_push_channel(_Sess(), alerting.AlertConfig())
    assert len(out) == 1
    assert out[0]["key"] == "pushpaused" and out[0]["level"] == "WARN"
    assert "12 条" in out[0]["msg"] and "code=900" in out[0]["msg"]


def test_check_push_channel_empty_when_not_paused(monkeypatch):
    from app.ops import alerting

    class _Res:
        def first(self):
            return None

    class _Sess:
        def execute(self, *a, **k):
            return _Res()

    assert alerting._check_push_channel(_Sess(), alerting.AlertConfig()) == []

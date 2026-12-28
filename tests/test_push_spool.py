# -*- coding: utf-8 -*-
"""CL-20261129-11：推送 spool 信箱（本地降级通道）契约。

背景：``fusion.fallback_webhook`` 生产为空，pushplus 是唯一通道。11-06 曾因
告警刷爆账号额度把交易信号一起打成静默。用户 2026-11-29 决定不引入外部
webhook，改为「投递失败落盘 + 定期重放」——把「静默丢失」降级为「延迟送达」。

本测试钉住四件事：
  1. 落盘是**幂等**的：同一条消息反复失败只占一个槽（否则每 35 分钟重试会把
     500 条上限撑爆，反而丢掉更早的、更重要的信号）；
  2. ``send_notify`` 在两通道都失败时返回 ``via="spool"``，且**消息真的落盘**；
  3. 容量上限会裁掉最旧，不是静默无限增长；
  4. ``spool_stats`` 能报出积压与最旧时长（守卫读它判"降级是否有效"）。
"""

from __future__ import annotations

import json

import time

import pytest

from app.notify import pushplus


@pytest.fixture()
def spool(tmp_path, monkeypatch):
    d = tmp_path / "push_spool"
    monkeypatch.setattr(pushplus, "SPOOL_DIR", d)
    monkeypatch.setattr(pushplus, "SPOOL_MAX_PENDING", 5)
    monkeypatch.setattr(pushplus, "SPOOL_MAX_AGE_HOURS", 72.0)
    # ledger 会连库；单测里旁路掉（它本身就是"失败不影响推送"的旁路设计）
    monkeypatch.setattr(pushplus, "_ledger", lambda *a, **k: None)
    # CL-20261228-18：带 source 的 send_notify 会先过预算/分级策略；本文件测的是
    # 「两通道都失败后的 spool 语义」，固定为「非交易时段 + 预算充足」，避免随
    # 测试运行时刻/真实 DB 状态漂移（否则盘中会被收盘汇总入队截走）。
    monkeypatch.setattr(pushplus, "_state_suppressed_now", lambda: False)
    monkeypatch.setattr(pushplus, "_budget_used", lambda: 0)
    return d


def test_write_is_idempotent_by_fingerprint(spool):
    """同 title+content 反复失败只占一个槽，且 attempts 递增。

    CL-20261216-04：重复落盘仍返回同一 spool 路径（旧实现返回 None 被
    send_notify 误记 channel=none，看起来像丢失）。
    """
    p1 = pushplus.spool_write("T", "C", source="v5x")
    p2 = pushplus.spool_write("T", "C", source="v5x")
    p3 = pushplus.spool_write("T", "C", source="v5x")
    assert p1 is not None and p1 == p2 == p3

    files = list(spool.glob("*.json"))
    assert len(files) == 1
    rec = json.loads(files[0].read_text(encoding="utf-8"))
    assert rec["title"] == "T"
    assert rec["source"] == "v5x"
    assert rec["attempts"] == 2          # 两次"已存在"各 +1


def test_send_notify_repeated_failure_stays_spool_never_none(spool, monkeypatch):
    """同一条消息重复投递失败：每次都返回 via='spool'，不得退化成 'none'。"""
    monkeypatch.setattr(pushplus, "send_pushplus", lambda *a, **k: False)
    monkeypatch.setattr(pushplus, "send_webhook", lambda *a, **k: False)
    for _ in range(3):
        ok, via = pushplus.send_notify("重复告警", "正文", fallback_webhook="",
                                       source="alert")
        assert ok is False
        assert via == "spool"
    assert len(list(spool.glob("*.json"))) == 1


def test_distinct_messages_get_distinct_slots(spool):
    pushplus.spool_write("T1", "C1")
    pushplus.spool_write("T2", "C2")
    assert len(list(spool.glob("*.json"))) == 2


def test_send_notify_falls_back_to_spool(spool, monkeypatch):
    """两通道都失败 → via='spool'，且消息落盘（不丢失）。"""
    monkeypatch.setattr(pushplus, "send_pushplus", lambda *a, **k: False)
    monkeypatch.setattr(pushplus, "send_webhook", lambda *a, **k: False)

    ok, via = pushplus.send_notify("告警标题", "正文", fallback_webhook="",
                                   source="alert")
    assert ok is False
    assert via == "spool"
    recs = [json.loads(p.read_text(encoding="utf-8"))
            for p in spool.glob("*.json")]
    assert len(recs) == 1
    assert recs[0]["title"] == "告警标题"
    assert recs[0]["reason"] == "all_channels_failed"


def test_send_notify_prefers_pushplus(spool, monkeypatch):
    monkeypatch.setattr(pushplus, "send_pushplus", lambda *a, **k: True)
    ok, via = pushplus.send_notify("T", "C")
    assert (ok, via) == (True, "pushplus")
    assert len(list(spool.glob("*.json"))) == 0


def test_send_notify_webhook_when_configured(spool, monkeypatch):
    monkeypatch.setattr(pushplus, "send_pushplus", lambda *a, **k: False)
    monkeypatch.setattr(pushplus, "send_webhook", lambda *a, **k: True)
    ok, via = pushplus.send_notify("T", "C", fallback_webhook="https://x/y")
    assert (ok, via) == (True, "webhook")
    assert len(list(spool.glob("*.json"))) == 0


def test_capacity_trims_oldest_not_silently(spool):
    """超上限裁最旧：上限 5，写 7 条不同的 → 留最新 5 条。"""
    for i in range(7):
        pushplus.spool_write(f"T{i}", f"C{i}")
        time.sleep(0.005)   # 保证 mtime 有序，避免同秒排序不稳
    files = sorted(spool.glob("*.json"), key=lambda p: p.stat().st_mtime)
    assert len(files) == 5
    titles = [json.loads(p.read_text(encoding="utf-8"))["title"] for p in files]
    assert "T0" not in titles and "T6" in titles


def test_stats_reports_backlog_and_age(spool):
    assert pushplus.spool_stats()["pending"] == 0
    pushplus.spool_write("T", "C")
    st = pushplus.spool_stats()
    assert st["pending"] == 1
    assert st["oldest_hours"] >= 0.0
    assert st["dead"] == 0


# ---------------------------------------------------------------- CL-20261129-12
def test_spool_dir_binds_runtime_root_not_repo_root():
    """spool 目录必须挂在**运行态根目录**下，不能跟着仓根走。

    容器里两者巧合相同（仓根 /app），宿主上却是
    ``/Docker/qhyc/runtime``（不存在）vs ``/app/runtime``（→ share/runtime 符号
    链接）。按仓根解析 → 宿主调度器与容器 API 各写一个目录，重放作业永远扫
    不到对方的消息，"降级"退化成"分头丢弃"。
    """
    from pathlib import Path

    assert pushplus.SPOOL_DIR.parent == pushplus._RUNTIME_ROOT
    assert pushplus._RUNTIME_ROOT.name == "runtime"
    if Path("/app/runtime").is_dir():
        # 宿主（符号链接）与容器（bind mount）都命中这里 → 同一物理目录
        assert pushplus._RUNTIME_ROOT == Path("/app/runtime")


def test_replay_script_root_falls_back_to_repo_root(monkeypatch):
    """重放脚本不再把 ``/app`` 写死——宿主 systemd 跑它会
    ``ModuleNotFoundError: No module named 'app'``（2026-11-29 事故）。"""
    import importlib.util
    from pathlib import Path

    monkeypatch.delenv("QHYC_ROOT", raising=False)
    path = (Path(__file__).resolve().parents[1]
            / "scripts" / "ops" / "push_spool_replay.py")
    spec = importlib.util.spec_from_file_location("_replay_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)          # 模块级只有路径设置，不 import app
    assert mod.ROOT == Path(__file__).resolve().parents[1]
    assert (mod.ROOT / "app" / "notify" / "pushplus.py").exists()

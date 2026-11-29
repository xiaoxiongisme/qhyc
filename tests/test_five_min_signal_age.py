# -*- coding: utf-8 -*-
"""CL-20261129-17 · 信号时效门 + 孤儿离场计划清理的回归测试。

背景（真实事故，非假设）：
    ``five_min_exit_plan`` 里有 6 笔 ``pool_id='5m-sim'`` 的计划，用 11-02~11-20
    的旧信号在 11-25~11-27 建仓，而离场开关 ``five_min_exit_sim_enabled``
    直到 11-29 16:59 才打开 ⇒ 建了没人管。5 笔击穿 init_stop 也没平，
    按 11-27 收盘结算毛浮亏 -37,950，比按止损结算的 -7,144 多亏约 3.08 万。
    根因之一：``runner.scan_once`` 取 ``sigs[-1]`` 却没有信号时效判断。
"""
from __future__ import annotations

import pytest

from app.strategies.five_min.indicators import DEFAULT_CFG, S2_PRESET
from app.strategies.five_min.runner import signal_age_ok
from scripts.ops import guard_invariants as gi


# --------------------------------------------------------------- 纯函数
def test_signal_age_zero_means_must_be_last_bar():
    """cap=0：只有落在末根 bar 上的信号才算新鲜。"""
    assert signal_age_ok(n_bars=100, sig_index=99, cap=0) is True
    assert signal_age_ok(n_bars=100, sig_index=98, cap=0) is False


def test_signal_age_two_bars_tolerates_one_round_of_lag():
    """cap=2：容得下数据延迟一轮（信号在倒数第 2/3 根），挡更旧的。"""
    assert signal_age_ok(100, 99, 2) is True     # 末根
    assert signal_age_ok(100, 98, 2) is True     # 差 1 根
    assert signal_age_ok(100, 97, 2) is True     # 差 2 根
    assert signal_age_ok(100, 96, 2) is False    # 差 3 根


def test_signal_age_none_disables_gate():
    """cap=None 等价于关闭（保留旧行为的逃生口）。"""
    assert signal_age_ok(100, 0, None) is True


def test_signal_age_rejects_weeks_old_signal():
    """真实事故形态：2000 根 bar 之后才被扫到（≈7 个交易日以上的旧信号）。"""
    assert signal_age_ok(n_bars=2000, sig_index=1500, cap=2) is False


# --------------------------------------------------------------- 配置
def test_both_cfgs_declare_signal_age_cap():
    """白盘与 S2 都必须显式声明；缺了就是「只有 bar 新鲜度门」的老状态。"""
    assert DEFAULT_CFG["max_signal_age_bars"] == 2
    assert S2_PRESET["max_signal_age_bars"] == 2


def test_runner_wires_the_gate():
    """防止「函数写了但没被调用」——本项目最典型的静默失效。"""
    src = gi._5m_src("app", "strategies", "five_min", "runner.py")
    assert "signal_age_ok(" in src
    assert "max_signal_age_bars" in src


def test_caliber_guard_includes_signal_age_gate():
    """5M-S2-CALIBER 必须带上 signal_age_gate 这一项，否则漂移无人知。"""
    ok, _label, obs, detail = gi._c_5m_s2_caliber(_Ctx([]))
    assert "signal_age_gate=Y" in obs, f"{obs} / {detail}"


# --------------------------------------------------------------- 守卫
class _Ctx:
    def __init__(self, rows):
        self._rows = rows

    def rows(self, sql, **params):  # noqa: ARG002
        return self._rows


def test_orphan_guard_passes_when_clean():
    ok, label, obs, detail = gi._c_5m_orphan_plan_free(_Ctx([(0, 0)]))
    assert ok, f"{label}: {obs} {detail}"
    assert "no_5msim_open=Y" in obs and "no_zombie_open=Y" in obs


def test_orphan_guard_fails_on_legacy_pool_leftover():
    """旧白盘池残留 OPEN —— 就是 2026-11-29 清理前的真实状态（6 笔）。"""
    ok, _label, obs, _detail = gi._c_5m_orphan_plan_free(_Ctx([(6, 0)]))
    assert not ok and "no_5msim_open=N" in obs


def test_orphan_guard_fails_on_zombie_plan():
    """超 7 天仍 OPEN：说明离场作业没在消费它（停摆/开关被关）。"""
    ok, _label, obs, _detail = gi._c_5m_orphan_plan_free(_Ctx([(0, 2)]))
    assert not ok and "no_zombie_open=N" in obs


def test_orphan_guard_fails_closed_when_db_unreadable():
    """查不到库时必须 FAIL（不能默认放行，否则守卫形同虚设）。"""
    class Boom(_Ctx):
        def rows(self, sql, **params):
            raise RuntimeError("db down")

    ok, _label, obs, _detail = gi._c_5m_orphan_plan_free(Boom([]))
    assert not ok and "no_5msim_open=N" in obs


# --------------------------------------------------------------- migration
def test_cleanup_migration_marks_force_cleanup_and_is_idempotent():
    from pathlib import Path

    p = (Path(__file__).resolve().parents[1] / "migrations"
         / "097_five_min_cleanup_5msim_orphan_plans.sql")
    if not p.exists():  # 生产容器内 migrations 未挂载时跳过，不制造假红
        pytest.skip("migration 文件不在当前工作树")
    sql = p.read_text(encoding="utf-8")
    assert "FORCE_CLEANUP" in sql
    assert "pool_id = '5m-sim'" in sql
    # 幂等：只改 status='OPEN' 的行
    assert "AND t.status = 'OPEN'" in sql
    # 不伪造成交：不得写 five_min_exit_action 或补 CLOSE 订单
    assert "INSERT INTO five_min_exit_action" not in sql
    assert "INSERT INTO execution_order" not in sql

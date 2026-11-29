# -*- coding: utf-8 -*-
"""CL-20261129-02 · S2 口径改成「最终策略」单测（纯函数，不依赖 DB/网络）。

钉死四件事：
  1. S2_PRESET = W_TREND(trend_pullback) + next_open + EVX(1.75/2/1) + 白盘 + 38 品种；
  2. 默认两族（白盘 W_UNION + 固定止盈）不被污染；
  3. EVX 离场：ExitPlan/run_replay 的吊灯+保本因果重放，无止盈；
  4. exit_executor 的 update_evx_stop/decide_evx 与 run_replay 同源、fixed 路径逐字不变。
"""
import numpy as np
import pandas as pd
import pytest

from app.strategies.five_min.indicators import (
    DEFAULT_CFG, S2_PRESET, S2_SYMBOLS, attach_indicators,
)
from app.strategies.five_min.signals import scan_signals
from app.strategies.five_min.engine import run_replay, ExitPlan
from app.strategies.five_min import exit_executor


def test_s2_preset_matches_final_strategy():
    assert S2_PRESET["families"] == ("trend_pullback",)
    assert S2_PRESET["macd_fast"] == 12 and S2_PRESET["macd_slow"] == 27
    assert S2_PRESET["session"] == (9, 15)
    assert S2_PRESET["sl_atr"] == 1.75 and S2_PRESET["tp_atr"] is None
    assert S2_PRESET["exit_mode"] == "evx"
    assert S2_PRESET["trail_atr"] == 2.0 and S2_PRESET["be_atr"] == 1.0
    assert S2_PRESET["limit_off_atr"] == 0.0
    assert S2_PRESET["atr_rank_min"] is None
    assert len(S2_SYMBOLS) == 38 and len(set(S2_SYMBOLS)) == 38
    assert all(s.endswith("888") for s in S2_SYMBOLS)


def test_default_cfg_unpolluted():
    # 默认白盘两族 + 固定止盈，逐字不变
    assert DEFAULT_CFG["families"] == ("trend_pullback", "macd_cross")
    assert DEFAULT_CFG["session"] == (9, 15)
    assert DEFAULT_CFG["macd_slow"] == 27
    assert DEFAULT_CFG["sl_atr"] == 3.0 and DEFAULT_CFG["tp_atr"] == 4.5
    assert "exit_mode" not in DEFAULT_CFG


def _trend_ctx(n=400):
    """构造带趋势的教学 ctx：白盘 9:00 起每 5 分钟一根。"""
    dts = [pd.Timestamp("2026-11-20 09:00:00") + pd.Timedelta(minutes=5 * i)
           for i in range(n)]
    t = np.arange(n)
    close = 3000.0 + 0.5 * t + 3.0 * np.sin(t / 10.0)
    bars = pd.DataFrame({
        "dt": dts, "open": close, "high": close + 3, "low": close - 3,
        "close": close, "volume": np.ones(n) * 100,
    })
    daily = pd.DataFrame({"date": [pd.Timestamp("2026-11-19")], "close": [2990.0]})
    return attach_indicators(bars, daily, S2_PRESET)


def test_evx_exit_plan_payload():
    p = ExitPlan(100.0, 1, 10.0, sl_atr=1.75, tp_atr=None,
                 exit_mode="evx", trail_atr=2.0, be_atr=1.0)
    payload = p.to_exit_guard_payload()
    assert abs(payload["init_stop"] - 82.5) < 1e-9   # 100 - 1.75*10
    assert abs(payload["r_unit"] - 17.5) < 1e-9
    assert payload["tp1_r"] is None and payload["tp2_r"] is None  # 无止盈
    assert payload["exit_mode"] == "evx"


def test_fixed_exit_plan_payload_unchanged():
    p = ExitPlan(100.0, 1, 10.0)  # 默认 fixed
    payload = p.to_exit_guard_payload()
    assert abs(payload["init_stop"] - 70.0) < 1e-9
    assert abs(payload["tp2_r"] - 1.5) < 1e-9
    assert payload["tp1_r"] is None
    assert "exit_mode" not in payload


def test_evx_replay_uses_trail_and_respects_cap():
    from app.strategies.five_min.signals import Signal
    ctx = _trend_ctx()
    # 直接注入一个多头信号（隔离信号层，专测 EVX 离场分支）
    sigs = [Signal(50, 1, 0.2, "trend_pullback", ctx["dt"].iloc[50])]
    tr = run_replay(ctx, sigs, "TEST888", mult=10, tick=1, fee_per_side=0.0,
                    slip_ticks=0.0, cfg=S2_PRESET, fill_mode="next_open")
    assert tr, "应产生至少一笔交易"
    for t in tr:
        assert t["reason"] in ("TRAIL", "TIME", "EOD")
        assert t["bars"] >= 1


def test_update_evx_stop_matches_replay_logic():
    """executor 的动态 stop 与 run_replay 的 EVX 分支同源（逐值比对）。"""
    plan = {
        "exit_mode": "evx", "direction": "LONG", "entry_px": 100.0,
        "init_stop": 82.5, "atr": 10.0, "trail_atr": 2.0, "be_atr": 1.0,
        "peak_px": 100.0, "be_done": False, "cur_stop": 82.5,
    }
    # 浮盈到 110（+10 = 1ATR ≥ be=1ATR）→ 保本生效，止损抬到 entry=100
    # （吊灯=110-2*10=90 更低，取更优者=保本 100）
    f = exit_executor.update_evx_stop(plan, last_price=110.0)
    assert f["be_done"] is True
    assert abs(f["peak_px"] - 110.0) < 1e-9
    assert abs(f["cur_stop"] - 100.0) < 1e-9
    # 未到保本线 → 不触发
    p2 = {**plan, **f}
    assert exit_executor.decide_evx(p2, last_price=105.0) is None
    # 回落到 entry=100 → 保本/吊灯触发
    assert exit_executor.decide_evx(p2, last_price=100.0) == "TRAIL"


def test_evx_plan_rejects_fixed_guards():
    plan = {"exit_mode": "evx", "tp_px": None}
    with pytest.raises(ValueError, match="EVX"):
        exit_executor.to_guard_plan(plan)


def test_build_evx_plan_fail_loud():
    with pytest.raises(ValueError, match="EVX"):
        exit_executor.build_exit_plan(
            signal_id="x", open_order_id=None, symbol_continuous="TEST888",
            real_symbol="TEST2610", exchange="SHFE", direction="LONG", lots=1,
            entry_px=100, init_stop=90, r_unit=10, exit_mode="evx",
            trail_atr=None, be_atr=1.0, atr=10)


# ---------------------------------------------------------------- CL-20261129-09
def _one_cross_ctx(last_bar_dt: str):
    """造一根 close 上穿 EMA21 的 bar（放在 last_bar_dt），其余保持状态。"""
    dts = [pd.Timestamp(last_bar_dt) - pd.Timedelta(minutes=5 * k) for k in range(5, -1, -1)]
    close = np.array([100.0, 100.0, 100.0, 100.0, 100.0, 101.0])
    n = len(close)
    return pd.DataFrame({
        "dt": dts, "open": close, "high": close + 0.5, "low": close - 0.5,
        "close": close, "ema_f": np.full(n, 100.5), "ema_s": np.full(n, 99.0),
        "dif": np.full(n, 0.2), "dea": np.zeros(n), "hist": np.full(n, 0.5),
        "atr": np.full(n, 1.0), "daily_dir": np.ones(n),
    })


def test_session_gate_excludes_last_day_bar():
    """bar 是收盘标签：hour==15 是当日最后一根，next_open 会落到夜盘 → 不入场。"""
    # 上穿发生在 15:00 那根 → 必须被时段门过滤
    assert scan_signals(_one_cross_ctx("2026-11-20 15:00")) == []
    # 同样的上穿发生在 14:55（当日倒数第二根）→ 正常出信号
    sigs = scan_signals(_one_cross_ctx("2026-11-20 14:55"))
    assert [s.index for s in sigs] == [5] and sigs[0].side == 1
    # 夜盘 21:00 照旧不在白盘窗口内
    assert scan_signals(_one_cross_ctx("2026-11-20 21:00")) == []


def test_open_cap_allows_only_remaining_room_strongest_first():
    from app.strategies.five_min.runner import apply_open_cap

    def it(sym, h):
        return {"status": "READY", "symbol_continuous": sym,
                "signal": {"hist_atr": h, "side": 1}}

    def fresh():
        return [it("A888", 0.12), it("B888", 0.55), it("C888", 0.31)]

    intents = fresh()
    # 池内已有 2 笔、上限 3 → 只剩 1 个额度，保留强度最高的 B888
    out = apply_open_cap(intents, used=2, max_open=3)
    st = {o["symbol_continuous"]: o["status"] for o in out}
    assert st == {"A888": "BLOCKED", "B888": "READY", "C888": "BLOCKED"}
    assert "并发上限" in out[0]["reason"]
    # 顺序不变（调用方日志/幂等键顺序依赖原序）
    assert [o["symbol_continuous"] for o in out] == ["A888", "B888", "C888"]
    # 额度够用 ⇒ 一个都不动
    assert all(o["status"] == "READY"
               for o in apply_open_cap(fresh(), used=0, max_open=3))
    # 无上限 ⇒ 原样返回（白盘作业行为不变）
    same = fresh()
    assert apply_open_cap(same, used=99, max_open=None) is same
    # 满仓 ⇒ 全部阻断
    assert all(o["status"] == "BLOCKED"
               for o in apply_open_cap(fresh(), used=3, max_open=3))


def test_s2_preset_has_pool_concurrency_cap():
    assert S2_PRESET["max_open"] == 10
    assert DEFAULT_CFG["max_open"] is None  # 白盘不设限，行为不变


def test_exit_poll_cron_is_every_5_minutes():
    """离场作业每 5 分钟：CronTrigger 实际触发的相邻间隔必须是 300 秒。"""
    from datetime import datetime, timedelta

    from apscheduler.triggers.cron import CronTrigger

    trig = CronTrigger(minute="*/5", timezone="Asia/Shanghai")
    t0 = datetime(2026, 11, 30, 9, 1, tzinfo=trig.timezone)
    fires = []
    cur = t0
    for _ in range(4):
        nxt = trig.get_next_fire_time(None, cur)
        fires.append(nxt)
        cur = nxt + timedelta(seconds=1)
    gaps = {(b - a).total_seconds() for a, b in zip(fires, fires[1:])}
    assert gaps == {300.0}, gaps
    # 代码侧真实注册：five_min_exit_scan 必须用 */5，且不再有 30 分钟写法
    from pathlib import Path

    src = Path(__file__).resolve().parents[1].joinpath("app/scheduler.py").read_text(
        encoding="utf-8")
    anchor = src.find('id="five_min_exit_scan"')
    block = src[src.rfind("sched.add_job(", 0, anchor):anchor]
    assert 'CronTrigger(minute="*/5"' in block
    assert 'minute="5,35"' not in block

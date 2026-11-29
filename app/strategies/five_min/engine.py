# -*- coding: utf-8 -*-
"""5m 执行引擎（缺口2/3/4）：限价成交 + ATR 离场 + 全局单持仓（CL-20261121-04）。

口径与研究基线 `strategy_engine.run` 完全一致：
* 信号 bar 收盘确认；``next_open``=次根开盘成交（基线），``limit``=信号收盘价挂单、
  次根高低点触及才成交，否则撤单（不成交不记交易）；
* 止损/止盈按**收盘价**判定（过滤盘中插针），成交当根不判定；
* ``lots = floor(R / (sl_atr * ATR * mult))``，<1 手直接跳过；
* 往返成本 = ``2 * (fee + slip_ticks * tick * mult) * lots``（tick 是价格跳值，
  每跳价值 = tick×mult；2026-11-21 P0 修复过的漏乘 mult bug 不再重犯）；
* 在场期间忽略一切新信号，平仓后下一根才开始接单。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd

from app.strategies.five_min.indicators import DEFAULT_CFG
from app.strategies.five_min.signals import Signal


@dataclass(frozen=True)
class ExitPlan:
    """离场计划对齐层。

    两种模式（CL-20261129-02）：
    * 默认 ``fixed``：1R ≙ 3ATR，止盈 1.5R（4.5ATR），白盘两族口径逐字不变。
    * ``evx``（S2/最终策略）：1.75ATR 初损 + 2ATR 吊灯 + 1ATR 保本、无止盈。
      EVX 的吊灯/保本由 :func:`run_replay` 因果重放、由 exit_executor 盘中动态更新。

    ⚠ 不要再把 ``init_stop`` 传成 entry±1ATR：那样 r_unit 会变成 1ATR，
    手数与止盈全错（CL-20261121-04 风险登记）。
    """

    entry_px: float
    side: int
    atr: float
    sl_atr: float = 3.0
    tp_atr: float | None = 4.5
    lot_size: int = 0
    # CL-20261129-02 EVX opt-in；默认 None/0 → 走原 fixed 路径，逐字兼容
    exit_mode: str = "fixed"
    trail_atr: float | None = None
    be_atr: float | None = None

    @property
    def r_unit(self) -> float:
        return self.sl_atr * self.atr

    @property
    def stop_px(self) -> float:
        return self.entry_px - self.side * self.r_unit

    @property
    def target_px(self) -> float | None:
        if self.tp_atr is None:
            return None
        return self.entry_px + self.side * self.tp_atr * self.atr

    @property
    def tp_r(self) -> float | None:
        """fixed 模式 4.5/3=1.5R；EVX 模式无止盈 → None。"""
        if self.tp_atr is None:
            return None
        return self.tp_atr / self.sl_atr

    def to_exit_guard_payload(self) -> dict[str, Any]:
        """交给 exit_guard 的最小口径映射。

        fixed：tp1 禁用、单一 1.5R TP2；
        evx：tp1/tp2 均禁用（无止盈），吊灯/保本由 executor 动态维护。
        """
        if self.exit_mode == "evx":
            return {
                "init_stop": round(self.stop_px, 6),
                "r_unit": round(self.r_unit, 6),
                "tp1_r": None,
                "tp2_r": None,          # EVX 无固定止盈
                "long": self.side > 0,
                "exit_mode": "evx",
                "trail_atr": float(self.trail_atr or 0.0),
                "be_atr": float(self.be_atr or 0.0),
            }
        return {
            "init_stop": round(self.stop_px, 6),
            "r_unit": round(self.r_unit, 6),
            "tp1_r": None,          # 禁用分批止盈（研究口径是单一 4.5ATR 目标）
            "tp2_r": round(self.tp_r, 6),
            "long": self.side > 0,
        }


def lot_size(risk_r: float, atr: float, mult: float, sl_atr: float) -> int:
    if not np.isfinite(atr) or atr <= 0 or mult <= 0:
        return 0
    return int(np.floor(risk_r / (sl_atr * atr * mult)))


def run_replay(
    ctx: pd.DataFrame,
    signals: Sequence[Signal],
    symbol: str,
    *,
    mult: float,
    tick: float,
    fee_per_side: float,
    cfg: dict[str, Any] | None = None,
    fill_mode: str = "next_open",
    slip_ticks: float = 1.0,
) -> list[dict[str, Any]]:
    """单持仓因果重放，返回逐笔交易 dict（可直接落研究 CSV 口径）。"""
    p = dict(DEFAULT_CFG)
    if cfg:
        p.update(cfg)
    if fill_mode not in ("next_open", "limit"):
        raise ValueError(f"fill_mode 仅 next_open/limit，收到 {fill_mode!r}")
    if len(ctx) == 0:
        return []
    o = ctx["open"].to_numpy(float)
    h = ctx["high"].to_numpy(float)
    l = ctx["low"].to_numpy(float)
    c = ctx["close"].to_numpy(float)
    atr = ctx["atr"].to_numpy(float)
    dts = list(ctx["dt"]) if "dt" in ctx else [None] * len(ctx)
    sl, tp = float(p["sl_atr"]), p["tp_atr"]
    # CL-20261129-02 · EVX opt-in：exit_mode='evx' 时走吊灯+保本、无止盈。
    exit_mode = str(p.get("exit_mode", "fixed") or "fixed")
    trail_atr = float(p.get("trail_atr", 0.0) or 0.0)
    be_atr = float(p.get("be_atr", 0.0) or 0.0)
    if exit_mode == "evx":
        if trail_atr <= 0 or be_atr < 0:
            raise ValueError(f"[fail-loud] EVX 需 trail_atr>0, be_atr>=0，收到 {trail_atr}/{be_atr}")
        cap_bars = int(p.get("max_bars", 240) or 240)
    else:
        if tp is None:
            raise ValueError("[fail-loud] fixed 模式 tp_atr 不能为 None")
        tp = float(tp)
        cap_bars = int(max_bars) if (max_bars := p.get("max_bars")) is not None else None
    # CL-20261128-01 · S2 opt-in 限价偏移：默认 0/1 完全保持原行为。
    limit_off = float(p.get("limit_off_atr", 0.0) or 0.0)
    limit_wait = max(1, int(p.get("limit_wait", 1) or 1))
    events: dict[int, Signal] = {}
    for s in signals:
        events.setdefault(s.index, s)

    trades: list[dict[str, Any]] = []
    i = 0
    n = len(ctx)
    while i < n:
        sig = events.get(i)
        if sig is not None and np.isfinite(atr[i]) and atr[i] > 0 and i + 1 < n:
            a = float(atr[i])
            lots = lot_size(float(p["risk_r"]), a, float(mult), sl)
            if lots >= 1:
                sig_px = float(c[i])
                fill_px, fill_i = None, None
                if fill_mode == "next_open":
                    fill_px, fill_i = float(o[i + 1]), i + 1
                elif limit_off > 0:
                    # S2 研究口径：L = close - dir*off*ATR，挂 wait 根内触及成交，
                    # 否则踏空（calc_outcome 同源）。成交价取挂单 L。
                    limit_px = sig_px - sig.side * limit_off * a
                    for w in range(1, limit_wait + 1):
                        j = i + w
                        if j >= n:
                            break
                        touched = l[j] <= limit_px if sig.side > 0 else h[j] >= limit_px
                        if touched:
                            fill_px, fill_i = limit_px, j
                            break
                else:
                    j = i + 1
                    if l[j] <= sig_px <= h[j]:
                        fill_px, fill_i = sig_px, j
                if fill_px is not None:
                    plan = ExitPlan(fill_px, sig.side, a, sl, tp, lots,
                                    exit_mode=exit_mode, trail_atr=trail_atr or None,
                                    be_atr=be_atr or None)
                    k, exit_i, exit_px, reason = fill_i + 1, None, None, None
                    if exit_mode == "evx":
                        # CL-20261129-02 · EVX 因果重放（与 prod_combo_research._exit 同源）：
                        # 每根收盘更新峰值→吊灯止损，浮盈达 be_atr 后保本；收盘价判定触发。
                        init_stop = fill_px - sig.side * sl * a
                        stop = init_stop
                        peak = fill_px
                        be_done = False
                        while k < n:
                            px = float(c[k])
                            fav = (px - fill_px) if sig.side > 0 else (fill_px - px)
                            if fav >= be_atr * a:
                                be_done = True
                            peak = max(peak, px) if sig.side > 0 else min(peak, px)
                            trail = (peak - trail_atr * a) if sig.side > 0 else (peak + trail_atr * a)
                            stop = max(init_stop, trail) if sig.side > 0 else min(init_stop, trail)
                            if be_done:
                                stop = max(stop, fill_px) if sig.side > 0 else min(stop, fill_px)
                            hit = (px <= stop) if sig.side > 0 else (px >= stop)
                            if hit:
                                exit_i, exit_px, reason = k, stop, "TRAIL"
                                break
                            if cap_bars is not None and (k - fill_i + 1 >= cap_bars):
                                exit_i, exit_px, reason = k, px, "TIME"
                                break
                            k += 1
                    else:
                        while k < n:
                            if sig.side > 0:
                                hit_sl, hit_tp = c[k] <= plan.stop_px, c[k] >= plan.target_px
                            else:
                                hit_sl, hit_tp = c[k] >= plan.stop_px, c[k] <= plan.target_px
                            if hit_sl:
                                exit_i, exit_px, reason = k, float(c[k]), "SL"
                                break
                            if hit_tp:
                                exit_i, exit_px, reason = k, float(c[k]), "TP"
                                break
                            if cap_bars is not None and (k - fill_i + 1 >= cap_bars):
                                exit_i, exit_px, reason = k, float(c[k]), "TIME"
                                break
                            k += 1
                    if exit_i is None:
                        exit_i, exit_px, reason = n - 1, float(c[n - 1]), "EOD"
                    gross = sig.side * (exit_px - fill_px) * float(mult) * lots
                    cost = 2.0 * (fee_per_side + slip_ticks * tick * mult) * lots
                    trades.append({
                        "symbol": symbol, "entry_dt": str(dts[fill_i]),
                        "exit_dt": str(dts[exit_i]), "side": "L" if sig.side > 0 else "S",
                        "entry_px": fill_px, "exit_px": exit_px, "atr": a, "lots": lots,
                        "bars": int(exit_i - fill_i), "reason": reason,
                        "gross": float(gross), "cost": float(cost),
                        "pnl": float(gross - cost), "hist_atr": sig.hist_atr,
                        "family": sig.family, "exit_plan": plan.to_exit_guard_payload(),
                    })
                    i = exit_i + 1
                    continue
        i += 1
    return trades


def summarize(trades: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "total": 0.0, "win": 0.0, "pf": 0.0}
    pnl = np.array([t["pnl"] for t in trades], dtype=float)
    pos, neg = pnl[pnl > 0], pnl[pnl < 0]
    pf = float(pos.sum() / -neg.sum()) if len(neg) and neg.sum() < 0 else 99.0
    return {"n": len(pnl), "total": float(pnl.sum()),
            "win": float((pnl > 0).mean()), "pf": pf}

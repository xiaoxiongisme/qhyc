# -*- coding: utf-8 -*-
"""S2 人工信号口径的组合回测原语（CL-20261206-06）。

边界：这是"人工执行代理回测"，不是真实成交回测。
- 信号由已完成的 5m bar 产生；成交价口径由 entry_price_mode 显式控制：
  * next_open（默认，保守）：下一根 5m 开盘成交，含开盘跳空风险；
  * signal_close：信号 bar 收盘价成交，与实盘 manual.py 的限价代理价一致，
    用于与人工小样本对账，不含跳空，系统性偏乐观。
  实盘代理口径与回测默认口径不同是**已知且必须披露**的，真实对账以用户上传
  的成交记录为准；两者不可在未声明的情况下混用（CL-20261206-14）。
- 每边不利滑点显式计入成本；
- 单笔预算包含初损金额、开平手续费和开平滑点；
- 保证金缺失时 strict 拒绝、constant 使用显式固定假设率；
- 组合层按时间推进，支持 max_open 与保证金上限；
- 保护性止损遇到不利跳空时按开盘价成交，不假设止损价必然成交。

本模块只做研究与纯函数计算，不写交易表、不连接券商。
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
from sqlalchemy import text

from app.data import barstore
from app.ops.plf_protocol import actual_bars_only
from app.data.cost import fee_per_lot, fee_yuan_per_lot
from app.execution.roll_policy import select_real_contract
from app.research.trade_metrics import max_drawdown, max_drawdown_pct, profit_factor, win_rate
from app.strategies.five_min.exit_executor import decide_evx, update_evx_stop
from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS, attach_indicators
from app.strategies.five_min.signals import scan_signals


@dataclass
class SymbolSeries:
    symbol: str
    dt: np.ndarray
    open: np.ndarray
    close: np.ndarray
    atr: np.ndarray


@dataclass(frozen=True)
class EntryEvent:
    symbol: str
    signal_index: int
    fill_index: int
    signal_dt: np.datetime64
    fill_dt: np.datetime64
    side: int
    hist_atr: float
    atr: float
    fill_px: float


class CostBook:
    """按真实合约解析费率；一笔交易开平冻结同一合约。"""

    def __init__(self, session):
        self.session = session
        self._contract_cache: dict[tuple[str, date], str] = {}
        self._leg_cache: dict[tuple[str, str, str, date, float], dict[str, Any]] = {}

    def contract(self, symbol: str, on_date: date) -> str:
        key = (symbol, on_date)
        if key not in self._contract_cache:
            contract, _exchange, _changed, _main = select_real_contract(
                self.session, symbol, on_date)
            if not contract:
                raise ValueError(f"{symbol}@{on_date}: 无法解析真实合约")
            self._contract_cache[key] = str(contract)
        return self._contract_cache[key]

    def leg(self, symbol: str, action: str, on_date: date, price: float,
            *, contract: str | None = None) -> dict[str, Any]:
        contract = contract or self.contract(symbol, on_date)
        key = (symbol, action, contract, on_date, round(float(price), 8))
        if key not in self._leg_cache:
            raw = fee_per_lot(symbol, action, contract=contract, on_date=on_date)
            spec = barstore.variety_spec(symbol, as_of=on_date)
            self._leg_cache[key] = {
                "fee": float(fee_yuan_per_lot(
                    symbol, action, price, contract=contract, on_date=on_date)),
                "tick": float(spec["tick_size"]),
                "mult": float(spec["multiplier"]),
                "contract": contract,
                "action": action,
                "fee_as_of": str(raw.fee_as_of or on_date),
                "requested_date": str(raw.requested_date or on_date),
                "fell_back_to_current": bool(raw.fell_back_to_current),
            }
        return self._leg_cache[key]


def load_market_data(session, start: date, end: date,
                     *, max_entry_gap_min: int = 10,
                     entry_price_mode: str = "next_open") -> tuple[dict[str, SymbolSeries], list[EntryEvent], dict[str, Any]]:
    """加载 38 品种并生成因果入场事件；end 为含全天结束日。

    entry_price_mode 见模块 docstring：默认 next_open 保守，signal_close 与实盘
    限价代理对齐；不得静默混用，调用方必须显式声明并在披露中写明。
    """
    if entry_price_mode not in ("next_open", "signal_close"):
        raise ValueError("entry_price_mode 仅 next_open/signal_close")
    end_exclusive = datetime.combine(end + timedelta(days=1), datetime.min.time()) - timedelta(microseconds=1)
    daily_start = start.replace(year=max(start.year - 2, 2015))
    series: dict[str, SymbolSeries] = {}
    events: list[EntryEvent] = []
    coverage: dict[str, Any] = {}
    for sym in S2_SYMBOLS:
        bars = barstore.load(
            sym, freq="5m", caliber="continuous",
            start=start.isoformat(), end=end_exclusive.isoformat())
        daily = barstore.load(
            sym, freq="daily", caliber="continuous",
            start=daily_start.isoformat(), end=end_exclusive.isoformat())
        if bars.empty:
            continue
        bars = bars.rename(columns={"ts": "dt"})
        daily = daily.rename(columns={"ts": "dt"})
        ctx = attach_indicators(bars, daily, S2_PRESET)
        sigs = scan_signals(ctx, S2_PRESET)
        dt = ctx["dt"].to_numpy(dtype="datetime64[ns]")
        item = SymbolSeries(
            symbol=sym, dt=dt,
            open=ctx["open"].to_numpy(float),
            close=ctx["close"].to_numpy(float),
            atr=ctx["atr"].to_numpy(float),
        )
        series[sym] = item
        n_symbol_events = 0
        for sig in sigs:
            i = int(sig.index)
            # next_open 的成交下标是 i+1；signal_close 与信号同根（收盘价即代理成交价）。
            fill_idx = i if entry_price_mode == "signal_close" else i + 1
            if fill_idx >= len(ctx):
                continue
            fill_dt = dt[fill_idx]
            # next_open 必须仍在请求窗口内，避免用窗口外的开盘价成交；
            # signal_close 的成交时刻就是信号时刻，同样受窗口约束。
            if not (np.datetime64(start) <= fill_dt < np.datetime64(end_exclusive)):
                continue
            gap_min = float((fill_dt - dt[i]) / np.timedelta64(1, "m"))
            if gap_min > max_entry_gap_min:
                continue
            fill_px = float(item.close[i] if entry_price_mode == "signal_close" else item.open[fill_idx])
            atr = float(item.atr[i])
            if not (math.isfinite(fill_px) and fill_px > 0 and math.isfinite(atr) and atr > 0):
                continue
            events.append(EntryEvent(
                symbol=sym, signal_index=i, fill_index=fill_idx,
                signal_dt=dt[i], fill_dt=fill_dt, side=int(sig.side),
                hist_atr=float(sig.hist_atr), atr=atr, fill_px=fill_px,
            ))
            n_symbol_events += 1
        coverage[sym] = {
            "bars": int(len(ctx)),
            "first": str(dt[0]), "last": str(dt[-1]),
            "signals": int(len(sigs)), "entry_events": n_symbol_events,
        }
        print(f"[s2-manual] loaded {sym}: bars={len(ctx):,} events={n_symbol_events}", flush=True)
    actual_bars_only(list(series.values()), min_bars=1,
                     context="s2_manual_portfolio.load_market_data")
    events.sort(key=lambda e: (e.fill_dt, e.symbol))
    return series, events, coverage


def load_margin_rates(session, start: date, end: date) -> tuple[dict[tuple[str, date], float], dict[str, float], dict[str, Any]]:
    """返回 (精确日率, 每品种已知最新率, 诊断)。"""
    rows = session.execute(text(
        "SELECT code, trade_date, margin_ratio FROM public.futures_rule "
        "WHERE trade_date >= :s AND trade_date <= :e "
        "AND upper(code) = ANY(:codes) AND margin_ratio IS NOT NULL"),
        {"s": start, "e": end,
         "codes": [_product(sym) for sym in S2_SYMBOLS]}).fetchall()
    exact: dict[tuple[str, date], float] = {}
    latest: dict[str, float] = {}
    latest_day: dict[str, date] = {}
    for code, day, raw in rows:
        rate = float(raw)
        if rate > 1.5:
            rate /= 100.0
        if not (math.isfinite(rate) and rate > 0):
            continue
        code = str(code).upper()
        exact[(code, day)] = rate
        if code not in latest_day or day > latest_day[code]:
            latest_day[code] = day
            latest[code] = rate
    diag = {
        "rows": len(rows),
        "first_day": str(min((r[1] for r in rows), default="")),
        "last_day": str(max((r[1] for r in rows), default="")),
        "products": len(latest),
        "latest_day": {k: str(v) for k, v in sorted(latest_day.items())},
    }
    return exact, latest, diag


def _product(symbol: str) -> str:
    return "".join(ch for ch in symbol if ch.isalpha()).upper()


def _stats(trades: Sequence[Mapping[str, Any]], *, capital: float,
           equity_curve: Sequence[float] | None = None) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "net": 0.0, "win": None, "pf": None, "dd": 0.0,
                "dd_pct": 0.0, "cost": 0.0, "gross": 0.0}
    ordered = sorted(trades, key=lambda t: str(t["exit_dt"]))
    pnl = [float(t["net"]) for t in ordered]
    eq = capital
    realized_curve = []
    for value in pnl:
        eq += value
        realized_curve.append(eq)
    curve = list(equity_curve) if equity_curve else realized_curve
    pos = sum(v for v in pnl if v > 0)
    neg = -sum(v for v in pnl if v < 0)
    wins = sum(v > 0 for v in pnl)
    losses = sum(v < 0 for v in pnl)
    planned = [float(t.get("planned_risk") or 0.0) for t in ordered]
    return {
        "n": len(pnl), "net": round(sum(pnl), 2),
        "win": round(win_rate(pnl), 4), "pf": round(profit_factor(pnl), 4) if profit_factor(pnl) is not None else None,
        "dd": round(max_drawdown(curve), 2), "dd_pct": round(max_drawdown_pct(curve), 4),
        "gross": round(sum(float(t["gross"]) for t in ordered), 2),
        "cost": round(sum(float(t["cost"]) for t in ordered), 2),
        "avg_win": round(pos / wins, 2) if wins else None,
        "avg_loss": round(-neg / losses, 2) if losses else None,
        "max_loss": round(min(pnl), 2),
        "planned_risk": round(sum(planned), 2),
        "net_per_risk": round(sum(pnl) / sum(planned), 4) if sum(planned) > 0 else None,
        "avg_planned_risk": round(sum(planned) / len(planned), 2),
        "n_loss_over_budget": sum(v < -float(t.get("risk_budget") or 0) - 1e-6
                                  for v, t in zip(pnl, ordered)),
        "max_margin": round(max(float(t.get("margin_at_entry") or 0.0) for t in ordered), 2),
        "avg_bars": round(sum(int(t["bars"]) for t in ordered) / len(ordered), 2),
        "final_equity": round(realized_curve[-1], 2),
    }


def _group_trades(trades: Sequence[Mapping[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in trades:
        value = str(trade[key])
        if key == "exit_dt":
            value = value[:4]
        out[value].append(dict(trade))
    return dict(sorted(out.items()))


def run_portfolio(
    series: Mapping[str, SymbolSeries],
    events: Sequence[EntryEvent],
    costs: CostBook,
    margin_exact: Mapping[tuple[str, date], float],
    margin_latest: Mapping[str, float],
    *,
    capital: float = 50_000.0,
    risk_budget: float = 1_000.0,
    margin_cap: float = 20_000.0,
    max_open: int = 1,
    slip_ticks: float = 1.0,
    margin_mode: str = "constant",
    constant_margin_rate: float = 0.15,
    selection: str = "symbol",
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按时间推进的组合回测。max_open>1 时同刻事件仍逐个检查并发与保证金。"""
    if max_open < 1:
        raise ValueError("max_open 必须 >= 1")
    if margin_mode not in ("constant", "strict"):
        raise ValueError("margin_mode 仅 constant/strict")
    if margin_mode == "constant" and not (0 < constant_margin_rate <= 2):
        raise ValueError("constant_margin_rate 必须在 (0, 2] 内")
    if selection not in ("symbol", "hist_atr"):
        raise ValueError("selection 仅 symbol/hist_atr")
    p = dict(S2_PRESET)
    if cfg:
        p.update(cfg)
    sl_atr = float(p["sl_atr"])
    trail_atr = float(p["trail_atr"])
    be_atr = float(p["be_atr"])
    max_bars = int(p["max_bars"])

    by_time: dict[np.datetime64, list[EntryEvent]] = defaultdict(list)
    for event in events:
        by_time[np.datetime64(event.fill_dt, "ns")].append(event)
    for rows in by_time.values():
        rows.sort(key=(lambda e: e.symbol) if selection == "symbol"
                  else (lambda e: (-e.hist_atr, e.symbol)))

    timeline = np.unique(np.concatenate([item.dt for item in series.values()]))
    open_trades: list[dict[str, Any]] = []
    closed: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    equity = float(capital)
    equity_curve: list[float] = []

    def close_trade(trade: dict[str, Any], idx: int, raw_exit: float, reason: str,
                    exit_dt: np.datetime64) -> None:
        nonlocal equity
        item = series[trade["symbol"]]
        exit_date = pd.Timestamp(exit_dt).date()
        entry_date = pd.Timestamp(trade["entry_dt"]).date()
        action = "CLOSE_TODAY" if entry_date == exit_date else "CLOSE_YEST"
        exit_leg = costs.leg(trade["symbol"], action, exit_date, raw_exit,
                             contract=trade["entry_contract"])
        lots = int(trade["lots"])
        gross = trade["side"] * (raw_exit - trade["entry_px"]) * trade["mult"] * lots
        slippage = slip_ticks * (trade["entry_tick"] + float(exit_leg["tick"])) * trade["mult"] * lots
        fee_open = float(trade["entry_leg"]["fee"]) * lots
        fee_close = float(exit_leg["fee"]) * lots
        cost = fee_open + fee_close + slippage
        net = gross - cost
        equity += net
        row = {
            **trade,
            "exit_dt": str(exit_dt), "exit_px": float(raw_exit), "reason": reason,
            "bars": int(idx - trade["fill_index"]), "gross": float(gross),
            "cost": float(cost), "net": float(net),
            "fee_open": fee_open, "fee_close": fee_close, "slippage": float(slippage),
            "exit_fee_as_of": exit_leg["fee_as_of"],
            "exit_requested_date": exit_leg["requested_date"],
            "exit_fell_back_to_current": bool(exit_leg["fell_back_to_current"]),
            "cost_fallback_legs": int(bool(trade["entry_leg"]["fell_back_to_current"]))
                                 + int(bool(exit_leg["fell_back_to_current"])),
        }
        closed.append(row)

    for now in timeline:
        # 若开盘已跳空穿过保护性止损，按开盘先释放额度，再允许同刻新信号入场。
        still_open: list[dict[str, Any]] = []
        for trade in open_trades:
            item = series[trade["symbol"]]
            idx = int(np.searchsorted(item.dt, now))
            if idx < len(item.dt) and item.dt[idx] == now and idx > trade["fill_index"]:
                open_px = float(item.open[idx])
                stop = float(trade["cur_stop"])
                gapped = open_px <= stop if trade["side"] > 0 else open_px >= stop
                if gapped:
                    close_trade(trade, idx, open_px, "TRAIL_GAP", now)
                    continue
            still_open.append(trade)
        open_trades = still_open

        # 其余入场在开盘时刻处理；若同根收盘才平仓，就不能在同根开盘重入。
        for event in by_time.get(now, []):
            if len(open_trades) >= max_open:
                skipped["max_open_block"] += 1
                continue
            if equity <= 0:
                skipped["equity_exhausted"] += 1
                continue
            item = series[event.symbol]
            if event.fill_index >= len(item.dt) - 1:
                skipped["no_exit_bar"] += 1
                continue
            try:
                entry_leg = costs.leg(event.symbol, "OPEN", pd.Timestamp(now).date(),
                                      event.fill_px)
                contract = entry_leg["contract"]
                mult = float(entry_leg["mult"])
                tick = float(entry_leg["tick"])
            except Exception as exc:  # noqa: BLE001 - 单事件失败必须可观测
                skipped[f"cost_error:{type(exc).__name__}"] += 1
                continue
            stop_distance = sl_atr * event.atr
            stop_px = event.fill_px - event.side * stop_distance
            try:
                close_today = costs.leg(event.symbol, "CLOSE_TODAY", pd.Timestamp(now).date(),
                                        stop_px, contract=contract)
                close_yest = costs.leg(event.symbol, "CLOSE_YEST", pd.Timestamp(now).date(),
                                       stop_px, contract=contract)
            except Exception as exc:  # noqa: BLE001
                skipped[f"cost_error:{type(exc).__name__}"] += 1
                continue
            # 跨日平仓可能按 CLOSE_YEST，预留取两种动作中更贵的一档。
            close_leg = max((close_today, close_yest),
                            key=lambda leg: float(leg["fee"]))
            reserve_per_lot = (float(entry_leg["fee"]) + float(close_leg["fee"])
                               + slip_ticks * (tick + float(close_leg["tick"])) * mult)
            risk_per_lot = stop_distance * mult + reserve_per_lot
            if risk_per_lot <= 0:
                skipped["invalid_risk_per_lot"] += 1
                continue
            lots_by_risk = int(math.floor(risk_budget / risk_per_lot))
            product = _product(event.symbol)
            if margin_mode == "strict":
                rate = margin_exact.get((product, pd.Timestamp(now).date()))
            else:
                rate = constant_margin_rate
            if rate is None or rate <= 0:
                skipped["margin_missing"] += 1
                continue
            margin_per_lot = event.fill_px * mult * rate
            lots_by_margin = int(math.floor(margin_cap / margin_per_lot))
            lots = min(lots_by_risk, lots_by_margin)
            if lots < 1:
                skipped["risk_or_margin_below_one_lot"] += 1
                continue
            planned_risk = lots * risk_per_lot
            margin_at_entry = lots * margin_per_lot
            margin_used = sum(float(t["margin_at_entry"]) for t in open_trades)
            if margin_at_entry > equity:
                skipped["insufficient_equity_for_margin"] += 1
                continue
            if (planned_risk > risk_budget + 1e-6
                    or margin_used + margin_at_entry > margin_cap + 1e-6):
                skipped["post_check_failed"] += 1
                continue
            open_trades.append({
                "symbol": event.symbol, "signal_index": event.signal_index,
                "fill_index": event.fill_index, "signal_dt": str(event.signal_dt),
                "entry_dt": str(now), "side": event.side,
                "entry_px": event.fill_px, "entry_contract": contract,
                "entry_leg": entry_leg, "entry_tick": tick, "mult": mult,
                "atr": event.atr, "lots": lots, "hist_atr": event.hist_atr,
                "init_stop": stop_px, "cur_stop": stop_px, "peak_px": event.fill_px,
                "be_done": False, "planned_risk": planned_risk,
                "risk_budget": risk_budget, "margin_at_entry": margin_at_entry,
                "margin_rate": rate,
                "margin_mode": "exact" if margin_mode == "strict" else "constant",
                "last_px": event.fill_px,
            })

        # 收盘时刻评估现有持仓；TRAIL 遇不利跳空按开盘价，不虚构止损价成交。
        remaining: list[dict[str, Any]] = []
        for trade in open_trades:
            item = series[trade["symbol"]]
            idx = int(np.searchsorted(item.dt, now))
            if idx >= len(item.dt) or item.dt[idx] != now or idx <= trade["fill_index"]:
                remaining.append(trade)
                continue
            px = float(item.close[idx])
            trade["last_px"] = px
            evx = {
                "exit_mode": "evx", "direction": "LONG" if trade["side"] > 0 else "SHORT",
                "entry_px": trade["entry_px"], "init_stop": trade["init_stop"],
                "atr": trade["atr"], "trail_atr": trail_atr, "be_atr": be_atr,
                "peak_px": trade["peak_px"], "be_done": trade["be_done"],
                "cur_stop": trade["cur_stop"], "max_bars": max_bars,
            }
            evx.update(update_evx_stop(evx, last_price=px))
            kind = decide_evx(evx, last_price=px, bars_held=idx - trade["fill_index"])
            if kind == "TRAIL":
                stop = float(evx["cur_stop"])
                open_px = float(item.open[idx])
                raw_exit = min(open_px, stop) if trade["side"] > 0 else max(open_px, stop)
                close_trade(trade, idx, raw_exit, "TRAIL", now)
            elif kind == "TIME":
                close_trade(trade, idx, px, "TIME", now)
            elif idx >= len(item.dt) - 1:
                close_trade(trade, idx, px, "EOD", now)
            else:
                trade.update({"peak_px": evx["peak_px"], "be_done": evx["be_done"],
                              "cur_stop": evx["cur_stop"]})
                remaining.append(trade)
        open_trades = remaining
        unrealized = sum(
            t["side"] * (float(t["last_px"]) - t["entry_px"]) * t["mult"] * t["lots"]
            for t in open_trades)
        equity_curve.append(equity + unrealized)

    # 正常路径已在各品种末根平仓；这里只做 fail-loud 兜底。
    if open_trades:
        raise RuntimeError(f"[fail-loud] 回测结束仍有 {len(open_trades)} 个未平仓交易")

    stats = _stats(closed, capital=capital, equity_curve=equity_curve)
    stats["skipped"] = dict(sorted(skipped.items()))
    stats["n_events"] = len(events)
    stats["n_cost_fallback_legs"] = sum(int(t["cost_fallback_legs"]) for t in closed)
    stats["n_margin_constant_trades"] = sum(t["margin_mode"] == "constant" for t in closed)
    yearly = {year: _stats(rows, capital=capital) for year, rows in _group_trades(closed, "exit_dt").items()}
    per_symbol = {sym: _stats(rows, capital=capital)["net"]
                  for sym, rows in _group_trades(closed, "symbol").items()}
    return {"stats": stats, "yearly": yearly, "per_symbol": per_symbol, "trades": closed}


def variant_from_result(name: str, params: dict[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    """转换为 A/B 框架 VariantRun 的字典形态。"""
    return {"name": name, "params": params, "stats": result["stats"],
            "per_symbol": result["per_symbol"], "yearly": result["yearly"]}

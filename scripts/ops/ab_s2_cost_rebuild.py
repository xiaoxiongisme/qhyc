"""S2 历史成本重建对照（CL-20261206-05，手工研究入口）。

同一信号、同一成交路径，只对比 legacy 静态成本与 historical_legs 逐日/逐合约/
逐开平腿成本。输出 JSON 含分年、分品种、费用与 fallback 诊断；不改变生产参数。
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

from app.core.db import session_scope
from app.data import barstore
from app.data.cost import fee_per_lot, fee_yuan_per_lot
from app.execution.roll_policy import select_real_contract
from app.research.trade_metrics import max_drawdown, profit_factor, win_rate
from app.strategies.five_min.engine import run_replay
from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS, attach_indicators
from app.strategies.five_min.signals import scan_signals

OUT_DIR = Path("/app/output/ab")


def _stats(trades):
    pnl = [float(t["pnl"]) for t in trades]
    eq, curve = 0.0, []
    for t in sorted(trades, key=lambda x: str(x.get("exit_dt"))):
        eq += float(t["pnl"])
        curve.append(eq)
    pf = profit_factor(pnl) if pnl else None
    return {"n": len(pnl), "net": round(sum(pnl), 2),
            "win": round(win_rate(pnl), 4) if pnl else None,
            "pf": round(pf, 4) if pf is not None else None,
            "dd": round(max_drawdown(curve), 2),
            "cost": round(sum(float(t["cost"]) for t in trades), 2)}


def _group(trades, key):
    out = defaultdict(list)
    for t in trades:
        out[str(t[key])[:4] if key == "exit_dt" else str(t[key])].append(t)
    return {k: _stats(v) for k, v in sorted(out.items())}


def run(start: date, end: date):
    all_legacy, all_hist = [], []
    per_symbol = {}
    with session_scope() as s:
        for sym in S2_SYMBOLS:
            bars = barstore.load(sym, freq="5m", caliber="continuous",
                                 start=start.isoformat(), end=end.isoformat())
            daily = barstore.load(sym, freq="daily", caliber="continuous",
                                  start=(start.replace(year=start.year - 2)).isoformat(),
                                  end=end.isoformat())
            if bars.empty:
                continue
            bars = bars.rename(columns={"ts": "dt"})
            daily = daily.rename(columns={"ts": "dt"})
            ctx = attach_indicators(bars, daily, S2_PRESET)
            sigs = scan_signals(ctx, S2_PRESET)
            spec = barstore.variety_spec(sym, as_of=end)
            common = dict(mult=float(spec["multiplier"]), tick=float(spec["tick_size"]),
                          fee_per_side=3.0, cfg=S2_PRESET)
            legacy = run_replay(ctx, sigs, sym, **common)
            cache = {}

            def resolver(action, on_date, price):
                key = (action, on_date, round(float(price), 8))
                if key not in cache:
                    contract, _ex, _changed, _main = select_real_contract(s, sym, on_date)
                    leg_spec = barstore.variety_spec(sym, as_of=on_date)
                    cost = fee_per_lot(
                        sym, action, contract=contract, on_date=on_date)
                    cache[key] = {
                        "fee": float(fee_yuan_per_lot(
                            sym, action, price, contract=contract, on_date=on_date)),
                        "tick": float(leg_spec["tick_size"]),
                        "mult": float(leg_spec["multiplier"]),
                        "contract": contract, "action": action,
                        "fee_as_of": str(cost.fee_as_of or on_date),
                        "requested_date": str(cost.requested_date or on_date),
                        "fell_back_to_current": bool(cost.fell_back_to_current),
                    }
                return cache[key]

            hist = run_replay(ctx, sigs, sym, **common, cost_resolver=resolver)
            all_legacy.extend(legacy)
            all_hist.extend(hist)
            per_symbol[sym] = {"legacy": _stats(legacy), "historical_legs": _stats(hist)}
            print(f"[s2-cost] {sym}: legacy={_stats(legacy)['net']:,.0f} "
                  f"historical={_stats(hist)['net']:,.0f}", flush=True)
    return {
        "window": {"start": str(start), "end": str(end)},
        "legacy": {**_stats(all_legacy), "yearly": _group(all_legacy, "exit_dt")},
        "historical_legs": {
            **_stats(all_hist), "yearly": _group(all_hist, "exit_dt"),
            "n_cross_contract_episodes": sum(
                bool(t.get("cost_legs")) and
                t["cost_legs"][0].get("contract") != t["cost_legs"][-1].get("contract")
                for t in all_hist),
            "n_cost_fallback_legs": sum(
                bool(leg.get("fell_back_to_current"))
                for t in all_hist for leg in (t.get("cost_legs") or [])),
        },
        "per_symbol": per_symbol,
        "note": "历史费率无生效行时由 dim_trading_cost 显式回退当前费率；不是完整历史费率复原。",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2020-01-01")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--tag", default="cl06-s2-cost")
    args = ap.parse_args()
    result = run(date.fromisoformat(args.start), date.fromisoformat(args.end))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"s2_{args.tag}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps({"legacy": result["legacy"], "historical_legs": result["historical_legs"]},
                     ensure_ascii=False, indent=1, default=str))
    print(path)


if __name__ == "__main__":
    main()

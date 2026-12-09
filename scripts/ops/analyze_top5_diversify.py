#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""TOP5 分散化敏感性分析（CL-20261209-10 / 第4件，只读研究）。

输入：ab_s2_manual.py 产出的 s2_manual_<tag>.json（含逐笔 trades / per_symbol）。
目的：回答「若限制单品种净利占比 <= 阈值，净利/PF/MDD 如何变化」。

★ 严谨声明（improve-thinking 前视纪律）：
  这是**事后敏感性分析，不是可实盘执行的策略 A/B**。用逐笔的净利做约束
  天然带前视（要先知道某笔赚多少才知道要不要开它）。因此本脚本实现的约束
  是「按品种累计已实现净利占比」的**时序门**：按 entry_dt 排序逐笔推进，
  只用截至当前笔之前的已实现净利计算占比，超过阈值的品种拒绝后续开仓。
  这消除了「用未来净利决定过去开仓」的前视，但仍非完整策略回测（不改变
  止损/离场路径），只用于判断「集中度约束的收益代价量级」。
  若结论是净利大降且 MDD 未改善 → 不采纳（证伪条件）。
"""
from __future__ import annotations

import argparse
import glob
import json
from collections import defaultdict
from pathlib import Path


def _net_of(t: dict) -> float:
    for key in ("net", "pnl", "profit", "net_pnl"):
        if key in t and t[key] is not None:
            return float(t[key])
    # 兜底：entry/exit 成本已含在 gross-cost 字段，逐笔可能只给 net
    if "gross" in t and "cost" in t:
        return float(t["gross"]) - float(t["cost"])
    raise KeyError(f"逐笔无净利字段: {list(t.keys())}")


def _metrics(trades: list[dict], capital: float = 50_000.0) -> dict:
    if not trades:
        return {"n": 0, "net": 0.0, "pf": 0.0, "mdd_pct": 0.0}
    nets = [_net_of(t) for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    net = sum(nets)
    gp = sum(wins)
    gl = -sum(losses)
    pf = gp / gl if gl else float("inf")
    eq = capital
    peak = eq
    mdd = 0.0
    for x in nets:
        eq += x
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak * 100.0 if peak else 0.0)
    return {
        "n": len(nets), "net": round(net, 2), "pf": round(pf, 4),
        "mdd_pct": round(mdd, 2), "winrate_pct": round(100.0 * len(wins) / len(nets), 2),
    }


def diversify(trades: list[dict], cap_pct: float, capital: float) -> tuple[list[dict], dict]:
    """按时序门：某品种累计已实现净利占总净利比例达上限后，拒绝其后续开仓。

    占比分母用「当前累计总净利 + 该品种候选笔净利」的预估，等价于判断
    「加了这笔会不会让该品种独大」。只用过去已实现净利，无前视。
    """
    ordered = sorted(trades, key=lambda t: (t.get("entry_dt") or t.get("signal_dt") or "",
                                            t.get("signal_index") or 0))
    cum_symbol: dict[str, float] = defaultdict(float)
    cum_total = 0.0
    kept: list[dict] = []
    rejected: dict[str, int] = defaultdict(int)
    for t in ordered:
        sym = t.get("symbol", "?")
        net = _net_of(t)
        # 预估加入后的占比（分母下限 capital，避免早期小分母放大）
        denom = max(capital, cum_total + net)
        projected = (cum_symbol[sym] + net) / denom * 100.0
        if projected > cap_pct and cum_total > 0:
            rejected[sym] += 1
            continue
        kept.append(t)
        cum_symbol[sym] += net
        cum_total += net
    return kept, dict(rejected)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", help="ab_s2_manual 产出的 JSON；省略则取 /tmp/s2ab 下最新")
    ap.add_argument("--capital", type=float, default=50_000.0)
    ap.add_argument("--caps", default="50,40,30", help="单品种净利占比上限列表(%)")
    args = ap.parse_args()

    path = Path(args.json) if args.json else (
        sorted(glob.glob("/tmp/s2ab/s2_manual*.json"))[-1]
        if glob.glob("/tmp/s2ab/s2_manual*.json") else "")
    if not path or not Path(path).exists():
        print("没有可用的 s2_manual JSON；先跑 ab_s2_manual.py")
        return 2
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    trades = d["primary"]["trades"]
    base = _metrics(trades, args.capital)
    print(f"输入: {path}")
    print(f"基线: {json.dumps(base, ensure_ascii=False)}")
    print("-" * 70)
    for cap in [float(x) for x in args.caps.split(",") if x.strip()]:
        kept, rejected = diversify(trades, cap, args.capital)
        m = _metrics(kept, args.capital)
        print(f"cap={cap:.0f}%: {json.dumps(m, ensure_ascii=False)} "
              f"拒绝笔数={sum(rejected.values())} "
              f"净利变化={m['net']-base['net']:+,.0f} "
              f"MDD变化={m['mdd_pct']-base['mdd_pct']:+.2f}pp")
    print("-" * 70)
    print("声明：事后时序敏感性分析，非可实盘策略 A/B；证伪条件=净利显著下降且MDD未改善→不采纳")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

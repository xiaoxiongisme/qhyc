# -*- coding: utf-8 -*-
"""S2 动态手数校准：sl_atr 止损分母单变量 A/B（CL-20261213-08）。

背景：S2 已实现动态以损定仓 lots=floor(R/(sl_atr*ATR*mult+成本))。
R 预算已由 CL-20261210-01 证伪（N19 回撤率等比缩放不敏感）。
本脚本只扫 sl_atr（每手风险分母，直接决定动态手数），同池同期同滑点，
用 ab_framework 四关判定。纯研究，不改生产参数。

信号生成仍用 S2_PRESET（sl_atr 经 run_portfolio 的 cfg 覆盖，只改止损宽度与定仓，
不改入场信号），保证单变量。
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import date
from pathlib import Path
from typing import Any

from app.core.db import session_scope
from app.research.ab_framework import VariantRun, evaluate, write_bundle
from app.research.s2_manual_portfolio import (
    CostBook, load_margin_rates, load_market_data, run_portfolio, variant_from_result,
)


def _default(value: Any):
    if hasattr(value, "item"):
        return value.item()
    return str(value)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2020-01-01")
    ap.add_argument("--end", default="2026-12-04")
    ap.add_argument("--capital", type=float, default=50_000.0)
    ap.add_argument("--risk", type=float, default=1_000.0)
    ap.add_argument("--margin-cap", type=float, default=20_000.0)
    ap.add_argument("--max-open", type=int, default=10)
    ap.add_argument("--slip-ticks", type=float, default=1.0)
    ap.add_argument("--margin-mode", default="constant")
    ap.add_argument("--margin-rate", type=float, default=0.15)
    ap.add_argument("--selection", default="symbol")
    ap.add_argument("--sl-attrs", default="1.5,1.75,2.0")
    ap.add_argument("--baseline-atr", type=float, default=1.75)
    ap.add_argument("--tag", default="slatr-calib")
    ap.add_argument("--output-dir", default="/app/output/ab")
    args = ap.parse_args()

    if not os.getenv("QHYC_GIT_SHA"):
        raise RuntimeError("必须显式设置 QHYC_GIT_SHA")
    sl_attrs = [float(x) for x in args.sl_attrs.split(",")]
    if len(sl_attrs) < 3:
        raise ValueError("sl_atr 至少 3 档（四关要求 min_param_points=3）")

    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with session_scope() as session:
        series, events, coverage = load_market_data(
            session, start, end, entry_price_mode="next_open")
        if not series or not events:
            raise RuntimeError("没有可用数据或入场事件")
        costs = CostBook(session)
        margin_exact, margin_latest, margin_diag = load_margin_rates(session, start, end)
        common = dict(
            capital=args.capital, risk_budget=args.risk, margin_cap=args.margin_cap,
            max_open=args.max_open, slip_ticks=args.slip_ticks,
            margin_mode=args.margin_mode, constant_margin_rate=args.margin_rate,
            selection=args.selection,
        )
        runs: dict[float, dict[str, Any]] = {}
        for sl in sl_attrs:
            print(f"[slatr] run sl_atr={sl:g}", flush=True)
            runs[sl] = run_portfolio(
                series, events, costs, margin_exact, margin_latest,
                cfg={"sl_atr": sl}, **common,
            )

    git_sha = os.getenv("QHYC_GIT_SHA", "unknown")
    data_asof = max(str(item.dt[-1])[:10] for item in series.values())
    data_version = {"git_sha": git_sha, "data_asof": data_asof,
                    "source": "l1_mkt.bar_5m continuous + daily_bar + dim_trading_cost + futures_rule"}

    params = {**vars(args)}
    def mk(sl: float) -> VariantRun:
        return VariantRun(**variant_from_result(
            f"slatr_{sl:g}", {**params, "sl_atr": sl}, runs[sl]))

    baseline = mk(args.baseline_atr)
    candidates = [mk(sl) for sl in sl_attrs if sl != args.baseline_atr]
    report = evaluate(
        study="S2 动态手数校准 sl_atr 单变量",
        window={"start": str(start), "end": str(end)},
        data_version=data_version, baseline=baseline, candidates=candidates,
        tuned_param="sl_atr", pool_size=len(series),
        notes=[
            "信号生成仍用 S2_PRESET；sl_atr 经 cfg 只覆盖止损宽度与定仓，不改入场信号（单变量）。",
            "R=1000 固定（CL-20261210-01 维持），margin_cap=2万、max_open=10 沿用当前预设。",
            "四关threshold默认；net_per_risk 同步核对（N19/N41 教训：效率不劣化才采纳）。",
        ],
    )
    bundle_dir = write_bundle(report, out_dir / "bundles" / f"s2_sl_atr_{args.tag}")

    payload = {
        "study": "s2_dynamic_lot_slatr_calibration",
        "window": {"start": str(start), "end": str(end)},
        "params": params,
        "data_version": data_version,
        "coverage": coverage,
        "margin_diag": margin_diag,
        "runs": {f"{sl:g}": runs[sl] for sl in sl_attrs},
        "ab_verdict": report.verdict,
        "bundle": str(bundle_dir),
    }
    out_path = out_dir / f"s2_sl_atr_{args.tag}.json"
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=_default),
                        encoding="utf-8")

    summary = {
        "output": str(out_path), "bundle": str(bundle_dir), "verdict": report.verdict,
        "runs": {f"{sl:g}": runs[sl]["stats"] for sl in sl_attrs},
        "gates": {c.name: {k: v.status for k, v in g.items()}
                  for c in candidates for g in [report.gates[c.name]]},
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=_default))


if __name__ == "__main__":
    main()

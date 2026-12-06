# -*- coding: utf-8 -*-
"""S2 人工信号口径回测入口（CL-20261206-06）。

用户口径：5 万资金、单笔风险预算 1000 元、保证金上限 2 万、最多同时 1 笔；
盘前候选不参与撮合，正式 5m 信号后下一根开盘代理人工成交，每边 1 跳不利滑点。

默认输出：
- s2_manual_<tag>.json：主结果 + 风险/滑点/选择规则敏感性 + 逐笔;
- bundles/s2_manual_<tag>/：复用 A/B 四关框架（R500 基线 vs R750/1000/1250）。

历史保证金 2023 年前无真源。默认 constant 使用显式固定假设率（默认15%），
避免把期末费率回填早期造成前视；--margin-mode strict 只使用当日真实率，
缺保证金日的入场直接拒绝。两者不可混称。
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

try:
    from app.research.s2_manual_portfolio import (
        CostBook, load_margin_rates, load_market_data, run_portfolio, variant_from_result,
    )
except ImportError:  # 研究文件以 /tmp 单文件注入容器时
    from s2_manual_portfolio import (  # type: ignore
        CostBook, load_margin_rates, load_market_data, run_portfolio, variant_from_result,
    )


def _json_default(value: Any):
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
    ap.add_argument("--max-open", type=int, default=1)
    ap.add_argument("--slip-ticks", type=float, default=1.0)
    ap.add_argument("--entry-price-mode", choices=("next_open", "signal_close"),
                    default="next_open",
                    help="next_open=下一根开盘(默认保守,含跳空); signal_close=信号bar收盘(对齐实盘限价代理)")
    ap.add_argument("--margin-mode", choices=("constant", "strict"), default="constant")
    ap.add_argument("--margin-rate", type=float, default=0.15,
                    help="constant 模式的固定保证金率假设，默认 0.15=15%%")
    ap.add_argument("--selection", choices=("symbol", "hist_atr"), default="symbol")
    ap.add_argument("--tag", default="50k-r1000-m20k-o1")
    ap.add_argument("--output-dir", default="/app/output/ab")
    ap.add_argument("--no-sensitivity", action="store_true")
    args = ap.parse_args()

    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    if end < start:
        raise ValueError("end 必须 >= start")
    if not os.getenv("QHYC_GIT_SHA"):
        raise RuntimeError("必须显式设置 QHYC_GIT_SHA，禁止用 unknown 通过数据版本关")
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with session_scope() as session:
        series, events, coverage = load_market_data(
            session, start, end, entry_price_mode=args.entry_price_mode)
        if not series or not events:
            raise RuntimeError("没有可用数据或入场事件")
        costs = CostBook(session)
        margin_exact, margin_latest, margin_diag = load_margin_rates(session, start, end)
        common = dict(
            capital=args.capital, margin_cap=args.margin_cap, max_open=args.max_open,
            slip_ticks=args.slip_ticks, margin_mode=args.margin_mode,
            constant_margin_rate=args.margin_rate, selection=args.selection,
        )

        def run_one(risk: float, slip: float, selection: str) -> dict[str, Any]:
            print(f"[s2-manual] run risk={risk:g} slip={slip:g} selection={selection}", flush=True)
            return run_portfolio(
                series, events, costs, margin_exact, margin_latest,
                risk_budget=risk, slip_ticks=slip, selection=selection, **{k: v for k, v in common.items()
                                                                          if k not in ("slip_ticks", "selection")},
            )

        primary = run_one(args.risk, args.slip_ticks, args.selection)
        risk_runs: dict[str, Any] = {}
        slip_runs: dict[str, Any] = {}
        selection_runs: dict[str, Any] = {}
        if not args.no_sensitivity:
            for risk in (args.risk * 0.5, args.risk * 0.75, args.risk, args.risk * 1.25):
                risk_runs[f"r{risk:g}"] = run_one(risk, args.slip_ticks, args.selection)
            for slip in (0.0, 1.0, 2.0, 3.0):
                slip_runs[f"s{slip:g}"] = run_one(args.risk, slip, args.selection)
            other = "hist_atr" if args.selection == "symbol" else "symbol"
            selection_runs[other] = run_one(args.risk, args.slip_ticks, other)

    git_sha = os.getenv("QHYC_GIT_SHA", "unknown")
    data_asof = max(str(item.dt[-1])[:10] for item in series.values())
    payload: dict[str, Any] = {
        "study": "s2_manual_execution_proxy",
        "window": {"start": str(start), "end": str(end)},
        "params": {**vars(args), "margin_mode": args.margin_mode},
        "data_version": {"git_sha": git_sha, "data_asof": data_asof,
                         "source": "l1_mkt.bar_5m continuous + daily_bar + dim_trading_cost + futures_rule"},
        "coverage": coverage,
        "margin_diag": margin_diag,
        "primary": primary,
        "risk_sensitivity": risk_runs,
        "slip_sensitivity": slip_runs,
        "selection_sensitivity": selection_runs,
        "notes": [
            ("成交价口径=" + args.entry_price_mode + "：" +
             ("信号后下一根5m开盘成交，含开盘跳空，保守口径。" if args.entry_price_mode == "next_open"
              else "信号bar收盘价成交，与实盘manual.py限价代理对齐，不含跳空、系统性偏乐观。") +
             "两种口径不可混用；实盘代理口径与默认回测口径不同，真实对账以用户上传成交记录为准。"),
            "人工执行代理：不是真实人工成交记录。",
            "单笔预算包含1.75ATR初损、开平手续费和两边滑点；不利跳空可能突破预算。",
            "保证金strict只使用当日futures_rule；constant使用显式固定假设率，避免期末费率回填早期的前视。",
            "初损沿用S2回测口径：入场当根不评估；真实人工保护单可能同根触发，属于残留执行差异。",
            "开平冻结同一真实合约；连续价信号与真实合约成本/保证金组合仍是代理口径。",
            "盘前候选池不参与撮合；max_open=1时同刻多信号按selection规则确定性择一。",
        ],
    }
    json_path = out_dir / f"s2_manual_{args.tag}.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=_json_default),
                         encoding="utf-8")

    bundle_note = "未运行敏感性，四关参数点不足。"
    if risk_runs:
        base_params = {**common, "risk_budget": args.risk * 0.5}
        base = VariantRun(**variant_from_result("manual_r0500", base_params, risk_runs[f"r{args.risk * 0.5:g}"]))
        candidates = []
        for risk in (args.risk * 0.75, args.risk, args.risk * 1.25):
            key = f"r{risk:g}"
            candidates.append(VariantRun(**variant_from_result(
                f"manual_{key}", {**common, "risk_budget": risk}, risk_runs[key])))
        report = evaluate(
            study="S2 人工口径风险预算敏感性",
            window={"start": str(start), "end": str(end)},
            data_version=payload["data_version"], baseline=base, candidates=candidates,
            tuned_param="risk_budget", pool_size=len(series),
            notes=payload["notes"] + [
                "四关沿用通用A/B语义：只判断相对R500是否单调改善；它不是R1000附近稳健性的专门判据。",
                "R1000是否值得采用须同时看原始风险/滑点敏感性曲线，不能只看bundle verdict。",
            ],
        )
        bundle_dir = write_bundle(report, out_dir / "bundles" / f"s2_manual_{args.tag}")
        bundle_note = f"bundle={bundle_dir} verdict={report.verdict}"

    summary = {
        "output": str(json_path), "bundle": bundle_note,
        "primary": payload["primary"]["stats"],
        "margin_diag": margin_diag,
        "risk_sensitivity": {k: v["stats"] for k, v in risk_runs.items()},
        "slip_sensitivity": {k: v["stats"] for k, v in slip_runs.items()},
        "selection_sensitivity": {k: v["stats"] for k, v in selection_runs.items()},
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=_json_default))


if __name__ == "__main__":
    main()

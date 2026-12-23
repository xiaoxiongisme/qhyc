# -*- coding: utf-8 -*-
"""CL-20261223-06：把 plf 基准汇总统计注入 l3_ref（仅汇总，禁止写入逐根 K 线）。

两种用法
--------
1) 与 flow_backtest.py 内存管道联动（--inject-baseline 自动调用）：
     plf-cli history ... | flow_backtest.py --bars-stdin \
         --multi-preset flow_15pct_plf,flow_20pct_plf --inject-baseline

2) 注入已产出的纯汇总 JSON：
     python scripts/ops/inject_flow_plf_baseline.py --input /tmp/flow_plf_summary.json --apply

JSON 结构（不含逐根 K 线）：
    {"presets": {"flow_15pct_plf": {..., "compare": {...}, "pervar": [...]}}}
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session as SASession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pgconn import add_conn_args, conn_from_args  # noqa: E402

_VALID_WINDOWS = ("B0", "A_only", "B_only", "A_plus_B")
_FORBIDDEN_KEYS = ("bars", "close", "open", "high", "low", "volume", "ohlc")


def _check_no_raw_bars(payload: dict) -> None:
    """硬闸：拒绝任何顶层逐根行情字段，防误把 K 线写进基准表。"""
    bad = [k for k in payload if k in _FORBIDDEN_KEYS]
    if bad:
        raise ValueError(f"[fail-loud] 注入载荷含逐根行情键 {bad}；禁止落盘 K 线")
    for pv in payload.get("pervar") or []:
        if any(k in pv for k in ("close", "open", "high", "low", "prices", "timestamps")):
            raise ValueError("[fail-loud] pervar 含逐根行情字段")


def inject_baseline(engine, payload: dict, *, apply: bool = True) -> dict:
    """写入总体四象限与逐品种汇总；返回写入行数。"""
    presets = payload.get("presets")
    if not isinstance(presets, dict) or not presets:
        raise ValueError("[fail-loud] 注入载荷需含非空 presets 字典")
    if payload.get("valuation_basis") != "ideal_segment":
        raise ValueError("[fail-loud] 仅接受 valuation_basis=ideal_segment 的汇总")

    n_main = n_pervar = 0
    with SASession(engine) as s:
        for key, item in presets.items():
            _check_no_raw_bars(item)
            if item.get("preset") != key or item.get("data_source") != "plf":
                raise ValueError(f"[fail-loud] preset 键或 data_source 不一致: {key}")
            cmp = item["compare"]
            src = item.get("bars_source", "plf_mi_stdin_memory")
            w_start, w_end = item["start"], item["end"]
            total_bars, products = int(item["total_bars"]), int(item["products"])
            blocked = int(cmp.get("blocked_by_B", 0))
            note = ("CL-20261223-06 内存管道注入；逐根K线未落盘；"
                    "ideal_segment 等权单利非可实盘净值")
            for win in _VALID_WINDOWS:
                st = cmp[win]
                cov = st.get("coverage")
                s.execute(text("""
                    INSERT INTO l3_ref.flow_plf_baseline (
                        preset_key, window_key, n_segments, coverage_pct, total_bars, products,
                        cum_return_pct, mean_return_pct, median_return_pct, win_rate,
                        max_single_pct, min_single_pct, equity_dd_ratio, blocked_by_B,
                        source_label, valuation_basis, window_start, window_end, note)
                    VALUES (
                        :preset_key, :window_key, :n_segments, :coverage_pct, :total_bars, :products,
                        :cum_return_pct, :mean_return_pct, :median_return_pct, :win_rate,
                        :max_single_pct, :min_single_pct, :equity_dd_ratio, :blocked_by_B,
                        :source_label, 'ideal_segment', :window_start, :window_end, :note)
                    ON CONFLICT (preset_key, window_key) DO UPDATE SET
                        n_segments       = EXCLUDED.n_segments,
                        coverage_pct     = EXCLUDED.coverage_pct,
                        total_bars       = EXCLUDED.total_bars,
                        products         = EXCLUDED.products,
                        cum_return_pct   = EXCLUDED.cum_return_pct,
                        mean_return_pct  = EXCLUDED.mean_return_pct,
                        median_return_pct= EXCLUDED.median_return_pct,
                        win_rate         = EXCLUDED.win_rate,
                        max_single_pct   = EXCLUDED.max_single_pct,
                        min_single_pct   = EXCLUDED.min_single_pct,
                        equity_dd_ratio  = EXCLUDED.equity_dd_ratio,
                        blocked_by_B     = EXCLUDED.blocked_by_B,
                        source_label     = EXCLUDED.source_label,
                        window_start     = EXCLUDED.window_start,
                        window_end       = EXCLUDED.window_end,
                        note             = EXCLUDED.note,
                        injected_at      = now()
                """), {
                    "preset_key": key, "window_key": win,
                    "n_segments": int(st["n"]),
                    "coverage_pct": None if cov is None else round(float(cov) * 100.0, 4),
                    "total_bars": total_bars, "products": products,
                    "cum_return_pct": round(float(st["cum_return_pct"]), 4),
                    "mean_return_pct": round(float(st["mean_return_pct"]), 4),
                    "median_return_pct": round(float(st["median_return_pct"]), 4),
                    "win_rate": round(float(st["win_rate"]), 6),
                    "max_single_pct": round(float(st["max_single_pct"]), 4),
                    "min_single_pct": round(float(st["min_single_pct"]), 4),
                    "equity_dd_ratio": (None if st.get("equity_drawdown_ratio") is None
                                        else round(float(st["equity_drawdown_ratio"]), 6)),
                    "blocked_by_B": blocked,
                    "source_label": src[:200],
                    "window_start": w_start, "window_end": w_end,
                    "note": note,
                })
                n_main += 1
            for pv in item.get("pervar") or []:
                s.execute(text("""
                    INSERT INTO l3_ref.flow_plf_baseline_pervar (
                        preset_key, product, bars, n_segments, coverage_pct,
                        avg_return_pct, max_return_pct, avg_er, avg_bars, source_label)
                    VALUES (
                        :preset_key, :product, :bars, :n_segments, :coverage_pct,
                        :avg_return_pct, :max_return_pct, :avg_er, :avg_bars, :source_label)
                    ON CONFLICT (preset_key, product) DO UPDATE SET
                        bars           = EXCLUDED.bars,
                        n_segments     = EXCLUDED.n_segments,
                        coverage_pct   = EXCLUDED.coverage_pct,
                        avg_return_pct = EXCLUDED.avg_return_pct,
                        max_return_pct = EXCLUDED.max_return_pct,
                        avg_er         = EXCLUDED.avg_er,
                        avg_bars       = EXCLUDED.avg_bars,
                        source_label   = EXCLUDED.source_label,
                        injected_at    = now()
                """), {
                    "preset_key": key, "product": pv["product"],
                    "bars": int(pv["bars"]), "n_segments": int(pv["n_segments"]),
                    "coverage_pct": round(float(pv["coverage_pct"]), 4),
                    "avg_return_pct": round(float(pv["avg_return_pct"]), 4),
                    "max_return_pct": round(float(pv["max_return_pct"]), 4),
                    "avg_er": round(float(pv["avg_er"]), 6),
                    "avg_bars": round(float(pv["avg_bars"]), 4),
                    "source_label": src[:200],
                })
                n_pervar += 1
        if not apply:
            s.rollback()
        else:
            s.commit()
    return {"main_rows": n_main, "pervar_rows": n_pervar, "applied": apply}


def main() -> int:
    ap = argparse.ArgumentParser(description="plf 基准汇总统计注入（仅汇总，不含逐根K线）")
    add_conn_args(ap)
    ap.add_argument("--input", default="-", help="汇总 JSON 路径；'-'=stdin")
    ap.add_argument("--apply", action="store_true", help="实际写库（默认 dry-run）")
    args = ap.parse_args()
    raw = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
    payload = json.loads(raw)
    d = conn_from_args(args)
    url = (f"postgresql+psycopg2://{quote(d['user'])}:{quote(d['password'])}"
           f"@{d['host']}:{d['port']}/{d['dbname']}")
    engine = create_engine(url, pool_pre_ping=True)
    try:
        res = inject_baseline(engine, payload, apply=args.apply)
    finally:
        engine.dispose()
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

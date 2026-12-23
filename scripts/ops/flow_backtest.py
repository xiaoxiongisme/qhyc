# -*- coding: utf-8 -*-
"""CL-20261223-05：流畅趋势 + 路径 A/B 叠加研究回测入口（只读，不下单）。

用法
----
    # 生产服务器 888 会话网格（对照口径）
    python scripts/ops/flow_backtest.py --preset flow_15pct_server --start 2020-01-01 --out /tmp/flow_ab.json

    # 盘立方 MI 对齐 CSV（columns: product,bucket,close）——盘立方基准
    python scripts/ops/flow_backtest.py --preset flow_15pct_plf --bars-csv /tmp/plf_mi_hourly.csv --out /tmp/flow_ab_plf.json

⚠️ 输出恒标注 ``valuation_basis='ideal_segment'``：等权单利、段重叠、未扣手续费滑点，
   不是可实盘净值；本脚本不写任何生产信号表、不调用执行层。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import quote

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session as SASession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pgconn import add_conn_args, conn_from_args  # noqa: E402
from app.strategies.flow.data import (  # noqa: E402
    load_gap_profile, load_hourly_bars, load_margin_rates,
    load_roll_events, load_trading_days, load_whitelist,
)
from app.strategies.flow.evaluator import compare_paths  # noqa: E402
from app.strategies.flow.params import (  # noqa: E402
    PRESET_FLOW_15_PLF, PRESET_FLOW_15_SERVER, PRESET_FLOW_20_PLF,
    PRESET_FLOW_40_CAPITAL,
)
from app.strategies.flow.roll_overlay import overlay_segments  # noqa: E402
from app.strategies.flow.segments import scan_flow_segments  # noqa: E402

PRESETS = {
    "flow_15pct_plf": PRESET_FLOW_15_PLF,
    "flow_20pct_plf": PRESET_FLOW_20_PLF,
    "flow_40pct_capital": PRESET_FLOW_40_CAPITAL,
    "flow_15pct_server": PRESET_FLOW_15_SERVER,
}


def _date(v) -> date:
    return v.date() if hasattr(v, "date") else date.fromisoformat(str(v)[:10])


def main() -> int:
    ap = argparse.ArgumentParser(description="流畅趋势 + 路径 A/B 叠加只读研究回测")
    add_conn_args(ap)
    ap.add_argument("--preset", choices=sorted(PRESETS), default="flow_15pct_server")
    ap.add_argument("--bars-csv", default=None,
                    help="外部对齐小时收盘 CSV（product,bucket,close）；默认读生产 l1_mkt.bar_60m")
    ap.add_argument("--start", type=date.fromisoformat, default=date(2017, 1, 1))
    ap.add_argument("--end", type=date.fromisoformat, default=None)
    ap.add_argument("--out", default=None, help="JSON 输出路径；不传则打到 stdout")
    args = ap.parse_args()

    params = PRESETS[args.preset]
    if args.bars_csv and params.data_source != "plf":
        raise ValueError("[fail-loud] --bars-csv 用于盘立方基准，请选 *_plf 预设")
    if not args.bars_csv and params.data_source == "plf":
        raise ValueError("[fail-loud] plf 基准必须提供 --bars-csv；"
                         "服务器 l1_mkt.bar_60m 是 888 口径，不可冒充盘立方基准")

    d = conn_from_args(args)
    url = (f"postgresql+psycopg2://{quote(d['user'])}:{quote(d['password'])}"
           f"@{d['host']}:{d['port']}/{d['dbname']}")
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with SASession(engine) as s:
            whitelist = load_whitelist(s)
            margins = load_margin_rates(s, whitelist)
            gap_profile = load_gap_profile(s, whitelist)
            trading_days = load_trading_days(s, args.start, args.end)
            roll_events = load_roll_events(s, whitelist, args.start, args.end)
            if args.bars_csv:
                raw = pd.read_csv(args.bars_csv)
                if not {"product", "bucket", "close"}.issubset(raw.columns):
                    raise ValueError("[fail-loud] --bars-csv 需含 product,bucket,close 列")
                raw = raw[raw["product"].isin(whitelist)]
                raw["bucket"] = pd.to_datetime(raw["bucket"])
                raw["close"] = raw["close"].astype(float)
                raw["_date"] = raw["bucket"].dt.date
                if args.start:
                    raw = raw[raw["_date"] >= args.start]
                if args.end:
                    raw = raw[raw["_date"] <= args.end]
                by_prod = {p: g.sort_values("bucket") for p, g in raw.groupby("product")}
                total_bars = len(raw)
            else:
                by_prod = {}
                total_bars = 0
                for prod in whitelist:
                    df = load_hourly_bars(s, f"{prod}888", args.start, args.end)
                    if not df.empty:
                        df["_date"] = df["bucket"].dt.date
                        by_prod[prod] = df
                        total_bars += len(df)
        missing = [p for p in whitelist if p not in margins or p not in gap_profile]
        if missing:
            raise RuntimeError(
                f"[fail-loud] 保证金率/分档画像缺失：{missing}；"
                "请执行 scripts/ops/build_flow_gap_profile.py --apply")
    finally:
        engine.dispose()

    all_segments = []
    for prod, df in sorted(by_prod.items()):
        all_segments.extend(scan_flow_segments(
            df["close"].to_numpy(float), params, prod,
            margin_rate=margins[prod],
            timestamps=list(df["bucket"]),
        ))
    overlay = overlay_segments(
        all_segments, roll_events, trading_days, gap_profile, params,
        margin_overrides=margins,
    )
    cmp = compare_paths(all_segments, overlay, total_bars=total_bars)
    out = {
        "valuation_basis": "ideal_segment",
        "NOTE": "等权单利、段可能重叠、未扣手续费滑点，不是可实盘净值",
        "preset": args.preset,
        "data_source": params.data_source,
        "bars_source": args.bars_csv or "l1_mkt.bar_60m(session_grid)",
        "start": str(args.start), "end": str(args.end),
        "total_bars": total_bars,
        "products": len(by_prod),
        "compare": cmp,
        "blocked_reasons": dict(Counter(b["reason"] for b in overlay.blocked)),
        "params": params.as_dict(),
    }
    txt = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(txt, encoding="utf-8")
        print(f"[flow-backtest] 已写入 {args.out} | 基准段数={cmp['B0']['n']} "
              f"A+B段数={cmp['A_plus_B']['n']} | {out['valuation_basis']}")
    else:
        print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

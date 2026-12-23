# -*- coding: utf-8 -*-
"""CL-20261223-05 / 06：流畅趋势 + 路径 A/B 叠加研究回测入口（只读，不下单）。

用法
----
    # 生产服务器 888 会话网格（对照口径）
    python scripts/ops/flow_backtest.py --preset flow_15pct_server --start 2020-01-01 --out /tmp/flow_ab.json

    # 盘立方 MI 内存管道（CL-20261223-06，推荐；逐根 K 线不落盘）
    # stdin 行格式：H|product|end_time+1(UTC epoch 秒)|close
    plf-cli history ... | python scripts/ops/flow_backtest.py --bars-stdin \
        --multi-preset flow_15pct_plf,flow_20pct_plf --inject-baseline

    # 盘立方 MI 对齐 CSV（columns: product,bucket,close）——仅用于已有合规数据
    python scripts/ops/flow_backtest.py --preset flow_15pct_plf --bars-csv /tmp/plf_mi_hourly.csv --out /tmp/flow_ab_plf.json

⚠️ 输出恒标注 ``valuation_basis='ideal_segment'``：等权单利、段重叠、未扣手续费滑点，
   不是可实盘净值；本脚本不写任何生产信号表、不调用执行层、不落盘逐根 K 线。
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


#: 盘立方 MI 会话网格标签（与服务器 l1_mkt.bar_60m 一致；
#: 早期约 718 个交易日存在 09:30/10:45/13:45/14:45 非网格切桶，须按基准口径剔除）
PLF_MAIN_GRID = frozenset(
    {"10:00", "11:15", "14:15", "15:00", "22:00", "23:00", "23:30",
     "00:00", "01:00", "02:00", "02:30"})


def _load_bars_stdin(*, main_grid_only: bool = False) -> tuple[pd.DataFrame, int]:
    """从 stdin 读盘立方 MI 小时线内存管道；格式 H|product|end_time+1(UTC epoch 秒)|close。

    ⚠️ 逐根 K 线只驻留内存，绝不写盘、不进输出 JSON、不进数据库。
    返回 ``(会话网格 DataFrame, 被剔除的非网格根数)``。
    """
    rows = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if not line.startswith("H|"):
            raise ValueError(f"[fail-loud] --bars-stdin 仅接受 H| 行，收到 {line[:16]!r}")
        p = line.split("|")
        if len(p) < 4:
            raise ValueError("[fail-loud] H| 行需 4 段：H|product|epoch|close")
        rows.append((p[1].strip(), int(p[2]), float(p[3])))
    if not rows:
        raise ValueError("[fail-loud] --bars-stdin 无有效 H| 行")
    df = pd.DataFrame(rows, columns=["product", "_epoch", "close"])
    # 盘立方 end_time+1 是收盘时刻的 UTC epoch；转北京时间得到会话网格标签
    df["bucket"] = (pd.to_datetime(df["_epoch"], unit="s", utc=True)
                    .dt.tz_convert("Asia/Shanghai").dt.tz_localize(None))
    df = df.drop(columns=["_epoch"])
    n_off_grid = 0
    if main_grid_only:
        off = ~df["bucket"].dt.strftime("%H:%M").isin(PLF_MAIN_GRID)
        n_off_grid = int(off.sum())
        df = df[~off]
    return df, n_off_grid


def _pervar_stats(all_segments, by_prod: dict[str, pd.DataFrame]) -> list[dict]:
    """逐品种汇总统计（仅汇总，无逐根行情）。"""
    by_p: dict[str, list] = {}
    for s in all_segments:
        by_p.setdefault(s.product, []).append(s)
    rows = []
    for prod, df in sorted(by_prod.items()):
        ss = by_p.get(prod, [])
        rets = [float(s.return_pct) * 100.0 for s in ss]
        rows.append({
            "product": prod,
            "bars": int(len(df)),
            "n_segments": len(ss),
            "coverage_pct": (sum(s.bars for s in ss) / len(df) * 100.0) if ss else 0.0,
            "avg_return_pct": float(sum(rets) / len(rets)) if rets else 0.0,
            "max_return_pct": float(max(rets)) if rets else 0.0,
            "avg_er": (sum(s.er for s in ss) / len(ss)) if ss else 0.0,
            "avg_bars": (sum(s.bars for s in ss) / len(ss)) if ss else 0.0,
        })
    return rows


def _run_one(key: str, *, by_prod: dict[str, pd.DataFrame], raw: pd.DataFrame,
             margins: dict, roll_events, trading_days, gap_profile: dict,
             args, bars_source: str, missing_price_events: list[dict]) -> dict:
    params = PRESETS[key]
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
        fail_closed_on_missing_price=(args.roll_price_missing == "exclude"),
    )
    cmp = compare_paths(all_segments, overlay, total_bars=len(raw))
    return {
        "valuation_basis": "ideal_segment",
        "NOTE": "等权单利、段可能重叠、未扣手续费滑点，不是可实盘净值",
        "preset": key,
        "data_source": params.data_source,
        "bars_source": bars_source,
        "start": str(args.start), "end": str(args.end or "latest"),
        "total_bars": int(len(raw)),
        "products": len(by_prod),
        "compare": cmp,
        "blocked_reasons": dict(Counter(b["reason"] for b in overlay.blocked)),
        "pervar": _pervar_stats(all_segments, by_prod),
        "data_quality": {
            "roll_price_missing_policy": args.roll_price_missing,
            "roll_price_missing_events": missing_price_events,
            "segments_excluded_roll_price_missing":
                sum(1 for b in overlay.blocked if b["reason"] == "ROLL_PRICE_MISSING"),
        },
        "params": params.as_dict(),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="流畅趋势 + 路径 A/B 叠加只读研究回测")
    add_conn_args(ap)
    ap.add_argument("--preset", choices=sorted(PRESETS), default="flow_15pct_server")
    ap.add_argument("--multi-preset", default=None,
                    help="逗号分隔多个预设（覆盖 --preset），与 --bars-stdin 配套一次读管道")
    ap.add_argument("--bars-stdin", action="store_true",
                    help="从 stdin 读内存管道 H|product|end_time+1|close（逐根K线不落盘）")
    ap.add_argument("--bars-csv", default=None,
                    help="外部对齐小时收盘 CSV（product,bucket,close）；默认读生产 l1_mkt.bar_60m")
    ap.add_argument("--start", type=date.fromisoformat, default=date(2017, 1, 1))
    ap.add_argument("--end", type=date.fromisoformat, default=None)
    ap.add_argument("--out", default=None, help="JSON 输出路径（仅汇总统计）；不传则打到 stdout")
    ap.add_argument("--inject-baseline", action="store_true",
                    help="将 plf 基准汇总统计注入 l3_ref.flow_plf_baseline（仅汇总，不含K线）")
    ap.add_argument("--roll-price-missing", choices=("fail", "exclude"), default="fail",
                    help="换月事件缺新旧合约收盘价时：fail=抛错(默认)；"
                         "exclude=不臆造价差并 fail-closed 剔除受影响段（仅在输出显式记录）")
    ap.add_argument("--main-grid-only", action="store_true",
                    help="仅保留 11 个会话网格时刻（默认不过滤，与 b103 锁定基准一致）")
    args = ap.parse_args()

    keys = ([k.strip() for k in args.multi_preset.split(",") if k.strip()]
            if args.multi_preset else [args.preset])
    if not keys or any(k not in PRESETS for k in keys):
        raise ValueError(f"[fail-loud] 未知 preset: {keys}")
    if args.bars_stdin and args.bars_csv:
        raise ValueError("[fail-loud] --bars-stdin 与 --bars-csv 互斥")
    if any(PRESETS[k].data_source != "plf" for k in keys) and (args.bars_stdin or args.bars_csv):
        raise ValueError("[fail-loud] --bars-stdin/--bars-csv 仅用于 *_plf 预设")
    if any(PRESETS[k].data_source == "plf" for k in keys) and not (args.bars_stdin or args.bars_csv):
        raise ValueError("[fail-loud] plf 基准必须提供内存管道 --bars-stdin 或 --bars-csv；"
                         "服务器 l1_mkt.bar_60m 是 888 口径，不可冒充盘立方基准")
    if args.inject_baseline and any(PRESETS[k].data_source != "plf" for k in keys):
        raise ValueError("[fail-loud] --inject-baseline 仅允许 plf 预设")

    d = conn_from_args(args)
    url = (f"postgresql+psycopg2://{quote(d['user'])}:{quote(d['password'])}"
           f"@{d['host']}:{d['port']}/{d['dbname']}")
    engine = create_engine(url, pool_pre_ping=True)
    n_off_grid = 0
    try:
        with SASession(engine) as s:
            whitelist = load_whitelist(s)
            margins = load_margin_rates(s, whitelist)
            gap_profile = load_gap_profile(s, whitelist)
            trading_days = load_trading_days(s, args.start, args.end)
            roll_events = load_roll_events(s, whitelist, args.start, args.end)
            if args.bars_stdin:
                raw, n_off_grid = _load_bars_stdin(main_grid_only=args.main_grid_only)
                bars_source = ("plf_mi_stdin_memory(end_time+1,main_grid)"
                               if args.main_grid_only else "plf_mi_stdin_memory(end_time+1)")
            elif args.bars_csv:
                raw = pd.read_csv(args.bars_csv)
                if not {"product", "bucket", "close"}.issubset(raw.columns):
                    raise ValueError("[fail-loud] --bars-csv 需含 product,bucket,close 列")
                raw["bucket"] = pd.to_datetime(raw["bucket"])
                bars_source = f"plf_mi_csv:{args.bars_csv}"
            else:
                raw = None
                bars_source = "l1_mkt.bar_60m(session_grid)"
            missing = [p for p in whitelist if p not in margins or p not in gap_profile]
            if missing:
                raise RuntimeError(
                    f"[fail-loud] 保证金率/分档画像缺失：{missing}；"
                    "请执行 scripts/ops/build_flow_gap_profile.py --apply")
            if raw is None:
                frames = []
                for prod in whitelist:
                    df = load_hourly_bars(s, f"{prod}888", args.start, args.end)
                    if not df.empty:
                        frames.append(df.assign(product=prod))
                raw = (pd.concat(frames, ignore_index=True) if frames
                       else pd.DataFrame(columns=["product", "bucket", "close"]))
        raw = raw[raw["product"].isin(whitelist)].copy()
        raw["close"] = raw["close"].astype(float)
        raw["_date"] = raw["bucket"].dt.date
        if args.start:
            raw = raw[raw["_date"] >= args.start]
        if args.end:
            raw = raw[raw["_date"] <= args.end]
        by_prod = {p: g.sort_values("bucket") for p, g in raw.groupby("product")}

        missing_price_events = [
            {"product": e.product, "trade_date": str(e.trade_date),
             "from_contract": e.from_contract, "to_contract": e.to_contract}
            for evs in roll_events.values() for e in evs
            if e.from_close is None or e.to_close is None
        ]
        results = {
            k: _run_one(k, by_prod=by_prod, raw=raw, margins=margins,
                        roll_events=roll_events, trading_days=trading_days,
                        gap_profile=gap_profile, args=args, bars_source=bars_source,
                        missing_price_events=missing_price_events)
            for k in keys
        }
        out = {
            "valuation_basis": "ideal_segment",
            "NOTE": "等权单利、段可能重叠、未扣手续费滑点，不是可实盘净值；逐根K线未落盘",
            "bars_source": bars_source,
            "start": str(args.start), "end": str(args.end or "latest"),
            "data_quality": {
                "main_grid_only": args.main_grid_only,
                "off_grid_bars_excluded": n_off_grid,
                "roll_price_missing_policy": args.roll_price_missing,
                "roll_price_missing_events": missing_price_events,
            },
            "presets": results,
        }
        if args.inject_baseline:
            from inject_flow_plf_baseline import inject_baseline  # noqa: PLC0415
            res = inject_baseline(engine, out, apply=True)
            out["baseline_injection"] = res
    finally:
        engine.dispose()

    txt = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(txt, encoding="utf-8")
        brief = "; ".join(f"{k}: B0={v['compare']['B0']['n']}段 "
                          f"A+B={v['compare']['A_plus_B']['n']}段" for k, v in results.items())
        print(f"[flow-backtest] 已写入 {args.out} | {brief} | {out['valuation_basis']}")
    else:
        print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

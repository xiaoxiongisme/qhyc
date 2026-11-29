# -*- coding: utf-8 -*-
"""V5X 结构止损 A/B（CL-20261129-18）。

只做一件事：把**初始止损位**从纯波动率（``1.75×ATR``）换成结构防守位
（最近 N 根 bar 极值 ± 缓冲，与 ATR 位取更远者），看净收益 / 回撤 / 每单位
风险收益是否改善。吊灯（TRAIL_ATR）与保本（BE_R）逻辑完全不动，结构位只在
「吊灯尚未抬起」阶段有效。

口径与实盘回测一致（live-like，与 ab_v5x_backtest.py 同源）：
``bar_60m_ba`` / ``gate_lag=1`` / ``regime_mode=strict`` / ``fill_mode=next_open``
+ 1tick 滑点 + 0.5ATR 跳空拒绝。三道上下文门全开。

⚠ ``STOP_MODE`` 默认 ``'atr'``，即本脚本不改动任何生产行为；结构模式只在
``overrides`` 里显式打开。守卫 ``V5X-STOP-MODE-DEFAULT-ATR`` 钉住这一点。

用法：
    # 快速试水（前 8 个品种，几分钟）
    python scripts/ops/ab_v5x_stop_struct.py --tag pilot --symbols 8

    # 全池（38 白名单）
    python scripts/ops/ab_v5x_stop_struct.py --tag full

    # 扫结构回看窗口
    python scripts/ops/ab_v5x_stop_struct.py --tag lb --lb 10 20 40
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from app.backtest.v5x_backtest import V5XBacktestParams, run_v5x_backtest
from app.core.db import session_scope
from app.data.tradable_scope import load_tradable_pool

OUT_DIR = Path("/app/output/ab")


def _live_like(overrides: dict | None = None) -> V5XBacktestParams:
    """实盘口径。除了策略参数，其余一律不暴露给 CLI —— 口径漂移=数字不可比。"""
    return V5XBacktestParams(
        src="bar_60m_ba",
        regime_mode="strict",
        gate_lag=1,
        fill_mode="next_open",
        fill_slip_ticks=1.0,
        overrides=dict(overrides or {}),
    )


def _stats(trades: list[dict]) -> dict:
    """净收益 / 胜率 / 盈亏比 / 最大回撤 / 每单位风险收益。"""
    if not trades:
        return {"n": 0}
    net = sum(float(t["net"]) for t in trades)
    wins = [t for t in trades if float(t["net"]) > 0]
    losses = [t for t in trades if float(t["net"]) <= 0]
    pos = sum(float(t["net"]) for t in wins)
    neg = -sum(float(t["net"]) for t in losses)

    eq = 0.0
    peak = 0.0
    dd = 0.0
    for t in sorted(trades, key=lambda x: str(x.get("xdt"))):
        eq += float(t["net"])
        peak = max(peak, eq)
        dd = max(dd, peak - eq)

    # 每笔实际风险额 = lots × (r0×mult)；由 r = net/(r0×mult) 反解：
    # r0×mult = net/r → risk = lots × net/r。这样不必给 trades 加乘数字段。
    risk = 0.0
    r_ok = 0
    for t in trades:
        r = t.get("r")
        n = float(t["net"])
        lots = float(t.get("lots") or 1.0)
        try:
            if r is None or abs(float(r)) < 1e-9 or abs(n) < 1e-9:
                continue
            risk += lots * abs(n / float(r))
            r_ok += 1
        except (TypeError, ValueError):
            continue

    rs = [float(t["r"]) for t in trades
          if t.get("r") is not None and abs(float(t["r"])) < 100]
    stops = [t for t in trades if str(t.get("reason")) == "stop"]
    kinds: dict[str, int] = {}
    for t in trades:
        k = t.get("stop_kind") or "-"
        kinds[k] = kinds.get(k, 0) + 1
    return {
        "n": len(trades),
        "net": round(net, 2),
        "win": round(len(wins) / len(trades), 4),
        "pf": round(pos / neg, 4) if neg > 0 else None,
        "dd": round(dd, 2),
        "risk": round(risk, 2),
        "net_per_risk": round(net / risk, 4) if risk > 0 else None,
        "avg_r": round(sum(rs) / len(rs), 4) if rs else None,
        "avg_win": round(pos / len(wins), 2) if wins else None,
        "avg_loss": round(-neg / len(losses), 2) if losses else None,
        "n_stop": len(stops),
        "kinds": kinds,
        "n_risk_ok": r_ok,
    }


def run_one(session, symbols, start: date, end: date, overrides: dict) -> dict:
    res = run_v5x_backtest(session, symbols=symbols, start=start, end=end,
                           params=_live_like(overrides), include_trades=True)
    trades = res.get("trades") or []
    st = _stats(trades)
    st["per_symbol"] = {r["symbol"]: r.get("net_yuan")
                        for r in res.get("per_symbol") or []}
    st["yearly"] = res.get("yearly") or {}
    st["fill_stats"] = res.get("fill_stats") or {}
    st["overrides"] = overrides
    return st


def _fmt(v, nd=2) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.{nd}f}"
    if isinstance(v, int) and abs(v) >= 1000:
        return f"{v:,}"
    return str(v)


def _print_row(name: str, st: dict, base: dict | None) -> None:
    d = ""
    if base and base.get("net"):
        d = f"{(st.get('net', 0) / base['net'] - 1) * 100:+.1f}%"
    print(f"{name:<22}{_fmt(st.get('n')):>7}{_fmt(st.get('net')):>13}"
          f"{d:>9}{_fmt(st.get('win'), 3):>8}{_fmt(st.get('pf'), 3):>7}"
          f"{_fmt(st.get('dd')):>12}{_fmt(st.get('net_per_risk'), 3):>9}"
          f"{_fmt(st.get('avg_win')):>10}{_fmt(st.get('avg_loss')):>10}"
          f"{_fmt(st.get('n_stop')):>7}")


def _print_kinds(name: str, st: dict) -> None:
    k = st.get("kinds") or {}
    if not k:
        return
    tot = sum(k.values()) or 1
    part = "  ".join(f"{kk}={v}({v / tot * 100:.0f}%)"
                     for kk, v in sorted(k.items(), key=lambda x: -x[1]))
    print(f"    离场构成 {name}: {part}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="exp")
    ap.add_argument("--start", default="2015-01-01")
    ap.add_argument("--end", default="2026-11-07")
    ap.add_argument("--symbols", type=int, default=0,
                    help="只跑前 N 个品种（0=全池），用于快速试水")
    ap.add_argument("--lb", type=int, nargs="+", default=[20],
                    help="结构回看根数，可给多个做敏感性")
    ap.add_argument("--buf", type=float, default=0.25, help="结构位外缓冲（×ATR）")
    ap.add_argument("--cap", type=float, default=4.0, help="结构止损距均价上限（×ATR）")
    ap.add_argument("--design", default="basic",
                    choices=["basic", "be2x2", "sweep"],
                    help="basic=仅结构止损；be2x2=结构止损×去保本 2×2；"
                         "sweep=保本阈值扫描")
    ap.add_argument("--be", type=float, nargs="+",
                    default=[1.0, 1.5, 2.0, 3.0, 5.0, 99.0],
                    help="sweep 用：保本触发阈值（×ATR，>=50 视为关闭）")
    ap.add_argument("--show-yearly", action="store_true",
                    help="打印分年净收益（改策略前必看：防 2022 单年依赖）")
    args = ap.parse_args()

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)

    with session_scope() as s:
        pool = sorted(load_tradable_pool(s))
        symbols = [f"{v}888" for v in pool]
        if args.symbols > 0:
            symbols = symbols[: args.symbols]
        print(f"品种 {len(symbols)} 个；窗口 {start} ~ {end}；"
              f"口径 bar_60m_ba/lag1/strict/next_open+1tick+0.5ATR")

        variants: list[tuple[str, dict]] = [("base(atr 1.75)", {})]
        for lb in args.lb:
            variants.append((
                f"struct lb={lb}",
                {"STOP_MODE": "struct", "STRUCT_LB": int(lb),
                 "STRUCT_BUF_ATR": float(args.buf), "STRUCT_MAX_ATR": float(args.cap)},
            ))
        if args.design == "sweep":
            # 保本阈值扫描。为什么不是「开/关」二值：BE_R 从 1.0 直接跳到关，
            # 若净值单调上升，说明的是「越晚保本越好」这条连续规律，而不是某个
            # 端点特殊；若只在关掉时跳增、中间平坦，才更像过拟合到特定行情。
            variants = []
            for be in args.be:
                nm = "BE=off" if be >= 50 else f"BE={be:g}ATR"
                variants.append((nm, {"BE_R": float(be)}))
        elif args.design == "be2x2":
            # 2×2：结构止损 × 去掉保本。
            # 为什么要拆这一维：BE_R=1.0 在浮盈 1ATR 就把止损抬到入场价，初始止损
            # 的作用窗口被压到极短，结构位几乎没有施展空间（pilot 实测 Δ净 仅 +2.2%）。
            # 而 Q7 的原话是「只要这个位置不破，就不改变偏见」——它与「1ATR 就保本」
            # 在逻辑上直接冲突。必须把两维拆开，否则归因不清。
            no_be = {"BE_R": 99.0}
            variants = [("A base", {}), ("C 去保本(对照)", dict(no_be))]
            for lb in args.lb:
                ov = {"STOP_MODE": "struct", "STRUCT_LB": int(lb),
                      "STRUCT_BUF_ATR": float(args.buf),
                      "STRUCT_MAX_ATR": float(args.cap)}
                variants.append((f"B struct lb={lb}", dict(ov)))
                variants.append((f"D struct+去保本 lb={lb}", {**ov, **no_be}))

        print()
        print(f"{'变体':<22}{'笔数':>7}{'净收益':>13}{'Δ净':>9}{'胜率':>8}"
              f"{'盈亏比':>7}{'最大回撤':>12}{'收益/风险':>9}{'均盈':>10}{'均亏':>10}"
              f"{'止损笔':>7}")
        print("-" * 122)

        out: dict[str, dict] = {}
        base_st = None
        for name, ov in variants:
            st = run_one(s, symbols, start, end, ov)
            out[name] = st
            if base_st is None:
                base_st = st
            _print_row(name, st, base_st)

        print()
        if args.show_yearly:
            names = list(out)
            years = sorted({y for st in out.values() for y in (st.get("yearly") or {})})
            print("分年净收益（括号内为笔数）：")
            print(f"{'年份':<8}" + "".join(f"{n:>26}" for n in names))
            for y in years:
                row = f"{y:<8}"
                for n in names:
                    v = (out[n].get("yearly") or {}).get(y) or {}
                    cell = f"{_fmt(v.get('net'))} ({_fmt(v.get('n'))})"
                    row += f"{cell:>26}"
                print(row)
            print()

        print()
        for name, st in out.items():
            _print_kinds(name, st)

        print()
        if base_st and base_st.get("per_symbol"):
            bp = base_st["per_symbol"]
            for name, st in out.items():
                if st is base_st:
                    continue
                ps = st.get("per_symbol") or {}
                common = [k for k in bp if k in ps and bp[k] is not None]
                better = sum(1 for k in common if (ps[k] or 0) > (bp[k] or 0))
                print(f"{name}: 分品种改善 {better}/{len(common)}"
                      f"（净收益 {_fmt(st.get('net'))} vs 基线 {_fmt(base_st.get('net'))}）")

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / f"v5x_stop_struct_{args.tag}.json"
        path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str),
                        encoding="utf-8")
        print(f"\n结果已写 {path}")

        # 结论提示（不自动下判断，只把阈值摆出来）
        b = base_st or {}
        for name, st in out.items():
            if name.startswith("base"):
                continue
            dn = st.get("net", 0) - b.get("net", 0)
            dpr = (st.get("net_per_risk") or 0) - (b.get("net_per_risk") or 0)
            dd_better = (st.get("dd") or 0) <= (b.get("dd") or 0) * 1.0
            print(f"[判据] {name}: Δ净={_fmt(dn)} Δ收益/风险={dpr:+.3f} "
                  f"回撤{'不劣于' if dd_better else '劣于'}基线 "
                  f"→ {'值得深挖' if (dn > 0 and dpr > 0) else '不成立'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

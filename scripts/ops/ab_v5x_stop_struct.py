# -*- coding: utf-8 -*-
"""V5X 结构止损 A/B（CL-20261129-18）。

只做一件事：把**初始止损位**从纯波动率（``1.75×ATR``）换成结构防守位
（最近 N 根 bar 极值 ± 缓冲，与 ATR 位取更远者），看净收益 / 回撤 / 每单位
风险收益是否改善。吊灯（TRAIL_ATR）与保本（BE_R）逻辑完全不动，结构位只在
「吊灯尚未抬起」阶段有效。

口径与实盘回测一致（live-like，与 ab_v5x_backtest.py 同源）：
``bar_60m_ba`` / ``gate_lag=1`` / ``regime_mode=strict`` / ``fill_mode=next_open``
+ 1tick 滑点 + 0.5ATR 跳空拒绝。三道上下文门全开。

CL-20261130-01：本脚本已接入 ``app.research.ab_framework`` 的**四关框架**。
跑完会额外产出 bundle（metrics/gates/report/manifest），四关缺一不可；
结论必须以 bundle 的 ``verdict`` 为准，不能只看屏幕上某一列 Δ。
手工触发，不注册调度：``python scripts/ops/ab_v5x_stop_struct.py --tag full``。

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
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import text

from app.backtest.v5x_backtest import V5XBacktestParams, run_v5x_backtest
from app.core.db import session_scope
from app.data.tradable_scope import load_tradable_pool
from app.research.ab_framework import (
    REQUIRED_GATES,
    VariantRun,
    evaluate,
    summarize_trades,
    write_bundle,
)

# 容器内 /app/output 是内部目录；宿主直跑时改落仓库 output/（可写）。
OUT_DIR = Path(os.getenv("QHYC_AB_OUT_DIR") or (
    "/app/output/ab" if Path("/app/output").is_dir()
    else str(Path(__file__).resolve().parents[2] / "output" / "ab")
))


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
    """逐笔统计统一走 A/B 框架，避免脚本与框架两套口径漂移。"""
    return dict(summarize_trades(trades))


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


def _data_version(session, end: date, source: str = "bar_60m_ba") -> dict:
    """数据版本。没有它就不能和历史锚点对拍（数据层演进会静默改数字）。"""
    root = Path(__file__).resolve().parents[2]
    sha = os.getenv("QHYC_GIT_SHA", "")
    # 容器里没有 git 命令，也没有 .git；部署标记是唯一可信的运行态 sha。
    if not sha:
        for cand in (Path("/Docker/qhyc/.deployed_sha"),
                     root / ".deployed_sha", Path("/app/.deployed_sha")):
            if cand.exists():
                try:
                    lines = cand.read_text(encoding="utf-8").splitlines()
                    if lines:
                        sha = lines[0].split()[0]
                        break
                except OSError:
                    pass
    if not sha:
        try:
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root),
                                 capture_output=True, text=True,
                                 timeout=5).stdout.strip()
        except Exception:                                   # noqa: BLE001
            sha = ""
    try:
        asof = session.execute(
            text("SELECT max(bucket) FROM l2_adj.bar_60m_ba WHERE bucket <= :end"),
            {"end": end},
        ).scalar()
    except Exception:                                       # noqa: BLE001
        asof = None
    return {
        "git_sha": sha or "unknown",
        "data_asof": str(asof) if asof is not None else "",
        "source": source,
        "generated_by": "ab_v5x_stop_struct.py",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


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
    ap.add_argument("--out-dir", default=str(OUT_DIR), help="结果输出目录")
    ap.add_argument("--tuned-param", default="",
                    help="本次扫描的单一参数；basic/be2x2 默认 STRUCT_LB，sweep 默认 BE_R")
    args = ap.parse_args()

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    out_dir = Path(args.out_dir)
    tuned = args.tuned_param or ("BE_R" if args.design == "sweep" else "STRUCT_LB")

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

        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"v5x_stop_struct_{args.tag}.json"
        path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str),
                        encoding="utf-8")
        print(f"\n结果已写 {path}")

        # —— CL-20261130-01：统一走 A/B 四关框架，结论只认 bundle.verdict ——
        params_by_name = dict(variants)
        base_name = variants[0][0]

        def _run(name: str) -> VariantRun:
            st = out[name]
            return VariantRun(
                name=name,
                params=dict(params_by_name[name]),
                stats=dict(st),
                per_symbol={k: float(v) for k, v in (st.get("per_symbol") or {}).items()
                            if v is not None},
                yearly=dict(st.get("yearly") or {}),
            )

        notes = [f"design={args.design}", f"tuned_param={tuned}"]
        if args.symbols > 0:
            notes.append(f"pilot={args.symbols}品种（不满足全池关，仅用于跑通流程）")
        report = evaluate(
            study=f"v5x_stop_struct_{args.tag}",
            window={"start": args.start, "end": args.end,
                    "pool": str(len(symbols))},
            data_version=_data_version(s, end),
            baseline=_run(base_name),
            candidates=[_run(n) for n in out if n != base_name],
            tuned_param=tuned,
            pool_size=len(symbols),
            notes=notes,
        )
        bundle = write_bundle(report, out_dir / "bundles" / args.tag)
        print("\n四关判据（详见 report.md）：")
        for name, row in report.gates.items():
            marks = " ".join(f"{k}={row[k].status}" for k in REQUIRED_GATES)
            print(f"  {name:<22} {marks}")
        print(f"\n[结论] {report.verdict} → {bundle}")
        if report.verdict != "PASS":
            print("  不得据此改生产口径；复核命令："
                  "python -m app.research.ab_framework verify --bundle <bundle>")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""A/B 研究四关框架（CL-20261130-01）。

为什么要有这个东西
------------------
CL-20261129-18 的真实教训：8 品种 pilot 给出「去保本 +29%、回撤还改善」，
全池 38 品种反转为 −27%；结构止损 lb=10/20/40 的 Δ 净收益分别是 +11.6% /
+21.6% / −7.3%。**小样本 + 单窗口会在两个方向上都给出看似很硬的错误答案。**

所以本模块把「必须做的四关」变成机器可判定的产物，而不是口头纪律：

1. ``full_pool``              全池、样本量、回撤不显著恶化
2. ``concentration``          分品种改善面 + 头部品种集中度
3. ``parameter_sensitivity``  被扫参数至少 3 档，符号必须一致（防参数一动就反号）
4. ``yearly``                 分年改善面 + 单年集中度（防单年行情撑起全部收益）

任何候选只有**四关全 PASS 且数据版本齐全**才输出 ``verdict=PASS``；缺数据
（例如没跑分年、只跑了一个参数点）输出 ``INCOMPLETE``，有任一关失败输出
``REJECT``。报告落盘为 bundle（metrics.json / gates.json / report.md），
可以用 ``python -m app.research.ab_framework verify --bundle <dir>`` 复核。

设计边界
--------
* **手工触发**：这里不注册任何 APScheduler / crontab 作业。研究脚本必须被人
  显式调用；复核也由人显式调用。
* **口径不可从 CLI 漂移**：调用方（适配器）负责构造 live-like 参数；本模块
  只接收已经算好的 trades/per_symbol/yearly，不重新解释回测口径。
* **数据版本必须显式传入**：历史锚点（8,580 笔 / +342,152）在当前数据下已
  不可复现，原因只能是数据层演进。没有数据版本的 A/B 不允许给出 PASS。

用法（适配器侧）::

    from app.research.ab_framework import VariantRun, evaluate, write_bundle

    report = evaluate(
        study="v5x_stop_struct", window={"start": "2015-01-01", "end": "2026-11-07"},
        data_version={"git_sha": ..., "data_asof": ..., "source": "bar_60m_ba"},
        baseline=base_run, candidates=[lb10, lb20, lb40], tuned_param="STRUCT_LB",
        pool_size=38,
    )
    write_bundle(report, Path("/app/output/ab/bundles/v5x_stop_struct_lb"))
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.research.trade_metrics import max_drawdown, profit_factor, win_rate

REQUIRED_GATES: tuple[str, ...] = (
    "full_pool", "concentration", "parameter_sensitivity", "yearly",
)
GATE_LABELS = {
    "full_pool": "全池与回撤",
    "concentration": "分品种集中度",
    "parameter_sensitivity": "参数敏感性",
    "yearly": "分年稳定性",
}
PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
ACCEPT, REJECT, INCOMPLETE = "PASS", "REJECT", "INCOMPLETE"
BUNDLE_FILES = ("metrics.json", "gates.json", "report.md", "manifest.json")


@dataclass(frozen=True)
class GateThresholds:
    """四关阈值。改这里等于改研究判据，必须走台账并加守卫。"""

    min_symbols: int = 20
    min_trades: int = 200
    max_dd_regression: float = 0.05       # 候选回撤最多比基线差 5%
    min_improve_ratio: float = 0.55       # 品种/年份改善面必须过半
    max_top5_share: float = 0.80          # 前 5 品种贡献不超过正增量的 80%
    min_param_points: int = 3             # 被扫参数至少 3 档
    min_years: int = 6
    min_year_improve_ratio: float = 0.60  # 分年改善面必须过半
    max_single_year_share: float = 0.60   # 单年贡献不超过正增量的 60%


@dataclass
class VariantRun:
    """一个变体的完整结果。stats 由 :func:`summarize_trades` 产出。"""

    name: str
    params: dict[str, Any]
    stats: dict[str, Any]
    per_symbol: dict[str, float] = field(default_factory=dict)
    yearly: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class GateResult:
    key: str
    status: str
    detail: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class ABReport:
    study: str
    window: dict[str, str]
    data_version: dict[str, Any]
    baseline: VariantRun
    candidates: list[VariantRun]
    gates: dict[str, dict[str, GateResult]]
    verdict: str
    thresholds: GateThresholds
    generated_at: str
    notes: list[str] = field(default_factory=list)


def summarize_trades(trades: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """逐笔→汇总。与 CL-20261129-18 的 A/B 脚本逐位同口径，移植到框架里复用。

    ``net_per_risk`` 的分母由 ``lots × (r0×mult)`` 反解得到（``net / r``），
    这样不必给 trades 增加乘数字段；r 为 0/缺失的笔不计入风险分母。
    """
    tl = list(trades)
    if not tl:
        return {"n": 0}
    pnl = [float(t["net"]) for t in tl]
    net = sum(pnl)
    wins = [t for t in tl if float(t["net"]) > 0]
    losses = [t for t in tl if float(t["net"]) <= 0]
    pos = sum(float(t["net"]) for t in wins)
    neg = -sum(float(t["net"]) for t in losses)

    eq = 0.0
    equity: list[float] = []
    for t in sorted(tl, key=lambda x: str(x.get("xdt"))):
        eq += float(t["net"])
        equity.append(eq)
    dd = max_drawdown(equity)
    pf = profit_factor(pnl)
    wr = win_rate(pnl)

    risk, r_ok = 0.0, 0
    for t in tl:
        r, n = t.get("r"), float(t["net"])
        lots = float(t.get("lots") or 1.0)
        try:
            if r is None or abs(float(r)) < 1e-9 or abs(n) < 1e-9:
                continue
            risk += lots * abs(n / float(r))
            r_ok += 1
        except (TypeError, ValueError):
            continue

    rs = [float(t["r"]) for t in tl
          if t.get("r") is not None and abs(float(t["r"])) < 100]
    kinds: dict[str, int] = {}
    for t in tl:
        k = str(t.get("stop_kind") or "-")
        kinds[k] = kinds.get(k, 0) + 1
    return {
        "n": len(tl),
        "net": round(net, 2),
        "win": round(wr, 4) if wr is not None else None,
        "pf": round(pf, 4) if pf is not None else None,
        "dd": round(dd, 2),
        "risk": round(risk, 2),
        "net_per_risk": round(net / risk, 4) if risk > 0 else None,
        "avg_r": round(sum(rs) / len(rs), 4) if rs else None,
        "avg_win": round(pos / len(wins), 2) if wins else None,
        "avg_loss": round(-neg / len(losses), 2) if losses else None,
        "n_stop": sum(1 for t in tl if str(t.get("reason")) == "stop"),
        "kinds": kinds,
        "n_risk_ok": r_ok,
    }


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None  # NaN/inf 排除


def _gate_full_pool(base: VariantRun, cand: VariantRun, pool_size: int,
                    th: GateThresholds) -> GateResult:
    bad: list[str] = []
    b_n, c_n = int(base.stats.get("n") or 0), int(cand.stats.get("n") or 0)
    if pool_size < th.min_symbols:
        bad.append(f"品种池 {pool_size} < {th.min_symbols}（pilot 不算结论）")
    if len(base.per_symbol) < th.min_symbols:
        bad.append(f"基线有成交品种 {len(base.per_symbol)} < {th.min_symbols}")
    if min(b_n, c_n) < th.min_trades:
        bad.append(f"成交笔数 {b_n}/{c_n} < {th.min_trades}")
    b_dd, c_dd = _num(base.stats.get("dd")) or 0.0, _num(cand.stats.get("dd")) or 0.0
    if c_dd > b_dd * (1 + th.max_dd_regression) + 1e-9:
        bad.append(f"回撤 {c_dd:,.0f} 劣于基线 {b_dd:,.0f} 超过 "
                   f"{th.max_dd_regression * 100:.0f}%")
    return GateResult(
        "full_pool", FAIL if bad else PASS,
        "; ".join(bad) if bad else
        f"池={pool_size} 品种={len(base.per_symbol)} 笔数={b_n}/{c_n} "
        f"回撤={b_dd:,.0f}/{c_dd:,.0f}",
        {"pool_size": pool_size, "symbols": len(base.per_symbol),
         "n_base": b_n, "n_candidate": c_n, "dd_base": b_dd, "dd_candidate": c_dd},
    )


def _gate_concentration(base: VariantRun, cand: VariantRun,
                        th: GateThresholds) -> GateResult:
    common = [s for s, v in base.per_symbol.items()
              if s in cand.per_symbol and _num(v) is not None
              and _num(cand.per_symbol[s]) is not None]
    deltas = {s: _num(cand.per_symbol[s]) - _num(base.per_symbol[s]) for s in common}
    pos_sum = sum(max(d, 0.0) for d in deltas.values())
    total = sum(deltas.values())
    top = sorted(deltas.items(), key=lambda kv: -kv[1])[:5]
    top_share = (sum(d for _, d in top if d > 0) / pos_sum) if pos_sum > 0 else None
    better = sum(1 for d in deltas.values() if d > 1e-6)
    ratio = better / len(common) if common else 0.0
    bad: list[str] = []
    if len(common) < th.min_symbols:
        bad.append(f"可比品种 {len(common)} < {th.min_symbols}")
    if total <= 0:
        bad.append(f"全池净增量 {total:,.0f} ≤ 0")
    if ratio < th.min_improve_ratio:
        bad.append(f"改善面 {better}/{len(common)}={ratio:.0%} < "
                   f"{th.min_improve_ratio:.0%}")
    top_txt_share = f"{top_share:.0%}" if top_share is not None else "n/a"
    if top_share is None or top_share > th.max_top5_share:
        bad.append(f"前5品种贡献 {top_txt_share} > {th.max_top5_share:.0%}")
    top_txt = " ".join(f"{s}{d:+,.0f}" for s, d in top if d > 0)
    return GateResult(
        "concentration", FAIL if bad else PASS,
        "; ".join(bad) if bad else
        f"改善 {better}/{len(common)}={ratio:.0%} 前5贡献={top_share:.0%} [{top_txt}]",
        {"common": len(common), "improved": better, "improve_ratio": round(ratio, 4),
         "total_delta": round(total, 2), "top5_share": top_share,
         "top5": [{"symbol": s, "delta": round(d, 2)} for s, d in top]},
    )


def _tuned_values(cands: Sequence[VariantRun], tuned_param: str | None) -> tuple[str, str | None]:
    """返回 (实际扫描参数名, 失败原因)。多参数同时变 = 归因不清，直接拒。"""
    if tuned_param:
        keys = {tuned_param}
    else:
        all_keys = set().union(*(set(c.params) for c in cands)) if cands else set()
        common = set.intersection(*(set(c.params) for c in cands)) if cands else set()
        keys = all_keys - common
        if len(keys) != 1:
            return "", f"候选间差异参数 {sorted(keys)}，必须显式指定单个 --tuned-param"
    key = next(iter(keys))
    others = [{k: v for k, v in c.params.items() if k != key} for c in cands]
    if others and any(o != others[0] for o in others[1:]):
        return key, f"除 {key} 外还有参数不一致，无法单因素归因"
    return key, None


def _gate_param(base: VariantRun, cands: Sequence[VariantRun], tuned_param: str | None,
                th: GateThresholds) -> GateResult:
    key, err = _tuned_values(cands, tuned_param)
    if err:
        return GateResult("parameter_sensitivity", SKIP, err, {})
    if len(cands) < th.min_param_points:
        return GateResult(
            "parameter_sensitivity", SKIP,
            f"只有 {len(cands)} 个参数点 < {th.min_param_points}，不能判敏感性",
            {"tuned_param": key, "points": len(cands)},
        )
    vals: list[str] = []
    rows: list[dict[str, Any]] = []
    for c in cands:
        v = _num(c.params.get(key))
        if v is None:
            return GateResult("parameter_sensitivity", SKIP,
                              f"参数 {key} 的取值不可数值化：{c.params.get(key)!r}",
                              {"tuned_param": key})
        dn = _num(c.stats.get("net"))
        dr = _num(c.stats.get("net_per_risk"))
        if dn is None or dr is None:
            return GateResult("parameter_sensitivity", SKIP,
                              f"{c.name} 缺 net/net_per_risk，无法判参数敏感性",
                              {"tuned_param": key})
        b_n = _num(base.stats.get("net")) or 0.0
        b_r = _num(base.stats.get("net_per_risk")) or 0.0
        vals.append(repr(v))
        rows.append({"name": c.name, "value": v,
                     "d_net": round(dn - b_n, 2), "d_net_per_risk": round(dr - b_r, 4)})
    if len(set(vals)) < th.min_param_points:
        return GateResult("parameter_sensitivity", SKIP,
                          f"{key} 只有 {len(set(vals))} 个不同取值",
                          {"tuned_param": key, "values": vals})
    bad: list[str] = []
    signs = {(r["d_net"] > 0) == (r["d_net_per_risk"] > 0) for r in rows}
    if not all(signs):
        bad.append("Δ净收益与 Δ收益/风险 的符号不一致")
    if any(r["d_net"] <= 0 or r["d_net_per_risk"] <= 0 for r in rows):
        bad.append("存在 Δ≤0 的参数点（符号翻转或未改善）")
    txt = " ".join(f"{r['value']:g}:{r['d_net']:+,.0f}/{r['d_net_per_risk']:+.3f}"
                   for r in rows)
    return GateResult(
        "parameter_sensitivity", FAIL if bad else PASS,
        ("; ".join(bad) + " | " if bad else "") + f"{key} → {txt}",
        {"tuned_param": key, "points": rows},
    )


def _gate_yearly(base: VariantRun, cand: VariantRun, th: GateThresholds) -> GateResult:
    years = [y for y, v in (base.yearly or {}).items()
             if y in (cand.yearly or {}) and _num(v.get("net")) is not None
             and _num(cand.yearly[y].get("net")) is not None]
    deltas = {y: _num(cand.yearly[y]["net"]) - _num(base.yearly[y]["net"]) for y in years}
    pos_sum = sum(max(d, 0.0) for d in deltas.values())
    top = sorted(deltas.items(), key=lambda kv: -kv[1])[:3]
    top_share = (sum(d for _, d in top if d > 0) / pos_sum) if pos_sum > 0 else None
    better = sum(1 for d in deltas.values() if d > 1e-6)
    ratio = better / len(deltas) if deltas else 0.0
    bad: list[str] = []
    if len(deltas) < th.min_years:
        bad.append(f"可比年份 {len(deltas)} < {th.min_years}")
    if ratio < th.min_year_improve_ratio:
        bad.append(f"分年改善面 {better}/{len(deltas)}={ratio:.0%} < "
                   f"{th.min_year_improve_ratio:.0%}")
    top_txt_share = f"{top_share:.0%}" if top_share is not None else "n/a"
    if top_share is None or top_share > th.max_single_year_share:
        bad.append(f"前3年贡献 {top_txt_share} > {th.max_single_year_share:.0%}")
    worse = [y for y in years if deltas[y] <= 0]
    return GateResult(
        "yearly", FAIL if bad else PASS,
        "; ".join(bad) if bad else
        f"改善 {better}/{len(deltas)}={ratio:.0%} 前3年贡献={top_share:.0%}",
        {"years": len(deltas), "improved": better, "improve_ratio": round(ratio, 4),
         "top3_share": top_share, "worse_years": worse,
         "deltas": {y: round(d, 2) for y, d in sorted(deltas.items())}},
    )


def evaluate(
    study: str,
    window: dict[str, str],
    data_version: Mapping[str, Any],
    baseline: VariantRun,
    candidates: Sequence[VariantRun],
    *,
    tuned_param: str | None,
    pool_size: int,
    thresholds: GateThresholds | None = None,
    notes: Sequence[str] = (),
) -> ABReport:
    """跑四关并给出机器判据。绝不因为「看起来很强」而放行。"""
    th = thresholds or GateThresholds()
    gates: dict[str, dict[str, GateResult]] = {}
    blocking: list[str] = []
    if not data_version.get("git_sha") or not data_version.get("data_asof"):
        blocking.append("数据版本不全（git_sha/data_asof 必填）：结论不可与历史锚点对拍")
    for c in candidates:
        gates[c.name] = {
            "full_pool": _gate_full_pool(baseline, c, pool_size, th),
            "concentration": _gate_concentration(baseline, c, th),
            "parameter_sensitivity": _gate_param(baseline, candidates, tuned_param, th),
            "yearly": _gate_yearly(baseline, c, th),
        }
    if not candidates:
        blocking.append("没有候选变体，四关未执行")
    statuses = {g.status for row in gates.values() for g in row.values()}
    # 普通 notes 只是诊断信息，不能把 REJECT 升级/降级为 INCOMPLETE；
    # 只有「关卡没跑全」或「数据版本缺失」才允许 INCOMPLETE。
    if SKIP in statuses or blocking:
        verdict = INCOMPLETE
    elif FAIL in statuses:
        verdict = REJECT
    else:
        verdict = ACCEPT
    return ABReport(
        study=study, window=dict(window), data_version=dict(data_version),
        baseline=baseline, candidates=list(candidates), gates=gates, verdict=verdict,
        thresholds=th, generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        notes=[*notes, *blocking],
    )


def report_dict(report: ABReport) -> dict[str, Any]:
    """JSON 化。gates 的 Value 转成 dict，便于人工复核与程序 verify。"""
    d = asdict(report)
    d["thresholds"] = asdict(report.thresholds)
    return d


def render_markdown(report: ABReport) -> str:
    lines = [
        f"# {report.study} A/B 四关报告",
        "",
        f"- 生成时间（UTC）：{report.generated_at}",
        f"- 窗口：{report.window.get('start')} ~ {report.window.get('end')}",
        f"- 数据版本：git={report.data_version.get('git_sha')} "
        f"data_asof={report.data_version.get('data_asof')} "
        f"source={report.data_version.get('source')}",
        f"- **结论：{report.verdict}**（手工触发，无调度）",
        "",
        "## 四关判据",
        "",
        "| 变体 | " + " | ".join(GATE_LABELS.values()) + " |",
        "|---|---|---|---|---|",
    ]
    for name, row in report.gates.items():
        cells = [f"{row[k].status} {row[k].detail}" for k in REQUIRED_GATES]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    lines += ["", "## 变体指标", "",
              "| 变体 | 笔数 | 净收益 | Δ净 | 收益/风险 | 回撤 |",
              "|---|---:|---:|---:|---:|---:|"]
    bnet = _num(report.baseline.stats.get("net")) or 0.0
    rows = [("BASELINE", report.baseline)] + [(c.name, c) for c in report.candidates]
    for name, r in rows:
        net = _num(r.stats.get("net")) or 0.0
        lines.append(f"| {name} | {r.stats.get('n')} | {net:,.0f} | "
                     f"{net - bnet:+,.0f} | {r.stats.get('net_per_risk')} | "
                     f"{r.stats.get('dd')} |")
    lines += ["", "## 阈值", "",
              "```json", json.dumps(asdict(report.thresholds), ensure_ascii=False, indent=1),
              "```", ""]
    if report.notes:
        lines += ["## 说明", *[f"- {n}" for n in report.notes], ""]
    return "\n".join(lines)


def write_bundle(report: ABReport, out_dir: Path) -> Path:
    """落盘四件套。重复写同一目录会覆盖，目录名请带 tag。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    payload = report_dict(report)
    (out / "metrics.json").write_text(
        json.dumps({k: payload[k] for k in ("study", "window", "data_version",
                                            "baseline", "candidates", "thresholds",
                                            "verdict", "generated_at", "notes")},
                   ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / "gates.json").write_text(
        json.dumps(payload["gates"], ensure_ascii=False, indent=1, default=str),
        encoding="utf-8")
    (out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    manifest = {
        "verdict": report.verdict,
        "files": {f: {"bytes": (out / f).stat().st_size} for f in BUNDLE_FILES[:-1]},
        "required_gates": list(REQUIRED_GATES),
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def verify_bundle(bundle: Path) -> tuple[bool, str]:
    """复核 bundle 是否由框架产出且**四关全过**。失败时给出可读原因。"""
    path = Path(bundle)
    missing = [f for f in BUNDLE_FILES if not (path / f).exists()]
    if missing:
        return False, f"bundle 缺文件：{missing}"
    try:
        payload = json.loads((path / "metrics.json").read_text(encoding="utf-8"))
        gates = json.loads((path / "gates.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"bundle 解析失败：{type(exc).__name__}: {exc}"
    bad: list[str] = []
    if payload.get("verdict") != ACCEPT:
        bad.append(f"verdict={payload.get('verdict')}")
    if not gates:
        bad.append("无任何变体的关卡结果")
    for name, row in gates.items():
        for key in REQUIRED_GATES:
            g = (row or {}).get(key) or {}
            if g.get("status") != PASS:
                bad.append(f"{name}/{key}={g.get('status', 'MISSING')}")
    dv = payload.get("data_version") or {}
    if not dv.get("git_sha") or not dv.get("data_asof"):
        bad.append("数据版本不全")
    return (not bad), ("四关全 PASS，数据版本齐全" if not bad else "; ".join(bad))


def _main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="A/B 四关框架：复核研究 bundle")
    sub = ap.add_subparsers(dest="cmd", required=True)
    vp = sub.add_parser("verify", help="复核 bundle 是否四关全过")
    vp.add_argument("--bundle", required=True, type=Path)
    args = ap.parse_args(argv)
    if args.cmd == "verify":
        ok, msg = verify_bundle(args.bundle)
        print(f"[AB-FRAMEWORK] {msg} → {args.bundle}")
        return 0 if ok else 2
    return 2


if __name__ == "__main__":
    sys.exit(_main())

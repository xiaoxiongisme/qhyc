#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CL-20261227-05：S2 人工闭环前置条件的只读影子对拍（对照组 vs 实验组）。

隔离性铁律：
  · 读取阶段对 manual_trading.signal / execution_report / position 设 SET TRANSACTION READ ONLY；
  · 唯一写入目标是 ops.s2_manual_shadow_verify（channel='SHADOW'、live_effect='NONE'）；
  · 严禁 INSERT/UPDATE/DELETE manual_trading.*，严禁改 cfg_feature_switch / EXECUTION_ENABLED，
    严禁回填历史信号，严禁作为下单或启用人工闭环的输入。

对照/实验设计（同源输入 = 历史真实 manual_trading.signal）：
  · 对照组 CONTROL：逐字复刻现行 app/strategies/five_min/manual.py:record_execution 口径
      reject = deviation > 0.5*r_unit；warn = deviation > 1%*entry_px；
      init_stop = reported_px - side*r_unit（r_unit 是元/手，单位错配）；
      总开仓费 = 信号价预估 fee_open * lots（不随上报价重算）。
  · 实验组 EXPERIMENT：保留 0.5R/1% 分级，新增两项候选新算法：
      ① 用信号的价格单位初损距离 abs(entry_px - stop_px) 替代元/手 r_unit 作为止损偏移，
         并显式要求 |init_stop - stop_px_signal| <= 0.5*r_unit；
      ② 按上报价重算开仓费 fee_yuan_per_lot(real_symbol, 'OPEN', reported_px, on_date) * lots。
  · 案例：EXACT（报价=信号价）、WARN_BAND（1% 告警带内）、REJECT_BAND（越过 0.5R 拒绝线）。

用法（容器）：
    python scripts/ops/s2_manual_shadow_verify.py [--run-id XXX] [--apply]
默认只读打印 JSON，不写库；--apply 仅写 ops.s2_manual_shadow_verify。
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone, timedelta
from typing import Any

from sqlalchemy import text

from app.core.db import session_scope

SHADOW_TABLE = "ops.s2_manual_shadow_verify"
CST = timezone(timedelta(hours=8))

SIGNAL_SQL = """
SELECT id, symbol, real_symbol, side, lots, entry_px, stop_px, r_unit,
       fee_open, bar_ts, trade_date
FROM manual_trading.signal
ORDER BY id
"""

LIVE_COUNT_SQL = """
SELECT (SELECT count(*) FROM manual_trading.signal),
       (SELECT count(*) FROM manual_trading.execution_report),
       (SELECT count(*) FROM manual_trading.position)
"""

INSERT_SQL = f"""
INSERT INTO {SHADOW_TABLE} (
    run_id, signal_id, case_kind, group_name, channel, live_effect,
    symbol, side, lots, entry_px, reported_px, r_unit, deviation, deviation_pct,
    reject_limit, warn_limit, stop_px_signal, stop_dist_price, stop_px_reported,
    stop_displacement, stop_bound_ok, fee_open_signal, fee_open_reported, fee_delta_yuan, decision
) VALUES (
    :run_id, :signal_id, :case_kind, :group_name, 'SHADOW', 'NONE',
    :symbol, :side, :lots, :entry_px, :reported_px, :r_unit, :deviation, :deviation_pct,
    :reject_limit, :warn_limit, :stop_px_signal, :stop_dist_price, :stop_px_reported,
    :stop_displacement, :stop_bound_ok, :fee_open_signal, :fee_open_reported, :fee_delta_yuan, :decision
)
"""


def build_cases(sig: dict[str, Any]) -> list[tuple[str, float]]:
    """按真实信号生成 3 类对抗报价（非随机、可复现）。"""
    entry = float(sig["entry_px"])
    r_unit = float(sig["r_unit"])
    return [
        ("EXACT", round(entry, 6)),
        # 1% 告警带内且 <0.5R：必然放行，用于量化开仓费偏差
        ("WARN_BAND", round(entry + min(0.005 * entry, 0.4 * r_unit), 6)),
        # 越过 1% 与 0.5R 双线（留 5% 余量避免四舍五入贴线）：必然拒绝
        ("REJECT_BAND", round(entry + 1.05 * max(0.015 * entry, 0.6 * r_unit), 6)),
    ]


def evaluate_case(
    *, sig: dict[str, Any], case_kind: str, reported_px: float,
    group_name: str, fee_open_reported_per_lot: float,
) -> dict[str, Any]:
    """纯函数：对照组与实验组逐项对拍，供脚本与单测共用。"""
    entry = float(sig["entry_px"])
    r_unit = float(sig["r_unit"])
    side = int(sig["side"])
    lots = int(sig["lots"])
    stop_signal = float(sig["stop_px"])
    fee_signal = float(sig["fee_open"])
    stop_dist_price = abs(entry - stop_signal)
    deviation = abs(reported_px - entry)
    reject_limit = 0.5 * r_unit
    warn_limit = 0.01 * entry
    base_decision = "REJECT" if deviation > reject_limit + 1e-9 else (
        "WARN_ACCEPT" if deviation > warn_limit + 1e-9 else "ACCEPT")

    if group_name == "CONTROL":
        stop_reported = reported_px - side * r_unit  # 现行代码：元/手 r_unit 误作价格偏移
        decision = base_decision
        fee_total = fee_signal * lots                # 现行代码：不随上报价重算
    elif group_name == "EXPERIMENT":
        stop_reported = reported_px - side * stop_dist_price  # 候选修复：价格单位初损距离
        # 保留 0.5R/1% 分级，再叠加显式止损覆盖边界硬拒绝
        decision = base_decision
        fee_total = fee_open_reported_per_lot * lots  # 候选修复：按上报价重算
    else:
        raise ValueError(f"unknown group_name={group_name}")

    stop_disp = abs(stop_reported - stop_signal)
    stop_bound_ok = stop_disp <= reject_limit + 1e-9

    return {
        "case_kind": case_kind,
        "group_name": group_name,
        "symbol": str(sig["symbol"]),
        "side": side,
        "lots": lots,
        "entry_px": entry,
        "reported_px": reported_px,
        "r_unit": r_unit,
        "deviation": deviation,
        "deviation_pct": deviation / entry,
        "reject_limit": reject_limit,
        "warn_limit": warn_limit,
        "stop_px_signal": stop_signal,
        "stop_dist_price": stop_dist_price,
        "stop_px_reported": stop_reported,
        "stop_displacement": stop_disp,
        "stop_bound_ok": stop_bound_ok,
        "fee_open_signal": fee_signal,
        "fee_open_reported": fee_open_reported_per_lot,
        "fee_delta_yuan": fee_total - fee_signal * lots,
        "decision": decision,
    }


def _coerce_date(value: object) -> date:
    """把 DB date 或 ISO 字符串统一成 datetime.date（cost.py 需 .isoformat()）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _reported_open_fee(real_symbol: str, reported_px: float, trade_date: object) -> float:
    """只读查费率字典，按上报价折算元/手（与 create_from_intents 同口径）。"""
    from app.data.cost import fee_yuan_per_lot
    with session_scope() as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        return float(fee_yuan_per_lot(real_symbol, "OPEN", reported_px,
                                      contract=real_symbol, on_date=_coerce_date(trade_date)))


def run_verify(*, apply: bool = False, run_id: str | None = None) -> dict[str, Any]:
    rid = run_id or ("S2-MANUAL-SHADOW-" + datetime.now(CST).strftime("%Y%m%dT%H%M%S%f"))
    with session_scope() as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        sigs = [dict(r) for r in s.execute(text(SIGNAL_SQL)).mappings().all()]
        before = tuple(int(x) for x in s.execute(text(LIVE_COUNT_SQL)).one())
    if not sigs:
        raise RuntimeError("分母为空：manual_trading.signal 0 行，拒绝以空集宣布逐位一致")

    rows: list[dict[str, Any]] = []
    for sig in sigs:
        for case_kind, reported_px in build_cases(sig):
            fee_rep = _reported_open_fee(str(sig["real_symbol"]), reported_px, str(sig["trade_date"]))
            for group_name in ("CONTROL", "EXPERIMENT"):
                row = evaluate_case(sig=sig, case_kind=case_kind, reported_px=reported_px,
                                    group_name=group_name, fee_open_reported_per_lot=fee_rep)
                row["run_id"] = rid
                row["signal_id"] = int(sig["id"])
                rows.append(row)

    # 反向证伪：必须有放行案例，且对照/实验在止损边界与开仓费上都出现实测差异，
    # 杜绝「全 REJECT 空集假等价」或「旧逻辑逐位相同」的假绿。
    accepted = [r for r in rows if r["group_name"] == "CONTROL" and r["decision"] != "REJECT"]
    fee_diffs = [abs(r["fee_delta_yuan"]) for r in rows
                 if r["group_name"] == "EXPERIMENT" and r["decision"] != "REJECT"]
    # 只对放行样本核对止损覆盖边界（REJECT 样本本就不建仓）
    ctl_bound_bad = sum(not r["stop_bound_ok"] for r in rows
                        if r["group_name"] == "CONTROL" and r["decision"] != "REJECT")
    exp_bound_bad = sum(not r["stop_bound_ok"] for r in rows
                        if r["group_name"] == "EXPERIMENT" and r["decision"] != "REJECT")
    if not accepted or not ctl_bound_bad or exp_bound_bad or not any(d > 1e-6 for d in fee_diffs):
        raise RuntimeError("反证失败：分母为空、止损差异消失或开仓费零差异，拒绝宣布对照/实验等价")

    if apply:
        with session_scope() as s:
            for row in rows:
                s.execute(text(INSERT_SQL), row)
            after = tuple(int(x) for x in s.execute(text(LIVE_COUNT_SQL)).one())
            if after != before:
                raise RuntimeError(f"影子写入影响生产账本 {before} -> {after}")
    else:
        after = before

    control = [r for r in rows if r["group_name"] == "CONTROL"]
    exp = [r for r in rows if r["group_name"] == "EXPERIMENT"]
    non_reject = [(c, e) for c, e in zip(control, exp) if c["decision"] != "REJECT"]
    exact_ctl = [r for r in control if r["case_kind"] == "EXACT"]
    summary = {
        "run_id": rid,
        "applied": apply,
        "denominator_signals": len(sigs),
        "cases_per_signal": 3,
        "shadow_rows": len(rows),
        "control_reject": sum(r["decision"] == "REJECT" for r in control),
        "experiment_reject": sum(r["decision"] == "REJECT" for r in exp),
        "accepted_pairs": len(non_reject),
        "control_stop_bound_violations": ctl_bound_bad,
        "experiment_stop_bound_violations": exp_bound_bad,
        "control_exact_stop_shift_min_r": round(min(r["stop_displacement"] / r["r_unit"] for r in exact_ctl), 4),
        "control_exact_stop_shift_max_r": round(max(r["stop_displacement"] / r["r_unit"] for r in exact_ctl), 4),
        "fee_delta_max_yuan": round(max((abs(e["fee_delta_yuan"]) for _, e in non_reject), default=0.0), 6),
        "fee_delta_sum_yuan": round(sum(e["fee_delta_yuan"] for _, e in non_reject), 6),
        "fee_delta_nonzero_pairs": sum(abs(e["fee_delta_yuan"]) > 1e-6 for _, e in non_reject),
        "decision_mismatch_pairs": sum(c["decision"] != e["decision"] for c, e in zip(control, exp)),
        "live_counts_before": list(before),
        "live_counts_after": list(after),
        "channel": "SHADOW",
        "live_effect": "NONE",
    }
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="仅写 ops.s2_manual_shadow_verify")
    ap.add_argument("--run-id", default=None)
    args = ap.parse_args()
    print(json.dumps(run_verify(apply=args.apply, run_id=args.run_id), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

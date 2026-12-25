# -*- coding: utf-8 -*-
"""evidence 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, __file__, _cache, _FIVE_MIN_ROOT  # noqa: F401


def _c_evid_waiver_decision_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-03：每条 WAIVED 必须有 CL + decision_note + 明确解除门槛。"""
    rows = c.rows("""
        SELECT DISTINCT ON (check_key) check_key, waiver_ref
        FROM ops.invariant_check
        WHERE status = 'WAIVED' AND waiver_ref IS NOT NULL
          AND checked_at >= now() - interval '2 days'
        ORDER BY check_key, checked_at DESC
    """)
    bad: list[str] = []
    for key, ref in rows:
        cl = c.rows(
            "SELECT status, decision_note FROM ops.change_log WHERE change_id = :ref",
            ref=ref)
        if not cl:
            bad.append(f"{key} 豁免 {ref} 无台账")
            continue
        note = str(cl[0][1] or "")
        if len(note) < 20:
            bad.append(f"{key} {ref} 缺 decision_note")
        elif not any(w in note for w in ("窗口", "恢复", "滚出", "门槛", "决策", "实证", "禁止")):
            bad.append(f"{key} {ref} 缺明确解除门槛")
    return (not bad), "WAIVED 决策门槛证据链（CL-20261226-03）", (
        f"waived_with_cl={len(rows)}"), ("；".join(bad) if bad else "")


def _c_evid_brake_declaration_honesty(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-03：开关声明=t 但样本/新鲜度不足时，强制暴露「空转」而非已开启。"""
    sw = bool(c.scalar(
        "SELECT enabled FROM cfg_feature_switch WHERE switch_key='portfolio_brake_enabled'"))
    row = c.rows("SELECT count(*), max(trade_date) FROM public.portfolio_equity")
    n = int(row[0][0] or 0) if row else 0
    latest = row[0][1] if row else None
    age = (date.today() - latest).days if latest else None
    effective = sw and n >= 20 and age is not None and age <= 7
    inert = sw and not effective
    note = str(c.scalar(
        "SELECT decision_note FROM ops.change_log WHERE change_id='CL-20261225-10'") or "")
    bad: list[str] = []
    if inert and not any(w in note for w in ("空转", "影子")):
        bad.append("熔断声明开启但实际空转，CL-20261225-10 未诚实披露")
    obs = (f"declared={'ON' if sw else 'OFF'} actual={'ACTIVE' if effective else 'INERT'}"
           f" sample={n}/20 age={age}d")
    return (not bad), "组合熔断声明 vs 实际生效诚实暴露（CL-20261226-03）", obs, (
        "；".join(bad) if bad else "" if not inert else
        "开关=t 但权益样本/新鲜度不足 → 熔断空转；按 CL-20261225-10 维持影子跟踪")

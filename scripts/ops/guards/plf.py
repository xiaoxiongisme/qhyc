# -*- coding: utf-8 -*-
"""plf 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, __file__, _cache, _FIVE_MIN_ROOT  # noqa: F401


def _c_plf_data_clean(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261224-01：plf 新入库/派生数据已清空，自动刷新停用，表结构与代码保留。

    若后续决定恢复 plf 数据，须另立 CL 修改本断言并恢复 6 条原口径守卫。
    """
    try:
        tbls = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref' AND table_name IN (
                'plf_mi_map','flow_margin_snapshot','flow_roll_gap_profile',
                'flow_params','flow_plf_baseline','flow_plf_baseline_pervar')
        """)
        en = c.scalar("""
            SELECT enabled::text FROM ops.scheduled_task WHERE task_id='cron_plf_mi_map_daily'
        """)
        state, detail = _plf_clean_state(c)
        ok = (tbls == 6 and en in ("f", "false", "0") and state is True)
        return ok, "plf 派生表全空、自动刷新已停用、表结构保留", \
            f"tables={tbls}/6, cron_enabled={en}, {detail}", (
                "" if ok else "plf 数据未清干净或自动刷新仍在；检查 CL-20261224-01 备份与 crontab")
    except Exception as exc:  # noqa: BLE001
        return False, "plf 派生数据已清理", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_plf_mi_shadow_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-01（方案A）：盘立方影子映射表已建且被换月事件视图真实引用，规则口径钉死。

    防「表建了没人读」与「规则被悄悄改参数」：
      1. l3_ref.plf_mi_map / l3_ref.v_plf_mi_roll_events 存在；
      2. 视图定义真引用 plf_mi_map；
      3. 近 30 日 rule_k=2 且 rule_version='plf_vol_max_k2_v2'（CL-20261223-04 阈值 +2→+3）；
      4. 近 30 日白名单品种覆盖率 >= 95%（窗口化查询，禁止全表 GROUP BY）。
    """
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        wired = c.scalar("""
            SELECT count(*) FROM pg_views
            WHERE schemaname='l3_ref' AND viewname='v_plf_mi_roll_events'
              AND replace(lower(definition), ' ', '') LIKE '%l3_ref.plf_mi_map%'
        """)
        tbl = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref' AND table_name='plf_mi_map'
        """)
        if not tbl or not wired:
            return False, "影子表存在且被换月事件视图真实引用", \
                f"table={tbl} view_ref={wired}", "缺表或视图未引用 plf_mi_map"
        wl = sorted(c.whitelist)
        stat = c.rows("""
            SELECT                    count(*) FILTER (WHERE rule_k = 2
                                     AND rule_version = 'plf_vol_max_k2_v2') AS n_ok,
                   count(*) AS n_all,
                   count(DISTINCT product) AS n_prod
            FROM l3_ref.plf_mi_map
            WHERE trade_date >= CURRENT_DATE - 30
              AND product = ANY(:wl)
        """, wl=wl)
        n_ok, n_all, n_prod = stat[0]
        ok = (n_all > 0 and n_ok == n_all and n_prod >= max(1, int(len(wl) * 0.95)))
        return ok, "影子表被换月视图真实引用且近30日规则口径=vol_max K=2、覆盖>=95%白名单", \
            f"口径合规 {n_ok}/{n_all} 行, 品种 {n_prod}/{len(wl)}", (
                "" if ok else "规则口径漂移或近30日覆盖不足；执行 scripts/ops/build_plf_mi_map.py --apply")
    except Exception as exc:  # noqa: BLE001
        return False, "影子表被换月视图真实引用且规则口径钉死", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_plf_mi_shadow_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-01（方案A）：影子映射表最新交易日追平 contract_daily，且覆盖全部白名单。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        wl = sorted(c.whitelist)
        src_d = c.scalar("""
            SELECT max(trade_date) FROM l0_raw.contract_daily
            WHERE product = ANY(:wl) AND trade_date <= CURRENT_DATE
        """, wl=wl)
        m = c.rows("""
            SELECT max(trade_date), count(DISTINCT product) FILTER (WHERE trade_date = (SELECT max(trade_date) FROM l3_ref.plf_mi_map))
            FROM l3_ref.plf_mi_map WHERE product = ANY(:wl)
        """, wl=wl)
        map_d, n_prod = m[0]
        ok = (src_d is not None and map_d == src_d and n_prod >= len(wl))
        return ok, "影子映射最新日 == contract_daily 最新日且覆盖全部白名单", \
            f"map={map_d}({n_prod}/{len(wl)}) vs src={src_d}", (
                "" if ok else "影子层未追平；收盘后执行 scripts/ops/build_plf_mi_map.py --apply")
    except Exception as exc:  # noqa: BLE001
        return False, "影子映射最新日追平 contract_daily", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_plf_mech01_capability(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#1 双端能力协商门禁：V5X 回测 API 强制附 git_sha/data_asof/profile。"""
    from app.api.routers.backtest import v5x_live_like_profile
    from app.ops.plf_protocol import get_git_sha
    src = _plf_src(c, "app/api/routers/backtest.py")
    bad = []
    if "capability_envelope" not in src or "require_capabilities" not in src:
        bad.append("回测端点未接线 capability_envelope / require_capabilities")
    env = v5x_live_like_profile()
    sha = get_git_sha()
    if sha in ("unknown", "unavailable") or not env.get("capability_ready"):
        bad.append(f"git_sha 不可用（{sha}），禁止以 unknown 通过版本关")
    if not {"git_sha", "data_asof", "profile", "capability_schema"} <= set(env):
        bad.append("v5x/profile 证据信封缺字段")
    return (not bad), "机制#1 能力协商门禁与回测证据信封", f"git_sha={sha} schema={env.get('capability_schema')}", "; ".join(bad)


def _c_plf_mech02_quota(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#2 原子配额与受理口径：DB 原子计次 + 不可重试错误不计次。"""
    from app.ops.plf_protocol import acquire_quota
    src = _plf_src(c, "app/ops/plf_protocol.py")
    bad = []
    if "ON CONFLICT (namespace, quota_key, day) DO UPDATE" not in src:
        bad.append("acquire_quota 非原子 UPSERT")
    if "charge=False" not in src or "non_chargeable" not in src:
        bad.append("缺少不可重试错误不扣额度分支")
    has_tbl = bool(c.scalar("SELECT to_regclass('ops.plf_protocol_quota')"))
    if not has_tbl:
        bad.append("ops.plf_protocol_quota 未落库")
    r = acquire_quota(c.session, "guard_selftest", "non_chargeable", daily_limit=1, charge=False)
    if r.get("count_changed") is not False:
        bad.append("charge=False 仍计数")
    return (not bad), "机制#2 原子配额与受理口径", f"table={has_tbl} non_chargeable={r.get('count_changed')}", "; ".join(bad)


def _c_plf_mech03_error_codes(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#3 错误码分级与不可重试边界（四类）。"""
    from app.ops.plf_protocol import ERROR_CATALOG, classify_error
    cats = {v[0] for v in ERROR_CATALOG.values()}
    want = {"retryable", "boundary_skip", "manual", "never_retry"}
    bad = [f"缺分类 {x}" for x in sorted(want - cats)]
    for code, cat in (("DATA_RATE_LIMIT_EXCEEDED", "retryable"),
                      ("SESSION_CLOSE_BOUNDARY", "boundary_skip"),
                      ("INVALID_IPC_RESPONSE", "manual"),
                      ("PERMISSION_DENIED", "never_retry")):
        if classify_error(code)["category"] != cat:
            bad.append(f"{code} 分类错误")
    if 'classify_error("SESSION_CLOSE_BOUNDARY")' not in _plf_src(c, "app/data/bar5m_gate.py"):
        bad.append("bar5m_gate 未真实引用错误码分级")
    return (not bad), "机制#3 错误码分级与不可重试边界", f"categories={len(cats)}", "; ".join(bad)


def _c_plf_mech04_receipt(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#4 写操作回执与结果未知对账（operation_id）。"""
    src = _plf_src(c, "app/ops/plf_protocol.py")
    bt = _plf_src(c, "app/api/routers/backtest.py")
    has_tbl = bool(c.scalar("SELECT to_regclass('ops.plf_protocol_operation')"))
    bad = []
    if not has_tbl:
        bad.append("ops.plf_protocol_operation 未落库")
    for fn in ("begin_operation", "reconcile_operation", "finish_operation"):
        if f"def {fn}(" not in src:
            bad.append(f"缺 {fn}")
    if "begin_operation(" not in bt or "finish_operation(" not in bt:
        bad.append("回测异步入口未接线 operation_id")
    return (not bad), "机制#4 写操作回执与结果未知对账", f"table={has_tbl} wired={'begin_operation(' in bt}", "; ".join(bad)


def _c_plf_mech05_cleanup(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#5 清理失败显式标记（报告成功≠任务已清理）。"""
    from app.ops.plf_protocol import cleanup_report
    bt = _plf_src(c, "app/api/routers/backtest.py")
    bad = []
    if "cleanup_report(" not in bt:
        bad.append("回测端点未返回 cleanup_ok 契约")
    r = cleanup_report({"n_trades": 1}, cleanup_ok=False)
    if r.get("cleanup_ok") is not False or "cleanup_warning" not in r:
        bad.append("cleanup_report 未显式标记失败")
    return (not bad), "机制#5 清理失败显式标记", f"cleanup_ok={r.get('cleanup_ok')}", "; ".join(bad)


def _c_plf_mech06_default_params(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#6 单组参数 / 默认参数不因回测结果回写（基线哈希）。"""
    from app.ops.plf_protocol import assert_default_params_immutable
    try:
        got = assert_default_params_immutable()
        ok, det = True, ""
    except Exception as e:  # noqa: BLE001
        ok, got, det = False, {}, str(e)[:150]
    return ok, "机制#6 源码默认参数不可回写", f"sha256={list(got.values())[0][:12] if got else 'DRIFT'}", det


def _c_plf_mech07_actual_bars(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#7 实际 K 线取数，不强制交易日历。"""
    from app.ops.plf_protocol import ProtocolError, actual_bars_only
    bad = []
    if "actual_bars_only(" not in _plf_src(c, "app/research/s2_manual_portfolio.py"):
        bad.append("S2 研究取数未接线实际 K 线口径")
    try:
        actual_bars_only([], min_bars=1)
        bad.append("空窗口未返回 NO_HISTORY_DATA")
    except ProtocolError as e:
        if e.code != "NO_HISTORY_DATA":
            bad.append("空窗口错误码非 NO_HISTORY_DATA")
    return (not bad), "机制#7 实际 K 线取数不强制日历", "wired=1 empty=NO_HISTORY_DATA", "; ".join(bad)


def _c_plf_mech08_unique_resolve(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#8 标的目录唯一解析、绝不猜测。"""
    from app.ops.plf_protocol import ProtocolError, unique_resolve
    bad = []
    trials = [([], "CONTRACT_NOT_FOUND"), ([{"key": "A"}, {"key": "B"}], "CONTRACT_AMBIGUOUS")]
    for cands, want in trials:
        try:
            unique_resolve("Q", cands)
            bad.append(f"{want} 未阻断")
        except ProtocolError as e:
            if e.code != want:
                bad.append(f"期望 {want} 实得 {e.code}")
    try:
        got = unique_resolve("Q", [{"key": "SHFE RB 2601"}])
        if got["key"] != "SHFE RB 2601":
            bad.append("唯一命中解析错误")
    except ProtocolError as e:
        bad.append(str(e))
    return (not bad), "机制#8 标的目录唯一解析不猜测", "unique=1 ambiguous/blocked=2", "; ".join(bad)


def _c_plf_mech09_no_workaround(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#9 禁止用规避动作掩盖协议/数据完整性故障。"""
    from app.ops.plf_protocol import PROHIBITED_WORKAROUNDS, ProtocolError, assert_no_workaround
    bad = []
    if len(PROHIBITED_WORKAROUNDS) < 5:
        bad.append("禁止规避清单不完整")
    try:
        assert_no_workaround("INVALID_IPC_RESPONSE", "调参规避")
        bad.append("调参规避未被阻断")
    except ProtocolError as e:
        if e.code != "INVALID_IPC_RESPONSE":
            bad.append("阻断错误码不符")
    return (not bad), "机制#9 禁止规避掩盖协议故障", f"prohibited={len(PROHIBITED_WORKAROUNDS)}", "; ".join(bad)


def _c_plf_mech10_equity_curve(c: Ctx) -> tuple[bool, str, str, str]:
    """机制#10 资金曲线口径纪律（static_equity / dynamic_equity 分列）。"""
    from app.ops.plf_protocol import EQUITY_CURVE_CALIBER, equity_curve_caliber
    r = equity_curve_caliber([100.0, 110.0], [100.0, 120.0])
    bad = []
    if set(EQUITY_CURVE_CALIBER) != {"static_equity", "dynamic_equity"}:
        bad.append("曲线口径定义不全")
    if r.get("primary") != "static_equity" or r.get("static_equity") == r.get("dynamic_equity"):
        bad.append("已实现/浮动曲线被混写")
    return (not bad), "机制#10 资金曲线口径纪律", "primary=static_equity separated=True", "; ".join(bad)

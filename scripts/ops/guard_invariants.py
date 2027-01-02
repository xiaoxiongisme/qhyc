#!/usr/bin/env python
"""qhyc 不变量守卫（Invariant Guard）。

为什么要有这个脚本
==================
2026-11-07 审计反复出现同一类失败模式：**「系统应该是什么样」只存在于人的脑子里**
或一份讨论过但没落地的方案里，于是偏差只能靠人偶然发现。

实测案例（每条都真实发生过）：
  · 白名单 38 vs cloud.yaml 50 vs L1 主连 81 vs 融合信号 41 —— 四套品种口径并存，
    白名单表已落库但下游过滤从未实施，无人察觉；
  · portfolio_equity 建表后写入方从未实现（0 行），组合熔断恒放行；
  · data_selfcheck 双开关打架（switch=t 而 task.enabled=f），日检从未执行；
  · 周度作业 DB 写 `* * 6`（apscheduler 语义=周日），与代码 `day_of_week="sat"` 相反；
  · l0_raw.minute_bar 的 layer='index' 停更 6 个交易日，全套日检零提示。

机制
====
1. 每条**不变量**是一个可执行断言：expected（承诺）vs observed（实测）。
2. 违反时不是一律报红：若 `ops.change_log` 里存在状态为
   proposed/approved/in_progress/deferred 的台账项声明了该 key，
   则降级为 **WAIVED（已知缺口，附台账 ID）**——诚实但不刷屏。
3. 台账项一旦改成 implemented，豁免自动失效，不变量必须真通过。
   → 「欠债可以，但必须挂账；挂账不许假装已还」。
4. 只有 severity=block 且真实 FAIL 才让退出码非零（可接 cron 告警/部署门禁）。

用法
====
    python scripts/ops/guard_invariants.py                # 全部检查，人读表格
    python scripts/ops/guard_invariants.py --json          # 机器读
    python scripts/ops/guard_invariants.py --record        # 结果落库 ops.invariant_check
    python scripts/ops/guard_invariants.py --alert         # FAIL 时推送（带冷却）
    python scripts/ops/guard_invariants.py --only VAR-    # 只跑匹配前缀
    python scripts/ops/guard_invariants.py --no-waiver     # 验收模式：豁免失效

退出码：0 = 无 block 级 FAIL（WAIVED 视为通过但会列出）；1 = 有 block 级 FAIL；2 = 脚本自身异常。
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

# `__file__` 在「把本脚本经 stdin 送进容器做只读校验」时不存在；
# 这种情况下以当前工作目录（容器内 /app）为仓库根，避免 IndexError 直接崩掉。
_REPO_ROOT = (Path(__file__).resolve().parents[2] if "__file__" in globals()
             and "<stdin>" not in str(__file__) else Path.cwd())
sys.path.insert(0, str(_REPO_ROOT))


def _extract_smoke_json_arg(argv: list[str]) -> str:
    """从 argv 提取 --db-smoke-json 值（支持 ``--db-smoke-json X`` 与 ``--db-smoke-json=X``）。"""
    for i, a in enumerate(argv):
        if a == "--db-smoke-json" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--db-smoke-json="):
            return a.split("=", 1)[1]
    return ""


# G-3 宿主短路入口：--db-smoke 在宿主编排临时 Docker 容器，宿主 Python 没有 sqlalchemy，
# 必须在下面导入 sqlalchemy / 守卫模块之前短路执行（纯 stdlib 实现）。
if __name__ == "__main__" and "--db-smoke" in sys.argv[1:]:
    from scripts.ops.guard_db_smoke import run_host_smoke

    _res = run_host_smoke(repo_root=str(_REPO_ROOT),
                          json_out=_extract_smoke_json_arg(sys.argv[1:]) or None)
    print(f"G-3 --db-smoke ok={_res['ok']} summary={json.dumps(_res['summary'], ensure_ascii=False)[:600]}")
    raise SystemExit(0 if _res["ok"] else 1)

from sqlalchemy import text  # noqa: E402


from scripts.ops.guards.common import *  # noqa: F401,F403
from scripts.ops.guards.common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401
from scripts.ops.guard_meta import GUARD_META, validate_guard_meta, match_expected_skip  # noqa: E402
from scripts.ops.milestone_archive import partition_active_invariants  # noqa: E402
from scripts.ops.guards.scope import (  # noqa: F401
    _c_whitelist_nonempty,
    _c_signal_in_whitelist,
    _c_config_in_whitelist,
    _c_whitelist_in_config,
    _c_l1_in_whitelist,
    _c_index_in_scope,
    _c_scope_wired,
    _c_scope_view_healthy,
    _c_l2_no_index,
)
from scripts.ops.guards.data import (  # noqa: F401
    _c_l0_layers_fresh,
    _c_l0_index_coverage,
    _c_l0_index_hist_coverage,
    _c_index_8888_lag,
    _c_ba_orphan_guard_wired,
    _c_data_anomaly_tickets_clean,
    _c_equity_fresh,
    _c_calendar_fresh,
    _c_index_8888_seam,
    _c_gap_backfill_ts_window,
    _c_cross_tf_session_grid,
    _c_cross_tf_chunk_prune,
    _c_factor_stats_healthy,
    _c_l2_fresh,
    _c_l0_realtime_fresh,
    _c_l0_src_audit,
    _c_daily_derived_fresh,
    _c_main_contract_infer_fresh,
    _c_main_contract_follow,
    _c_l0_eod_reconcile,
    _c_contract_intraday_fresh,
    _c_data_smooth_ext_fresh,
    _c_l1_no_future_bucket,
    _c_data_caliber_single_side_2020,
    _c_data_caliber_cross_year_oi,
    _c_data_caliber_loader_wired,
    _c_contract_daily_clean,
    _c_no_volume_sentinel,
    _c_ohlc_self_consistent,
    _c_amount_caliber_consistent,
    _c_data_collect_range_metadata,
    _c_data_l0_upsert_schema_pinned,
    _c_data_chunk_baseline_pinned,
    _c_data_l0_first_bar_cumulative,
)
from scripts.ops.guards.ops_schedule import (  # noqa: F401
    _c_ops_schedule_source_aligned,
    _c_task_dict_aligned,
    _c_switch_job_consistency,
    _c_weekly_dow,
    _c_jobhb_cron_aware,
    _c_schedule_parity,
    _c_task_status_source,
    _c_reaped_abort_only,
    _c_reaper_periodic_wired,
    _c_jobhb_status_source,
    _c_guard_self_liveness,
    _c_guard_run_complete,
    _c_health_ready_ratio,
    _c_task_run_duration_sanity,
    _c_guard_utc_semi_open,
    _c_s2_session_boundary_skip,
)
from scripts.ops.guards.ops_alert import (  # noqa: F401
    _c_push_delivery_healthy,
    _c_signal_writer_unique,
    _c_ops_push_quota,
    _c_ops_push_pnl_wired,
    _c_alert_digest_dedup,
    _c_alert_jobfail_window,
    _c_alert_deploy_window,
    _c_deploy_mark_head,
    _c_v5x_brief_wired,
    _c_v5x_hourlybrief_wired,
    _c_push_guard_r3,
    _c_kpi_snapshot_fresh,
    _c_kpi_snapshot_wired,
    _c_kpi_guardrail_pinned,
    _c_kpi_archive_caliber,
    _c_ops_kpi_snapshot_timeout,
    _c_kpi_breach_action,
)
from scripts.ops.guards.ops_disk import (  # noqa: F401
    _c_ops_oom_kill_watch,
    _c_db_oom_kill_watch,
    _c_pg_mem_caliber,
    _c_tsdb_compression_healthy,
    _c_compress_log_path,
    _c_mem_caliber,
    _c_compress_effective,
    _c_pgdata_bind_mount,
    _c_data_disk_safe,
    _c_backup_capacity_safe,
    _c_dr_restore_drill,
    _c_dr_restore_drill_present,
    _c_ops_overlay_cold_reclaim,
    _c_ops_repo_hygiene_audit,
    _c_ops_tsdb_agg_bound,
    _c_mkt_temp_3section,
)
from scripts.ops.guards.ops import (  # noqa: F401
    _c_browser_runtime_health,
    _c_roll_yield_zero_loud,
    _c_factor_freshness_coverage,
    _c_mpr_exit_exemption_wired,
    _c_mpr_dce_contract_continuity,
    _c_daily_refresh_wired,
    _c_bt_run_complete,
    _c_lstm_snapshot_write,
    _c_fusion_profile_pinned,
    _c_config_snapshot_fresh,
    _c_ops_data_lag_trade_day,
    _c_ops_fresh_ready_hour,
    _c_ops_fresh_trade_day,
    _c_v5x_two_batch,
    _c_mpr_exchange_coverage,
    _c_dce_sina_wired,
    _c_mpr_dce_coverage,
    _c_factor_mpr_coverage,
    _c_warehouse_receipt_coverage,
    _c_factor_retired_consist,
    _c_vwap_caliber_wired,
    _c_git_sync_env_guard,
    _c_v5x_brake_wired,
    _c_job_failure_loud,
    _c_v5x_brake_close_safe,
    _c_infer_after_map_refresh,
    _c_l0_cross_src_quiet,
    _c_l0_replay_bounded,
    _c_exit_scan_fail,
    _c_exit_scan_return_contract,
    _c_ops_qhyc_pipeline_off,
    _c_logger_bound,
    _c_auth_fail_closed,
    _c_gap_backfill_lock_guard,
    _c_ops_plf_mi_auto_wired,
    _c_ops_synth_l1_stale_window,
    _c_ops_guard_modular_wired,
    _c_ops_collect_concurrency_bounded,
    _c_ops_guard_split_ast_complete,
    _c_ops_shadow_l2_boundary,
    _c_s2_manual_shadow_verify,
)
from scripts.ops.guards.research import (  # noqa: F401
    _c_s2_manual_isolated,
    _c_s2_manual_push_wired,
    _c_s2_manual_reply_safe,
    _c_s2_manual_reply_reachable,
    _c_s2_manual_fixed_domain,
    _c_s2_report_price_guard,
    _c_s2_manual_reported_stop_fee,
    _c_s2_boundary_bar_window,
    _c_s2_placed_no_deadlock,
    _c_s2_manual_validity_caliber,
    _c_bt_fill_mode_wired,
    _c_bt_v5x_fill_mode,
    _c_bt_live_like_profile,
    _c_bt_v5x_endpoint_live,
    _c_fusion_lazy_import,
    _c_bt_ba_price_space,
    _c_research_caliber_no_lookahead,
    _c_bt_gap_filter_wired,
    _c_bt_pool_in_whitelist,
    _c_bt_b1_penalty_wired,
    _c_bt_walkforward_same_source,
    _c_bt_exec_fork_declared,
    _c_review_duplicates_controlled,
    _c_s2_manual_backtest_repro,
    _c_ml_weight_db_no_override_zero,
    _c_ml_zero_weight_inert,
    _c_ml_gate_monitor_params,
    _c_ml_shadow_logged,
    _c_ml_gate_drift_daily_source,
    _c_res_ab_gates_enforced,
    _c_s2_manual_tunnel_single,
    _c_s2_dual_track_recon_wired,
    _c_s2_dual_attribution_wired,
)
from scripts.ops.guards.plf import (  # noqa: F401
    _c_plf_data_clean,
    _c_plf_mi_shadow_wired,
    _c_plf_mi_shadow_fresh,
    _c_plf_mech01_capability,
    _c_plf_mech02_quota,
    _c_plf_mech03_error_codes,
    _c_plf_mech04_receipt,
    _c_plf_mech05_cleanup,
    _c_plf_mech06_default_params,
    _c_plf_mech07_actual_bars,
    _c_plf_mech08_unique_resolve,
    _c_plf_mech09_no_workaround,
    _c_plf_mech10_equity_curve,
)
from scripts.ops.guards.evidence import (  # noqa: F401
    _c_evid_waiver_decision_gate,
    _c_evid_brake_declaration_honesty,
)
from scripts.ops.guards.misc_v5x import (  # noqa: F401
    _c_v5x_push_channel,
    _c_v5x_push_failure_loud,
    _c_v5x_push_single_channel,
    _c_push_spool_replay_healthy,
    _c_v5x_scan_off,
    _c_v5x_p6_sessions,
    _c_v5x_snapshot_wired,
    _c_v5x_snapshot_live_price,
    _c_v5x_push_trade_only,
    _c_v5x_stop_kind,
    _c_v5x_signal_backfill_wired,
    _c_v5x_pnl_scope_label,
    _c_v5x_position_reconcile,
    _c_v5x_signal_pairing,
    _c_v5x_stop_kind_label_honest,
    _c_v5x_close_scan_wired,
    _c_v5x_engine_parity,
    _c_v5x_data_safety,
    _c_v5x_t1_gate_no_leak,
    _c_v5x_live_wired,
    _c_strategy_single_push_source,
    _c_strategy_primary_push_s2,
    _c_v5x_replay_seeded,
    _c_push_log_retired,
    _c_push_log_revival_guard,
    _c_5m_push_wired,
    _c_v5x_stop_mode_default_atr,
    _c_push_spool_writable,
    _c_notify_category_routed,
)
from scripts.ops.guards.misc_5m import (  # noqa: F401
    _c_5m_bar_fresh,
    _c_5m_bar_grid,
    _c_5m_freshness_isolated,
    _c_5m_gate_index_layer,
    _c_5m_complete_gate,
    _c_5m_exit_caliber,
    _c_5m_limit_order,
    _c_5m_exec_gate,
    _c_5m_schedule_parity,
    _c_5m_single_pos,
    _c_5m_risk_r,
    _c_5m_sim_scan_wired,
    _c_5m_exit_wired,
    _c_5m_s2_caliber,
    _c_5m_s2_exec_parity,
    _c_5m_dt_beijing_caliber,
    _c_5m_exit_poll_cadence,
    _c_5m_data_cadence,
    _c_5m_closed_bar_lag,
    _c_5m_hot_contract_fresh,
    _c_5m_minute_value_settled,
    _c_5m_scan_timing_wired,
    _c_5m_orphan_plan_free,
    _c_5m_s2_scan_wired,
    _c_exec_startup_recovery_wired,
    _c_exec_cost_audit_wired,
    _c_exec_fill_writeback_wired,
    _c_5m_s2_variety_exposure,
    _c_5m_s2_time_exit,
    _c_5m_exit_fill_closed,
    _c_5m_bucket_minute_set,
    _c_5m_exit_real_contract_price,
    _c_exec_bridge_scope,
    _c_exec_fill_atomic,
    _c_exec_fill_idempotent,
    _c_exec_bridge_fill_units,
    _c_exec_fill_no_orphan,
    _c_flow_exec_gate,
    _c_5m_exit_price_session_aware,
)
from scripts.ops.guards.misc_roll import (  # noqa: F401
    _c_bar_grid_valid,
    _c_ba_nonpositive_guarded,
    _c_roll_gap_aware,
    _c_roll_gap_data,
    _c_roll_positivity_shortcircuit,
    _c_ba_real_price_derived,
    _c_roll_finer_anchor_wired,
    _c_roll_min5_no_fake_jump,
    _c_roll_segment_pending,
    _c_minute_continuous_continuity,
    _c_roll_freq_parity,
    _c_ba_price_identity,
    _c_mig_proc_baseline,
    _c_l1_session_grid,
    _c_synth_watermark_wired,
    _c_synth_watermark_safe,
)
from scripts.ops.guards.misc import (  # noqa: F401
    _c_futures_rule_fresh,
    _c_l0_no_offhours_bar,
    _c_minute_collect_window_gated,
    _c_exit_engine_nonzero_eval,
    _c_fee_whitelist_unique,
    _c_cfg_strategy_override,
    _c_factor_z_ts_distinct,
    _c_ci_same_source_wired,
    _c_loguru_fmt_braces,
    _c_position_sync_single_entry,
    _c_position_sync_switch_declared,
    _c_backfill_gap_calendar_wired,
    _c_bs_schema_wired,
    _c_bs_isolated_from_trading,
    _c_universe_not_stale,
    _c_spot_basis_unknown_variety,
    _c_cal_rule_coverage,
    _c_calendar_forward_coverage,
    _c_calendar_coverage_horizon,
    _c_flow_overlay_wired,
    _c_flow_margin_caliber,
    _c_flow_plf_baseline,
)
from scripts.ops.guards.mkt_temp import (  # noqa: F401
    _c_mkt_temp_signal_wired,
)
from scripts.ops.guards.fund import (  # noqa: F401
    _c_fund_pit_no_lookahead,
    _c_fund_archive_wired,
    _c_fund_coverage_denom,
    _c_fund_source_grade,
    _c_fund_publish_calendar_verified,
    _c_fund_calendar_deviation_checked,
    _c_fund_nbs_schedule_drift_checked,
    _c_fund_event_shock_ingest_sla,
)


INVARIANTS: list[tuple[str, str, str, Callable[[Ctx], tuple]]] = [
    # CL-20261207-03：futures_rule 当日未发布时，V5X 日历必须由 bar 证据补齐。
    ("CAL-RULE-COVERAGE", "V5X 日历不被规则表发布节奏掐死（bar 证据兜底）", "warn", _c_cal_rule_coverage),
    ("NOTIFY-CATEGORY-ROUTED", "推送三级分级（交易时段仅信号 / 状态盘前盘后汇总）", "block", _c_notify_category_routed),
    ("CALENDAR-FORWARD-COVERAGE", "交易日历前向覆盖夜盘下一交易日（CL-20261207-04）", "block", _c_calendar_forward_coverage),
    ("PUSH-SPOOL-WRITABLE", "spool 降级目录宿主/容器双写权限（CL-20261207-04）", "block", _c_push_spool_writable),
    # CL-20261129-06/07/08：模型权重口径与门控监控（生产缺陷修复，block）。
    ("ML-WEIGHT-DB-NO-OVERRIDE-ZERO", "DB 权重不得提权 config 否决模型（xgb_pool 保持 0）", "block", _c_ml_weight_db_no_override_zero),
    ("ML-ZERO-WEIGHT-INERT", "零权重模型不参与融合（幅度/波动/参与名单一致）", "block", _c_ml_zero_weight_inert),
    ("ML-XGB-GATE-MONITOR-PARAMS", "门控漂移监控已接线且参数合规（只告警不干预交易）", "info", _c_ml_gate_monitor_params),
    # CL-20261129-10：门控漂移监控数据源从周更回测升级为日频真 OOS。
    # 只锁"影子预测有没有真的在记"与"告警有没有真的读它"，判据参数仍由上面 info 守卫覆盖。
    ("ML-XGB-SHADOW-LOGGED", "零权重模型每日预测已落 ops.model_shadow_pred（日频真 OOS 源）", "block", _c_ml_shadow_logged),
    ("ML-GATE-DRIFT-DAILY-SOURCE", "门控漂移告警真读日频影子源且保留周更兜底", "block", _c_ml_gate_drift_daily_source),
    # CL-20261121-04/05/06：5m 策略九条守卫。开关未开时只钉"接线存在+默认兼容"，
    # 真正的行为断言在开关打开后生效；避免研究代码提前污染现网。
    ("5M-BAR-FRESH", "策略池逐品种 bar_5m 追平已收完桶", "block", _c_5m_bar_fresh),
    ("5M-BAR-GRID", "策略池 bar_5m 标签全在合法网格", "block", _c_5m_bar_grid),
    ("5M-COMPLETE-GATE", "完备性门存在且被扫描器真实调用", "block", _c_5m_complete_gate),
    ("5M-FRESHNESS-ISOLATED", "扫描新鲜度异常逐品种隔离且严格门保留", "block", _c_5m_freshness_isolated),
    ("5M-EXIT-CALIBER", "离场口径 fixed(1R=3ATR/TP1.5R) + evx(吊灯+保本) 双路互斥（CL-20261129-02）", "block", _c_5m_exit_caliber),
    # CL-20261129-02：S2 口径改成最终策略（W_TREND+EVX+38品种），默认白盘两族不受污染。
    ("5M-S2-CALIBER", "S2口径（W_TREND+EVX+38品种）真接线且默认两族未污染", "block", _c_5m_s2_caliber),
    # CL-20261205-04/05：EVX 计划可落库；S2 手数、MARKET 滑点、实际成交与回测同源。
    ("5M-S2-EXEC-PARITY", "S2 手数/成交/离场计划与回测同源且 EVX 可落库", "block", _c_5m_s2_exec_parity),
    ("5M-S2-VARIETY-EXPOSURE", "S2 同品种敞口门在扫描与落单两层生效", "block", _c_5m_s2_variety_exposure),
    ("5M-S2-TIME-EXIT", "S2 240根TIME在回测与生产同源", "block", _c_5m_s2_time_exit),
    ("5M-EXIT-FILL-CLOSED", "离场计划仅累计成交覆盖余量后关闭", "block", _c_5m_exit_fill_closed),
    ("5M-BUCKET-MINUTE-SET", "5m完整桶按分钟集合校验且入场离场均接线", "block", _c_5m_bucket_minute_set),
    ("5M-EXIT-REAL-CONTRACT-PRICE", "CLOSE使用真实合约完整桶价格与显式成本", "block", _c_5m_exit_real_contract_price),
    # CL-20261130-02：生产 dt 是 UTC-aware，研究是北京墙钟；不归一就会把
    # 「白盘 9-15」扫成北京 17-23，且夜盘可能消费补写的白盘 bar。
    ("5M-DT-BEIJING-CALIBER", "5m dt 按北京墙钟判时段且夜盘扫描不出订单意图", "block", _c_5m_dt_beijing_caliber),
    # CL-20261128-02：S2 独立扫描入口真接线，白盘扫描链路逐位不动。
    ("5M-S2-SCAN-WIRED", "5m S2 独立扫描作业真接线且白盘未污染", "block", _c_5m_s2_scan_wired),
    # CL-20261129-09：离场作业 5 分钟轮询（原 :05/:35 恒早于采集，延迟≈30min）。
    ("5M-EXIT-POLL-CADENCE", "5m 离场作业每 5 分钟轮询且代码/字典一致", "block", _c_5m_exit_poll_cadence),
    # CL-20261129-17：清理旧白盘池孤儿持仓 + 信号时效门（防「建了没人管」复发）。
    ("5M-ORPHAN-PLAN-FREE", "无无人托管的离场计划残留（旧白盘池清空/无僵尸计划）", "block", _c_5m_orphan_plan_free),
    ("5M-PUSH-WIRED", "5m S2 四段推送真接线（08:45/接近/成交/14:45）且开关注册", "block", _c_5m_push_wired),
    ("5M-DATA-CADENCE", "bar_5m 刷新与 5m 决策作业同为 5 分钟，指数层转冷层窗口", "block", _c_5m_data_cadence),
    # CL-20261215-10：热/冷分层（热路径闭合桶定时+合约 5m 采集+不阻塞扫描）
    ("5M-CLOSED-BAR-LAG", "策略池闭合桶 90s 内合成追平（热路径不阻塞）", "block", _c_5m_closed_bar_lag),
    ("5M-HOT-CONTRACT-FRESH", "热路径合约分钟 5m 新鲜（主力+离场计划）", "block", _c_5m_hot_contract_fresh),
    ("5M-SCAN-TIMING-WIRED", "5m 热路径闭合桶定时/采集/等待/离场接线完整", "block", _c_5m_scan_timing_wired),
    # CL-20261215-17：源分钟非落定（在途行/首写残值）导致合成与信号失真
    ("5M-MINUTE-VALUE-SETTLED", "5m 分钟值落定（在途丢弃/同源修订/热路径两轮一致）", "block", _c_5m_minute_value_settled),
    # CL-20261216-02：指数层 8888 查公共视图恒无分钟 + 非跨零点时段恒在盘中 → 刷屏修复。
    ("5M-GATE-INDEX-LAYER", "5m新鲜度门指数层分层取值且跨零点时段判据正确", "block",
     _c_5m_gate_index_layer),
    ("5M-LIMIT-ORDER", "限价单 price_type 全链路（API/DB/payload）", "block", _c_5m_limit_order),
    ("5M-EXEC-GATE", "启用时 EXECUTION_ENABLED=1 且 broker 非 sim", "block", _c_5m_exec_gate),
    ("5M-SCHEDULE-PARITY", "5m 扫描作业 DB/代码/函数三处一致", "block", _c_5m_schedule_parity),
    ("5M-SINGLE-POS", "同一 5m 池最多一笔在场单", "block", _c_5m_single_pos),
    ("5M-RISK-R", "单笔 R=500 / 整数手 / 成本含 mult", "block", _c_5m_risk_r),
    ("5M-SIM-SCAN-WIRED", "5m 模拟盘 sim 端点/作业同源且实盘隔离", "block", _c_5m_sim_scan_wired),
    # CL-20261125-01：凡调用 logger.xxx 的模块必须绑定 logger（AST 真实调用扫描）。
    ("OPS-LOGGER-BOUND-WIRED", "logger 调用模块均已绑定 logger", "block", _c_logger_bound),
    # CL-20261124-06：5m 离场执行两环（开仓写计划 + 盘中下 CLOSE）+ 口径/实盘隔离。
    ("5M-EXIT-WIRED", "5m 离场执行两环接线且口径/实盘隔离", "block", _c_5m_exit_wired),
    # CL-20261205-06：启动恢复必须接在真实启动链，SIM 订单簿归 scheduler 所有。
    ("EXEC-STARTUP-RECOVERY-WIRED", "启动恢复真实接线且 SIM 按进程归属隔离",
     "block", _c_exec_startup_recovery_wired),
    ("EXEC-COST-AUDIT-WIRED", "费用来源可区分且订单汇总跟随最新成交",
     "block", _c_exec_cost_audit_wired),
    # CL-20261123-03：成交回报写库——ACK/查单双入口 + 幂等 + 无孤儿成交单。
    ("EXEC-FILL-WRITEBACK-WIRED", "成交回报 ACK/查单双入口写库且幂等",
     "block", _c_exec_fill_writeback_wired),
    ("EXEC-FILL-NO-ORPHAN", "近30天成交订单均有成交明细",
     "block", _c_exec_fill_no_orphan),
    ("EXEC-BRIDGE-SCOPE", "桥接四端点绑定channel+account且禁止直接写订单",
     "block", _c_exec_bridge_scope),
    ("EXEC-FILL-ATOMIC", "桥报订单锁/累计fill/状态/持仓增量同事务且幂等",
     "block", _c_exec_fill_atomic),
    ("EXEC-FILL-IDEMPOTENT", "成交快照幂等键不含价格且重复回报沿用落库均价",
     "block", _c_exec_fill_idempotent),
    # CL-20261207-01：桥接 filled_lots 口径未对齐，守卫钉住停运现状，启用即告警。
    ("EXEC-BRIDGE-FILL-UNITS", "桥接停运期 filled_lots 口径未对齐不得静默启用",
     "warn", _c_exec_bridge_fill_units),
    # CL-20261112-09：实时重放 1024 根历史窗口造成 337 行跨源冲突留痕。
    # 三条分别锁「不再新增冲突」「窗口真被裁切」「日终补缺真跑」，全部 block。
    ("OPS-L0-CROSS-SRC-QUIET", "实时采集不再反复重写跨源占位键",
     "block", _c_l0_cross_src_quiet),
    ("OPS-L0-REPLAY-BOUNDED", "实时重放窗口受控且两条采集链真接护栏",
     "block", _c_l0_replay_bounded),
    ("DATA-L0-EOD-RECONCILE", "日终全天校验按期产出且缺口为零",
     "block", _c_l0_eod_reconcile),
    # CL-20261112-11：dim_main_contract_inferred 是执行层反解真实合约的首选真源，
    # 写入方从未进仓库/未挂调度 → 停在 2026-09-30，26/50 品种静默反解到陈旧合约。
    # 两条分别锁「写入链路 + 新鲜度」与「888 实际跟随行为」，均为 block。
    ("DATA-MAIN-CONTRACT-INFER-FRESH", "主力反推字典新鲜且写入链路真实存在",
     "block", _c_main_contract_infer_fresh),
    ("DATA-MAIN-CONTRACT-FOLLOW", "888 主连实际跟随合约与反推字典一致",
     "block", _c_main_contract_follow),
    # CL-20261118-01：上面两条都是「相对比较」，spot_basis / map / inferred 三表
    # 同步落后时全绿（11-18 09:10 实证）。这条以 futures_rule 真源做绝对基准，
    # 并锁住 20:30 收敛脚本的真实接线（fail-loud + 字典 + 依赖链时序）。
    ("DATA-DAILY-DERIVED-FRESH", "日频派生链绝对新鲜且收敛链路真实存在",
     "block", _c_daily_derived_fresh),
    # CL-20261113-03：上面两条在 11-13 回归。根因不是写入方坏了，是推断作业
    # (17:25) 排在上游 main_contract_map 刷新 (18:10) 之前 45 分钟，每天只能
    # 推断到 T-1。这条锁死「下游必须晚于上游」的依赖，防再次被挪回去。
    ("OPS-INFER-AFTER-MAP-REFRESH", "主连反推推断排在上游 map 刷新之后",
     "block", _c_infer_after_map_refresh),
    # CL-20261108-23：2026-11-06 单日 206 条运维告警击穿 pushplus 额度，
    # 把共用 token 的交易信号一起打成 60 小时静默。防「恢复逐条发送」与「休市误报」复发。
    ("OPS-PUSH-QUOTA", "告警日配额与单轮 digest（不挤爆信号通道）",
     "block", _c_ops_push_quota),
    # CL-20261109-18：fusion_push_log 于 2026-11-09 DROP（推送源唯一化为 V5X 后它只剩
    # 「监控误报源」这一个作用）。删表本身很容易，难的是「不许有人再查它」和
    # 「不许顺手把推送活性判据一起删掉」——两条后果都是沉默。
    ("PUSH-LOG-RETIRED", "已退役的 fusion_push_log 无残留（库/代码/监控判据）",
     "block", _c_push_log_retired),
    # CL-20261113-05：只查「有没有对象」抓不到复活机制。研究影子引擎复用退役前
    # 旧 ORM，ensure_fusion_table 会把 069 DROP 的表 create_all 回来（11-13 15:10 实证）。
    ("PUSH-LOG-REVIVAL-GUARD", "退役表无复活路径（DB 门禁 + 引擎副本无旧 ORM）",
     "block", _c_push_log_revival_guard),
    # CL-20261109-01：11-09 00:00 那条「日线滞后 3 天」是自然日差在周末被顶到阈值，
    # 数据实际零滞后。防「判据回退成自然日差」与「真源退回已死的 l3_ref.trade_calendar」。
    ("OPS-DATA-LAG-TRADE-DAY", "日线滞后按交易日计且真源为 futures_rule",
     "block", _c_ops_data_lag_trade_day),
    # CL-20261109-02：15 张表共用自然日判据时，国庆/春节长假会让它们同时越线。
    # 防「每张表都显式分类」被漏掉（漏分类会静默落 natural，长假立刻误报）。
    ("OPS-FRESH-TRADE-DAY", "新鲜度按交易日/时间戳分类且阈值真接进判定",
     "block", _c_ops_fresh_trade_day),
    # CL-20261112-10：BA 5/15/30m 由 11:55 批量重建产出，10:00 统一判据每个交易日
    # 必报 1h55m 假告警。防「配置没人读」与「为消噪把真断更一起消掉」。
    ("OPS-FRESH-READY-HOUR", "新鲜度按表就绪时刻真接线且真生效",
     "block", _c_ops_fresh_ready_hour),
    # CL-20261108-18：恢复推送盈亏金额后，防止功能再下线 / 契约测试再僵尸化。
    ("OPS-PUSH-PNL-WIRED", "推送盈亏金额已接线且契约测试真实通过（CL-20261108-18）",
     "block", _c_ops_push_pnl_wired),
    # P2-4 E3：CI 门禁复活 + data_same_source / signal_parity 真实接线并执行。
    ("CI-SAME-SOURCE-WIRED", "CI 同源断言已接线且真实通过（E3 / P2-4）",
     "block", _c_ci_same_source_wired),
    # P2-3 E1-A/E1-B：6 处分叉用声明式白名单钉住，且断言逐项核实「声明仍成立」。
    # 特别防「参数默认值被改了但声明表没更新」——E1 结论全部建立在实测数值上。
    ("BT-EXEC-FORK-DECLARED", "执行分叉声明契约与当前行为一致（E1-A/E1-B）",
     "block", _c_bt_exec_fork_declared),
    ("VAR-WHITELIST-NONEMPTY", "白名单表非空且有效", "block", _c_whitelist_nonempty),
    ("VAR-SIGNAL-IN-WHITELIST", "融合信号品种 ⊆ 白名单", "block", _c_signal_in_whitelist),
    # info 级：cloud.yaml 是**采集口径**（归档定案：L0/日线对所有品种生效，
    # 不因不交易而停采），所以允许是超集。信号池收口由 VAR-SIGNAL-IN-WHITELIST 保证。
    ("VAR-CONFIG-IN-WHITELIST", "cloud.yaml 主连（采集口径，允许超集）", "info", _c_config_in_whitelist),
    ("VAR-WHITELIST-IN-CONFIG", "白名单 ⊆ cloud.yaml 主连", "block", _c_whitelist_in_config),
    ("VAR-L1-IN-WHITELIST", "L1 主连新数据 ⊆ 白名单 ∪ 持仓豁免", "warn", _c_l1_in_whitelist),
    # CL-20261110-03：上面那条只匹配 '888$'，15 个口径外 8888 指数连
    # 在口径生效后持续派生却完全看不见。指数层收窄后单列 block 断言锁住。
    ("VAR-INDEX-IN-SCOPE", "L1 指数层新数据 ⊆ 口径", "block", _c_index_in_scope),
    # 直接针对 2026-11-07 事故根因：白名单落库 38 行，但 L1/L2/视图**零引用**。
    # 「建了表却没人读」= 口径永远不生效，且不报错，所以必须 block。
    ("VAR-SCOPE-WIRED", "口径被 L1/L2/视图真实引用", "block", _c_scope_wired),
    ("VAR-SCOPE-VIEW-OK", "口径视图存在、非空、覆盖白名单", "block", _c_scope_view_healthy),
    ("DATA-L0-LAYERS-FRESH", "L0 各 layer 未断层", "block", _c_l0_layers_fresh),
    # CL-20261110-01：上面那条只看 max(ts)，45 个 8888 品种全天 1 根也会被 8 个
    # 跑到 23:00 的品种「代表」成 PASS。补上覆盖广度维度，专治「只看有数据的 symbol」。
    ("DATA-L0-INDEX-COVERAGE", "index 层覆盖广度未塌陷", "block", _c_l0_index_coverage),
    # CL-20261107-11：11-02/11-03 的历史指数洞（25/65 品种）在基准日滚动后
    # 逃出上面那条断言的视野，换月 ratio 门静默关闭、漏检 7 个真实换月。
    # 洞不会自愈，必须逐交易日盯住最近 6 个已收盘日。
    ("DATA-L0-INDEX-HIST-COVERAGE", "近 6 个已收盘交易日指数层无历史洞",
     "block", _c_l0_index_hist_coverage),
    # CL-20261121-03 设定、CL-20261216-11 收紧：上面两条要 5/38 缺席才报警（实测
    # 晚 3 天）。本条盯单品种 index 落后 contract，原阈值 >2 交易日太宽（冷层化后
    # 8888 只在日盘窗口写，停写次日日盘仍不红），收紧到 >1 天(24h)；配合合成脚本的
    # 动态锚点判据 + 口径内 dormant 例外形成「自愈 + 早报」双保险。
    ("DATA-INDEX-8888-LAG", "口径内 8888 指数连滞后合约层 ≤ 1 天（24h）",
     "warn", _c_index_8888_lag),
    # CL-20261110-02：跨周期对拍只查 L1，而 V5X 读 BA；非网格在途桶与
    # BA 孤儿桶两层都没人看。必须同时断言标签合法性与 BA ⊆ L1。
    ("BAR-GRID-VALID", "L1/L2 桶标签合法且 BA ⊆ L1", "block", _c_bar_grid_valid),
    # CL-20261115-04：上一条只能事后报警；防复发能力必须锁在现网过程体上，
    # 防「081 迁移写了没应用」或「过程体被旧基线覆盖」这两类静默失效。
    ("DATA-BA-ORPHAN-GUARD-WIRED",
     "BA 孤儿清理真接在唯一写入过程（现网过程体）", "block",
     _c_ba_orphan_guard_wired),
    # CL-20261110-04：负价是加法后复权的数学必然，不该「修数据」；
    # 要锁的是 V5X 真实价反解别被改回去，以及负价不渗进主连原始层。
    ("BA-NONPOSITIVE-GUARDED", "非正价仅在复权层且 V5X 已反解", "block",
     _c_ba_nonpositive_guarded),
    ("DATA-CALENDAR-FRESH", "官方交易日历覆盖到最新数据日", "block", _c_calendar_fresh),
    # CL-20261111-03 / P0-1：遗留 l3_ref.trade_calendar(INF) 止于 2026-10-08，但生产逻辑
    # 早已改读 futures_rule 真源。锁住真源新鲜度（若 seed_futures_rule 停跑会静默失能）。
    ("CAL-FUTURES-RULE-FRESH", "官方日历真源 futures_rule 覆盖到近 3 日",
     "block", _c_futures_rule_fresh),
    # CL-20261111-03 / P1：L2 后复权只处理主连 888，8888 指数连本就不进 BA（设计）。
    # 钉死「L2 不得含 8888」，防未来有人把指数误塞进后复权层。
    ("VAR-L2-NO-INDEX", "L2 后复权层不含任何 8888 指数符号", "block", _c_l2_no_index),
    # CL-20261111-09：V5X 直接读 l2_adj.bar_*m_ba，但守卫只锁 BA 形状（网格/
    # 子集/负价反解），从不查 BA 新鲜度。BA 重建环节卡住会静默滞后、V5X 读数过时，
    # 而 L0/L1 全绿。锁「口径内主连 BA 与 L1 同交易日（缺口 0）」。
    ("DATA-L2-FRESH", "口径内 38 主连 BA 与 L1 同交易日（缺口 0）",
     "block", _c_l2_fresh),
    # CL-20261216-15：因子表 UPSERT 写入会让统计失真，
    # autovacuum 阈值骨失会静默退化（实测 12 万死元组、统计行数漂到 3421）。
    ("DATA-FACTOR-STATS-HEALTHY", "因子表统计健康", "warn",
     _c_factor_stats_healthy),
    # CL-20261125-04：L1 合成真增量水位。两条都是「此刻可判」，不靠时间衰减：
    # WIRED 防「水位表建了没人读/只在单侧接线」，SAFE 防「水位前移导致静默漏桶」
    # （后者是水位方案最致命的失效模式，一旦发生，中间桶再也不重算）。
    ("SYNTH-WATERMARK-WIRED", "L1 合成水位表被主调度+收盘链真实读写", "block",
     _c_synth_watermark_wired),
    ("SYNTH-WATERMARK-SAFE", "合成水位不越过 L0 最新分钟（防前移漏桶）", "block",
     _c_synth_watermark_safe),
    # CL-20261111-09：调度器成功=作业没抛异常、采集脚本吞子进程非0退出 → 假绿。
    # 不从 job 状态判健康，直接验证「数据真落地」：最近完整交易日实时
    # akshare_1min 须覆盖全部 53 主连（每品种≥100桶）。漏采=该品种全链路断更却记 success。
    ("DATA-L0-REALTIME-FRESH", "实时主连采集覆盖最近完整交易日全部 53 主连",
     "block", _c_l0_realtime_fresh),
    # CL-20261111-03 / P0-2：8888 指数负价是后复权设计产物（接缝连续、仅 delta 消费），
    # 不可重算为正。真正故障模式是 seam delta 算错导致接缝跳变数千点。钉死接缝连续性。
    ("DATA-INDEX-8888-SEAM", "8888 指数层相邻接缝连续（缺口≤2日且跳变≤2000点）",
     "block", _c_index_8888_seam),
    # CL-20261109-04：休市期 akshare 会给「时间戳=当前时刻」的合成 bar，
    # 采集作业无时段门 → 周一凌晨写入 11 根幽灵 bar，一路进 V5X 信号源且不报错。
    ("L0-NO-OFFHOURS-BAR", "l0 无时间戳落在非交易时段的 bar", "block",
     _c_l0_no_offhours_bar),
    ("MINUTE-COLLECT-WINDOW-GATED", "采集作业与采集器都走交易时段门", "block",
     _c_minute_collect_window_gated),
    # CL-20261221-03：内联缺口回补的 bar 时间戳门（源码）+ 全层无幽灵 bar（数据）
    ("DATA-GAP-BACKFILL-TS-WINDOW", "主连缺口回补按bar时间戳过时段门且全层无幽灵bar",
     "block", _c_gap_backfill_ts_window),
    # warn 而非 block：录权益是运营动作，且调度器已有每日一条 pushplus 提醒，
    # 守卫再报 block 只会重复轰炸。挂账后变 WAIVED，录满 20 天自动转 PASS。
    ("DATA-EQUITY-FRESH", "组合权益流新鲜", "warn", _c_equity_fresh),
    # CL-20261216-05：异常工单不积压、近 7 天真异常不被历史噪音淹没。
    ("DATA-ANOMALY-TICKETS-CLEAN", "数据质量工单积压受控（无超期/近7天新增=0/在办≤500）",
     "block", _c_data_anomaly_tickets_clean),
    ("OPS-SWITCH-JOB-CONSIST", "开关表与任务字典同向", "block", _c_switch_job_consistency),
    # CL-20261206-07：人工信号不是SIM自动交易；三条断言分别钉物理隔离、
    # 扫描推送真接线、一次性回执安全。未配置公网地址时总开关必须关闭。
    ("S2-MANUAL-ISOLATED", "S2人工账本与SIM订单/券商物理隔离", "block", _c_s2_manual_isolated),
    ("S2-MANUAL-PUSH-WIRED", "S2人工扫描/PushPlus/离场提醒真实接线且默认关闭", "block", _c_s2_manual_push_wired),
    ("S2-MANUAL-REPLY-SAFE", "S2人工回执一次性限时且管理入口鉴权", "block", _c_s2_manual_reply_safe),
    # CL-20261213-01：离场作业 success 却零评估（ts/dt 列名不一致）防回归。
    ("EXIT-ENGINE-NONZERO-EVAL", "S2离场作业评估真实推进（success非零评估）", "block", _c_exit_engine_nonzero_eval),
    # CL-20261213-02：费率同条件多条 active 歧义（白名单内阻断，非白名单展示）。
    ("FEE-WHITELIST-UNIQUE", "白名单品种同条件 active 费率唯一", "block", _c_fee_whitelist_unique),
    # CL-20261213-04：trycloudflare 临时域名漂移会推出点不开的回执链接。
    ("S2-MANUAL-REPLY-REACHABLE", "S2人工回执域名可达性加固接线且当前可达", "block",
     _c_s2_manual_reply_reachable),
    # CL-20261213-06：固定域名钉住，防同步脚本回写 trycloudflare 临时域名。
    ("S2-MANUAL-FIXED-DOMAIN", "S2回执固定域名钉住且同步脚本不覆盖", "block",
     _c_s2_manual_fixed_domain),
    ("S2-MANUAL-BACKTEST-REPRO", "人工回测在发布分支可复现且成交价口径显式声明", "block",
     _c_s2_manual_backtest_repro),
    ("OPS-SIGNAL-WRITER-UNIQUE", "融合信号单一写入方", "warn", _c_signal_writer_unique),
    # CL-20261213-07：OOM kill（exit=137）独立可见，不再当排除项忽略（warn 级进日报）。
    ("OPS-OOM-KILL-WATCH", "近7天无作业被OOM kill", "warn", _c_ops_oom_kill_watch),
    # CL-20261216-01：DB 后端被内核 cgroup OOM kill 独立观测（宿主 journalctl 采集）。
    ("OPS-DB-OOM-KILL-WATCH", "postgres最近一次cgroup OOM后连续无OOM≥60min且采集心跳新鲜（CL-20261228-10）", "block",
     _c_db_oom_kill_watch),
    # CL-20261228-01：库级关闭并行查询 worker 放大，钉住 work_mem/shared_buffers
    ("OPS-PG-MEM-CALIBER", "PG会话级内存放大参数受控(并行=0/work_mem<=16MB/shared_buffers<=1GB)",
     "block", _c_pg_mem_caliber),
    # CL-20261216-07：TimescaleDB 压缩策略失败可见（job 1009 曾连续 13 次启动失败）
    # + 逾期未压缩 chunk 必须为 0（防压缩静默停滞）。
    ("OPS-TSDB-COMPRESSION-HEALTHY", "TimescaleDB压缩策略健康(无近期错误/作业成功/无逾期未压)",
     "block", _c_tsdb_compression_healthy),
    # CL-20261213-09：明早空仓重启三件套——v5x_scan 停用 + 上报价校验接线 + 幽灵plan清场。
    ("V5X-SCAN-OFF", "v5x_scan 作业字典已禁用", "block", _c_v5x_scan_off),
    # CL-20261216-02：多空策略简报管线已下线（CL-20261215-04），字典必须同步 disabled。
    ("OPS-QHYC-PIPELINE-OFF", "已下线简报管线(pipeline_* + 服务行)字典保持disabled", "block",
     _c_ops_qhyc_pipeline_off),
    ("S2-REPORT-PRICE-GUARD", "上报价偏离校验接线（0.5R拒绝+1%告警）", "block",
     _c_s2_report_price_guard),
    # CL-20261214-04：末根bar信号静默丢失防回归（运行时行为 + 源码接线）。
    ("S2-BOUNDARY-BAR-WINDOW", "S2时段末根bar信号窗口覆盖（防静默丢失）", "block",
     _c_s2_boundary_bar_window),
    # CL-20261214-08：PLACED 回执永久死锁防回归（超时释放 + 二次回执接线）。
    ("S2-PLACED-NO-DEADLOCK", "S2 PLACED回执无死锁（超时释放+二次回执）", "block",
     _c_s2_placed_no_deadlock),
    # CL-20261214-10：方案①正名后必须钉住「bar 起点起算 / 用户窗口=配置-5min」。
    ("S2-MANUAL-VALIDITY-CALIBER", "S2有效期口径bar起点起算且盘前文案不误导", "block",
     _c_s2_manual_validity_caliber),
    # CL-20261214-11：跨年日历覆盖。futures_rule 对未来日期恒无表（No tables found），
    # 旧三分判定对任何未来日期都退化为「周一~周五」→ 2027-01-01 元旦被判交易日。
    # 锁三件事：覆盖 horizon ≥30 天、节假与交易日不重叠、11 个 2027 锚点真跑正确。
    ("CALENDAR-COVERAGE-HORIZON", "交易日历确认边界≥30天且2027节假日判定正确", "block",
     _c_calendar_coverage_horizon),
    # CL-20261214-12：运行流水配对错位。实测 0.9s 的作业全记 300.0s（=调度间隔），
    # 台账因此无法判断卡死、真实失败会被下一轮 success 掩盖。block 级钉死。
    ("OPS-TASK-RUN-DURATION-SANITY", "运行流水时长不混淆且无超45分钟running", "block",
     _c_task_run_duration_sanity),
    # CL-20261214-14：固定域名之外不得再有遗留 quick tunnel 公网入口（unless-stopped 会复活）。
    ("S2-MANUAL-TUNNEL-SINGLE", "S2回执仅固定域名入口且遗留quick tunnel不可达", "warn",
     _c_s2_manual_tunnel_single),
    # CL-20261214-15：DB schedule 是元数据，cron_* 真实触发在宿主 crontab。
    # task_runner 把宿主行镜像到流水 payload.host_cron，比对两处防「只改 DB 假修复」。
    ("OPS-SCHEDULE-SOURCE-ALIGNED", "DB调度字典与宿主crontab实际触发行一致", "block",
     _c_ops_schedule_source_aligned),
    # CL-20261109-21：从「三个周度作业 != 6」扩展到全部带星期位的 apscheduler
    # 作业真实触发星期比对；`1-5` 这类范围错位此前完全没被覆盖，直接让 inventory
    # 每个周一停跑。升级 block：这类错误必然静默断供，不能只当告警。
    ("OPS-WEEKLY-DOW", "DB cron 真实触发星期与代码意图一致", "block", _c_weekly_dow),
    # CL-20261110-10 A：周频改期造成 13 天合法空档被固定 9 天阈值误报成「链路停摆」。
    # 判据换成 cron 感知后，必须用行为对拍锁住「改期不误报 + 连续漏跑仍告警 + 真实接线」。
    ("OPS-JOBHB-CRON-AWARE", "周/月频心跳按 cron 推算应触发且判据真实接线", "block",
     _c_jobhb_cron_aware),
    # CL-20261110-14 C：/var/log 硬编码靠 sudo 维持，且 psql 无 ON_ERROR_STOP 会假绿。
    ("OPS-COMPRESS-LOG-PATH", "压缩脚本日志落在项目可写目录且失败可冒泡", "block",
     _c_compress_log_path),
    # CL-20261111-14：只验「接线」不够——6 张 bar hypertable 合计 5.4 GB 长期
    # compression_enabled=f / 无策略 / 不在存量 SQL 里，作业却天天记 success。
    ("OPS-COMPRESS-EFFECTIVE", "6 张 bar hypertable 压缩真生效", "block",
     _c_compress_effective),
    # CL-20261111-13 / A 接线 S1：熔断模块齐备 + 开关开着，但唯一消费点在
    # fusion_v34 关闭时的 early return 之后（永不可达）→ 投产链路从无保护。
    ("OPS-V5X-BRAKE-WIRED", "V5X 组合熔断真接线", "block",
     _c_v5x_brake_wired),
    # CL-20261110-15：11-09 roll_yield 0 行假绿 + f_atr_pctile 逐日 0 行巡检盲区。
    ("OPS-ROLL-YIELD-ZERO-LOUD", "roll_yield 整交易日零写入必须非零退出且调度已接线",
     "block", _c_roll_yield_zero_loud),
    ("OPS-FACTOR-FRESHNESS-COVERAGE", "因子巡检按交易日出覆盖判据且补算链路真实接线",
     "block", _c_factor_freshness_coverage),
    # CL-20261110-12：11-06 DCE 11 个合约数值腰斩，品种数型监控全 PASS。
    ("OPS-MPR-DCE-CONTRACT-CONTINUITY", "DCE 会员持仓逐合约规模连续（无腰斩/暴涨）",
     "block", _c_mpr_dce_contract_continuity),
    # ★ 2026-12-15（CL-20261215-08）：灾备可恢复性——备份"成功"≠"可恢复"。
    # 恢复演练失败/覆盖率不足 = block；演练记录缺席 = warn（显性化"未验证"）。
    ("OPS-DR-RESTORE-DRILL", "灾备恢复演练通过（可恢复性可验证）",
     "block", _c_dr_restore_drill),
    ("OPS-DR-RESTORE-DRILL-PRESENT", "灾备演练记录存在且不过期",
     "warn", _c_dr_restore_drill_present),
    # ★ 2026-12-15（CL-20261215-09）：离场失败不得静默降级。
    ("OPS-EXIT-SCAN-FAIL", "离场扫描最近失败后已连续成功 >=6 次且当前未停摆（CL-20261231-02 当下可判定）",
     "block", _c_exit_scan_fail),
    ("OPS-EXIT-SCAN-RETURN-CONTRACT", "离场扫描跳过路径返回结构化结果且记账层禁写字符串 None（CL-20261231-03）",
     "block", _c_exit_scan_return_contract),
    # CL-20261122-04：退场豁免是放宽判据，必须有真实引用断言锁住——
    # 既防「定义了没接线」，也防条件被悄悄放宽到放过采集坏值。
    ("OPS-MPR-EXIT-EXEMPTION-WIRED", "DCE 退场豁免真接线且坏值不放行",
     "block", _c_mpr_exit_exemption_wired),
    ("OPS-DAILY-REFRESH-WIRED", "日频刷新链接通且失败冒泡", "block",
     _c_daily_refresh_wired),
    ("OPS-MEM-CALIBER", "内存告警读 cgroup 限额（非宿主全局口径）", "block", _c_mem_caliber),
    ("OPS-LSTM-SNAPSHOT-WRITE", "LSTM 快照共享卷可写且原子写已启用", "warn", _c_lstm_snapshot_write),
    # warn 而非 block：重跑期间最新 run 天然是半成品，靠「活跃写入 <2h」放行；
    # 只有停滞超过 2h 才报，正好抓住 CL-20261108-02 的容器重启误杀。
    ("OPS-BT-RUN-COMPLETE", "最新回测 run 完整或仍在活跃写入", "warn", _c_bt_run_complete),
    # CL-15 之前挂 high 却零断言覆盖：算法一旦回退或重跑错归，没有任何告警。
    # 一条防 SP 回退、一条盯当前主表状态，都是「此刻可判」，不靠时间衰减。
    ("L2-ROLL-GAP-AWARE", "L2 换月映射跨休市感知（055 未回退）", "block", _c_roll_gap_aware),
    ("L2-ROLL-GAP-DATA", "PF888 夜盘换月段位置与后复权偏移", "block", _c_roll_gap_data),
    ("L2-POSITIVITY-SHORTCIRCUIT", "min5 shift 默认路径短路（056 未回退）", "block",
     _c_roll_positivity_shortcircuit),
    # P2-1：审计报告 §4④「三套参数口径并存」的防漂移断言。此前无任何断言在盯
    # 「回测的参数是不是生产在跑的参数」，静默调参 / 静默覆盖都无人察觉。
    ("OPS-FUSION-PROFILE-PINNED", "实际生效 fusion 参数与已登记 V3.4 基线一致",
     "block", _c_fusion_profile_pinned),
    # P2-2：把「哪次启动 / 哪条信号用的是哪套参数」变成机器可判。
    # 特别防「加了列没人填」——qhyc 历史上最隐蔽的失效模式。
    ("OPS-CONFIG-SNAPSHOT-FRESH", "启动快照与信号流水绑定当前生效 params_hash",
     "block", _c_config_snapshot_fresh),
    # P2-3 前置：成交口径是回测结论的地基。此前 close 模式硬编码、无任何断言盯它，
    # 「改成下一根开盘」或「默认被悄悄改掉」都不会有人发现。行为级对拍而非只查源码。
    ("BT-FILL-MODE-WIRED", "回测成交口径 fill_mode 真实接线（默认 next_open +1tick）",
     "block", _c_bt_fill_mode_wired),
    # E1-C / CL-20261108-15：0.5 ATR 不利跳空过滤（语义 B 整段作废）。
    # 行为级合成 K 对拍 + AST 真实引用 + 活跃品种 tick_size 覆盖，
    # 防「定义了没人用」「静默丢滑点」「退化成延后一根」三种假绿。
    ("BT-GAP-FILTER-WIRED", "E1-C 跳空不利过滤（0.5 ATR / 语义 B）真实接线",
     "block", _c_bt_gap_filter_wired),
    # C2b / CL-20261109-05：V5X 回测原为「同根收盘」，与 fusion 的 E1-C 差一整个
    # 成交假设，却没有任何东西阻止别人拿 +273,705 去和 V3.4 比。断言同时钉
    # 「默认口径」「真实接线」「close 零回归」「next_open 确实落在下一根开盘」。
    ("BT-V5X-FILL-MODE-WIRED", "V5X 回测成交口径接 E1-C（默认 next_open / close 零回归）",
     "block", _c_bt_v5x_fill_mode),
    # CL-20261117-02：类默认 gate_lag=0/frozen 是历史归档口径（含前视），
    # 只有 ab_v5x_backtest.py 是 live-like 入口。钉死它的默认值=实盘常量，
    # 防「改一个默认值就悄悄回到含前视、与实盘不可比」。
    ("BT-LIVE-LIKE-PINNED", "live-like 回测默认口径钉死生产 V5X（lag/regime/src/fill）",
     "block", _c_bt_live_like_profile),
    # CL-20261117-03：Web 的 /backtest/v5x/live-like 端点口径取自 live 常量，
    # 且请求模型不接受口径覆盖——防网页又变回「拿另一套策略对比实盘」。
    ("BT-V5X-ENDPOINT-LIVE", "Web V5X live-like 端点口径取自 live 常量（不可覆盖）",
     "block", _c_bt_v5x_endpoint_live),
    # CL-20261117-06：V3.4 fusion 改为端点内惰性 import，不得再是 backtest 路由
    # 模块级加载前置条件（否则 fusion 一坏，V5X 端点跟着挂）。
    ("BT-FUSION-LAZY-IMPORT", "V3.4 fusion 从 backtest 路由解耦（惰性 import）",
     "block", _c_fusion_lazy_import),
    # CL-20261109-10：P6 会话末根集合被历史并集污染，9:00/13:00 被当成末根，
    # SF/SM 十年零成交，且实盘/回测随载入窗口长度分叉。
    ("V5X-P6-SESSIONS", "P6 会话末根取常态末根（非历史并集）", "block",
     _c_v5x_p6_sessions),
    # CL-20261109-08：V5X 只推事件不推持仓，用户漏看一条 CLOSE 就彻底失联；
    # 首份人工清单 5 个仓抄反了 4 个方向，所以「方向标签」也进断言。
    ("V5X-SNAPSHOT-WIRED", "理论持仓快照真实接线且方向标签正确", "block",
     _c_v5x_snapshot_wired),
    # CL-20261124-01：现价改取分钟真实价；必须挡住「换价顺手改了止损/回放口径」。
    ("V5X-SNAPSHOT-LIVE-PRICE", "V5X 快照现价分钟价接线且止损/回放口径隔离", "block",
     _c_v5x_snapshot_live_price),
    # CL-20261128-03：交易消息只含持仓/计划/累计盈亏，系统状态另发一条；
    # 挡住「状态词回流交易消息」「累计口径漂移到别的起点/字段」两类静默漂移。
    ("V5X-PUSH-TRADE-ONLY", "V5X 推送分流（交易信息单一消息 / 系统状态独立）", "block",
     _c_v5x_push_trade_only),
    # CL-20261124-05：离场原因细分。挡住「改 reason 顶替 stop / net 反推吊灯 /
    # 列没加静默丢字段」三种失效——都表现为「照常推送但机制标错」。
    ("V5X-STOP-KIND", "V5X 离场原因细分（吊灯/初始/保本）真实接线", "block",
     _c_v5x_stop_kind),
    # CL-20261211-03：漏扫补扫 / 分口径盈亏 / 中性文案三件套。
    # 12-11 实证：应出 142 条仅落库 101（漏 65 条净 -7,325）；-8,797 混入
    # 3 条从未推送的 replay；13 笔 trail 中 11 笔实亏却被标「锁盈」。
    # CL-20270101-07：V5X 整体退役、S2 接管唯一策略后，v5x_backfill.enabled=f
    # 是正确下线态（缺行仍 FAIL）；「V5X 四作业全禁用」由 STRATEGY-PRIMARY-PUSH-S2
    # 字典层独立钉死，二者组合闭环（仿 CL-20261212-07 范式）。
    ("V5X-SIGNAL-COMPLETENESS", "V5X 补扫接线 + 日线判据对齐（退役允许字典禁用）",
     "block", _c_v5x_signal_backfill_wired),
    ("V5X-PNL-SCOPE-LABEL", "V5X 累计盈亏分 live/replay 两口径展示",
     "block", _c_v5x_pnl_scope_label),
    ("V5X-STOP-KIND-LABEL", "V5X 离场文案中性（无「锁盈」误导后缀）",
     "block", _c_v5x_stop_kind_label_honest),
    # CL-20261212-01：系统理论持仓被当成实盘持仓展示 → 用户照单核对处处无仓。
    # 12-12 实证两者在 5 个共有品种方向/手数全不符；必须双口径如实展示差异。
    ("V5X-POSITION-RECONCILE", "V5X 持仓双口径对账（系统理论 vs 已推送跟随）",
     "block", _c_v5x_position_reconcile),
    # CL-20261212-03：孤儿信号（无仓加仓/无仓却平/手数不足/方向相反）持续发生，
    # 最近 12-10 HC888 仍在推。必须标注「勿照此下单」，不拦截、不改策略。
    ("V5X-SIGNAL-PAIRING", "V5X 推送信号账本配对标注（孤儿信号勿照单操作）",
     "block", _c_v5x_signal_pairing),
    # CL-20261109-17：用户要求「60m 收盘 +10s 扫描推送」。四个接缝都可静默断掉
    # （标签不同源 / 没注册 / 字典被写成 5 段 cron / 半截桶门失效），且表现都是
    # 「照常运行就是不推」。这条把它们钉在一处。
    ("V5X-CLOSE-SCAN-WIRED", "V5X 收盘即时扫描链接线（标签同源/注册/字典惰性/窗口语义）",
     "block", _c_v5x_close_scan_wired),
    # CL-20261109-07：ops.scheduled_task.schedule 会覆盖代码 CronTrigger（字典赢）。
    # fusion_scan 字典 1,31 vs 代码 5,35；v5x_scan 靠 executor='manual'+'unknown'
    # 两条巧合才保住节奏 —— 纯属幸存，必须变成断言。
    ("OPS-SCHEDULE-PARITY", "调度频率单一真相（字典 == 代码）", "block",
     _c_schedule_parity),
    # CL-20261108-09：YamlConfig 一度没有 strategies 字段，params_for 恒返回 {}，
    # 而 scheduler 的注释写着「写了就会覆盖」——又一次「口径只存在注释里」。
    ("CFG-STRATEGY-OVERRIDE-WIRED", "策略 config 覆盖层真实生效（strategies.<key>.params）",
     "block", _c_cfg_strategy_override),
    # CL-20261108-06：换月映射有 SQL / Python 两份实现，历史上三次「改一边忘另一边」。
    # 063 首次实施还从 055 文本重建、把 056 的 shift 短路一起覆盖掉（166s/品种、
    # 重新踩 OOM 路径）。两条断言：双真源一致 + 数据层无假跳空。
    ("ROLL-FINER-ANCHOR-WIRED", "min5 锚点取桶内第一根（SQL+056 短路 / Python 双真源）",
     "block", _c_roll_finer_anchor_wired),
    # 2026-11-09 起判据换成精确恒等式：段首那根的 (Δba − Δraw) 必须正好等于 −roll_delta。
    # 原阈值法（|Δba|>50 且 raw 未跳）会把「缺口落在段首 bar 的 open 里」的
    # 正确形态误判成假跳空（OI888@2012-11-02、SF888@2016-09-28 两根即此类）。
    ("ROLL-MIN5-NO-FAKE-JUMP", "5m 换月 delta 精确落在段首（无假跳空）",
     "block", _c_roll_min5_no_fake_jump),
    # CL-20261108-05：四个频率各自建段，历史上不同频率是在不同版本的检测代码下
    # 生成的，"min5 比 min15 少几段"到底是合法的分辨率合并还是丢事件，肉眼分不出。
    # 用 Σroll_delta 守恒 + 段数单调两条恒等式把"同源"钉住（廉价的聚合，不是重算）。
    # CL-20261109-14：旧网格（time_bucket 左沿）内部自洽，跨周期对拍抓不到，
    # 只能直接检 bucket 墙钟。这是「口径已统一」唯一可验证的判据。
    ("L1-SESSION-GRID", "白名单 2015+ L1 bucket 全落在会话网格（旧网格残留=0）",
     "block", _c_l1_session_grid),
    ("ROLL-FREQ-PARITY", "四频换月段同源（Σroll_delta 跨频相等 + 段数单调）",
     "block", _c_roll_freq_parity),
    # CL-20261216-11：P0-2 的回归守卫。修复前 roll_segment 全表停在 11-04 也无人
    # 报警；本条用与调度器同式的双门预检看「现在还有没有检出但没落段的新换月
    # 事件」，并校验字典+代码双侧在位，堵住作业停摆/被禁/注册被删的静默失效。
    ("ROLL-SEG-PENDING", "换月事件全部落段且 roll_segment_build 作业在位",
     "block", _c_roll_segment_pending),
    # CL-20261216-12：主连分钟缺口自愈的回归守卫。上轮误把小节休市当缺口，
    # 真实缺陷是交易时段边界少量品种连续几分钟缺失且无重试；本条用与自愈作业
    # 同式的对拍 + gaps-and-islands，只判 ≥10min 连续缺口（≥2 个自愈周期），
    # 并校验字典行在位，堵住作业停摆/被禁的静默失效。
    ("MINUTE-CONTINUOUS-CONTINUITY", "主连分钟无 ≥10min 连续缺口且自愈作业在位",
     "block", _c_minute_continuous_continuity),
    # CL-20261109-12：增量重建只补新桶，l1 历史被修订后 ba 会静默保留错的 close
    # （adj_offset 却仍正确）。2026-11-09 252/252 对拍才发现 37/38 品种在
    # 2026-10-21~10-28 违约、60m 最大 215 点。这条断言把"静默错位"变成红灯。
    ("BA-PRICE-IDENTITY", "后复权行与原始价自洽（ba.close - adj_offset == raw.close）",
     "block", _c_ba_price_identity),
    # CL-20261111-10：V5X 两批次推送。防「机制写了没人读」——
    #   收盘链必须真按「已定稿/未定稿」拆两批，未定稿品种的信号不许被
    #   dedupe_key 永久固化（残缺 bar 算出的错信号不可逆）。
    #   三面验：AST 真实引用 + 行为级对拍（安全阀真的压得住）+ 窗口口径与合成器同源。
    ("OPS-V5X-TWO-BATCH", "V5X 两批次推送真接线且安全阀真生效",
     "block", _c_v5x_two_batch),
    # CL-20261109-13：2026-11-09 一天之内两次「拿旧迁移作基线 CREATE OR REPLACE」——
    # 063 覆盖 056、065 覆盖 053。每次只丢一个 token，而既有断言各自只盯自己那一个，
    # 正好漏掉被覆盖的那一方。这条按「迁移来源」逐 token 追责，缺了直接报哪个迁移被回退。
    ("MIG-PROC-BASELINE", "关键过程未被旧基线覆盖（迁移 token 集合完整）",
     "block", _c_mig_proc_baseline),
    # P2-3 E2：walkforward 此前用 HourlyBar 查范围，src='bar_60m' 时 0 行 →
    # run_walk_forward 默认调用静默「无数据」。行为级同源对拍，防第二条读取路径复活。
    ("BT-WALKFORWARD-SAME-SOURCE", "walk-forward 日期范围取自唯一 K 线真源",
     "block", _c_bt_walkforward_same_source),
    # CL-20261108-12 / 用户 19:48 拍板：38 白名单是回测与交易池唯一口径。
    # 行为级拒绝非白名单 + AST 真实引用 + 持仓豁免仍在数据链路，三面防漂移。
    ("BT-POOL-IN-WHITELIST", "回测品种池严格 38 白名单（持仓豁免只留数据链路）",
     "block", _c_bt_pool_in_whitelist),
    # P2-5 / CL-20261108-19：B1 执行惩罚（路线图 §3.3 第 2/3/4 项）。
    # 行为级对拍（盘中击穿/一字K/保证金/未收盘K）+ off 逐位零回归 + AST 引用，
    # 防「字段建了没人读」「盘中击穿静默失效」「低波动被误判成停板」三种假绿。
    ("BT-B1-PENALTY-WIRED", "B1 执行惩罚真实接线（盘中击穿/一字K/保证金/未收盘K）",
     "block", _c_bt_b1_penalty_wired),
    # A1 / CL-20261108-20：`member_net_z` 是**横截面** z（品种间排序），却被当
    # 单品种择时门用，实测 19/38 品种 |z|>=1 占比为 0%（静默 100% 误杀）。
    # 断言同时验「两种 z 真不是一回事」（含无前视）与「时序 z 已注册并有数据」。
    ("FACTOR-Z-TS-DISTINCT", "横截面 z 与时序 z 语义可辨且时序 z 已落库",
     "block", _c_factor_z_ts_distinct),
    # A2 / CL-20261108-21：后复权价不是可成交价（JD888 实测 ba.close=-462）。
    # 断言用合成 K 对拍「换月假跳空被消除 + 成交价取真实价」，防静默失真。
    ("BT-BA-PRICE-SPACE", "后复权维度的信号空间与真实价空间已分离",
     "block", _c_bt_ba_price_space),
    # C1 / CL-20261108-22：V5X.3 引擎移植。价值全在「逐位复现冻结版」，
    # 参数或门控一次静默改动就让历史数字不可比，故用行为级门控对拍钉住。
    ("V5X-ENGINE-PARITY", "V5X.3 引擎默认值=冻结参数且五道门控仍生效",
     "block", _c_v5x_engine_parity),
    ("V5X-DATA-SAFETY", "V5X 官方日历真源、会员 z 有效、定稿异常 fail-closed",
     "block", _c_v5x_data_safety),
    ("RES-CALIBER-NO-LOOKAHEAD", "M4 冻结权重、V5X ADD 拒单作废、逐腿成本可重建",
     "block", _c_research_caliber_no_lookahead),
    # C3 / CL-20261108-08：小时级推送链路。两条断言分别钉「口径」与「接线+反解」：
    # t-1 偷看当日会让回测好看但实盘做不到；接线断了或忘反解则推的是负价。
    ("V5X-T1-GATE-NO-LEAK", "V5X t-1 门控不得使用当日日线",
     "block", _c_v5x_t1_gate_no_leak),
    ("V5X-LIVE-WIRED", "V5X 小时扫描已接线且出口价已反解",
     "block", _c_v5x_live_wired),
    # CL-20261108-25：BA 是等差后复权，只对差值平移不变。日频派生（振幅率、
    # 对数收益）若留在 BA 空间，负价处会符号翻转 / 除零，且全程不报错。
    ("BA-REAL-PRICE-DERIVED", "BA 空间的日频派生已回真实价",
     "block", _c_ba_real_price_derived),
    # CL-20261108-24：loguru 只认 {}。写成 %s 会原样打印占位符并丢参数，
    # 事故排查时最需要的信息恰好丢失。只查 loguru 调用方（标准库 %s 是对的）。
    ("LOGURU-FMT-BRACES", "loguru 调用不得使用 % 占位符",
     "block", _c_loguru_fmt_braces),
    # CL-20261108-26：持仓同步此前是「断链 + 一句谎话」——apply_fill 零调用方，
    # bridge_report 的注释却声称持仓已被维护。收口成唯一入口并用开关关掉；
    # 这里钉住「只能有一个入口」与「开关行真的在表里」。
    ("POSITION-SYNC-SINGLE-ENTRY", "写实盘持仓只有 position_sync 一个业务入口",
     "block", _c_position_sync_single_entry),
    ("POSITION-SYNC-SWITCH-DECLARED", "持仓同步/策略单源开关已登记（区分『故意关』与『行不存在』）",
     "block", _c_position_sync_switch_declared),
    # CL-20261108-27：V3.4 停用、V5X.3 接唯一推送源。两个开关同时开是最危险状态：
    # 微信里会同时出现「开多」和「平空」，而两边都自认为对。
    ("STRATEGY-SINGLE-PUSH-SOURCE", "V3.4 与 V5X.3 不得同时作为生产推送源",
     "block", _c_strategy_single_push_source),
    # CL-20261212-07：用户授权 S2 接管唯一推送源、V5X 下线。旧守卫只管
    # V3.4/V5X 互斥、且只查代码接线不查开关值，证明不了「推送源真的切了」，
    # 故新增 block 断言钉死「S2 推 / V5X 停」的此刻状态 + S2 四段真接线。
    ("STRATEGY-PRIMARY-PUSH-S2", "S2 为唯一生产推送源（V5X 已停 + S2 四段真接线）",
     "block", _c_strategy_primary_push_s2),
    # CL-20261108-28：V5 统计起点（2026-11-05 夜盘）必须落在库里。
    # warn 而非 block：回放是一次性数据动作，清库重来不该把守卫打成永久红。
    ("V5X-REPLAY-SEEDED", "V5X 回放补录已落库（source 列 + replay 行）",
     "warn", _c_v5x_replay_seeded),
    # CL-20261109-06：V5X 是唯一推送源，通道退化 = 策略不可用。
    ("V5X-PUSH-FALLBACK-WIRED", "V5X 推送带备用通道且失败可补发",
     "block", _c_v5x_push_channel),
    ("V5X-PUSH-FAILURE-LOUD", "V5X 推送失败必须升级为任务失败",
     "block", _c_v5x_push_failure_loud),
    # 配置态：空值不阻断发布，但要让「单通道」在每轮报告里持续可见。
    ("V5X-PUSH-SINGLE-CHANNEL", "推送存在有效降级路径（webhook 或 spool 信箱）",
     "warn", _c_v5x_push_single_channel),
    # CL-20261129-12：降级通道自己崩了，反而变成告警风暴源头（真实发生过）。
    ("PUSH-SPOOL-REPLAY-HEALTHY", "spool 重放作业可正常执行且近 24h 有成功",
     "block", _c_push_spool_replay_healthy),
    # CL-20261216-04：投递当前健康（连续失败/2h丢失/失败风暴/spool 超限）。
    ("OPS-PUSH-DELIVERY-HEALTHY", "推送投递健康（无连续失败/2h无丢失/spool不超限）",
     "block", _c_push_delivery_healthy),
    # CL-20261129-13：字典必须如实描述运行态（TSDB 覆盖/target 可解析/真节奏）。
    ("OPS-TASK-DICT-ALIGNED", "任务字典如实描述运行态",
     "warn", _c_task_dict_aligned),
    # CL-20261129-18：结构止损（Q7「结构防守位」假设）为研究开关，默认必须 atr。
    ("V5X-STOP-MODE-DEFAULT-ATR", "V5X 默认止损仍为纯 ATR（结构止损仅研究开关）",
     "block", _c_v5x_stop_mode_default_atr),
    # CL-20261130-01：所有策略研究必须复用同一套四关框架，且只手工触发。
    ("RES-AB-GATES-ENFORCED", "A/B 四关框架已接线且保持手工触发",
     "block", _c_res_ab_gates_enforced),
    ("RES-DUPLICATE-CALIBER-CONTROLLED", "5m落单/EVX状态机/研究指标单一真源",
     "block", _c_review_duplicates_controlled),
    # CL-20261110-05：11-09 总行数 -26% 只有 DCE 一个所塌陷，旧新鲜度断言
    # 被「其它三所有数据」掩盖。按交易所各自中位数比，才看得见单所静默断档。
    ("OPS-MPR-EXCHANGE-COVERAGE", "各交易所持仓排名覆盖未塌陷",
     "warn", _c_mpr_exchange_coverage),
    # CL-20261110-07：节后首日（10-08）被星期几众数误判成缺口 → 补进合成脏 bar。
    ("BACKFILL-GAP-CALENDAR-WIRED", "5m 缺口探测接交易日历（防节后首日假阳性）",
     "block", _c_backfill_gap_calendar_wired),
    # CL-20261110-11 / 用户 18:16 拍板①：DCE 官网瑞数 412 时改用新浪单合约补齐。
    # 源码级锁「按名次对齐 + 禁批量清单 + 三道质量门 + 真实接线」，
    # 数据级锁「近 30 天逐日品种覆盖」，防止再出现 11-09 那种单所静默断档。
    ("OPS-DCE-SINA-WIRED", "DCE 新浪单合约通道真实接线且对齐口径正确",
     "block", _c_dce_sina_wired),
    ("OPS-MPR-DCE-COVERAGE", "DCE 会员持仓排名逐日品种覆盖未塌陷",
     "block", _c_mpr_dce_coverage),
    # CL-20261110-08：明细补数 → summary 55 品种，但 18:00 B 组作业已跑完，
    # 因子层停在 41 品种；因子巡检只看整表 max(trade_date)，永远等不到重算。
    # 逐日比对 summary 与 5 个会员类因子的品种数，把「补数后忘记重算」变成可判定的当前状态。
    ("OPS-FACTOR-MPR-COVERAGE", "会员类因子逐日品种覆盖与 summary 一致",
     "block", _c_factor_mpr_coverage),
    # CL-20261226-22：仓单 DCE/GFEX 12-25 整所 0 行导致 warehouse_receipt_z 61→40 品种，
    # 而仓单此前无覆盖守卫且采集脚本浏览器缺失时返回 0 记 success。日历锚定防 0 行日缺席。
    ("OPS-WAREHOUSE-RECEIPT-COVERAGE", "仓单逐日四所覆盖未塌陷（日历锚定）",
     "block", _c_warehouse_receipt_coverage),
    # CL-20261110-16：f_amt_conc 因 X888 主力连续 amount 全 NULL 而结构性不可算，
    # 正式退役。锁「代码真接线 + registry 标记 + 历史不删」，防只改注释或删数据蒙混。
    ("OPS-FACTOR-RETIRED-CONSIST", "退役因子在巡检中真接线且历史数据保留",
     "block", _c_factor_retired_consist),
    # CL-20261110-17：f_vwap_dev 有值但语义失真（amount=0 退化成 cl/atr*100），
    # 逐日覆盖类巡检看不见 → 必须锁源码口径 + 数值量级。
    ("OPS-VWAP-CALIBER-WIRED", "f_vwap_dev 成交量加权典型价口径真接线且数值未退化",
     "block", _c_vwap_caliber_wired),
    # CL-20261110-13：作业在跑、流水没写 ≠ 停摆。置 NULL 必须声明真实状态源，
    # 且该来源（job_stats / backtest_result）当前真的健康。
    ("OPS-TASK-STATUS-SOURCE", "非流水监控作业声明真实状态源且来源健康",
     "block", _c_task_status_source),
    ("OPS-REAPED-ABORT-ONLY", "aborted 仅为重启自愈遗留且无僵尸 running",
     "block", _c_reaped_abort_only),
    # CL-20261111-02：_reap_stale_running 原仅启动跑一次，上一进程崩溃残留的 running
    # 僵尸若逃过启动自愈只能等下次重启才清。周期 reaper 每 30 分钟补扫「启动前遗留」僵尸，
    # 且必须零误伤活作业（started_at<启动时刻判定）。断言锁住真接线，防缺陷静默复发。
    ("OPS-REAPER-PERIODIC-WIRED", "周期 reaper 真接线（函数+注册+启动前判定）",
     "block", _c_reaper_periodic_wired),
    # CL-20261110-20：告警刷屏（20 条/日重复 digest）与 jobhb 周频误报，
    # 两条都让交易信号被埋；git 一致性检查在容器内误跑还会推假告警。
    ("OPS-ALERT-DIGEST-DEDUP", "告警汇总按状态指纹去重，不是每 30 分钟重推",
     "block", _c_alert_digest_dedup),
    # CL-20261218-01：作业失败窗口 ≤4h，防止已恢复的陈旧失败持续刷 CRIT。
    ("OPS-ALERT-JOBFAIL-WINDOW", "作业失败告警窗口 ≤4h（已恢复失败不刷屏）",
     "block", _c_alert_jobfail_window),
    # CL-20261221-01：部署窗口失败计数必须套 win 窗口且按条去重（不虚报近4h）。
    ("OPS-ALERT-DEPLOY-WINDOW", "部署窗口失败计数套 win 窗口且按条去重",
     "block", _c_alert_deploy_window),
    # CL-20261221-02：跨周期守卫映射表按会话网格生效日分新旧口径。
    ("DATA-CROSS-TF-SESSION-GRID", "跨周期守卫按会话网格生效日分口径（不误报历史）",
     "block", _c_cross_tf_session_grid),
    ("OPS-JOBHB-STATUS-SOURCE", "心跳阈值/状态源以 ops.scheduled_task 为单一真相",
     "block", _c_jobhb_status_source),
    ("OPS-GIT-SYNC-ENV-GUARD", "一致性检查有宿主环境自检，容器内误跑不推假告警",
     "block", _c_git_sync_env_guard),
    # CL-20261209-11：部署标记满额时丢新首行 → C5 永远漂移。
    ("OPS-DEPLOY-MARK-HEAD", "部署标记满额时仍写新首行（head -n 40 prepend）",
     "block", _c_deploy_mark_head),
    # CL-20261110-21：无信号的收盘根原本完全静默，用户看不到任何推送。
    ("OPS-V5X-BRIEF-WIRED", "收盘链真接线 V5X 状态简报且去重/静默齐全",
     "block", _c_v5x_brief_wired),
    # CL-20261111-01：每小时状态简报须真接线（函数/scheduler 注册/DB 字典行齐全）。
    ("OPS-V5X-HOURLYBRIEF-WIRED", "每小时状态简报真接线（函数/scheduler/DB 行齐全）",
     "block", _c_v5x_hourlybrief_wired),
    # CL-20261112-04：全系统「看不见的问题」四项收口。
    ("OPS-JOB-FAILURE-LOUD", "cron 作业失败被集中汇总进告警 digest", "block",
     _c_job_failure_loud),
    ("OPS-GUARD-SELF-LIVENESS", "不变量守卫自身存活性被独立触发链检查", "block",
     _c_guard_self_liveness),
    ("DATA-L0-SRC-AUDIT", "L0 跨源冲突真可审计（行为探针 + 真接线）", "block",
     _c_l0_src_audit),
    # CL-20261112-06：第三轮「看不见」修复的行为级护栏。
    ("OPS-V5X-BRAKE-CLOSE-SAFE", "组合熔断不误伤 CLOSE 平仓手数", "block",
     _c_v5x_brake_close_safe),
    ("OPS-GUARD-RUN-COMPLETE", "守卫轮次完成标记与期望 09:10 轮次", "block",
     _c_guard_run_complete),
    ("OPS-BACKUP-CAPACITY-SAFE", "周全量备份容量受控且状态可见", "block",
     _c_backup_capacity_safe),
    ("OPS-PGDATA-BIND-MOUNT", "PGDATA 宿主 bind mount 生效且已持久化", "block",
     _c_pgdata_bind_mount),
    ("OPS-DATA-DISK-SAFE", "/data 卷水位受控且宿主监控新鲜", "block",
     _c_data_disk_safe),
    ("OPS-PUSH-GUARD-R3", "推送额度 DB 持久化 + 备用通道真接线", "block",
     _c_push_guard_r3),
    # CL-20261116-01：少数面发现独立分区。两条 block 级防漂移——
    # 一条防「表建了没人读」（真实引用），一条防「研究数据渗进交易链路」（硬隔离）。
    ("BS-SCHEMA-WIRED", "少数面分区真实接线（表+数据+API+视图）", "block",
     _c_bs_schema_wired),
    ("BS-ISOLATED-FROM-TRADING", "少数面分区与交易链路硬隔离", "block",
     _c_bs_isolated_from_trading),
    # CL-20261126-02：上游陈旧合约批次污染清单 → 水位归零 → 采集超时 → flock 假失败。
    ("L0-UNIVERSE-NOT-STALE", "active 合约清单非陈旧且 refresh 拒绝污染", "block",
     _c_universe_not_stale),
    ("DATA-CONTRACT-INTRADAY-FRESH", "采集时段内 contract 跟平 continuous", "block",
     _c_contract_intraday_fresh),
    # CL-20261127-02：akshare chinese_list 缺「氢氧化锂」→ 现货接口 0 行 →
    # 三表派生链停更。兜底补丁必须真实接线、只影响未知品种、退出后复原。
    ("SPOT-BASIS-AKSHARE-UNKNOWN-VARIETY", "现货接口未知品种兜底真实接线且可复原",
     "block", _c_spot_basis_unknown_variety),
    # CL-20261201-01：安全审查 H1+H2——鉴权必须 fail-closed，前端不得打包共享密钥。
    ("OPS-AUTH-FAIL-CLOSED", "鉴权 fail-closed + 会话 Cookie 双通道 + 前端不打包 key",
     "block", _c_auth_fail_closed),
    # CL-20261216-20/22：平滑主连延伸真产出 + 新鲜 + 真引用（防作业空转复发）。
    ("DATA-SMOOTH-EXT-FRESH", "平滑主连延伸真产出 + 新鲜 + 特征链路真引用",
     "block", _c_data_smooth_ext_fresh),
    # CL-20261216-21：补数作业锁外预检 + 语句超时 + 持锁告警（防慢查询堵分钟管线）。
    ("OPS-GAP-BACKFILL-LOCK-GUARD", "补数作业锁外预检 + 语句超时 + 持锁告警",
     "block", _c_gap_backfill_lock_guard),
    # CL-20261217-01：L1/BA 不得有上午尾段错打成下午标签的无源未来桶。
    ("DATA-L1-NO-FUTURE-BUCKET", "L1/BA 无无源未来时间戳桶",
     "block", _c_l1_no_future_bucket),
    # CL-20261206-10：/health 就绪率分子分母同集，恢复 [0,1] 语义与门控能力。
    ("OPS-HEALTH-READY-RATIO", "/health ready_ratio 分子分母同为目标品种集（[0,1]）",
     "block", _c_health_ready_ratio),
    # CL-20261209-06：六维优化 KPI 每日快照三件套 —— 新鲜、真接线、阈值钉死。
    # 三缺一都会让「长期优化可量化可跟踪」退化成一句口号：
    # 表建了没人写 = 无基线；写了没人读 = 无对照；阈值能改 = 无护栏。
    ("OPS-KPI-SNAPSHOT-FRESH", "六维 KPI 每日快照新鲜且六层齐全",
     "block", _c_kpi_snapshot_fresh),
    ("OPS-KPI-SNAPSHOT-WIRED", "六维 KPI 快照真接线（脚本/调度/字典/表）",
     "block", _c_kpi_snapshot_wired),
    ("OPS-KPI-GUARDRAIL-PINNED", "MDD<=20% / TOP5<=50% 护栏已钉死并写入快照",
     "block", _c_kpi_guardrail_pinned),
    # CL-20261209-07 第1件：归档基线入快照后，护栏有裁判对象且归档不冒充实盘。
    ("OPS-KPI-ARCHIVE-CALIBER", "归档基线入快照且未冒充实盘（caliber 钉死+实盘仍缺）",
     "block", _c_kpi_archive_caliber),
    # CL-20261209-09 第3件：护栏超限有显式处置动作，非静默/非自动交易。
    ("OPS-KPI-SNAPSHOT-TIMEOUT", "KPI快照脚本带DB超时保护（防PG恢复期挂起误记success）",
     "block", _c_ops_kpi_snapshot_timeout),
    ("OPS-KPI-BREACH-ACTION", "护栏超限有显式处置动作（非静默/非自动交易/口径不混）",
     "block", _c_kpi_breach_action),
    # CL-20261210-04：跨周期校验 timestamptz 显式写法防回退（516s 慢查询）。
    ("DATA-CROSS-TF-CHUNK-PRUNE", "跨周期校验显式 timestamptz 目标戳（chunk 剪枝生效）",
     "block", _c_cross_tf_chunk_prune),
    # CL-20261223-01：盘立方主连换月影子对齐层（方案A）——真实引用+口径钉死+新鲜度。
    ("PLF-MI-SHADOW-WIRED", "盘立方影子映射被换月视图真实引用且规则口径 vol_max K=2",
     "block", _c_plf_mi_shadow_wired),
    ("PLF-MI-SHADOW-FRESH", "盘立方影子映射最新日追平 contract_daily 且覆盖白名单",
     "warn", _c_plf_mi_shadow_fresh),
    # CL-20261223-02：源表年份错标与别名重复行单列工单并修复（窗口化断言）。
    ("DATA-CONTRACT-DAILY-CLEAN", "contract_daily 年份错标/别名重复已单列工单且近30日无脏行",
     "block", _c_contract_daily_clean),
    # CL-20261223-03：影子层每日自动刷新调度 + 异常不吞 returncode。
    ("OPS-PLF-MI-AUTO-WIRED", "影子层自动刷新已挂 crontab 且异常不吞 returncode",
     "block", _c_ops_plf_mi_auto_wired),
    # CL-20261223-05：流畅趋势 + 路径 A/B 叠加策略模块（真实引用 + 口径钉死 + 实盘隔离）
    ("FLOW-OVERLAY-WIRED", "路径A/B叠加视图与取数层真实引用影子换月视图、分档画像与保证金快照",
     "block", _c_flow_overlay_wired),
    ("FLOW-MARGIN-CALIBER", "用户保证金率快照口径钉死（38品种均值14.61%、AO=12%、FU=29%）",
     "block", _c_flow_margin_caliber),
    ("FLOW-EXEC-GATE", "流畅策略默认隔离：execution_enabled全false、无生产调度、门禁代码在位",
     "block", _c_flow_exec_gate),
    ("FLOW-PLF-BASELINE", "plf基准统计已注入且与锁定口径一致、无逐根K线落库、内存管道代码在位",
     "block", _c_flow_plf_baseline),
    # CL-20261224-01：用户裁决清理新入库/派生的 plf 数据；恢复须另立 CL 并改本断言。
    ("PLF-DATA-CLEAN", "plf派生表全空、自动刷新停用、表结构与代码保留",
     "block", _c_plf_data_clean),
    # CL-20261224-02：2020-01-01 单双边口径切换全链路归一（L0/L1/L2 + loader 接线）。
    ("DATA-CALIBER-SINGLE-SIDE-2020", "L0 同合约跨 2020 量仓无 2 倍断层",
     "block", _c_data_caliber_single_side_2020),
    ("DATA-CALIBER-CROSS-YEAR-OI", "L1/L2 物化层跨 2020 持仓量连续",
     "block", _c_data_caliber_cross_year_oi),
    ("DATA-CALIBER-LOADER-WIRED", "loader 按 (exchange,ts) 分段归一 volume+OI 且 caliber_oi 在位",
     "block", _c_data_caliber_loader_wired),
    # CL-20261225-02/03/04：哨兵、OHLC 自洽、新源成交额口径降级防复发。
    ("DATA-NO-VOLUME-SENTINEL", "L0/L1/L2 无负成交量哨兵",
     "block", _c_no_volume_sentinel),
    ("DATA-OHLC-SELF-CONSISTENT", "L1/L2 OHLC 自洽",
     "block", _c_ohlc_self_consistent),
    ("DATA-AMOUNT-CALIBER-CONSISTENT", "新源成交额口径显式降级",
     "warn", _c_amount_caliber_consistent),
    ("OPS-GUARD-UTC-SEMI-OPEN", "守卫分钟表按日过滤走 UTC 半开区间（CL-20261225-14）",
     "block", _c_guard_utc_semi_open),
    ("OPS-S2-SESSION-BOUNDARY-SKIP", "S2 收盘边界快退与非边界 fail-loud 保留（CL-20261225-15）",
     "block", _c_s2_session_boundary_skip),
    ("S2-DUAL-TRACK-RECON-WIRED", "S2 双轨口径对账接线与口径披露（CL-20261226-01）",
     "block", _c_s2_dual_track_recon_wired),
    # CL-20261226-02 · 盘立方 10 类可迁移机制
    ("PLF-MECH-01-CAPABILITY", "机制#1 能力协商门禁与回测证据信封", "block", _c_plf_mech01_capability),
    ("PLF-MECH-02-QUOTA", "机制#2 原子配额与受理口径", "block", _c_plf_mech02_quota),
    ("PLF-MECH-03-ERROR-CODES", "机制#3 错误码分级与不可重试边界", "block", _c_plf_mech03_error_codes),
    ("PLF-MECH-04-RECEIPT", "机制#4 写操作回执与结果未知对账", "block", _c_plf_mech04_receipt),
    ("PLF-MECH-05-CLEANUP", "机制#5 清理失败显式标记", "block", _c_plf_mech05_cleanup),
    ("PLF-MECH-06-DEFAULT-IMMUTABLE", "机制#6 源码默认参数不可回写", "block", _c_plf_mech06_default_params),
    ("PLF-MECH-07-ACTUAL-BARS", "机制#7 实际 K 线取数不强制日历", "block", _c_plf_mech07_actual_bars),
    ("PLF-MECH-08-UNIQUE-RESOLVE", "机制#8 标的目录唯一解析不猜测", "block", _c_plf_mech08_unique_resolve),
    ("PLF-MECH-09-NO-WORKAROUND", "机制#9 禁止规避掩盖协议故障", "block", _c_plf_mech09_no_workaround),
    ("PLF-MECH-10-EQUITY-CURVE", "机制#10 资金曲线口径纪律", "block", _c_plf_mech10_equity_curve),
    # CL-20261226-03 · 证据链自动化（声明 vs 实际）
    ("EVID-WAIVER-DECISION-GATE", "WAIVED 决策门槛证据链（CL-20261226-03）", "block", _c_evid_waiver_decision_gate),
    ("EVID-BRAKE-DECLARATION-HONESTY", "组合熔断声明 vs 实际生效诚实暴露（CL-20261226-03）", "block", _c_evid_brake_declaration_honesty),
    ("OPS-OVERLAY-COLD-RECLAIM", "冷 overlay 单块串行回收机制（CL-20261226-04）", "block", _c_ops_overlay_cold_reclaim),
    ("OPS-REPO-HYGIENE-AUDIT", "代码库卫生 C6 接线与台账（CL-20261226-05）", "block", _c_ops_repo_hygiene_audit),
    ("OPS-TSDB-AGG-BOUND", "Hypertable 最新值聚合均带时间下界（CL-20261228-06）", "block", _c_ops_tsdb_agg_bound),
    ("MKT-TEMP-3SECTION", "市场温度推送固定三段式（CL-20261228-07）", "block", _c_mkt_temp_3section),
    # CL-20261226-06/07 · 采集取数元数据 + 双轨归因全覆盖
    ("DATA-COLLECT-RANGE-METADATA", "采集侧取数元数据披露与接线（CL-20261226-06）", "info", _c_data_collect_range_metadata),
    ("S2-DUAL-ATTRIBUTION-WIRED", "S2 双轨归因全覆盖与语义拆分（CL-20261226-07）", "block", _c_s2_dual_attribution_wired),
    ("DATA-L0-UPSERT-SCHEMA-PINNED", "实时分钟 upsert schema 与 caliber_amt 对齐（CL-20261226-09）", "block", _c_data_l0_upsert_schema_pinned),
    ("OPS-SYNTH-L1-STALE-WINDOW", "指数层 stale 检查 l1 时间窗下界（CL-20261226-10）", "block", _c_ops_synth_l1_stale_window),
    ("OPS-GUARD-MODULAR-WIRED", "守卫按域拆模块接线与死脚本归档（CL-20261226-11）", "block", _c_ops_guard_modular_wired),
    ("OPS-COLLECT-CONCURRENCY-BOUNDED", "采集并发度上界与并发抓取/串行落库结构（CL-20261226-12）", "block", _c_ops_collect_concurrency_bounded),
    ("OPS-GUARD-SPLIT-AST-COMPLETE", "守卫域模块 AST 顶层节点 100% 覆盖与注册一一对应（CL-20261226-14）", "block", _c_ops_guard_split_ast_complete),
    ("OPS-SHADOW-L2-BOUNDARY", "L2 后复权影子对拍隔离性与 5 交易日样本进度（CL-20261226-18）", "block", _c_ops_shadow_l2_boundary),
    # CL-20261226-13 · 守卫同族全表扫一次清零
    ("DATA-CHUNK-BASELINE-PINNED", "守卫 chunk 生命周期分层与压缩块基线钉住（CL-20261226-13）", "block", _c_data_chunk_baseline_pinned),
    ("DATA-L0-FIRST-BAR-CUMULATIVE", "新浪1min首根跨休市累计量防线与剔除（CL-20261228-11）", "block", _c_data_l0_first_bar_cumulative),
    # CL-20261226-31 · 细项 4B 浏览器运行时真实可用（非路径字符串检查）
    ("DATA-WR-BROWSER-READY", "仓单浏览器运行时健康（自检冒烟新鲜 + 仓单近期成功）", "block", _c_browser_runtime_health),
    # CL-20261227-05 · S2 人工闭环影子对拍隔离性与对照/实验非空证据
    ("S2-MANUAL-SHADOW-VERIFIED", "S2人工闭环影子验证物理隔离与对照/实验非空（不启用实盘）", "block", _c_s2_manual_shadow_verify),
    # CL-20261227-06 · P0 上报价止损价格单位与开仓费按上报价重算防回归
    ("S2-MANUAL-REPORTED-STOP-FEE", "S2上报价止损价格单位与开仓费按上报价重算接线（防P0回归）", "block", _c_s2_manual_reported_stop_fee),
    # CL-20261227-07 · 市场温度计开火信号（观察期，只推信号不接交易）
    ("MKT-TEMP-SIGNAL-WIRED", "市场温度计开火信号台账在跟行情、cron在跑、脚本不引用任何下单/执行模块",
     "block", _c_mkt_temp_signal_wired),
    # CL-20261230-03 · Phase 1 双门槛 A：覆盖矩阵＋PIT 零未来函数
    ("FUND-PIT-NO-LOOKAHEAD", "基本面因子层 PIT 双锁、effective_at 一致与回填隔离",
     "block", _c_fund_pit_no_lookahead),
    ("FUND-ARCHIVE-WIRED", "基本面 6 张影子表经 Store/只读 API 真实引用（防表建了没人读）",
     "block", _c_fund_archive_wired),
    ("FUND-COVERAGE-DENOM", "基本面覆盖矩阵分母非空且 NO_COVERAGE 显式入账",
     "block", _c_fund_coverage_denom),
    ("FUND-SOURCE-GRADE", "基本面档案四时点/source_grade/快照哈希齐全且非空表",
     "block", _c_fund_source_grade),
    ("FUND-PUBLISH-CALENDAR", "基本面官方发布日历 >=20 条原文核验且零前视/零错配",
     "block", _c_fund_publish_calendar_verified),
    ("FUND-CALENDAR-DEVIATION-CHECKED", "iFinD/Wind 实际海关序列首次出现日 vs 官方日历零提前泄露",
     "block", _c_fund_calendar_deviation_checked),
    ("FUND-NBS-SCHEDULE-DRIFT-CHECKED", "统计局日程表页面哈希与锁定清单逐期一致（官方改期自动检出）",
     "block", _c_fund_nbs_schedule_drift_checked),
    # CL-20270102-01 · L0-F 突发事件 2 小时入档闭环
    ("FUND-EVENT-SHOCK-INGEST-SLA", "重大供给冲击监测台账非空、HIT_HIGH 全入档且 2h SLA 零违例",
     "block", _c_fund_event_shock_ingest_sla),
    # CL-20261231-01：离场取价按交易会话回看，禁跨午休空桶计数与陈旧价平仓
    ("OPS-EXIT-PRICE-SESSION-AWARE", "离场合约参考价按交易会话回看（不跨休市、5/5 门不放松）",
     "block", _c_5m_exit_price_session_aware),
]


def _load_waivers(session) -> dict[str, str]:
    """key -> change_id（同一 key 多条时取最新）。"""
    rows = session.execute(text(f"""
        SELECT change_id, invariant_keys FROM ops.change_log
        WHERE status IN ({','.join("'%s'" % s for s in OPEN_STATUS)})
          AND invariant_keys IS NOT NULL AND invariant_keys <> ''
        ORDER BY created_at
    """)).fetchall()
    out: dict[str, str] = {}
    for cid, keys in rows:
        for k in re.split(r"[,\s]+", keys.strip()):
            if k:
                out[k] = cid
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="qhyc 不变量守卫")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    ap.add_argument("--record", action="store_true", help="结果写入 ops.invariant_check")
    ap.add_argument("--alert", action="store_true", help="block 级 FAIL 时推送")
    ap.add_argument("--only", default="", help="只跑 key 前缀匹配")
    ap.add_argument("--no-waiver", action="store_true", help="验收模式：忽略台账豁免")
    ap.add_argument("--db-smoke", action="store_true",
                    help="G-3：在临时 TimescaleDB 容器跑 Top60 三态证伪 + 全 block INVARIANT SQL 冒烟（需宿主 docker）")
    ap.add_argument("--db-smoke-json", default="", help="与 --db-smoke 联用：结果 JSON 落盘路径")
    args = ap.parse_args()

    if args.db_smoke:
        from scripts.ops.guard_db_smoke import run_host_smoke
        res = run_host_smoke(repo_root=str(Path(__file__).resolve().parents[2]),
                             json_out=args.db_smoke_json or None)
        print(f"G-3 --db-smoke ok={res['ok']} summary={json.dumps(res['summary'], ensure_ascii=False)[:600]}")
        return 0 if res["ok"] else 1

    run_id = f"{datetime.now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
    results: list[Result] = []
    try:
        with session_scope() as s:
            ctx = Ctx(session=s)
            ctx.whitelist = {r[0] for r in ctx.rows(WHITELIST_SQL)}
            try:
                from app.core.config import get_settings
                ctx.cfg_products = {
                    re.sub(r"888$", "", m.symbol)
                    for m in get_settings().main_contracts
                }
            except Exception as e:  # noqa: BLE001
                results.append(Result(
                    "VAR-CONFIG-LOAD", "读取 cloud.yaml 主连", "block", False,
                    "配置可读", f"异常 {type(e).__name__}", str(e)[:200]))
            waivers = {} if args.no_waiver else _load_waivers(s)

            # G-2：元数据完整性硬校验 + MILESTONE 到期/CL 关闭自动移出活跃执行
            validate_guard_meta(INVARIANTS)
            closed_cls = {
                row[0] for row in s.execute(text(
                    "SELECT change_id FROM ops.change_log "
                    "WHERE status IN ('implemented', 'rejected') OR verified_at IS NOT NULL"
                )).fetchall()
            }
            active_inv, archived_ms = partition_active_invariants(
                INVARIANTS, GUARD_META, closed_cls, datetime.now())

            for key, title, severity, fn in active_inv:
                if args.only and not key.startswith(args.only):
                    continue
                meta = GUARD_META[key]
                try:
                    ok, exp, obs, detail = fn(ctx)
                except Exception as e:  # noqa: BLE001
                    s.rollback()
                    ok, exp, obs, detail = False, "执行不报错", f"{type(e).__name__}: {e}"[:200], ""
                    severity = "block"
                r = Result(key, title, severity, ok, exp, obs, detail,
                           guard_kind=meta.guard_kind)
                if match_expected_skip(meta, bool(ok), str(obs)):
                    r.expected_skip = True
                    r.observed = f"[SKIP-WINDOW] {obs}"
                if not ok and key in waivers:
                    r.status = "WAIVED"
                    r.waiver_ref = waivers[key]
                elif ok:
                    r.status = "PASS"
                else:
                    r.status = "FAIL"
                results.append(r)

            if args.record and archived_ms:
                for ms_key, ms_cl, ms_exp, ms_why in archived_ms:
                    s.execute(text("""
                        INSERT INTO ops.milestone_guard_archive
                            (guard_key, cl_id, expires_after, reason)
                        VALUES (:k, :c, :e, :r)
                        ON CONFLICT (guard_key) DO UPDATE SET
                            last_archived_at = now(), reason = EXCLUDED.reason
                    """), {"k": ms_key, "c": ms_cl, "e": ms_exp, "r": ms_why})

            if args.record:
                for r in results:
                    s.execute(text("""
                        INSERT INTO ops.invariant_check
                            (run_id, check_key, title, severity, status,
                             expected, observed, detail, waiver_ref)
                        VALUES (:rid, :k, :t, :sev, :st, :exp, :obs, :det, :wr)
                    """), {"rid": run_id, "k": r.key, "t": r.title, "sev": r.severity,
                           "st": r.status, "exp": r.expected, "obs": r.observed,
                           "det": r.detail[:1000], "wr": r.waiver_ref or None})
                # CL-20261112-06 P1：只有整轮跑完才写完成标记；半途崩溃时
                # 本行不会落库，_check_guard_liveness 与 OPS-GUARD-RUN-COMPLETE
                # 会据此判定「守卫没跑完」，而不是被逐条流水骗成 PASS。
                s.execute(text("""
                    INSERT INTO ops.invariant_run
                        (run_id, finished_at, n_total, n_fail, n_waived, n_warn)
                    VALUES (:rid, now(), :n, :nf, :nw, :nwarn)
                    ON CONFLICT (run_id) DO UPDATE SET
                        finished_at = EXCLUDED.finished_at,
                        n_total = EXCLUDED.n_total, n_fail = EXCLUDED.n_fail,
                        n_waived = EXCLUDED.n_waived, n_warn = EXCLUDED.n_warn
                """), {
                    "rid": run_id, "n": len(results),
                    "nf": sum(1 for x in results if x.status == "FAIL"),
                    "nw": sum(1 for x in results if x.status == "WAIVED"),
                    "nwarn": sum(1 for x in results
                                 if x.severity == "warn" and x.status == "FAIL"),
                })
                s.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[guard] 运行失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    real_fail = [r for r in results if r.status == "FAIL"]
    blocked = [r for r in real_fail if r.severity == "block"]
    waived = [r for r in results if r.status == "WAIVED"]

    kind_counts = {k: sum(1 for r in results if r.guard_kind == k)
                   for k in ("INVARIANT", "WIRING", "MILESTONE", "OBSERVABILITY")}
    n_exp_skip = sum(1 for r in results if r.expected_skip)

    if args.json:
        print(json.dumps({
            "run_id": run_id,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "total": len(results),
            "pass": sum(1 for r in results if r.status == "PASS"),
            "fail": len(real_fail), "waived": len(waived),
            "guard_kind_counts": kind_counts,
            "expected_skip_count": n_exp_skip,
            "exit_code": 1 if blocked else 0,
            "results": [r.__dict__ for r in results],
        }, ensure_ascii=False, indent=2))
    else:
        icon = {"PASS": "✅", "FAIL": "❌", "WAIVED": "🟡", "SKIP": "⏭"}
        print(f"\nqhyc 不变量守卫  run={run_id}")
        print("=" * 96)
        print(f"{'状态':<4} {'断言':<34} {'实测':<28} 依据/说明")
        print("-" * 96)
        for r in results:
            # 分级显示（2026-11-09）：
            #   block 级 FAIL → ❌（拦发布）
            #   warn  级 FAIL → ⚠️（要处理但不拦）
            #   info  级 FAIL → ℹ️（设计如此，例如「配置允许是白名单超集」）
            # 三者混成一个 ❌ 会让人以为守卫坏了，也会让「FAIL 数」永远降不到 0。
            if r.status == "FAIL":
                ic = {"block": "❌", "info": "ℹ️"}.get(r.severity, "⚠️")
            else:
                ic = icon.get(r.status, "?")
            print(f"{ic} {r.key:<32} {r.observed[:26]:<28} "
                  f"{r.waiver_ref or ''}")
            if r.detail and r.status != "PASS":
                print(f"     └ {r.detail[:150]}")
        print("-" * 96)
        n_info = sum(1 for r in real_fail if r.severity == "info")
        n_warn_fail = sum(1 for r in real_fail
                          if r.severity not in ("block", "info"))
        # ★ FAIL 只数 block（2026-11-09）：原先用 len(real_fail)，把 warn/info 也算进
        #   FAIL，于是「58 PASS · FAIL 3 · 仅告警 2 · INFO 1」——3 就是那 2+1 重复计数，
        #   三项相加还等于 61，看起来自洽但含义是错的：全绿的一轮会显示 FAIL 3，读到的人
        #   只会记住「有 3 个失败」。这正是要防的「监控骗人」的镜像版本（狼来了）。
        n_block_fail = sum(1 for r in real_fail if r.severity == "block")
        tail = ""
        if n_warn_fail:
            tail += f" · 仅告警 {n_warn_fail}"
        if n_info:
            tail += f" · INFO {n_info}"
        print(f"合计 {len(results)}：PASS {sum(1 for r in results if r.status == 'PASS')}"
              f" · FAIL {n_block_fail}{tail} · WAIVED {len(waived)}")
        print(f"guard_kind：INVARIANT={kind_counts['INVARIANT']} WIRING={kind_counts['WIRING']}"
              f" MILESTONE={kind_counts['MILESTONE']} OBSERVABILITY={kind_counts['OBSERVABILITY']}"
              f" · 时段预期跳过={n_exp_skip}（observed 带 [SKIP-WINDOW] 前缀）")
        if waived:
            print("\n已挂账缺口（不算违约，但必须有人推进）：")
            for r in waived:
                print(f"  {r.waiver_ref} ← {r.key}：{r.detail[:110] or r.observed}")
        if blocked:
            print("\n❌ 验收模式下未豁免的阻断项（豁免已禁用）：" + ", ".join(r.key for r in blocked))

    if args.alert and (blocked or waived):
        try:
            from app.ops.alerting import send_alert
            lines = [f"❌ {r.key}: {r.detail or r.observed}" for r in blocked]
            lines += [f"🟡 {r.waiver_ref} {r.key}: {r.detail[:90]}" for r in waived]
            send_alert(
                f"[qhyc守卫] {'FAIL' if blocked else '欠账'} {len(blocked)}块/{len(waived)}挂账",
                "\n".join(lines)[:1500],
                key="invariant_guard",
            )
        except Exception as e:  # noqa: BLE001
            print(f"[guard] 告警失败：{e}", file=sys.stderr)

    return 1 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())


-- CL-20261226-34（第 3 批 S2）：任务字典 target 随 scheduler.py 纯搬运同步到 app/jobs/<domain>.py
-- 背景：S2 将 85 个 handler 函数从 app/scheduler.py 纯搬运到 12 个 app/jobs/<domain>.py 模块；
--       fusion_scan 已硬退役（RETIRED_JOB_IDS），target 指向退役治理声明模块 catalog.py（纯文件路径）。
-- 性质：幂等 UPDATE（IS DISTINCT FROM 守卫），不改 executor / enabled / schedule，不影响调度行为。
-- 执行：python scripts/db_apply_migrations.py --only 133_s2_scheduler_target_paths.sql --apply

BEGIN;

UPDATE ops.scheduled_task SET target = 'app/jobs/bars_derived.py::_back_adjusted_job' WHERE task_id = 'back_adjusted_rebuild' AND target IS DISTINCT FROM 'app/jobs/bars_derived.py::_back_adjusted_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/models_fusion.py::_backtest_weekly_job' WHERE task_id = 'backtest_weekly' AND target IS DISTINCT FROM 'app/jobs/models_fusion.py::_backtest_weekly_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/risk_ops.py::_sync_cloud_local_job' WHERE task_id = 'cloud_local_sync' AND target IS DISTINCT FROM 'app/jobs/risk_ops.py::_sync_cloud_local_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_collect_member_rank_summary_job' WHERE task_id = 'collect_member_rank_summary_daily' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_collect_member_rank_summary_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/bars_derived.py::_continuous_gap_backfill_job' WHERE task_id = 'continuous_gap_backfill' AND target IS DISTINCT FROM 'app/jobs/bars_derived.py::_continuous_gap_backfill_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/risk_ops.py::_data_selfcheck_job' WHERE task_id = 'data_selfcheck_daily' AND target IS DISTINCT FROM 'app/jobs/risk_ops.py::_data_selfcheck_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_factor_freshness_job' WHERE task_id = 'factor_freshness_daily' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_factor_freshness_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_factor_ic_monitor_job' WHERE task_id = 'factor_ic_monitor_daily' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_factor_ic_monitor_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_factor_v1v6_job' WHERE task_id = 'factor_v1v6_daily' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_factor_v1v6_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_factor_value_b_job' WHERE task_id = 'factor_value_b_daily' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_factor_value_b_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_factor_value_job' WHERE task_id = 'factor_value_daily' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_factor_value_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/five_min_exit.py::_five_min_exit_job' WHERE task_id = 'five_min_exit_scan' AND target IS DISTINCT FROM 'app/jobs/five_min_exit.py::_five_min_exit_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/five_min_exit.py::_five_min_s2_brief_job' WHERE task_id = 'five_min_s2_brief' AND target IS DISTINCT FROM 'app/jobs/five_min_exit.py::_five_min_s2_brief_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/five_min_exit.py::_five_min_s2_eod_job' WHERE task_id = 'five_min_s2_eod' AND target IS DISTINCT FROM 'app/jobs/five_min_exit.py::_five_min_s2_eod_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/five_min.py::_five_min_s2_scan_job' WHERE task_id = 'five_min_s2_scan' AND target IS DISTINCT FROM 'app/jobs/five_min.py::_five_min_s2_scan_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/five_min.py::_five_min_scan_job' WHERE task_id = 'five_min_scan' AND target IS DISTINCT FROM 'app/jobs/five_min.py::_five_min_scan_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/catalog.py' WHERE task_id = 'fusion_scan' AND target IS DISTINCT FROM 'app/jobs/catalog.py';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_hourly_job' WHERE task_id = 'hourly_collect' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_hourly_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_ingest_job(label=midday)' WHERE task_id = 'ingest_midday' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_ingest_job(label=midday)';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_ingest_job(label=pre_night)' WHERE task_id = 'ingest_pre_night' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_ingest_job(label=pre_night)';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_ingest_job(label=pre_open)' WHERE task_id = 'ingest_pre_open' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_ingest_job(label=pre_open)';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_inventory_job' WHERE task_id = 'inventory_weekly' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_inventory_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_l0_eod_reconcile_job' WHERE task_id = 'l0_eod_reconcile' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_l0_eod_reconcile_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/models_fusion.py::_lstm_weekly_job' WHERE task_id = 'lstm_weekly_retrain' AND target IS DISTINCT FROM 'app/jobs/models_fusion.py::_lstm_weekly_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_minute_and_bars_job' WHERE task_id = 'minute_and_bars' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_minute_and_bars_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/risk_ops.py::_alert_check_job' WHERE task_id = 'ops_alert_check' AND target IS DISTINCT FROM 'app/jobs/risk_ops.py::_alert_check_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/risk_ops.py::_backup_daily_job' WHERE task_id = 'ops_backup_daily' AND target IS DISTINCT FROM 'app/jobs/risk_ops.py::_backup_daily_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_rank_job' WHERE task_id = 'rank_position' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_rank_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/bars_derived.py::_roll_segment_build_job' WHERE task_id = 'roll_segment_build' AND target IS DISTINCT FROM 'app/jobs/bars_derived.py::_roll_segment_build_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/s2_manual.py::_s2_manual_plan_job' WHERE task_id = 's2_manual_plan' AND target IS DISTINCT FROM 'app/jobs/s2_manual.py::_s2_manual_plan_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/s2_manual.py::_s2_manual_review_job' WHERE task_id = 's2_manual_review' AND target IS DISTINCT FROM 'app/jobs/s2_manual.py::_s2_manual_review_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/s2_manual.py::_s2_manual_tick_job' WHERE task_id = 's2_manual_tick' AND target IS DISTINCT FROM 'app/jobs/s2_manual.py::_s2_manual_tick_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/factors_fund.py::_spot_basis_job' WHERE task_id = 'spot_basis_daily' AND target IS DISTINCT FROM 'app/jobs/factors_fund.py::_spot_basis_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/models_fusion.py::_transmission_weekly_job' WHERE task_id = 'transmission_weekly_recalc' AND target IS DISTINCT FROM 'app/jobs/models_fusion.py::_transmission_weekly_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_backfill_job' WHERE task_id = 'v5x_backfill' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_backfill_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_close_scan_job' WHERE task_id = 'v5x_close_scan' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_close_scan_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_hourly_brief_job' WHERE task_id = 'v5x_hourly_brief' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_hourly_brief_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/v5x.py::_v5x_snapshot_job' WHERE task_id = 'v5x_snapshot' AND target IS DISTINCT FROM 'app/jobs/v5x.py::_v5x_snapshot_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/ingest_bars.py::_warehouse_receipt_job' WHERE task_id = 'warehouse_receipt' AND target IS DISTINCT FROM 'app/jobs/ingest_bars.py::_warehouse_receipt_job';
UPDATE ops.scheduled_task SET target = 'app/jobs/models_fusion.py::_weights_monthly_job' WHERE task_id = 'weights_monthly_update' AND target IS DISTINCT FROM 'app/jobs/models_fusion.py::_weights_monthly_job';

DO $$
DECLARE
    leftover integer;
BEGIN
    SELECT count(*) INTO leftover
    FROM ops.scheduled_task
    WHERE target LIKE 'app/scheduler.py%' OR target LIKE 'app.scheduler:%';
    IF leftover <> 0 THEN
        RAISE EXCEPTION 'target still points to legacy scheduler path: % rows', leftover;
    END IF;
END $$;

COMMIT;

# scripts/ops 运维脚本目录与四象限可达性清单（G-4 / CL-20261226-45）

本目录是生产运维、守卫、台账与发布脚本的唯一 Git 管理入口。为防止「宿主机在跑但仓库不知道」或
「零引用脚本无限堆积」，每个顶层脚本必须在下表中登记唯一象限，由 `tests/test_ops_script_inventory.py` 强制校验。

## 四象限定义与处置规则
- **Q1（保留并纳入 CI）**：生产 crontab / DB `ops.scheduled_task.target` / `app/` 任务调用 / 守卫源码钉住 /
  同目录基础设施模块直接 import 的脚本。保持原路径，移动前必须同步改引用与守卫。
- **Q2（保留的手工运维/研究工具）**：手工审计、修复、演练、查询工具。其中部分路径被守卫修复提示、
  migration 报错文案或测试钉住，**同样保持 `scripts/ops/` 原路径不迁移**，用法在本表说明。
- **Q3（历史一次性脚本 → `attic/`）**：一次性迁移/归一/修复已完成且结果已被数据表或审计表覆盖的脚本，
  用 `git mv` 移入 `scripts/ops/attic/`（保留 git 历史），**观察满 1 个发布周期且无人引用后再单独 CL 删除**。
  移入时必须修正 `Path(__file__).parents[N]` 等目录深度假设（`attic/` 比原目录深一层）。
- **Q4（零引用死脚本/重复版本）**：直接删除并跑全量 pytest。本次仓内未发现 md5 重复或零引用死脚本（Q4=0）；
  外部 4 个 `.bak` 文件已先 tar 备份再移出活脚本目录（见下）。

## 边界声明（不可违反）
- `docker-compose.yml` 中 `scheduler` 服务带 `CLOUD_SYNC_ENABLED=1`，是本地「云→地」同步专用容器定义；
  云端调度器由 systemd `qhyc-scheduler` 运行 `python -m app.scheduler`，**不得误删该 compose 服务**。
- `/opt/qhyc-ops/state` 仍被生产 `ops_monitor.py` 的 `LEGACY_STATE_DIR` 读取，**不得删除 `/opt/qhyc-ops/` 目录**。
- DR 演练已于 CL-20261226-204 完成根因修复与收编：唯一执行入口为仓内 `scripts/ops/dr_restore_drill.sh`，crontab 经 `task_runner.py` 包装（节奏 `10 5 * * 0` 不变），字典 target 为 `scripts/ops/dr_restore_drill.sh`。
- 既有 `archive/deprecated_20261129/`、`archive/deprecated_20261226/` 为更早批次的历史归档（以 `_probe_*` 诊断脚本为主），
  与本目录 Q3 `scripts/ops/attic/` 不冲突；后续新增 `scripts/ops` 一次性脚本统一走 Q3 → `attic/`。

## 逐文件象限清单（表格由测试解析，格式：`| `文件名` | Qx | 依据 |`）

| 文件名 | 象限 | 用途与实证依据 |
| --- | --- | --- |
| `ab_s2_cost_rebuild.py` | Q1 | 守卫钉住(research.py) |
| `ab_s2_manual.py` | Q1 | 守卫钉住(research.py) |
| `ab_v5x_backtest.py` | Q1 | 运行代码引用(app/api/routers/backtest.py)；守卫钉住(research.py) |
| `ab_v5x_stop_struct.py` | Q1 | 守卫钉住(research.py) |
| `archive_nontradable.py` | Q1 | DB target: archive_nontradable；运行代码引用(app/jobs/factors_fund.py) |
| `backfill_bars_from_5m.py` | Q1 | 运行代码引用(app/ingest/minute_collector.py)；守卫钉住(misc.py) |
| `backfill_continuous_gaps.py` | Q1 | 守卫钉住(data.py) |
| `backfill_dce_rank_sina.py` | Q1 | 守卫钉住(ops.py) |
| `build_plf_mi_map.py` | Q1 | crontab 调度；DB target: cron_plf_mi_map_daily；守卫钉住(plf.py) |
| `change_log.py` | Q1 | 改造台账 ops.change_log 唯一 CLI 基础设施（守卫豁免判定与发布收口共用） |
| `dump_fusion_profile.py` | Q1 | 运行代码引用(app/core/config_snapshot.py)；守卫钉住(ops.py) |
| `ensure_browser.py` | Q1 | crontab 调度；DB target: cron_ensure_browser_daily；守卫钉住(ops.py) |
| `extend_index_8888.py` | Q1 | 运行代码引用(app/jobs/ingest_bars.py)；守卫钉住(data.py) |
| `flow_backtest.py` | Q1 | 守卫钉住(misc.py) |
| `fund_blindtest_lock.py` | Q1 | CL-20261230-03：门槛 B 反常事件清单事前锁定与封存（守卫钉住(fund.py)） |
| `fund_blindtest_key.py` | Q1 | CL-20261230-03：门槛 B 独立答案键（A 级单合约/公告锚点推导，与归因卡隔离） |
| `fund_blindtest_score.py` | Q1 | CL-20261230-03：门槛 B 归因卡落库与独立判分（守卫钉住(fund.py)） |
| `fund_publish_calendar_verify.py` | Q1 | CL-20261230-03：门槛 A3 官方发布日历 >=20 条原文抽样核验（守卫钉住(fund.py)） |
| `fund_calendar_deviation_audit.py` | Q1 | CL-20270101-01/04：3 主线（海关快讯/统计局 CPI/PPI）× 7 源 iFinD/Wind 实际首次出现日 vs 官方日历偏差巡检（守卫钉住(fund.py)） |
| `nbs_schedule_drift_check.py` | Q1 | CL-20270101-08：统计局 2026/2027 静态日程表页面哈希与结构化日历哈希 vs OFFICIAL_CALENDAR_LOCK 逐期比对巡检（守卫钉住(fund.py)） |
| `fund_event_shock_collect.py` | Q1 | CL-20270102-01：L0-F 突发事件采集、A/B/C 分级事件卡入库与重大供给冲击 2 小时入档 SLA 巡检（守卫钉住(fund.py)） |
| `fund_shadow_verify.py` | Q1 | CL-20261230-03：基本面影子库播种与 M1-M4 反向证伪验证（守卫钉住(fund.py)） |
| `guard_db_smoke.py` | Q1 | G-3 真库冒烟编排器/驱动（被 guard_invariants.py --db-smoke 调用，亦支持宿主独立 CLI） |
| `guard_db_smoke_cases.py` | Q1 | 被 guard_db_smoke.py 直接 import 的 Top60 fixture 与用例数据模块 |
| `guard_invariants.py` | Q1 | crontab 调度；DB target: cron_invariant_guard；运行代码引用(app/contracts/__init__.py) |
| `guard_meta.py` | Q1 | 被 guard_invariants.py / guard_db_smoke.py / wiring_dualrun.py 直接 import 的守卫元数据模块 |
| `host_oom_collect.py` | Q1 | crontab 调度；DB target: host_oom_collect |
| `index_stat_snapshot.py` | Q1 | crontab 调度；DB target: cron_index_stat_snapshot |
| `infer_main_contract.py` | Q1 | crontab 调度；DB target: infer_main_contract_daily；守卫钉住(common.py) |
| `inject_flow_plf_baseline.py` | Q1 | 守卫钉住(misc.py) |
| `kpi_daily_snapshot.py` | Q1 | DB target: kpi_daily_snapshot；运行代码引用(app/jobs/risk_ops.py)；守卫钉住(ops_alert.py) |
| `manual_tunnel_url_sync.sh` | Q1 | crontab 调度；DB target: cron_manual_tunnel_url_sync；守卫钉住(research.py) |
| `milestone_archive.py` | Q1 | 被 guard_invariants.py 直接 import 的 MILESTONE 自动归档模块 |
| `mkt_temp_signal.py` | Q1 | crontab 调度；DB target: cron_mkt_temp_signal；守卫钉住(mkt_temp.py) |
| `ops_cleanup.sh` | Q1 | crontab 调度；DB target: cron_ops_cleanup |
| `ops_monitor.py` | Q1 | crontab 调度；DB target: cron_ops_monitor,cron_ops_monitor_daily；运行代码引用(app/ops/alerting.py) |
| `publish.py` | Q1 | 运行代码引用(app/ops/alerting.py)；守卫钉住(ops_alert.py) |
| `push_spool_replay.py` | Q1 | DB target: push_spool_replay；运行代码引用(app/jobs/risk_ops.py)；守卫钉住(misc_v5x.py) |
| `rebuild_roll_all_freqs.py` | Q1 | 运行代码引用(app/jobs/bars_derived.py)；守卫钉住(misc_roll.py) |
| `reclaim_cold_overlay_chunks.py` | Q1 | 守卫钉住(ops_disk.py) |
| `reclaim_compressed_shells.py` | Q2 | DB-1 第3步候选甲回收工具（用户 2026-12-26 授权）：默认 compress_chunk + VACUUM FULL 串行小批、lock_timeout=3s、单批独立 CL |
| `reconcile_daily_derived.py` | Q1 | crontab 调度；DB target: daily_derived_reconcile；守卫钉住(data.py) |
| `repair_dce_rank_sina.py` | Q1 | 测试钉住(test_dce_rank_continuity.py) |
| `s2_dual_track_recon.py` | Q1 | crontab 调度；DB target: cron_s2_dual_track_recon；运行代码引用(app/ops/s2_dual_attribution.py) |
| `s2_manual_shadow_verify.py` | Q1 | 守卫钉住(ops.py)；CL-20261227-05 S2 人工闭环影子对拍（只读+旁路写影子表） |
| `shadow_l2_recon.py` | Q1 | 守卫钉住(ops.py) |
| `shadow_l2_recon_host.sh` | Q1 | crontab 调度；DB target: cron_shadow_l2_recon |
| `task_runner.py` | Q1 | crontab 调度；守卫钉住(ops_schedule.py) |
| `trading_day_caliber.py` | Q1 | 守卫钉住(misc.py) |
| `upsert_equity.py` | Q1 | crontab 调度；DB target: cron_sync_account_equity；运行代码引用(app/strategies/v5x/live.py) |
| `v5x_signal_backfill.py` | Q1 | 运行代码引用(app/jobs/v5x.py)；守卫钉住(misc_v5x.py) |
| `waiver_bare_audit.py` | Q1 | crontab 调度；DB target: cron_waiver_bare_audit |
| `weekly_pgdump.sh` | Q1 | crontab 调度；DB target: cron_weekly_pgdump,cron_backup_health_daily；运行代码引用(app/ops/alerting.py) |
| `wiring_dualrun.py` | Q1 | crontab 调度；DB target: cron_wiring_dualrun |
| `audit_chunk_baseline.py` | Q2 | 新压缩 chunk 补审并登记 ops.dq_chunk_baseline 的运维工具（DATA-CHUNK-BASELINE-PINNED 基线来源） |
| `build_flow_gap_profile.py` | Q2 | 守卫修复提示指定的量能缺口画像手工生成工具（--apply 才写库） |
| `diff_registry_vs_runtime.py` | Q2 | JobCatalog 声明 vs DB 字典 vs 运行时 _build_scheduler 三方差异手工对拍工具（S3 配套） |
| `dr_restore_drill.sh` | Q2 | DR 恢复演练唯一执行脚本（CL-20261226-204 收编仓内 + task_runner；双盘空间预检、单表最小覆盖率、pre/post/restore/INSERT rc 全核验；外部原路径仅留转发 shim） |
| `drill_portfolio_brake.py` | Q2 | 组合熔断事务内演练手工工具（change_log.py 帮助文案指定路径，零残留零推送） |
| `fix_contract_daily_dq.py` | Q2 | 守卫 DATA-CONTRACT-DAILY-CLEAN 修复提示指定的手工修复脚本（--apply 才写库） |
| `plf_mi_roll_rule.py` | Q2 | migration 118 注释指引的按需 PLF-MI 移仓规则手工查询工具 |
| `rebuild_l1_grid.py` | Q2 | migration 067 报错文案与 app/core/config.py 注释指定的历史 L1 网格手工重建工具 |
| `import_ledger_shadow.py` | Q2 | 第5批细项6：券商权益/持仓 CSV 或手工权益原子导入 `ledger_*_shadow` 影子表（AST 测试硬锁禁止写实盘表） |
| `ledger_shadow_eval.py` | Q2 | 第5批细项6：`brake_scalar` 实验组影子计算与旧参考曲线对拍（只读 DB，满20日仅给待拍板状态绝不自动激活） |
| `normalize_single_side_caliber.py` | Q3 | 历史一次性口径归一/指数层修复脚本（已完成且带备份/审计表留证），本次 git mv 入 attic 观察 1 个发布周期 |
| `repair_index_layer.py` | Q3 | 历史一次性口径归一/指数层修复脚本（已完成且带备份/审计表留证），本次 git mv 入 attic 观察 1 个发布周期 |

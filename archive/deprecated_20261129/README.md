# deprecated_20261129 · 归档说明（CL-20261129-14）

用户 2026-11-29 要求"看看哪些功能/模块没用起来、有没有必要保存"。本目录留存的
是**建成但从未接线**或**一次性用完**的代码。**不删只归档**：删了将来要复原只能靠
记忆，归档则 `git mv` 回去即可（历史记录完整保留）。

判定依据（不是印象，是三重证据）
1. **AST 全仓引用分析**：`app/` 195 个模块里零引用者；
2. **运行证据**：`ops.scheduled_task_run` / `ops.scheduled_task` 里没有任何作业指向它；
3. **字符串引用排查**：连注释/docstring/配置里的名字都逐个看过，确认不是"通过
   字符串动态加载"（例如 `warehouse_receipt` 这个名字在 scheduler 里指的是
   `scripts/collect_warehouse_receipt.py` 子进程，不是本目录里的 app 模块）。

## 归档清单

| 文件 | 规模 | 为什么归档 |
|---|---|---|
| `app/db/timescale_guard.py` | 329 行 | 早期迁移工具，已被 `migrations/` + `db_apply_migrations.py` 取代，零引用 |
| `app/backtest/level_touch/`（含 README） | 254 行 | 2026-10-25 研究原型，仅 `risk/variety_gate.py:39` 的**注释**提及，从未接回测入口 |
| `app/ingest/backfill_rank.py` | 248 行 | 与 `rank_position.py` / `scripts/collect_member_rank_summary.py` 重复的旧实现 |
| `app/ingest/warehouse_receipt.py` | 221 行 | 同上，生产实际跑 `scripts/collect_warehouse_receipt.py` |
| `app/ingest/member_rank_summary.py` | 209 行 | 同上，生产实际跑 `scripts/collect_member_rank_summary.py` |
| `app/strategies/fusion_signal_exp.py` | 49 行 | 实验分支残留，零引用 |
| `scripts/ctp_gateway.py` | 695 行 | CTP 通道从未接入（无依赖、无调度、零引用），留档备将来 |
| `scripts/release_gate.py` | 296 行 | 已被 `scripts/ops/publish.py` 的六步发布取代 |
| `scripts/rebuild_index_8888_window.py` | 320 行 | 一次性指标重建，任务完成后无入口 |
| `scripts/ops/repair_index_8888_roll_20261121.py` | 260 行 | 一次性修复（其数据源 `stage_cl20261121_01_index` 表也已在 CL-20261129-14 删除） |
| `scripts/ops/repair_index_8888_roll_20261127.py` | 252 行 | 同上 |
| `scripts/ops/v5x_replay_backfill.py` | 197 行 | 一次性回放补数 |
| `scripts/ops/p3_baseline.py` | 111 行 | 一次性基线（研究的 baseline 已在台账留档） |
| `scripts/ops/verify_roll_ab.py` | 126 行 | 一次性 A/B 校验 |
| `scripts/ops/ab_snapshot_252d.py` | 57 行 | 一次性 252 日快照 |
| `scripts/ops/cleanup_var_l1_whitelist_20261122.py` | 64 行 | 一次性白名单清洗（已完成） |
| `scripts/ops/manual_inventory_backfill.py` | 38 行 | 一次性库存回填 |
| `scripts/ops/verify_cost2.py` | 38 行 | 一次性费率校验 |
| `scripts/ops/verify_inventory_backfill.py` | 22 行 | 一次性回填校验 |

## 没有归档的东西（看过但刻意保留）

* `scripts/ops/change_log.py`：仓内零引用，但是改造台账的唯一写入口（人和 agent 都在用）。
* `scripts/ops/ops_cleanup.sh`：crontab 通过 `/opt/qhyc-ops/ops_cleanup.sh` 调用同名脚本，
  仓内是源；删了会失去宿主机那份的可追溯来源。
* `scripts/validate/run_bar_consistency_daily.py`：crontab `cron_bar_consistency_check` 每日 09:30 在跑。
* `app/repositories/__init__.py` / `app/schemas/__init__.py` 等 7 个包 `__init__`：
  AST 判定"零引用"是假阳性——真正的引用走 `app.repositories.calendar_repo` 这类子模块，
  包本身当然不会有人 import。

## 如何恢复

```bash
git mv archive/deprecated_20261129/app/ingest/backfill_rank.py app/ingest/
git commit -m "恢复 backfill_rank"
```

数据类恢复（46 张备份表）不在这里：表结构见宿主
`/home/ubuntu/qhyc_work/backup/dropped_tables_schema_20261129.sql`，
数据在周 pgdump（`pgdump_20261129_043001.dump`）里，按表 `pg_restore -t <表名>` 即可。

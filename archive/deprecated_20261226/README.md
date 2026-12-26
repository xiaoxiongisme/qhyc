# CL-20261226-19 一次性探针与历史日志归档

本目录内容由五维可达性审计（import / crontab / DB 任务字典 / 守卫静态引用 / 全仓文本含 CL 与测试）确证零引用后 **归档移动**，未删除任何文件；原路径与目标路径均留痕，可随时移回原位。

范围：39 个 `scripts/` 顶层 `_probe_*` / `_diag_*` / `_corr_*` / `_smoke_*` 一次性探针，以及 3 个根目录 `.workbuddy_cl06_*.log` 历史小日志。

**保守边界**：`scripts/ops/` 下 3 个五维零引用工具（`audit_chunk_baseline.py`、`normalize_single_side_caliber.py`、`repair_index_layer.py`）属运维资产，未移动；`archive/deprecated_20261129/` 原有归档未改动。

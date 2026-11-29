# A/B 研究协议：四关强制校验（CL-20261130-01）

## 为什么强制

CL-20261129-18 的实测给出反例：

| 实验 | 8 品种 pilot | 全池 38 品种 |
|---|---:|---:|
| 去保本 | **+29%**（回撤还改善 19%） | **−27%** |
| 结构止损 lb=20 | +2.2% | +21.6%（但 lb=40 变成 −7.3%） |

两个方向的结论都被推翻。小样本 + 单窗口 + 单参数点，会在两个方向上
都给出看起来很硬的错误答案。因此**任何策略/参数假设的研究结论**，
必须复用 `app.research.ab_framework`，并过完四关才允许写进结论。

## 四关与默认阈值

| 关卡 key | 判据 | 默认阈值 |
|---|---|---|
| `full_pool` | 全池、样本量、回撤不显著恶化 | 池 ≥20 品种；成交 ≥200 笔；回撤劣化 ≤5% |
| `concentration` | 分品种改善面 + 头部集中度 | 改善品种 ≥55%；前 5 品种贡献 ≤正增量的 80% |
| `parameter_sensitivity` | 被扫参数至少 3 档且方向一致 | ≥3 个不同取值；Δ净与 Δ收益/风险必须同为正 |
| `yearly` | 分年改善面 + 单年集中度 | ≥6 个可比年份；改善年份 ≥60%；前 3 年贡献 ≤60% |

阈值在 `GateThresholds` 中，改阈值等同改研究判据：必须走 change_log
并更新守卫。任何一关 `SKIP` → `INCOMPLETE`；任一关 `FAIL` → `REJECT`；
只有四关全 `PASS` **且数据版本齐全**才是 `PASS`。

## 数据版本是硬要求

历史锚点 `8,580 笔 / +342,152`（`ab_v5x_backtest.py` 的 BASELINE）
在当前数据下只能跑出 `6,118 笔 / 77,548`；参数逐项一致，差异来自数据层演进。
所以每个 bundle 都要写：

* `git_sha`：回测所用代码提交；
* `data_asof`：`l2_adj.bar_60m_ba` 在窗口末的最大 bucket；
* `source` / `window` / `pool`。

缺任一项，框架直接把结论降为 `INCOMPLETE`，不给出 PASS。
**容器里没有 git 命令也没有 `.git`**，`docker exec` 时必须显式注入
`-e QHYC_GIT_SHA="$(git -C /Docker/qhyc rev-parse HEAD)"`；宿主调度器直跑
时脚本会自己取 git sha。

## 手工触发（不注册调度）

研究脚本由人显式调用，**不进 APScheduler / crontab**。守卫
`RES-AB-GATES-ENFORCED`（block）会检查调度器里没有 `ab_v5x` 注册。

现有 V5X 结构止损研究：

```bash
# 容器内，全池 + 三档回看窗口（手工触发）
docker exec -w /app -e PYTHONPATH=/app \
  -e QHYC_GIT_SHA="$(git -C /Docker/qhyc rev-parse HEAD)" \
  qhyc-api python scripts/ops/ab_v5x_stop_struct.py \
  --tag full --lb 10 20 40 --show-yearly

# 保本阈值扫描
docker exec -w /app -e PYTHONPATH=/app \
  -e QHYC_GIT_SHA="$(git -C /Docker/qhyc rev-parse HEAD)" \
  qhyc-api python scripts/ops/ab_v5x_stop_struct.py \
  --tag be --design sweep --be 1.0 1.5 2.0 3.0 5.0 99 --show-yearly

# 复核结论（退出码 0=四关全过，2=不过/不完整）
docker exec -w /app -e PYTHONPATH=/app qhyc-api python -m \
  app.research.ab_framework verify \
  --bundle /app/output/ab/bundles/v5x_stop_struct_full
```

脚本会同时输出旧的 `v5x_stop_struct_<tag>.json`（兼容历史查询）和新的
bundle 四件套：`metrics.json` / `gates.json` / `report.md` / `manifest.json`。
**结论只看 bundle 的 `verdict`**，屏幕上的单行 Δ 只是诊断提示。

宿主直跑（调度器 venv，需先 `source /home/ubuntu/qhyc_work/qhyc.env`）时
默认输出目录自动回退到仓库 `output/ab`；也可用 `--out-dir` 或
`QHYC_AB_OUT_DIR` 显式指定。容器内仍为 `/app/output/ab`。

## 新研究如何接入

1. 适配器负责构造口径固定的回测参数（不要让 CLI 覆盖口径）与逐笔 trades，
   调用 `summarize_trades()` 得到 `stats`；
2. 组装 `VariantRun(name, params, stats, per_symbol, yearly)`：
   * `baseline` 是第一个变体；
   * `params` 只写真正变化的策略参数；
3. 调 `evaluate(..., tuned_param=<单个被扫参数>, pool_size=<全池大小>,
   data_version=...)`；多参数同时变会把 `parameter_sensitivity` 判为 `SKIP`；
4. `write_bundle(report, out_dir / "bundles" / tag)` 落盘；
5. 复核：`python -m app.research.ab_framework verify --bundle <dir>`。

适配器模板：`scripts/ops/ab_v5x_stop_struct.py`。研究脚本放
`scripts/research/ab_<topic>.py` 或 `scripts/ops/ab_<topic>.py`，
都必须 import + 调用框架；守卫会对已有适配器做 AST 断言。

## 什么情况下可以只看 pilot

仅用于「跑通流程 / 查崩溃」，不能用来下结论：`--symbols 8` 会让
`full_pool` 关失败，框架输出 `REJECT`。pilot 结果只能写进诊断笔记，
不能写进决策依据。

# v5x_signal_log 统计口径备忘（CL-20261215-06）

> 一句话规则：**任何对 `v5x_signal_log` 的统计/对账/展示，必须过滤 `source='replay'`，或按 `source` 拆分口径展示。**

## 背景

- `scripts/ops/v5x_signal_backfill.py` 每天 08:50 对历史信号做 replay 回放落库
  （`source='replay'`），**有意保留**（用户 2026-12-15 拍板）。
- replay 行是回放补录：**从未推送过**、`notify_ok` 语义不适用。
- 口径污染实证（2026-12-11）：文案「累计 -8,797 元」里混着 3 条从未推送的
  replay 平仓（-1,742.85 元）——用户「抽查推送都在赚、总账却亏」的直接原因之一。

## 统计规则

| 用途 | 正确口径 |
|---|---|
| 实盘观感 / 推送文案 | 只算 `source='live'`（推送过才算实盘） |
| 跟随者持仓重建 | `source='live' AND notify_ok IS TRUE` |
| 全量审计 / 守卫对拍 | 可含 replay，但必须**显式标注**「含回放补录」 |
| 任何聚合文案 | 按 `source` 拆行展示（live / replay 各一行），禁止只给总和 |

## 唯一有意全量例外（勿"修复"）

`app/strategies/v5x/snapshot.py::pnl_since_sql` /
`cumulative_signal_pnl` —— SQL **不按 source 拆**，是守卫
`V5X-PUSH-TRADE-ONLY` 的源码对拍依赖，属于**有意的全量审计口径**；
2026-12-11 起用户文案已改用 `pnl_by_source` 分口径展示，全量口径仅留在
审计/守卫/对账路径。改动它必须同步改守卫并登记台账。

## 现存统计点合规状态（2026-12-15 复核）

| 位置 | 口径 | 状态 |
|---|---|---|
| `app/strategies/v5x/snapshot.py::pnl_by_source` | 按 source 拆分 | ✅ |
| `app/strategies/v5x/snapshot.py::FOLLOWER_EVENTS_SQL` | 只认 live+notify_ok | ✅ |
| `app/strategies/v5x/brief.py::_signal_pushed_for_hour` | 只认 live+notify_ok | ✅ |
| `app/strategies/v5x/snapshot.py::cumulative_signal_pnl` | 全量（有意例外，见上） | ✅ 已标注 |
| `scripts/ops/ops_monitor.py` | 推送新鲜度只看 live（replay 仅剩回放行，按设计） | ✅ |
| `scripts/ops/v5x_signal_backfill.py` | 只写 replay、只补缺失 | ✅（写入方） |
| SQL / shell / 文档侧 | 无统计点 | ✅ |

## 新增统计的检查清单

1. 写 SQL 前先问：这行 replay 补录该不该算进来？
2. 聚合结果里若无法拆 source，必须 WHERE 排除 `source='replay'`。
3. 文案展示总和时，live / replay 各一行，禁止只报总和。
4. 若确需全量口径（审计/对账），在变量名/函数名/注释里写明「含回放补录」。

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""六维优化 KPI 每日快照（CL-20261209-06）。

为什么要有这个脚本
==================
2026-12-09 的三维框架评审发现：原框架（策略/数据/系统）只有「改进手段」，
没有目标函数与裁判。N1-N18 手工归类 O1/S3/D5/E1/I5/G3 —— 至少 9 条落在
验证治理与系统架构，唯一属于执行交易的 N1 恰好是 P1 阻塞（滑点校准）。
若不放一份每日冻结的六层基线，每次讨论都要重新记忆，且无法做同口径前后对照。

取值纪律（最重要）
------------------
* **禁止推算填充**：P1 的真实水单与 20 日净值尚未到位，S2 净利/PF/胜率、
  滑点分布、TOP5 集中度、实盘回撤/跟踪误差一律写 ``state='unavailable'``，
  并注明归档口径来源。绝不因为「表里没有数」就填 0 或拿回测当实盘。
* 每条 KPI 必带 ``caliber``（口径）与 ``source``（事实来源）。
* 所有大表查询必须窗口化；``l0_raw.minute_bar`` 6000 万+ 行，禁止全表聚合。
* 按 (snapshot_date, layer, kpi_key) 幂等 upsert，重跑同一天安全。

阈值（用户 2026-12-09 18:45 确认，由 OPS-KPI-GUARDRAIL-PINNED 守卫钉死）
--------------------------------------------------------------------------
* MDD_LIMIT_PCT = 20.0（S2 5 万本金口径当前 26.91%，超限）
* TOP5_LIMIT_PCT = 50.0（S2 当前 61.99%，超限）

用法
----
    python scripts/ops/kpi_daily_snapshot.py                 # dry-run，不写库
    python scripts/ops/kpi_daily_snapshot.py --json          # 机器读
    python scripts/ops/kpi_daily_snapshot.py --date 2026-12-09 --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import text  # noqa: E402

from app.core.db import session_scope  # noqa: E402

# ---- 用户给定 / 确认的硬参数（禁止在运行时从别处猜） -----------------------
CAPITAL_BASE = 50_000.0
RISK_PER_TRADE = 1_000.0
MDD_LIMIT_PCT = 20.0
TOP5_LIMIT_PCT = 50.0
EQUITY_MIN_DAYS = 20

LAYERS = ("O", "S", "D", "I", "E", "G")
NA = "unavailable"
S_CALIBER = "5万本金/单笔R1000/1跳滑点/next_open代理；归档口径，非DB真源"
R_ARCHIVE = "长效思考_第1次_20261207#附录A"
R_USER = "user_confirmed_20261209"
OPEN_STATUS = ("proposed", "approved", "in_progress", "deferred")


def _one(s, sql: str, **kw):
    r = s.execute(text(sql), kw).fetchone()
    return None if r is None else r[0]


def _n(x):
    return None if x is None else round(float(x), 4)


def _kpi(layer, key, value=None, text_value=None, unit="", caliber="",
         state="ok", source=""):
    return {
        "layer": layer,
        "kpi_key": key,
        "kpi_value": value,
        "kpi_text": text_value,
        "unit": unit,
        "caliber": caliber,
        "state": state,
        "source": source,
    }


def collect(s, day: date) -> list[dict]:
    """采集六层 KPI。无真源的指标只声明缺失，不造数。"""
    out: list[dict] = []

    # ---- O 目标与约束：用户给定，不做现场推算 ----
    out.append(_kpi("O", "capital_base", CAPITAL_BASE, unit="元",
                    caliber="用户锁定当前可投资金",
                    source="user_locked_20261207#appendixA"))
    out.append(_kpi("O", "risk_per_trade", RISK_PER_TRADE, unit="元",
                    caliber="S2 5万本金回测单笔计划风险（2%/笔，偏高）",
                    source="CL-20261206-06"))
    out.append(_kpi("O", "mdd_limit_pct", MDD_LIMIT_PCT, unit="%",
                    caliber="护栏上限：最大回撤/峰值权益", source=R_USER))
    out.append(_kpi("O", "top5_limit_pct", TOP5_LIMIT_PCT, unit="%",
                    caliber="护栏上限：TOP5 品种净利占比", source=R_USER))

    # ---- S 策略与信号：收益类指标无 DB 真源，显式声明 unavailable ----
    for key, label, unit in (
        ("s2_oos_net", "S2 5万本金1跳样本外净利", "元"),
        ("s2_pf", "S2 盈亏因子", ""),
        ("s2_winrate_pct", "S2 胜率", "%"),
        ("slippage_2jump_net", "S2 2跳滑点净利（腰斩点）", "元"),
        ("top5_concentration_pct", "TOP5 品种净利占比", "%"),
    ):
        out.append(_kpi("S", key, None, label, unit, S_CALIBER, NA, R_ARCHIVE))
    bt_rows = _one(s, "SELECT count(*) FROM public.backtest_result "
                      "WHERE created_at >= now() - interval '24 hours'")
    out.append(_kpi("S", "bt_result_rows_24h", _n(bt_rows), unit="行",
                    caliber="预测模型回测活动量，非 S2 策略收益（禁止误用）",
                    source="public.backtest_result"))

    # ---- D 数据与口径 ----
    run_id = _one(s, "SELECT run_id FROM ops.invariant_check "
                     "WHERE checked_at >= now() - interval '48 hours' "
                     "ORDER BY checked_at DESC LIMIT 1")
    if run_id:
        total = _one(s, "SELECT count(*) FROM ops.invariant_check "
                        "WHERE run_id = :r", r=run_id)
        npass = _one(s, "SELECT count(*) FROM ops.invariant_check "
                        "WHERE run_id = :r AND status = 'PASS'", r=run_id)
        rate = _n(100.0 * npass / total) if total else None
        rate_cal = f"最近完整轮次 run={run_id}, PASS/total"
    else:
        rate, rate_cal = None, "48h 内无守卫轮次"
    out.append(_kpi("D", "invariant_pass_rate_pct", rate, unit="%",
                    caliber=rate_cal, state="ok" if rate is not None else NA,
                    source="ops.invariant_check"))

    idx_n = _one(s, "SELECT count(DISTINCT symbol) FROM l0_raw.minute_bar "
                    "WHERE ts >= now() - interval '2 days' AND layer = 'index'")
    out.append(_kpi("D", "index_8888_coverage", _n(idx_n), unit="品种",
                    caliber="近2日 index 层 distinct symbol（窗口化，禁全表扫）",
                    source="l0_raw.minute_bar"))

    fwd = _one(s, "SELECT (max(trade_date) - current_date) "
                  "FROM l3_ref.trade_date_calendar")
    out.append(_kpi("D", "calendar_forward_days", _n(fwd), unit="天",
                    caliber="独立日历源前瞻天数（夜盘归下一交易日）",
                    source="l3_ref.trade_date_calendar"))

    lag = _one(s, "SELECT round(extract(epoch FROM (now() - max(ts)))/60.0, 1) "
                  "FROM l0_raw.minute_bar WHERE ts >= now() - interval '6 hours'")
    out.append(_kpi("D", "bar_l0_lag_minutes", _n(lag), unit="分钟",
                    caliber="L0 全层最新桶距现在；休市期数值不作异常判定",
                    source="l0_raw.minute_bar"))

    ba_fail = _one(s, "SELECT count(*) FROM ops.invariant_check "
                      "WHERE check_key = 'BA-PRICE-IDENTITY' "
                      "AND checked_at >= now() - interval '24 hours' "
                      "AND status = 'FAIL'")
    out.append(_kpi("D", "ba_identity_fail_24h", _n(ba_fail), unit="次",
                    caliber="近24h BA 复权价恒等式违约次数",
                    state="block" if (ba_fail or 0) > 0 else "ok",
                    source="ops.invariant_check"))

    # ---- I 系统架构与效率 ----
    tf = _one(s, "SELECT count(*) FROM ops.scheduled_task_run "
               "WHERE started_at >= now() - interval '24 hours' "
               "AND status = 'failed'")
    out.append(_kpi("I", "task_failed_24h", _n(tf), unit="次",
                    caliber="近24h 调度失败（success 判据=作业未抛异常）",
                    source="ops.scheduled_task_run"))
    ta = _one(s, "SELECT count(*) FROM ops.scheduled_task_run "
               "WHERE started_at >= now() - interval '24 hours' "
               "AND status = 'aborted'")
    out.append(_kpi("I", "task_aborted_24h", _n(ta), unit="次",
                    caliber="近24h 重启自愈遗留的 aborted 流水",
                    source="ops.scheduled_task_run"))
    gc = _one(s, "SELECT count(*) FROM pg_stat_activity "
               "WHERE datname = current_database()")
    out.append(_kpi("I", "db_connections", _n(gc), unit="连接",
                    caliber="当前库连接数（含空闲，OOM 排查辅助）",
                    source="pg_stat_activity"))
    gbf = _one(s, "SELECT count(*) FROM ops.invariant_check "
               "WHERE checked_at >= now() - interval '24 hours' "
               "AND severity = 'block' AND status = 'FAIL'")
    out.append(_kpi("I", "guard_block_fail_24h", _n(gbf), unit="次",
                    caliber="近24h 未挂账的 block 级违约（发布门禁口径）",
                    source="ops.invariant_check"))

    # ---- E 执行与交易：真实成交/权益可查，滑点与跟踪误差必须等水单 ----
    real = _one(s, """
        SELECT count(*) FROM public.execution_fill f
        JOIN public.execution_order o ON o.id = f.order_id
        WHERE o.channel <> 'SIM'
          AND f.created_at >= now() - interval '90 days'
    """)
    out.append(_kpi("E", "real_fill_count_90d", _n(real), unit="笔",
                    caliber="近90天非 SIM 通道成交笔数（滑点校准样本量）",
                    state="ok" if (real or 0) >= 20 else "warn",
                    source="public.execution_fill + execution_order"))
    eq = _one(s, "SELECT count(*) FROM public.portfolio_equity")
    out.append(_kpi("E", "equity_days", _n(eq), unit="交易日",
                    caliber="真实账户净值天数（组合熔断需 >=20）",
                    state="ok" if (eq or 0) >= EQUITY_MIN_DAYS else "warn",
                    source="public.portfolio_equity"))
    out.append(_kpi("E", "slippage_bp_p90", None, "真实滑点 p90", "bp",
                    "需 20-30 笔真实水单按成交时间/委托价/成交价计算",
                    NA, "P1 阻塞：真实水单 CSV 未提供"))
    out.append(_kpi("E", "tracking_error", None, "实盘 vs 回测跟踪误差", "%",
                    "需真实成交 + 同口径回测逐笔对拍",
                    NA, "P1 阻塞：真实水单/净值未提供"))

    # ---- G 验证与治理 ----
    out.append(_kpi("G", "guard_pass_rate_pct", rate, unit="%",
                    caliber=rate_cal, state="ok" if rate is not None else NA,
                    source="ops.invariant_check"))
    open_n = _one(s, "SELECT count(*) FROM ops.change_log "
                     "WHERE status IN ('proposed', 'approved', 'in_progress', 'deferred')")
    out.append(_kpi("G", "change_open_count", _n(open_n), unit="条",
                    caliber="未闭环台账数（含挂账，非违约数）",
                    source="ops.change_log"))
    out.append(_kpi("G", "mdd_breach", None,
                    f"实盘 MDD 是否超 {MDD_LIMIT_PCT:.0f}%", "",
                    "需真实账户净值曲线；S2 回测 26.91% 不可当实盘",
                    NA, "P1 阻塞：20 日净值 CSV 未提供"))
    out.append(_kpi("G", "top5_breach", None,
                    f"TOP5 占比是否超 {TOP5_LIMIT_PCT:.0f}%", "",
                    "需真实成交按品种归因；S2 回测 61.99% 不可当实盘",
                    NA, "P1 阻塞：真实水单 CSV 未提供"))

    layers = sorted({r["layer"] for r in out})
    out.append(_kpi("G", "snapshot_layers", len(layers), "/6", ",".join(layers),
                    "六层齐全性；缺层即视为快照失效",
                    "ok" if len(layers) == 6 else "block", "本脚本"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="六维优化 KPI 每日快照")
    ap.add_argument("--date", default=date.today().isoformat(),
                    help="快照业务日期 YYYY-MM-DD，默认今天")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只预览）")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args()
    day = date.fromisoformat(args.date)

    with session_scope() as s:
        rows = collect(s, day)
        if args.apply:
            for r in rows:
                s.execute(text("""
                    INSERT INTO ops.optimization_kpi_snapshot
                        (snapshot_date, layer, kpi_key, kpi_value, kpi_text,
                         unit, caliber, state, source)
                    VALUES (:d, :l, :k, :v, :t, :u, :c, :st, :src)
                    ON CONFLICT (snapshot_date, layer, kpi_key) DO UPDATE SET
                        kpi_value = EXCLUDED.kpi_value,
                        kpi_text = EXCLUDED.kpi_text,
                        unit = EXCLUDED.unit,
                        caliber = EXCLUDED.caliber,
                        state = EXCLUDED.state,
                        source = EXCLUDED.source,
                        captured_at = now()
                """), {
                    "d": day, "l": r["layer"], "k": r["kpi_key"],
                    "v": r["kpi_value"], "t": r["kpi_text"], "u": r["unit"],
                    "c": r["caliber"], "st": r["state"], "src": r["source"],
                })
            s.commit()

    if args.json:
        print(json.dumps({
            "snapshot_date": day.isoformat(),
            "applied": bool(args.apply),
            "n": len(rows),
            "rows": rows,
        }, ensure_ascii=False, indent=2))
    else:
        print(f"六维 KPI 快照 {day}  applied={bool(args.apply)}  n={len(rows)}")
        for r in rows:
            v = r["kpi_value"] if r["kpi_value"] is not None else "-"
            print(f"  {r['layer']} {r['kpi_key']:<26} {str(v):>12}  "
                  f"{r['state']:<12} {r['source']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

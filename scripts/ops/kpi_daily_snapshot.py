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

# ---- S2 归档基线（CL-20261209-07 / 第1件）----------------------------------
# 出处：长效思考_第1次_20261207 附录A 第198/199/203/212行 + CL-20261206-06。
# 精确值来自 12/06 归档 `s2_manual_full-diag.json`，1354 笔人工1手口径。
# 纪律：这些是**归档回测口径**，不是 DB 真源、更不是实盘。caliber 必须显式
# 标注，source 指向归档文档；一旦 E 层 P1 水单到位，实盘字段另起 key 填真值，
# 不得覆盖这些归档 key —— 归档值要与实盘值长期并存做跟踪误差对照。
S2_OOS_NET = 128_962.29       # 1 跳净利（6.9 年累计，禁止年化外推）
S2_PF = 1.4100
S2_WINRATE_PCT = 33.09
S2_SLIP_NET = {0: 217_963.0, 1: 128_962.0, 2: 42_513.0, 3: -40_387.0}
S2_TOP5_PCT = 61.99
S2_MDD_PCT = 26.91             # 13,454.79 / 50,000（M6 已消解，非 20.094%）
S_ARCHIVE_CALIBER = ("S2人工口径归档/5万本金/1跳/next_open代理/1354笔；"
                     "归档回测口径，非DB真源、非实盘，禁止年化外推")

LAYERS = ("O", "S", "D", "I", "E", "G")
NA = "unavailable"
S_CALIBER = "5万本金/单笔R1000/1跳滑点/next_open代理；归档口径，非DB真源"
R_ARCHIVE = "长效思考_第1次_20261207#附录A:198/199/203/212 + CL-20261206-06"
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

    # ---- S 策略与信号：归档回测口径真值（CL-20261209-07 第1件）------------
    # 这些数字有明确归档出处，此前因「保守」一律写 unavailable，导致护栏
    # MDD/TOP5 钉死却没有裁判对象。现以归档口径写入真实数值，caliber 显式
    # 标注「非DB真源/非实盘」，source 指向归档文档行号 —— 既不推算填充，
    # 也让 G 层 breach 有可判定对象。E 层实盘字段仍保持 unavailable。
    out.append(_kpi("S", "s2_oos_net", _n(S2_OOS_NET), "S2 归档1跳净利（6.9年累计）",
                    "元", S_ARCHIVE_CALIBER, "ok", R_ARCHIVE))
    out.append(_kpi("S", "s2_pf", _n(S2_PF), "S2 归档盈亏因子",
                    "", S_ARCHIVE_CALIBER, "ok", R_ARCHIVE))
    out.append(_kpi("S", "s2_winrate_pct", _n(S2_WINRATE_PCT), "S2 归档胜率",
                    "%", S_ARCHIVE_CALIBER, "ok", R_ARCHIVE))
    out.append(_kpi("S", "s2_mdd_pct", _n(S2_MDD_PCT), "S2 归档最大回撤/峰值权益",
                    "%", S_ARCHIVE_CALIBER,
                    "block" if S2_MDD_PCT > MDD_LIMIT_PCT else "ok", R_ARCHIVE))
    out.append(_kpi("S", "slippage_0jump_net", _n(S2_SLIP_NET[0]), "S2 归档0跳净利",
                    "元", S_ARCHIVE_CALIBER, "ok", R_ARCHIVE))
    out.append(_kpi("S", "slippage_1jump_net", _n(S2_SLIP_NET[1]), "S2 归档1跳净利",
                    "元", S_ARCHIVE_CALIBER, "ok", R_ARCHIVE))
    out.append(_kpi("S", "slippage_2jump_net", _n(S2_SLIP_NET[2]), "S2 归档2跳净利（腰斩）",
                    "元", S_ARCHIVE_CALIBER, "ok", R_ARCHIVE))
    out.append(_kpi("S", "slippage_3jump_net", _n(S2_SLIP_NET[3]), "S2 归档3跳净利（转负）",
                    "元", S_ARCHIVE_CALIBER, "ok", R_ARCHIVE))
    out.append(_kpi("S", "top5_concentration_pct", _n(S2_TOP5_PCT),
                    "TOP5品种净利占比（UR/JD/I/SM/JM）", "%", S_ARCHIVE_CALIBER,
                    "block" if S2_TOP5_PCT > TOP5_LIMIT_PCT else "ok", R_ARCHIVE))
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
    # CL-20261211-01：原 caliber 称「未挂账的 block 违约」，但此查询未做豁免
    # 过滤，ops.invariant_check 落的是每次运行原始 status（FAIL 不会被回填），
    # 因此值里含当日已修复的历史 FAIL（如 12-10 的日历误报/5M 短暂滞后）。
    # 如实标注为「原始记录」，避免把它误读成「当前仍有 N 项阻断」。
    out.append(_kpi("I", "guard_block_fail_24h", _n(gbf), unit="次",
                    caliber="近24h block 级 FAIL 原始记录数（含已修复项，非当前状态；"
                            "当前真实状态以守卫 --no-waiver 运行结果为准）",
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
    # CL-20261209-07 第1件：breach 按**归档回测口径**转真，让护栏有裁判对象。
    # 关键区分：这里判的是「归档口径是否超限」，不是「实盘是否超限」；
    # 实盘 breach 等 P1 到位后另起 key（mdd_breach_live/top5_breach_live），
    # 两者长期并存做跟踪误差对照，绝不混用。
    mdd_breach = 1 if S2_MDD_PCT > MDD_LIMIT_PCT else 0
    top5_breach = 1 if S2_TOP5_PCT > TOP5_LIMIT_PCT else 0
    out.append(_kpi("G", "mdd_breach_archive", _n(mdd_breach),
                    f"归档 MDD 是否超 {MDD_LIMIT_PCT:.0f}%", "0/1",
                    S_ARCHIVE_CALIBER + "；仅判归档回测，不代表实盘",
                    "ok", R_ARCHIVE))
    out.append(_kpi("G", "top5_breach_archive", _n(top5_breach),
                    f"归档 TOP5 占比是否超 {TOP5_LIMIT_PCT:.0f}%", "0/1",
                    S_ARCHIVE_CALIBER + "；仅判归档回测，不代表实盘",
                    "ok", R_ARCHIVE))
    out.append(_kpi("G", "mdd_breach_live", None,
                    f"实盘 MDD 是否超 {MDD_LIMIT_PCT:.0f}%", "0/1",
                    "需真实账户净值曲线；归档 26.91% 不可当实盘",
                    NA, "P1 阻塞：20 日净值 CSV 未提供"))
    out.append(_kpi("G", "top5_breach_live", None,
                    f"实盘 TOP5 占比是否超 {TOP5_LIMIT_PCT:.0f}%", "0/1",
                    "需真实成交按品种归因；归档 61.99% 不可当实盘",
                    NA, "P1 阻塞：真实水单 CSV 未提供"))

    # CL-20261209-09 第3件：护栏超限的处置规则（显式、可审计、非自动交易）。
    # 关键纪律：归档回测口径超限 ≠ 实盘超限，绝不据此自动暂停/降仓实盘。
    # 处置对象是「研究与资金决策」，由人确认后才执行；动作写进快照留痕，
    # 由 OPS-KPI-BREACH-ACTION 守卫钉死「超限时不得静默」。
    if mdd_breach or top5_breach:
        actions = []
        if mdd_breach:
            actions.append("MDD超限:冻结加仓/提高现金比例待复评")
        if top5_breach:
            # CL-20261211-01：分散化 A/B 已于 CL-20261210-01 证伪（cap50/40/30
            # 拒绝 0 笔、净利 PF MDD 全不变；61.99% 是事后截面归因非实时敞口）。
            # 旧文案「做分散化A/B后再定」会让人重复无意义实验，改为结论直陈。
            actions.append("TOP5超限:分散化A/B已证伪(CL-20261210-01)不采纳;维持并监控")
        actions.append("P1真实水单+净值优先解锁实盘裁判")
        action_text = ("归档口径超限→" + "；".join(actions)
                       + "（仅决策建议,非自动交易,需人确认后执行）")
        action_state = "warn"
    else:
        action_text = "归档口径未超限→维持当前策略与资金计划"
        action_state = "ok"
    out.append(_kpi("G", "breach_action", None, action_text, "",
                    "护栏超限处置规则（归档口径）；动作需人确认，不自动改实盘",
                    action_state, "CL-20261209-09"))
    # CL-20261209-10 第4件：TOP5 分散化 A/B 结论（证伪，不采纳）。
    # 固化为可跟踪事实，防止未来重复做无意义的净利归因层约束实验。
    out.append(_kpi("G", "top5_diversify_verdict", None,
                    "证伪:单品种净利占比<=50%时序约束拒绝0笔/净利PF-MDD不变;不采纳;"
                    "TOP5 61.99%为事后截面归因非实时敞口,不是可执行的实时风控变量", "",
                    "S2归档回测时序敏感性(git 3dca22a);非策略A/B;"
                    "信号层同品种敞口门已由CL-20261206-03实现(5M-S2-VARIETY-EXPOSURE守卫),"
                    "2026-12-10更正早期误导措辞",
                    "ok", "CL-20261209-10 + qhyc_TOP5分散化A-B_第4件_20261209.md"))
    # CL-20261210-01 第2件：R500 风险预算对照结论（不采纳，R1000 不变）。
    # 固化「降 R 不改回撤率」这一可复用教训，防未来重复劳动。
    out.append(_kpi("G", "risk_budget_r500_verdict", None,
                    "不采纳降R:R900 dd_pct20.107%反高于R1000的20.094%(等比例缩放不改回撤率);"
                    "R500净利-41.8%/net_per_risk-13.9%,效率倒退;维持R1000", "",
                    "S2归档回测同池同滑点三档A/B(git 3dca22a);逐笔已实现权益口径,非实盘",
                    "ok", "CL-20261210-01 + qhyc_R500风险对照A-B_第2件_20261210.md"))
    # CL-20261210-02 第3件：数据扩展门槛的决策规则（非数值守卫）。
    # 为什么不做独立"边际增益"守卫：ops 无数据扩展登记表、无增益数值真源；
    # 强建会误伤 70 条历史 CL（仅 6 条含 OOS 关键词）或成低频恒真守卫（skill 禁止）。
    # 改法：门槛写成可跟踪决策规则，执行层复用两条已 PASS 的真 OOS 守卫。
    out.append(_kpi("G", "data_expansion_gate", None,
                    "新增数据/因子门槛:须证边际增益(同池同滑点A/B净利或PF提升)+OOS检验"
                    "(walk-forward/影子预测,禁止样本内);无真源则标unavailable不推算;"
                    "执行层=BT-WALKFORWARD-SAME-SOURCE+ML-XGB-SHADOW-LOGGED", "",
                    "决策规则非数值守卫(无数据扩展登记表,强建守卫会误伤历史/恒真);"
                    "门槛依据六维框架D层+CL-20261109-19挑品种证伪教训",
                    "ok", "CL-20261210-02"))
    # CL-20261211-01 C2：滑点敏感决策规则。真实滑点校准依赖 P1 水单（C1 未提供），
    # 按 skill 铁律不推算假数值——归档三档净利是真源常量，直接写入；
    # 转实盘门槛固化为可跟踪规则，执行层复用已 PASS 的成本/滑点真守卫。
    out.append(_kpi("G", "slippage_decision_gate", None,
                    "滑点是S2命门:0跳净利%.0f/1跳%.0f/2跳%.0f/3跳%.0f元(归档,5万本金1354笔);"
                    "3跳转负;转实盘前须真实水单校准滑点p90+同口径逐笔对拍,"
                    "无真源标unavailable不推算;当前按1跳口径+单笔R1000维持"
                    % (S2_SLIP_NET[0], S2_SLIP_NET[1], S2_SLIP_NET[2], S2_SLIP_NET[3]), "",
                    "决策规则非数值守卫(真实滑点无真源,P1水单未到位);"
                    "数字来自S2归档A/B真源常量;执行层=E层slippage_bp_p90/tracking_error"
                    "(unavailable直到C1到位)",
                    "ok", "CL-20261211-01 + qhyc_长效思考_第1次_20261207#附录A"))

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
        # CL-20261214-01：PG 重启/恢复窗口期连接会挂起（psycopg 默认无语句超时），
        # 08:55 作业曾卡死 24h 被 reaper 误记 success，调度器从未真正写入过快照
        # （captured_at 全是人工补写时刻）。SET LOCAL 随事务结束失效，不污染其他作业。
        s.execute(text("SET LOCAL statement_timeout = '120s'"))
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

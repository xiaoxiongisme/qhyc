"""5m 模拟扫描（5m 与 5m S2 扫描及 SIM 下单包装）。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


from datetime import datetime, timedelta
from app.core.db import session_scope
from app.core.logging import logger
from app.jobs.runtime import (
    _SH_TZ,
    _push_on,
    _switch_on,
)


def _submit_five_min_sim_order(
    it: dict, *, pool_id: str, signal_prefix: str, s2_caliber: bool,
) -> tuple[object, dict, int, float | None]:
    """5m 白盘/S2 共用的反解与 SIM 落单编排（CL-20261205-09）。

    只允许策略口径在这里分叉：S2 使用意图手数 + MARKET + 1tick 滑点；旧白盘
    保留 LIMIT 与执行层反解手数。幂等、反解、提交端点、成交汇总只有一份实现。
    """
    from datetime import date

    from app.api.routers.execution import SubmitOrderReq, submit_sim_order
    from app.execution.schemas import ReverseRequest
    from app.execution.service import resolve_signal_to_order

    sym = it["symbol_continuous"]
    side = int(it["signal"]["side"])
    direction = "LONG" if side > 0 else "SHORT"
    if s2_caliber:
        if str(it.get("fill_mode", "next_open")) != "next_open":
            raise RuntimeError(f"[fail-loud] S2 fill_mode 漂移：{it.get('fill_mode')!r}")
        rev = ReverseRequest(
            symbol=sym, trade_date=date.today(), direction=direction,
            entry_px=float(it["entry_px"]), lots=int(it["lots"]), price_space="raw",
        )
    else:
        rev = ReverseRequest(
            symbol=sym, trade_date=date.today(), direction=direction,
            entry_px=float(it["entry_px"]), atr=float(it["atr"]),
            target_risk=float(it["risk_r"]), price_space="raw",
        )
    with session_scope() as s2:
        order = resolve_signal_to_order(s2, rev)
    if order.blocking_reasons or not order.real_symbol:
        return order, {}, 0, None

    sim_fee = float(it.get("fee_per_side") or 0.0)
    if s2_caliber:
        from app.data.cost import fee_yuan_per_lot
        slip = float(it.get("slip_ticks", 1.0))
        tick = float(it["tick"])
        proxy = float(order.price or it["entry_px"]) + (tick * slip if side > 0 else -tick * slip)
        sim_fee = float(fee_yuan_per_lot(
            sym, "OPEN", proxy, contract=order.real_symbol, on_date=date.today()))

    req = SubmitOrderReq(
        real_symbol=order.real_symbol,
        exchange=order.exchange or "",
        action="OPEN",
        direction="BUY" if side > 0 else "SELL",
        price=float(order.price or it["entry_px"]),
        price_type="MARKET" if s2_caliber else "LIMIT",
        price_space="raw",
        lots=int(it["lots"]) if s2_caliber else int(order.lots or it["lots"]),
        sim_slip_ticks=float(it.get("slip_ticks", 1.0)) if s2_caliber else 0.0,
        sim_tick_size=float(it["tick"]) if s2_caliber else None,
        sim_fee_per_side=sim_fee,
        symbol_continuous=sym,
        signal_id=f"{signal_prefix}{sym}:{it['signal']['dt']}",
        pool_id=pool_id,
        channel="SIM",
    )
    res = submit_sim_order(req)
    filled_lots = int(res.get("filled_lots") or 0)
    fill_px = float(res["avg_fill_price"]) if res.get("avg_fill_price") is not None else None
    if res.get("order_id") and (
            res.get("state") in ("DUPLICATE_BLOCKED", "SKIPPED")
            or filled_lots <= 0 or fill_px is None):
        import app.execution.persistence as exec_persistence
        summary = exec_persistence.get_fill_summary(int(res["order_id"]))
        filled_lots = int(summary["filled_lots"])
        fill_px = summary["avg_fill_price"]
    return order, res, filled_lots, fill_px


def _five_min_scan_job() -> None:
    """5m 策略模拟盘扫描（CL-20261123-02）：复用 runner.scan_once 产出意图，
    经 reverse 反解真实合约后落 SIM 单。全程不碰 EXECUTION_ENABLED 与实盘开关。

    安全口径（三重，任一不满足即整轮跳过，fail-loud 记日志）：
      1. ``cfg_feature_switch.five_min_sim_scan_enabled`` 必须 on（默认 off）；
      2. ``EXECUTION_BROKER`` 必须 sim —— 配置漂移时绝不把模拟单送到真实柜台；
      3. 交易时段门 + bar_5m 新鲜度门由 scan_once 内部 require_fresh 执行。

    落单复用 :func:`app.api.routers.execution.submit_sim_order` 的同一实现——
    由守卫 ``5M-SIM-SCAN-WIRED`` 钉住这条同源关系，禁止另起一套落单逻辑。
    """
    if not _switch_on("five_min_sim_scan_enabled", "QH_FIVE_MIN_SIM_SCAN", default=False):
        logger.debug("[scheduler] five_min_sim_scan_enabled=off → 跳过 5m 模拟盘扫描")
        return
    import os

    if str(os.getenv("EXECUTION_BROKER", "sim")).lower() != "sim":
        logger.exception("[scheduler] EXECUTION_BROKER 非 sim → 拒绝 5m 模拟盘扫描")
        raise RuntimeError("[fail-loud] 5m 模拟盘 broker 非 sim")

    from app.ingest.trading_window import is_hourly_collection_allowed
    from app.strategies.five_min.runner import DEFAULT_SYMBOLS, scan_once

    now = datetime.now(_SH_TZ)
    if not is_hourly_collection_allowed(now):
        logger.info(f"[scheduler] 5m sim scan {now:%m-%d %H:%M} 非交易时段，跳过")
        return
    # CL-20261215-11：白盘作业当前开关=off，但与其他 5m 入口保持同一闭合桶时序，
    # 防止日后重新启用时绕过水位等待、重演整池读旧桶/在途桶的故障。
    from app.data.bar5m_gate import floor_5m, wait_closed_bucket_ready
    from app.ingest.trading_window import is_bucket_close_boundary
    if not is_bucket_close_boundary(now):
        logger.debug(f"[scheduler] 5m sim scan {now:%m-%d %H:%M} 非 5m 闭合桶时点，跳过")
        return
    target_bucket = floor_5m(now)
    wait_state, covered = wait_closed_bucket_ready(
        target_bucket, timeout_sec=75.0, session_close_skip=True)
    if wait_state == "round_done":
        logger.info(
            f"[scheduler] 5m sim scan {target_bucket:%m-%d %H:%M} 本轮无新闭合桶"
            f"（水位 {covered}，数据源缺分钟）→ 跳过本轮")
        return
    if wait_state == "session_close_boundary":
        logger.info(
            f"[scheduler] 5m sim scan {target_bucket:%m-%d %H:%M} 会话收盘边界"
            f"（水位 {covered}）→ 跳过本轮（CL-20261225-15）")
        return
    if wait_state != "ready":
        raise RuntimeError(
            f"[fail-loud] 5m sim scan 等待闭合桶 {target_bucket:%m-%d %H:%M} 水位就绪超时"
            f"（covered={covered}）")

    n_ready = n_ordered = n_blocked = 0
    try:
        with session_scope() as s:
            intents = scan_once(s, DEFAULT_SYMBOLS, pool_id="5m-sim")
        for it in intents:
            if it.get("status") != "READY":
                n_blocked += 1
                continue
            n_ready += 1
            sym = it["symbol_continuous"]
            side = int(it["signal"]["side"])
            order, res, _filled_lots, _fill_px = _submit_five_min_sim_order(
                it, pool_id="5m-sim", signal_prefix="5M:", s2_caliber=False)
            if order.blocking_reasons or not order.real_symbol:
                n_blocked += 1
                logger.warning(f"[scheduler] 5m sim {sym} 反解阻断：{order.blocking_reasons[:2]}")
                continue
            if res.get("state") in ("ACK", "DUPLICATE_BLOCKED", "DRY_RUN"):
                n_ordered += 1
            else:
                n_blocked += 1
            logger.info(f"[scheduler] 5m sim order {sym}→{order.real_symbol} "
                        f"lots={order.lots} state={res.get('state')} id={res.get('order_id')}")
            # CL-20261124-06：开仓落单成功后写离场计划（P3 闭环第一环）。
            # 只有真正 ACK/FILLED（或幂等命中已存在的单）才建计划；DRY_RUN 不建，
            # 避免空计划。口径取意图 exit_plan payload（1R=3ATR / TP=1.5R，CL-20261128-01）。
            if res.get("state") in ("ACK", "DUPLICATE_BLOCKED"):
                try:
                    from app.strategies.five_min.exit_executor import (
                        build_exit_plan, persist_plan,
                    )
                    ep = it.get("exit_plan") or {}
                    plan = build_exit_plan(
                        signal_id=f"5M:{sym}:{it['signal']['dt']}",
                        open_order_id=res.get("order_id"),
                        symbol_continuous=sym, real_symbol=order.real_symbol,
                        exchange=order.exchange or "",
                        direction="LONG" if side > 0 else "SHORT",
                        lots=int(order.lots or it["lots"]),
                        entry_px=float(it["entry_px"]),
                        init_stop=float(ep["init_stop"]), r_unit=float(ep["r_unit"]),
                        tp_r=float(ep.get("tp2_r") or 1.5),
                        pool_id="5m-sim",
                    )
                    with session_scope() as sp:
                        pid = persist_plan(sp, plan)
                    logger.info(f"[scheduler] 5m exit plan sym={sym} "
                                f"plan_id={pid} tp_px={plan['tp_px']}")
                except Exception as e:  # noqa: BLE001 —— 建计划失败必须 fail-loud
                    logger.exception(f"[scheduler] 5m exit plan write failed {sym}: {e}")
                    raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] 5m sim scan failed: {e}")
        raise
    logger.info(f"[scheduler] 5m sim scan done ready={n_ready} ordered={n_ordered} blocked={n_blocked}")


def _five_min_s2_scan_job() -> None:
    """5m S2 白盘模拟盘扫描（CL-20261128-02）：独立扫描，共用落单编排。

    与 :func:`_five_min_scan_job` 的差异仅在四处：
      * 独立开关 ``five_min_s2_sim_enabled``（默认 off）；
      * 扫描口径 cfg=S2_PRESET / symbols=S2_SYMBOLS（W_TREND+EVX，白盘）；
      * pool_id=5m-s2-sim（与白盘 5m-sim 隔离，离场作业按 plan 的 pool 隔离）；
      * 幂等信号前缀 ``5M-S2:``（避免与白盘 EB888 信号撞幂等键）。

    安全口径（三重，与白盘作业对称，任一不满足即整轮跳过/fail-loud）：
      1. ``cfg_feature_switch.five_min_s2_sim_enabled`` 必须 on（默认 off）；
      2. ``EXECUTION_BROKER`` 必须 sim —— 配置漂移时绝不把模拟单送到真实柜台；
      3. 交易时段门 + bar_5m 新鲜度门由 scan_once 内部 require_fresh 执行。

    落单复用 :func:`app.api.routers.execution.submit_sim_order` 的**同一实现**——
    由守卫 5M-S2-SCAN-WIRED 钉住这条同源关系，禁止另起一套落单逻辑。
    S2 离场复用全局 :func:`_five_min_exit_job`（按 plan 的 pool_id 隔离），不另建。
    """
    if not _switch_on("five_min_s2_sim_enabled", "QH_FIVE_MIN_S2_SCAN", default=False):
        logger.debug("[scheduler] five_min_s2_sim_enabled=off → 跳过 5m S2 模拟盘扫描")
        return
    import os

    if str(os.getenv("EXECUTION_BROKER", "sim")).lower() != "sim":
        logger.exception("[scheduler] EXECUTION_BROKER 非 sim → 拒绝 5m S2 模拟盘扫描")
        raise RuntimeError("[fail-loud] 5m S2 模拟盘 broker 非 sim")

    from app.data.bar5m_gate import floor_5m
    from app.ingest.trading_window import is_hourly_collection_allowed
    from app.strategies.five_min import brief
    from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS
    from app.strategies.five_min.runner import scan_once, session_now_ok

    now = datetime.now(_SH_TZ)
    if not is_hourly_collection_allowed(now):
        logger.info(f"[scheduler] 5m S2 sim scan {now:%m-%d %H:%M} 非交易时段，跳过")
        return
    # CL-20261202-06：白盘时段门必须在 scan_once 的逐品种 freshness 门**之前**。
    # S2_PRESET session=(9,15) 是白盘口径（唯一实盘单 12-01 09:25 可证）；夜盘
    # 本就不出信号，但 CL-20261201-04 让 STALE 生效后，scan_once 内的
    # require_fresh_safe 会先拿墙钟 now 把无夜盘品种（AP/JD/PK 停 15:00）判
    # STALE 并 fail-loud，走不到 runner 内的白盘门 → 夜盘每 5 分钟一次 failed。
    # 时段外直接跳过，既不误报也不弱化白盘内的停更检测（CL-20261201-04 保留）。
    if not session_now_ok(now, S2_PRESET):
        logger.debug(f"[scheduler] 5m S2 sim scan {now:%m-%d %H:%M} 非白盘时段，跳过")
        return

    # CL-20261215-10：只在会话 5m 闭合桶时点评估，并先等本轮合成水位就绪。
    # 原实现与 minute_and_bars 同在 */5 整点同秒触发：扫描读到的是上一桶/在途桶，
    # 被新鲜度门整池阻断（实测日 2231 条阻断、14 次整池空扫）。
    from app.data.bar5m_gate import floor_5m, wait_closed_bucket_ready
    from app.ingest.trading_window import is_bucket_close_boundary

    if not is_bucket_close_boundary(now):
        logger.debug(f"[scheduler] 5m S2 sim scan {now:%m-%d %H:%M} 非 5m 闭合桶时点，跳过")
        return
    target_bucket = floor_5m(now)
    wait_state, covered = wait_closed_bucket_ready(
        target_bucket, timeout_sec=75.0, session_close_skip=True)
    if wait_state == "round_done":
        logger.info(
            f"[scheduler] 5m S2 sim scan {target_bucket:%m-%d %H:%M} 本轮无新闭合桶"
            f"（水位 {covered}，数据源缺分钟）→ 跳过本轮")
        return
    if wait_state == "session_close_boundary":
        logger.info(
            f"[scheduler] 5m S2 sim scan {target_bucket:%m-%d %H:%M} 会话收盘边界"
            f"（水位 {covered}）→ 跳过本轮（CL-20261225-15）")
        return
    if wait_state != "ready":
        raise RuntimeError(
            f"[fail-loud] 5m S2 sim scan 等待闭合桶 {target_bucket:%m-%d %H:%M} 水位就绪超时"
            f"（covered={covered}）")

    n_ready = n_ordered = n_blocked = 0
    # CL-20261129-16 · 接近预警：scan_once 顺带产出条件态（复用已算指标，不额外取数）
    watch: list[dict] = []
    try:
        with session_scope() as s:
            intents = scan_once(s, S2_SYMBOLS, cfg=S2_PRESET, pool_id="5m-s2-sim",
                                watch_out=watch)
        for it in intents:
            if it.get("status") != "READY":
                n_blocked += 1
                continue
            n_ready += 1
            sym = it["symbol_continuous"]
            side = int(it["signal"]["side"])
            order, res, filled_lots, fill_px = _submit_five_min_sim_order(
                it, pool_id="5m-s2-sim", signal_prefix="5M-S2:", s2_caliber=True)
            if order.blocking_reasons or not order.real_symbol:
                n_blocked += 1
                logger.warning(f"[scheduler] 5m S2 sim {sym} 反解阻断：{order.blocking_reasons[:2]}")
                continue
            state = res.get("state")
            if state in ("ACK", "DUPLICATE_BLOCKED", "DRY_RUN"):
                n_ordered += 1
            else:
                n_blocked += 1
            logger.info(f"[scheduler] 5m S2 sim order {sym}→{order.real_symbol} "
                        f"req_lots={it['lots']} filled_lots={filled_lots} fill_px={fill_px} "
                        f"state={state} id={res.get('order_id')}")
            # CL-20261129-16 · 开仓回执（推送是旁路：失败只记日志，不影响已下发的单）
            if filled_lots > 0 and fill_px is not None and _push_on():
                try:
                    brief.push_entry(
                        it,
                        {"real_symbol": order.real_symbol,
                         "price": fill_px, "lots": filled_lots},
                        now=now)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[scheduler] 5m S2 开仓推送失败 {sym}: {e}")
            # 写离场计划：实际成交后才建；EVX tp_px=NULL 由 migration 099 放行。
            if filled_lots > 0 and fill_px is not None:
                try:
                    from app.strategies.five_min.exit_executor import (
                        build_exit_plan, persist_plan,
                    )
                    ep = it.get("exit_plan") or {}
                    ex_mode = str(ep.get("exit_mode", "fixed"))
                    r_unit = float(ep["r_unit"])
                    init_stop = float(fill_px) - side * r_unit
                    if ex_mode == "evx":
                        plan = build_exit_plan(
                            signal_id=f"5M-S2:{sym}:{it['signal']['dt']}",
                            open_order_id=res.get("order_id"),
                            symbol_continuous=sym, real_symbol=order.real_symbol,
                            exchange=order.exchange or "",
                            direction="LONG" if side > 0 else "SHORT",
                            lots=filled_lots,
                            entry_px=float(fill_px),
                            init_stop=init_stop, r_unit=r_unit,
                            pool_id="5m-s2-sim", exit_mode="evx",
                            trail_atr=float(ep["trail_atr"]), be_atr=float(ep["be_atr"]),
                            atr=float(ep["atr"]),
                            max_bars=int(ep["max_bars"]) if ep.get("max_bars") is not None else None,
                            # 研究 next_open 的成交桶是信号后的首根；TIME 从该桶之后开始计数。
                            entry_bar_ts=floor_5m(now) + timedelta(minutes=5),
                        )
                    else:
                        plan = build_exit_plan(
                            signal_id=f"5M-S2:{sym}:{it['signal']['dt']}",
                            open_order_id=res.get("order_id"),
                            symbol_continuous=sym, real_symbol=order.real_symbol,
                            exchange=order.exchange or "",
                            direction="LONG" if side > 0 else "SHORT",
                            lots=filled_lots,
                            entry_px=float(fill_px),
                            init_stop=init_stop, r_unit=r_unit,
                            tp_r=float(ep.get("tp2_r") or 1.5),
                            pool_id="5m-s2-sim",
                        )
                    with session_scope() as sp:
                        pid = persist_plan(sp, plan)
                    logger.info(f"[scheduler] 5m S2 exit plan sym={sym} "
                                f"plan_id={pid} mode={ex_mode} tp_px={plan.get('tp_px')} "
                                f"lots={filled_lots} entry_px={fill_px}")
                except Exception as e:  # noqa: BLE001 —— 建计划失败必须 fail-loud
                    logger.exception(f"[scheduler] 5m S2 exit plan write failed {sym}: {e}")
                    raise
        # CL-20261129-16 · 盘中接近预警（距触发线 ≤0.5ATR；同品种每日至多 1 条）。
        # 独立开关 five_min_s2_near_enabled，默认开但受日上限约束（防刷屏）。
        if watch and _push_on() and _switch_on(
                "five_min_s2_near_enabled", "QH_FIVE_MIN_S2_NEAR", default=False):
            try:
                with session_scope() as sn:
                    res_near = brief.push_near(sn, watch, now=now,
                                               pool_id="5m-s2-sim")
                if res_near.get("sent"):
                    logger.info(f"[scheduler] 5m S2 接近预警已推 "
                                f"{res_near.get('n')} 个（{res_near.get('via')}）")
                else:
                    logger.debug(f"[scheduler] 5m S2 接近预警未推: {res_near.get('skip')}")
            except Exception as e:  # noqa: BLE001 —— 推送永不影响交易
                logger.warning(f"[scheduler] 5m S2 接近预警失败: {e}")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] 5m S2 sim scan failed: {e}")
        raise
    logger.info(f"[scheduler] 5m S2 sim scan done ready={n_ready} ordered={n_ordered} blocked={n_blocked}")

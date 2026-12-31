"""5m 离场扫描与 S2 定时简报/收盘小结推送 handler。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import time
from datetime import datetime
from app.core.db import session_scope
from app.core.logging import logger
from app.jobs.notify_format import (
    is_trading_day,
)
from app.jobs.runtime import (
    _SH_TZ,
    _push_on,
    _switch_on,
)


def _skip_result(reason: str) -> dict:
    """离场扫描统一跳过返回（CL-20261231-03）。

    task_registry 把作业返回值 ``repr(retval)`` 写进 ``ops.scheduled_task_run.message``；
    裸 ``return`` 会写成字符串 ``'None'``，守卫无法区分「交易时段预期跳过」与
    「作业静默异常早退」。所有跳过路径统一返回带 exit_plan_failed:0 与 skipped 原因的 dict。
    """
    return {"exit_plan_failed": 0, "exit_plan_ok": 0, "exit_plan_eval": 0,
            "exit_plan_failed_detail": [], "skipped": reason}


def _five_min_exit_job() -> dict:
    """5m 模拟盘离场扫描：完整桶门 + TIME + 成交回执驱动关计划。"""
    if not _switch_on("five_min_exit_sim_enabled", "QH_FIVE_MIN_EXIT_SCAN", default=False):
        logger.debug("[scheduler] five_min_exit_sim_enabled=off → 跳过 5m 离场扫描")
        return _skip_result("switch_off")
    import os

    if str(os.getenv("EXECUTION_BROKER", "sim")).lower() != "sim":
        logger.exception("[scheduler] EXECUTION_BROKER 非 sim → 拒绝 5m 离场扫描")
        raise RuntimeError("[fail-loud] 5m 离场扫描 broker 非 sim")

    from datetime import date
    from app.api.routers.execution import SubmitOrderReq, submit_sim_order
    from app.data import barstore
    from app.data.bar5m_gate import (
        _norm_ts, complete_bucket, floor_5m, load_bar5m_max, load_minute_max,
        require_fresh_safe, wait_closed_bucket_ready,
    )
    from app.data.contract_price import candidate_contract_buckets, load_contract_5m_close
    from app.data.cost import fee_yuan_per_lot
    from app.ingest.trading_window import is_bucket_close_boundary, is_hourly_collection_allowed
    from app.strategies.five_min import exit_executor
    from app.strategies.five_min.indicators import beijing_naive

    now = datetime.now(_SH_TZ)
    if not is_hourly_collection_allowed(now):
        logger.info(f"[scheduler] 5m exit scan {now:%m-%d %H:%M} 非交易时段，跳过")
        return _skip_result("non_trading_session")

    # CL-20261215-10：只在会话 5m 闭合桶时点评估 + 等本轮合成水位就绪（同 S2 扫描）。
    if not is_bucket_close_boundary(now):
        logger.debug(f"[scheduler] 5m exit scan {now:%m-%d %H:%M} 非 5m 闭合桶时点，跳过")
        return _skip_result("not_bucket_close_boundary")
    target_bucket = floor_5m(now)
    wait_state, covered = wait_closed_bucket_ready(
        target_bucket, timeout_sec=75.0, session_close_skip=True)
    if wait_state == "round_done":
        logger.info(
            f"[scheduler] 5m exit scan {target_bucket:%m-%d %H:%M} 本轮无新闭合桶"
            f"（水位 {covered}，数据源缺分钟）→ 跳过本轮")
        return _skip_result("round_done")
    if wait_state == "session_close_boundary":
        logger.info(
            f"[scheduler] 5m exit scan {target_bucket:%m-%d %H:%M} 会话收盘边界"
            f"（水位 {covered}）→ 跳过本轮（CL-20261225-15）")
        return _skip_result("session_close_boundary")
    if wait_state != "ready":
        raise RuntimeError(
            f"[fail-loud] 5m exit scan 等待闭合桶 {target_bucket:%m-%d %H:%M} 水位就绪超时"
            f"（covered={covered}）")

    n_eval = n_exit = 0
    # ★ 2026-12-15（CL-20261215-09）：单计划失败原来只留 ERROR 日志后
    # 「跳过并继续下一计划」，ops_monitor / 守卫都没有这一项 → 持仓离场保护
    # 可静默缺失（2026-12-14 夜盘 SH888 连续 4 次失败）。这里把失败计数
    # 随作业返回值落到运行流水（task_registry 把 retval 写进 message），
    # 让「离场失败」变成守卫能看见的事实。
    failed_plans: list[str] = []
    try:
        with session_scope() as s:
            plans = exit_executor.open_plans(s)
        for plan in plans:
            sym = plan["symbol_continuous"]
            try:
                kind = str(plan.get("close_kind") or "TRAIL")
                order_id = plan.get("close_order_id")

                # 已受理但未确认成交：只推进订单状态，不重复下单。
                if plan["status"] == "EXIT_PENDING" and order_id:
                    with session_scope() as s:
                        result = exit_executor.apply_close_order_state(
                            s, plan, order_id=int(order_id), kind=kind)
                        if result["state"] != plan.get("last_exit_state"):
                            exit_executor.record_action(
                                s, plan["id"], kind, int(plan.get("lots_open") or plan["lots"]),
                                float(plan.get("exit_avg_px") or plan["entry_px"]),
                                int(order_id), result["state"], note="poll close order")
                    if result["state"] == "CLOSED":
                        n_exit += 1
                        if _push_on():
                            try:
                                from app.strategies.five_min import brief
                                brief.push_exit(plan, kind, float(plan.get("exit_avg_px") or plan["entry_px"]), now=now)
                            except Exception as e:  # noqa: BLE001
                                logger.warning(f"[scheduler] 5m 离场推送失败 {sym}: {e}")
                    continue

                # 离场与入场共用逐品种新鲜度 + 桶内分钟集合门；旧桶/缺根绝不下 CLOSE。
                with session_scope() as s:
                    mm = load_minute_max(s, [sym])
                    bm = load_bar5m_max(s, [sym])
                    fresh, _gate_rows = require_fresh_safe(
                        [sym], mm, bm, now=now, max_age_min=90, session=s)
                if sym not in fresh:
                    logger.warning(f"[scheduler] 5m exit data gate blocked {sym}")
                    continue
                closed = complete_bucket(mm.get(sym))
                bars = barstore.load(sym, freq="5m", caliber="continuous", limit=400)
                # CL-20261213-01: barstore.load 返回列名为 ts，runner.py/brief.py 均显式
                # rename(ts->dt)；本离场作业 a640f4f 引入时遗漏，导致 "dt" not in bars
                # 恒真 → 每个 plan 静默 skip → 作业 success 但零评估（19 plan 全 bars_held=0）。
                if not bars.empty and "ts" in bars and "dt" not in bars:
                    bars = bars.rename(columns={"ts": "dt"})
                # CL-20261214-09: barstore ts 是 aware UTC（indicators.py 头注释实证：
                # DB 21:30+08 → barstore 13:30Z），不归一就与 load_bar5m_max 的 +08
                # 墙钟桶标签比较恒差 8h → 「loaded bar != expected」永久 skip →
                # 止损/吊灯/保本/TIME 全部失灵。实证 12-14 plan_id=87（SH888 空
                # @1478，初损 1484.46）：自建仓起 evaluated=0，夜盘 21:20/21:25
                # 收盘 1486/1489 连续越过初损未触发 HARD_STOP。与入场链同源归一。
                if not bars.empty:
                    bars["dt"] = beijing_naive(bars["dt"])
                    # CL-20261215-10：截掉在途桶（bar_5m 最新桶可能领先闭合桶一格），
                    # 只按期望闭合桶评估；原实现拿在途桶与 bm 比恒不等而 skip。
                    if closed is not None:
                        bars = bars.loc[bars["dt"] <= closed].reset_index(drop=True)
                if bars.empty or "close" not in bars or "dt" not in bars:
                    logger.warning(f"[scheduler] 5m exit no price for {sym}, skip")
                    continue
                latest_dt = bars["dt"].iloc[-1]
                if closed is None or floor_5m(_norm_ts(latest_dt, closed)) != closed:
                    logger.warning(
                        f"[scheduler] 5m exit loaded bar != closed bucket for {sym} "
                        f"(bar={latest_dt}, closed={closed}), skip")
                    continue
                last_price = float(bars["close"].iloc[-1])
                entry_ts = plan.get("entry_bar_ts")
                if entry_ts is None:
                    # 兼容历史 fixed 计划；S2 新计划必须显式持久化 entry_bar_ts。
                    entry_ts = floor_5m(plan["created_at"])
                held = int((bars["dt"] > _norm_ts(entry_ts, latest_dt)).sum())
                with session_scope() as s:
                    exit_executor.persist_eval(s, plan["id"], bars_held=held, bar_ts=latest_dt)
                plan = {**plan, "bars_held": held}

                ex_mode = str(plan.get("exit_mode", "fixed") or "fixed")
                if ex_mode == "evx":
                    fields = exit_executor.update_evx_stop(plan, last_price=last_price)
                    changed = (
                        abs(float(fields["cur_stop"]) - float(plan.get("cur_stop") or 0)) > 1e-9
                        or abs(float(fields["peak_px"]) - float(plan.get("peak_px") or 0)) > 1e-9
                        or bool(fields["be_done"]) != bool(plan.get("be_done"))
                    )
                    if changed:
                        with session_scope() as su:
                            exit_executor.persist_evx_stop(su, plan["id"], fields)
                    plan = {**plan, **fields}
                kind = exit_executor.decide(plan, last_price=last_price, now=now, bars_held=held)
                n_eval += 1
                if kind is None:
                    continue
                close_kind = {"HARD_STOP": "HARD_STOP", "TP": "TP", "TRAIL": "TRAIL", "TIME": "TIME"}.get(kind, kind)

                # 策略触发用连续价；真实合约订单价格只取 contract 层完整 5m 桶。
                # CL-20261214-09: 实测合约层分钟落库滞后 ≈2-7 分钟（21:47 时
                # l0_raw.minute_bar layer=contract 才到 21:47:00），而 bar_5m 最新桶
                # 收盘即触发评估 → 最新桶的合约数据在扫描时刻必然不完整（0-2/5），
                # 单点取价=结构性死锁，该作业上线以来从未成功平仓。改为自最新桶
                # 回看至多 2 桶（10 分钟）取最近一个完整合约桶收盘作参考价；
                # 三桶皆缺仍 fail-loud 拒绝盲价平仓（完整性门不放松）。
                order_price = None
                # CL-20261231-01：回看按真实交易桶枚举，遇休市桶即止，绝不跨午休/小节
                # 取 2 小时前的陈旧价发平仓单；旧自然回退把 13:30/13:25/.../13:10
                # 午休空桶误计为「不完整」，在 13:35 午后首桶耗尽 6 个名额（12-17 V2705
                # 同形状复现）。仍只取**完整 5/5** 桶，不放松完整性门。
                buckets = candidate_contract_buckets(latest_dt, max_buckets=6)
                # 会话首桶（同会话仅 1 个候选桶，如 13:35）合约层热抓取与连续层合成
                # 并行且滞后，等待预算对齐 wait_closed_bucket_ready(75s)；常规桶保持
                # 15s 短等 + 同会话 6 桶回看，零行为回归。
                wait_sec = 75.0 if len(buckets) == 1 else 15.0
                _deadline = time.monotonic() + wait_sec
                while buckets:
                    try:
                        with session_scope() as s:
                            order_price = load_contract_5m_close(
                                s, plan["real_symbol"], bar_ts=buckets[0])
                        break
                    except ValueError:
                        if time.monotonic() >= _deadline:
                            break
                        time.sleep(0.5)
                for back, bts in enumerate(buckets[1:], start=1):
                    if order_price is not None:
                        break
                    try:
                        with session_scope() as s:
                            order_price = load_contract_5m_close(
                                s, plan["real_symbol"], bar_ts=bts)
                        logger.warning(
                            f"[scheduler] 5m exit {sym} 最新合约桶不完整，"
                            f"同会话回看 {back} 桶({bts:%H:%M})取完整桶参考价 {order_price:g}")
                        break
                    except ValueError:
                        continue
                if order_price is None:
                    raise RuntimeError(
                        f"[fail-loud] {plan['real_symbol']} 同会话 {len(buckets)} 个合约 5m 桶均不完整"
                        f"（最新桶 {buckets[0] if buckets else latest_dt}，拒绝盲价平仓）")
                spec = barstore.variety_spec(plan["real_symbol"])
                tick = float(spec["tick_size"])
                entry_date = entry_ts.date() if hasattr(entry_ts, "date") else date.today()
                if plan["exchange"] == "CZCE":
                    close_action = "CLOSE"
                else:
                    close_action = "CLOSE_TODAY" if entry_date == now.date() else "CLOSE_YEST"
                # CL-20261214-09: 费率引擎 fee_per_lot 只认 OPEN/CLOSE_YEST/
                # CLOSE_TODAY（cost.py:263 白名单）；CZCE 的 CLOSE（无平今指令，
                # position_manager.py:80 收敛语义）费率按 CLOSE_YEST 档计，
                # 订单动作本身保持 CLOSE 不变。
                fee_action = "CLOSE_YEST" if close_action == "CLOSE" else close_action
                close_fee = float(fee_yuan_per_lot(
                    sym, fee_action, order_price,
                    contract=plan["real_symbol"], on_date=now.date()))

                direction = "SELL" if plan["direction"] == "LONG" else "BUY"
                exit_prefix = "5M-S2-EXIT:" if plan.get("pool_id") == "5m-s2-sim" else "5M:EXIT:"
                attempt = int(plan.get("exit_attempts") or 0) + 1
                suffix = f"#a{attempt}" if attempt > 1 else ""
                exit_signal_id = f"{exit_prefix}{sym}:{plan['signal_id']}{suffix}"
                # lots_open 已是“原入场手数 - 累计已平手数”的剩余敞口，禁止再次扣减。
                lots_open = int(plan.get("lots_open") or plan["lots"])
                req = SubmitOrderReq(
                    real_symbol=plan["real_symbol"], exchange=plan["exchange"],
                    action=close_action, direction=direction, price=order_price,
                    price_type="MARKET", price_space="raw", lots=lots_open,
                    sim_slip_ticks=1.0, sim_tick_size=tick, sim_fee_per_side=close_fee,
                    symbol_continuous=sym, signal_id=exit_signal_id,
                    pool_id=plan.get("pool_id"), channel="SIM",
                )
                res = submit_sim_order(req)
                state = str(res.get("state"))
                order_id = res.get("order_id")
                plan = {**plan, "exit_attempts": attempt}
                result = {"state": state, "filled_lots": 0, "remaining_lots": lots_open}
                with session_scope() as s:
                    exit_executor.record_action(
                        s, plan["id"], close_kind, lots_open, order_price, order_id, state,
                        note=f"contract_px={order_price:g} signal={plan['signal_id']} mode={ex_mode} attempt={attempt}")
                    if order_id:
                        result = exit_executor.apply_close_order_state(
                            s, plan, order_id=int(order_id), kind=close_kind)
                if result["state"] == "CLOSED":
                    n_exit += 1
                logger.info(f"[scheduler] 5m exit {sym} kind={kind} state={state} "
                            f"order_id={order_id} contract_px={order_price:g} result={result['state']}")
                if result["state"] == "CLOSED" and _push_on():
                    try:
                        from app.strategies.five_min import brief
                        brief.push_exit(plan, close_kind, float(result.get("avg_px") or order_price), now=now)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"[scheduler] 5m 离场推送失败 {sym}: {e}")
            except Exception as e:  # noqa: BLE001 —— 单计划失败不得饿死整池离场
                logger.exception(f"[scheduler] 5m exit plan={plan.get('id')} {sym} 失败，跳过并继续下一计划：{e}")
                failed_plans.append(f"{sym}#{plan.get('id')}:{str(e)[:80]}")
                continue
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] 5m exit scan failed: {e}")
        raise
    logger.info(f"[scheduler] 5m exit scan done evaluated={n_eval} exited={n_exit} "
                f"failed={len(failed_plans)}")
    # 返回值会被 task_registry 写进 ops.scheduled_task_run.message（repr(retval)），
    # 守卫 OPS-EXIT-SCAN-FAIL 据此判定"离场失败是否发生过"。
    return {
        "exit_plan_failed": len(failed_plans),
        "exit_plan_ok": n_exit,
        "exit_plan_eval": n_eval,
        "exit_plan_failed_detail": failed_plans[:5],
    }


def _five_min_s2_brief_job() -> None:
    """08:45 盘前清单（CL-20261129-16，推送时点表第 1 段）。

    为什么是 08:45 而不是 08:30 或 09:00：日盘 09:00 开盘，08:45 留 15 分钟给用户
    看清单；再早则昨夜 02:30 才收的贵金属 barrel 可能还没合成完，再晚则来不及准备。

    **刻意不给固定点位**：EMA21 日内漂移实测中位 3.20 ATR / 0.69% 价格
    （58,860 个品种日样本），盘前写死的价位到十点就失效。清单给的是
    「触发线 = 当时的 EMA21」+ 条件句（5m 收盘上穿且 hist/ATR>0.10 才成立）。

    门控：总开关 five_min_s2_push_enabled + 工作日 + 官方交易日历
    （``is_trading_day`` 带播种边界保护，不会把节后首日误判休市）。
    去重：``ops.notify_dedup`` 按日期，跨调度器重启有效。
    """
    if not _push_on():
        logger.debug("[scheduler] five_min_s2_push_enabled=off → 跳过盘前清单")
        return
    now = datetime.now(_SH_TZ)
    if now.weekday() >= 5:
        logger.debug("[scheduler] 周末 → 跳过盘前清单")
        return
    if not is_trading_day(now):
        logger.info(f"[scheduler] {now:%Y-%m-%d} 非交易日 → 跳过盘前清单")
        return
    from app.strategies.five_min import brief
    from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS

    try:
        with session_scope() as s:
            res = brief.push_premarket(s, S2_SYMBOLS, S2_PRESET, now=now)
    except Exception as e:  # noqa: BLE001 —— 取数/渲染失败要让流水记 failed
        logger.exception(f"[scheduler] 5m S2 盘前清单失败: {e}")
        raise
    logger.info(f"[scheduler] 5m S2 盘前清单 sent={res.get('sent')} "
                f"via={res.get('via')} n={res.get('n')} "
                f"candidates={res.get('candidates')} skip={res.get('skip')}")
    # 既没送达也没落 spool = 彻底丢失，抛出让 OPS-JOB-FAILURE-LOUD 抓到
    if res.get("sent") is False and not res.get("skip") and res.get("via") == "none":
        raise RuntimeError("[fail-loud] 5m S2 盘前清单未送达且未落 spool")


def _five_min_s2_eod_job() -> None:
    """14:45 收盘前小结（CL-20261129-16，推送时点表第 4 段）。

    为什么是 14:45：最后一根可入场 bar 是 14:50（15:00 那根按 CL-20261129-09
    已被时段门排除），14:45 推「在场/浮动/今日成交/未成交挂单」正好在收盘前
    给用户一次确认窗口，又不与 15:00 后的收盘作业抢数据。

    刻意**不做自动撤单**：S2 入场价 = 信号 bar 收盘价（next_open 近似），不存在
    跨 bar 挂单，没有可撤对象；只如实报告未成交单数量，避免用户误以为系统会清理。
    """
    if not _push_on():
        logger.debug("[scheduler] five_min_s2_push_enabled=off → 跳过收盘前小结")
        return
    now = datetime.now(_SH_TZ)
    if now.weekday() >= 5 or not is_trading_day(now):
        logger.info(f"[scheduler] {now:%Y-%m-%d} 非交易日 → 跳过收盘前小结")
        return
    from app.strategies.five_min import brief

    try:
        with session_scope() as s:
            res = brief.push_eod(s, now=now)
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] 5m S2 收盘前小结失败: {e}")
        raise
    logger.info(f"[scheduler] 5m S2 收盘前小结 sent={res.get('sent')} "
                f"via={res.get('via')} n_pos={res.get('n_pos')} "
                f"float={res.get('float_pnl')} skip={res.get('skip')}")
    if res.get("sent") is False and not res.get("skip") and res.get("via") == "none":
        raise RuntimeError("[fail-loud] 5m S2 收盘前小结未送达且未落 spool")

"""V5X 策略扫描、收盘扫描、简报、快照与回补 handler。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import subprocess
from datetime import datetime, timedelta
from sqlalchemy import text
from app.core.db import session_scope
from app.core.logging import logger
from app.core.db import get_engine
from app.jobs.runtime import (
    _SH_TZ,
    _require_subprocess_success,
    _switch_on,
)


def _tradable_scan_pool(specs):
    """按交易白名单收口融合扫描池（CL-20261107-01）。

    背景（2026-11-07 实测）：白名单 38 / cloud.yaml 50 / L1 主连 82 / 融合信号 41
    四套口径并存，其中 12 个非白名单品种仍在产出信号、3 个白名单品种（BR/PF/PK）
    因不在配置里永远扫不到。

    三条安全设计
    ------------
    1. **fail-open**：开关关闭、表缺失、读取异常、白名单为空 → 一律返回原池并告警。
       宁可多扫，也不能因为一张参考表读不到就零信号。
    2. **已持仓豁免**：非白名单品种若当前有持仓（position <> 'FLAT'），继续纳入扫描，
       否则它既不会产出平仓/止损信号，持仓会永久冻结。语义是「不再开新仓，
       但存量持仓管理到平仓为止」。
    3. **可秒回退**：`cfg_feature_switch.tradable_filter_enabled=f` 即恢复全池扫描。

    Returns:
        过滤后的 MainContractSpec 列表（顺序保持不变）。
    """
    if not _switch_on("tradable_filter_enabled", "QH_TRADABLE_FILTER", default=True):
        logger.info("[scheduler] tradable_filter_enabled=off → 扫描池不做白名单收口")
        return specs
    try:
        with get_engine().connect() as conn:
            codes = {r[0] for r in conn.execute(text(
                "SELECT variety_code FROM l3_ref.tradable_variety "
                "WHERE effective_from <= CURRENT_DATE "
                "AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)"))}
            held = {r[0] for r in conn.execute(text(
                "SELECT symbol FROM fusion_position "
                "WHERE coalesce(position, 'FLAT') <> 'FLAT'"))}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[scheduler] 白名单/持仓读取失败 → 本轮不收口（fail-open）: {e}")
        return specs
    if not codes:
        logger.warning("[scheduler] 白名单为空 → 本轮不收口（fail-open，避免零信号）")
        return specs

    def _v(sym: str) -> str:
        return sym[:-3] if sym.endswith("888") else sym

    kept = [x for x in specs if _v(x.symbol) in codes or x.symbol in held]
    dropped = sorted({_v(x.symbol) for x in specs
                      if _v(x.symbol) not in codes and x.symbol not in held})
    if dropped:
        logger.info(
            f"[scheduler] 白名单收口：{len(specs)} → {len(kept)}，"
            f"跳过非白名单且无持仓的 {len(dropped)} 个：{dropped}")
    orphans = sorted({_v(x.symbol) for x in specs
                      if _v(x.symbol) not in codes and x.symbol in held})
    if orphans:
        logger.warning(
            f"[scheduler] 非白名单但仍有持仓，继续管理至平仓（不再开新仓）：{orphans}")
    missing = sorted(codes - {_v(x.symbol) for x in specs})
    if missing:
        logger.warning(f"[scheduler] 白名单品种不在主连配置（永远不产信号）：{missing}")
    return kept


def _v5x_scan_job() -> dict | None:
    """V5X.3 小时级信号扫描（C3-min：**只推送，不建单、不回写持仓**）。

    与 :func:`_fusion_scan_job` 的三点区别（2026-11-08，CL-20261108-08）：
      1. 信号跑在 **BA 后复权空间**，出口处反解回真实可成交价（``price_real``）；
         BA 价可为负（JD888 实测 -462），下游不得直接引用 BA 价下单。
      2. 日频门控用 **t-1 口径**（``gate_lag=1`` + ``regime_mode=strict``）：
         hvol / 簇冲击 / 体制三道门只吃 ≤ T-1 的日线聚合，全天恒定 ——
         这是小时级扫描唯一可复现的口径（当日口径要等收盘才算得出来）。
      3. 只写 ``public.v5x_signal_log``（去重 + 留痕）并推送；**不**碰
         ``execution_order`` 与 ``fusion_position``。持仓回写统一由
         :mod:`app.execution.position_sync` 收口并默认关闭（CL-20261108-26）。

    触发节奏：:data:`app.strategies.v5x.live.SCAN_MINUTES` = 每小时 :05 与 :35。
    **必须是两个时刻，不能只跑 :05**（2026-11-08 实测修正，CL-20261108-28）：
    真实 60m bar 的收盘标签不是整点（日盘 10:00/11:15/14:15/15:00，
    夜盘 22:00/23:00/00:00/01:00/02:00/02:30），只跑 :05 会让 14:15 那根
    在 15:05 已被 15:00 顶掉、在 14:05 又还没收盘 —— 永远不被评估。
    实证：2026-11-06 14:15 的 FU888 平仓信号在 :05-only 下从未产出。

    时段门用 :func:`app.ingest.trading_window.is_hourly_collection_allowed`
    而不是 :func:`is_trading_day`：夜盘跨午夜（周五 21:00→周六 02:30）时，
    按日历日判断会把 00:00-02:30 的 bar 全部误杀。该函数已专门处理这个边界。

    开关 ``cfg_feature_switch.v5x_live_enabled``（migrations/059，2026-11-08 开启），
    关闭时整轮不跑（不采集、不评估、不推送）。
    """
    if not _switch_on("v5x_live_enabled", "QH_V5X_LIVE", default=False):
        logger.debug("[scheduler] v5x_live_enabled=off → 跳过 V5X 扫描")
        return
    now = datetime.now(_SH_TZ)

    from app.ingest.trading_window import is_hourly_collection_allowed
    if not is_hourly_collection_allowed(now):
        logger.info(f"[scheduler] v5x scan {now:%m-%d %H:%M} 非交易时段，跳过")
        return

    # 扫描节奏常量与扫描器同源（不在这里另抄一份，否则两处会漂）
    from app.strategies.v5x.live import RETRY_WINDOW_HOURS, SCAN_MINUTES, run_v5x_scan
    from app.ingest.close_pipeline import BATCH_FALLBACK, RETRY_FINALIZE_LOOKBACK_S

    if now.minute not in SCAN_MINUTES:
        logger.debug(f"[scheduler] v5x scan {now:%H:%M} 非扫描时刻，跳过")
        return

    # ★ 定稿安全阀（CL-20261111-10）：兜底扫描**也**不许用未定稿的 bar 出信号。
    #   兜底这条路是「收盘链没赶上时的补救」，但它同样会落库并被 dedupe_key
    #   **永久固化** ⇒ 若 bar 的分钟窗口还没收全，用它算出的信号可能是错的，
    #   一旦固化就再也改不回来（比漏推更糟）。
    #   实测 11-11 10:00：M888 的信号直到 10:35 才出，且落库价与最终 BA
    #   逐位一致 —— 说明当时若用残缺 bar 算，结果会是**错价**且被钉死。
    # 未知目标标签也必须 fail-closed；None 在 run_v5x_scan 中表示不限定。
    finalized: set[str] = set()
    try:
        from app.ingest.close_pipeline import current_close_label, finalized_symbols
        label = current_close_label(now, max_lag_s=RETRY_FINALIZE_LOOKBACK_S)
        if label is not None:
            with session_scope() as s2:
                finalized = finalized_symbols(s2, label)
    except Exception as exc:  # noqa: BLE001
        # CL-20261206-04：定稿状态未知 = 全部未定稿，不能把异常解释成不限制。
        # 扫描链继续运行以保留监控与补发，但 finalized=空集会压住全部新信号。
        logger.warning(f"[scheduler] v5x scan 定稿判定失败（本轮全部压住）：{exc}")
        finalized = set()

    try:
        with session_scope() as s:
            res = run_v5x_scan(s, now=now, finalized=finalized, batch=BATCH_FALLBACK)
    except Exception as e:  # noqa: BLE001
        # ★ 必须**外抛**，不能吞（CL-20261109-06）。
        #   ops.scheduled_task_run 的 success 判据是 apscheduler 有没有收到异常
        #   （EVENT_JOB_EXECUTED = 没抛 = success）。原实现只 logger.exception
        #   然后返回，等于「失败静默」—— 2026-11-07 的 pgconn.py 误删事故就是
        #   这么让 9 个脚本连续 ImportError 而流水全绿的。
        #   至于注释里原先担心的「影响同一分钟触发的 fusion_scan」：apscheduler
        #   的作业互相隔离，一个 job 抛异常只改它自己的 run 记录；且 V3.4 已停用
        #   （fusion_v34_live_enabled=f），不存在互相拖累。
        logger.exception(f"[scheduler] v5x scan 失败：{e}")
        raise

    logger.info(f"[scheduler] v5x scan 完成：{res}")

    # 有信号但没送达 → 升级为任务失败。否则「推送挂了」和「本轮没信号」
    # 在监控和用户侧完全不可区分（CL-20261109-06）。
    if res.get("n_unsent") and not res.get("pushed"):
        raise RuntimeError(
            f"V5X {res['n_unsent']} 条信号已落库但推送失败（via={res.get('via')}）——"
            f"数据在 v5x_signal_log（notify_ok=false），{RETRY_WINDOW_HOURS:g}h 内下一轮"
            f"会自动补发；持续失败请查 PUSHPLUS_TOKEN / fusion.fallback_webhook / 网络"
        )
    return res


def _v5x_close_scan_job() -> dict | None:
    """V5X 收盘即时扫描（CL-20261109-17）：每根 60m 收盘 **+10s** 跑一条完整链。

    「收盘 → 推送」四步（:mod:`app.ingest.close_pipeline`）：补 L0 分钟 →
    合成 L1 → 刷 BA(60m) → 扫描推送。**顺序不能换**：任一步缺，扫描读到的
    就不是这根刚收盘的 K 线（BA 一天只重建 3 次，实测 15:00 那根要到 15:55）。

    触发时刻由 ``live.CLOSE_HM`` + ``live.SCAN_SECOND`` 决定（日盘 10:00/11:15/
    14:15/15:00，夜盘 22:00/23:00/00:00/01:00/02:00/02:30），与 :05/:35 的
    兜底扫描并存：本作业负责「准时」，兜底负责「不漏」。

    实测送达时刻约在收盘后 40~60 秒（采集并发 6 路 ≈8s、L1 ≈9s、BA ≈10~30s、
    扫描 ≈13s）。**10 秒只是触发时刻，不是送达时刻** —— 数据源本身有秒级延迟，
    53 个品种要逐个拉，这一点写死在台账里，不粉饰。
    """
    if not _switch_on("v5x_live_enabled", "QH_V5X_LIVE", default=False):
        logger.debug("[scheduler] v5x_live_enabled=off → 跳过收盘即时扫描")
        return
    now = datetime.now(_SH_TZ)

    from app.ingest.close_pipeline import current_close_label, run_close_chain

    label = current_close_label(now)
    if label is None:
        # misfire 补跑、手动触发、或 cron 抖动晚了 >MAX_LAG_S：这根早已被后续 bar
        # 顶掉，重跑只会对错位的 bar 出信号 → 放弃，交给兜底扫描。
        logger.info(f"[scheduler] v5x close scan {now:%H:%M:%S} 不在收盘窗口内，跳过")
        return

    from app.ingest.trading_window import is_hourly_collection_allowed
    if not is_hourly_collection_allowed(now):
        logger.info(f"[scheduler] v5x close scan {label:%m-%d %H:%M} 非交易时段，跳过")
        return

    try:
        res = run_close_chain(label)
    except Exception as e:  # noqa: BLE001
        # 与 _v5x_scan_job 同一条纪律：必须外抛，否则「链跑挂了」会被记成 success。
        logger.exception(f"[scheduler] v5x close scan 失败：{e}")
        raise

    scan = res.get("scan") or {}
    if scan.get("n_unsent") and not scan.get("pushed"):
        raise RuntimeError(
            f"V5X 收盘链 {label:%H:%M} 有 {scan['n_unsent']} 条信号已落库但推送失败"
            f"（via={scan.get('via')}）——数据在 v5x_signal_log(notify_ok=false)，"
            f"2h 内下一轮会自动补发"
        )

    # ★ CL-20261110-21：无信号的收盘根补一条「状态确认」简报。
    #   没有它，用户整晚看不到任何推送，无法区分「策略正常」与「链路挂了」。
    #   去重按收盘标签持久化、非交易时段静默、有信号时不重复推，
    #   全部收敛在 brief.py，这里只负责接线。
    if not scan.get("n_unsent"):
        from app.strategies.v5x.brief import push_close_brief
        with session_scope() as s2:
            res["brief"] = push_close_brief(s2, label, res)
    return res


def _v5x_hourly_brief_job() -> dict | None:
    """V5X 每小时状态简报（CL-20261111-01）：每交易小时 top-of-hour 推一条状态确认。

    独立于信号与收盘简报，保证**每个交易小时**用户都能收到「系统活着」的回执，
    不再因「白天标签被信号占用」而整段静默（这是 P1 收盘简报与「每小时简报」
    预期不符的根因）。触发由 apscheduler 每小时 :00 驱动，交易时段门控交给
    ``is_hourly_collection_allowed``（非交易时段直接跳过）；与收盘简报按小时去重，
    同小时不双推。全部收敛在 brief.py，这里只负责接线。
    """
    if not _switch_on("v5x_live_enabled", "QH_V5X_LIVE", default=False):
        logger.debug("[scheduler] v5x_live_enabled=off → 跳过每小时简报")
        return
    now = datetime.now(_SH_TZ)
    from app.ingest.trading_window import is_hourly_collection_allowed
    if not is_hourly_collection_allowed(now):
        # CL-20261207-02：交易时段 state 已抑制，非交易时段的 03/08/16/20
        # 四个窗口补一条状态汇总——否则用户整段看不到系统存活回执。
        from app.ingest.trading_window import is_collection_window
        if now.hour in (3, 8, 16, 20) and not is_collection_window(now):
            label = now.replace(minute=0, second=0, microsecond=0)
            from app.strategies.v5x.brief import push_state_digest
            try:
                with session_scope() as s:
                    return push_state_digest(
                        s, label, {"symbols": 38, "attempts": "状态汇总"})
            except Exception as e:  # noqa: BLE001 —— 同简报纪律：失败必须外抛
                logger.exception(f"[scheduler] v5x 状态汇总失败：{e}")
                raise
        return
    # top-of-hour 标签（与收盘简报的分钟级标签区分，去重键用整点）
    label = now.replace(minute=0, second=0, microsecond=0)
    summary = {
        "scan": {"n_new": 0, "n_unsent": 0},
        "coverage": (0, 0),
        "symbols": 38,
        "attempts": "周期",
    }
    from app.strategies.v5x.brief import push_periodic_brief
    try:
        with session_scope() as s:
            return push_periodic_brief(s, label, summary)
    except Exception as e:  # noqa: BLE001 —— 必须外抛，否则「简报没送达」会被记成 success
        logger.exception(f"[scheduler] v5x hourly brief 失败：{e}")
        raise


def _v5x_snapshot_job() -> dict | None:
    """V5X 理论持仓快照（只读 + 推送）— CL-20261109-08。

    为什么需要它：V5X 是**无状态回放**扫描器，只推「当根 bar 发生了什么事件」，
    从不回答「按规则现在应该持有什么」。2026-11-09 首次实盘前实测：
    按 11-07 末根重放，理论上持有 5 个多头（A888/P888/SF888/SS888/Y888），
    而用户手上一个都没有 —— 于是之后推这 5 个的 ``CLOSE`` 时用户无仓可平，
    统计与实盘从此永久错位，且没有任何地方会提醒。

    三条约束：
      1. **只读**：不写 ``execution_order`` / ``execution_position`` /
         ``fusion_position`` / ``v5x_signal_log``；
      2. 复用 :func:`app.strategies.v5x.live._replay_orders` 的唯一重放路径，
         不另写循环（两套重放必然分叉）；
      3. 推送失败**外抛** —— 与 ``_v5x_scan_job`` 同一条纪律（CL-20261109-06）：
         ``ops.scheduled_task_run`` 的 success 判据是「作业有没有抛异常」。
    """
    if not _switch_on("v5x_live_enabled", "QH_V5X_LIVE", default=False):
        logger.debug("[scheduler] v5x_live_enabled=off → 跳过持仓快照")
        return
    # 只交易日跑：cron 的 mon-fri 挡不住国庆/春节，长假期间推一份过期清单
    # 比不推更糟（用户会以为那 5 个仓还该持有）。
    from app.data.trade_calendar import is_futures_trading_day
    today = datetime.now(_SH_TZ).date()
    if not is_futures_trading_day(today):
        logger.info(f"[scheduler] v5x 持仓快照 {today} 非交易日，跳过")
        return
    from app.strategies.v5x.snapshot import push_snapshot

    try:
        res = push_snapshot()
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] v5x 持仓快照失败：{e}")
        raise
    logger.info(f"[scheduler] v5x 持仓快照完成：{res}")
    return res


def _v5x_backfill_job() -> None:
    """V5X 漏扫 bar 每日补扫（CL-20261211-04）—— 只落库不推送。

    为什么需要独立作业（而不是改 scan_once）：
      ``scan_once`` 每轮只处理末根已收盘 bar，作业 failed/aborted 时那根信号
      **永久丢失**（12-07 实证 13 failed + 2 aborted，漏 65 条）。补扫用同一
      引擎 ``scan_range`` 重放近 N 日，与去重键对账后只补缺失（source=replay，
      ``notify_ok=NULL``）。幂等，重复跑不会重复记账。

    为什么是「只落库不推送」：回放的是历史 bar，价格已过时，补推会误导下单。
    用户要的是总账完整与可审计，不是把过期信号再推一遍。

    执行纪律（skill 坑 #9）：子进程非 0 退出**必须外抛**，不能只 logger.warning
    —— 否则补扫脚本挂了也会被 ops.scheduled_task_run 记成 success。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "v5x_signal_backfill.py"
    if not script.exists():
        raise RuntimeError(f"[scheduler] 补扫脚本缺失: {script}")
    # 近 7 日窗口足够覆盖一次作业故障；历史一次性缺口已在 CL-20261211-03 补齐。
    # 全量回放起点（PNL_SINCE）仍可由人工显式跑脚本做全量对账。
    cmd = [_sys.executable, str(script), "--start",
           (datetime.now(_SH_TZ) - timedelta(days=7)).strftime("%Y-%m-%d")]
    logger.info("[scheduler] v5x_backfill start")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        logger.info(f"[scheduler] v5x_backfill exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-500:]}")
        _require_subprocess_success(proc, "v5x_backfill")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] v5x_backfill timeout>900s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] v5x_backfill failed: {e}")
        raise

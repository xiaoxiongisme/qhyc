"""分钟/小时采集管线、日线刷新、仓单、排名与 L0 EOD 对账 handler。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from sqlalchemy import text
from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import logger
from app.ingest.orchestrator import IngestOrchestrator
from app.repositories.task_repo import TaskRepository
from app.jobs.runtime import (
    _SH_TZ,
    _require_subprocess_success,
)


def _predict_job(session, symbols: list[str], label: str) -> int:
    """⑦ 数据更新入库后立即触发预测（轻模型在线更新）"""
    from app.engine.service import predict_symbols

    repo = TaskRepository(session)
    run = repo.start("predict", label=label, payload={"symbols": symbols})
    try:
        out = predict_symbols(session, symbols=symbols)
        ok = sum(1 for r in out if "error" not in r)
        # 2026-10-23：原实现只要不抛异常就记 success，"0/50 symbols"（实际全灭）也会
        # 写成 success，心跳巡检因此永远发现不了批量失败。按成功率分档。
        if not out:
            status = "failed"
        elif ok == len(out):
            status = "success"
        elif ok == 0:
            status = "failed"
        else:
            status = "partial"
        repo.finish(run, status, f"{ok}/{len(out)} symbols")
        logger.info(f"[scheduler] predict done label={label} {ok}/{len(out)} status={status}")
        return ok
    except Exception as e:
        repo.finish(run, "failed", str(e))
        logger.exception(f"[scheduler] predict failed label={label}: {e}")
        return 0


def _ingest_job(label: str) -> None:
    """单次完整 ingest 任务（akshare 单一源）→ 成功后联动预测（⑦）"""
    logger.info(f"[scheduler] ingest job start label={label}")
    try:
        with session_scope() as s:
            repo = TaskRepository(s)
            run = repo.start("ingest", label=label, payload={"trigger": "scheduler"})
            orch = IngestOrchestrator(s)
            reports = orch.ingest_all()
            failed = [r for r in reports if r.error]
            status = "success" if not failed else "partial"
            repo.finish(
                run,
                status,
                f"{len(reports)} symbols, failed={len(failed)}",
            )
            logger.info(
                f"[scheduler] ingest done label={label} status={status} "
                f"total={len(reports)} failed={len(failed)}"
            )

            # §16 大类指数更新（M2 排期）：分类同步 → 指数合成（增量重算）
            try:
                from app.sectors.builder import build_sector_index, sync_sector_map

                sync_sector_map(s)
                idx_stats = build_sector_index(s)
                logger.info(f"[scheduler] sector index done label={label}: {idx_stats}")
            except Exception as se:
                logger.warning(f"[scheduler] sector index failed label={label}: {se}")

            # M2.1 平滑主连自动延伸（R1）：先延伸再预测，保证预测用最新权威口径
            try:
                from app.ingest.smooth_extender import extend_all

                ext_results = extend_all(s)
                logger.info(f"[scheduler] smooth extend done label={label}: {ext_results}")
            except Exception as ee:
                logger.warning(f"[scheduler] smooth extend failed label={label}: {ee}")

            # ⑦ 预测联动：对本次成功入库的品种触发一次预测
            done_syms = [r.symbol for r in reports if not r.error]
            if done_syms:
                _predict_job(s, done_syms, label=label)
    except Exception as e:
        logger.exception(f"[scheduler] ingest job failed label={label}: {e}")


def _daily_futures_refresh_job() -> None:
    from scripts.daily_futures_refresh import main as _refresh
    _refresh()


def _rank_job() -> None:
    """每日收盘后入库会员持仓排名（龙虎榜）。交易所官方 CSV，单所失败不影响其他所。"""
    logger.info("[scheduler] rank_position start")
    try:
        settings = get_settings()
        cfg = settings.yaml.rank_position
        if not cfg.enabled:
            # ★ 不得静默 skip：采集类作业被关闭会导致数据断供，而下游
            # pipeline readiness 依赖 member_position_rank 新鲜度（曾因此恒 False）。
            logger.warning(
                "[scheduler] rank_position 已被配置关闭（rank_position.enabled=false），"
                "本次跳过采集 —— member_position_rank 将逐渐滞后并拖垮 pipeline readiness；"
                "若非有意停采请检查 config/cloud.yaml 与 app/core/config.py 的默认值")
            return
        from app.ingest import rank_position as RP
        summary = RP.run(exchanges=cfg.exchanges)
        logger.info(f"[scheduler] rank_position done: {summary}")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] rank_position job error: {e}")


def _warehouse_receipt_job() -> None:
    """仓单日报采集（scrapling 浏览器版，四所全量）。

    依赖容器内已装 scrapling + 无头 chromium（镜像须以 WITH_SCRAPLING=1 构建）。
    未装时脚本/导入会直接抛错（fail-loud），便于发现镜像缺漏，而非静默缺数据。
    默认关闭：镜像重建并置 WAREHOUSE_RECEIPT_ENABLED=1 后启用。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "collect_warehouse_receipt.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return
    # 抓最近 2 个交易日（含周末/节假日补采），脚本内部按交易所工作日过滤
    end = datetime.now().date()
    start = end - timedelta(days=2)
    cmd = [_sys.executable, str(script), "--start", start.isoformat(),
           "--end", end.isoformat(), "--exchange", "all"]
    logger.info(f"[scheduler] warehouse_receipt start {cmd}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5400)
        logger.info(f"[scheduler] warehouse_receipt exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-600:]}")
        _require_subprocess_success(proc, "warehouse_receipt")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] warehouse_receipt timeout>5400s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] warehouse_receipt failed: {e}")
        raise


def _hourly_job() -> None:
    """小时线每小时自动更新（决策 7）：整点触发一次全品种小时线增量采集。

    与主连日线三档调度解耦；融合信号扫描在交易时段内另有 15 分钟尾部刷新兜底。
    """
    # B5 (2026-11-07): 非交易日日盘 akshare 仍会返回 09:30 幽灵 K，
    # 此处在调度入口拦截；手动补采脚本不经过本函数，不受影响。
    from app.ingest.trading_window import is_hourly_collection_allowed
    if not is_hourly_collection_allowed():
        logger.info("[scheduler] B5 gate: 非交易日/非交易时段，跳过 hourly_bar 直拉采集")
        return
    logger.info("[scheduler] hourly collect start")
    try:
        with session_scope() as s:
            from app.ingest.hourly_collector import HourlyCollector

            hc = HourlyCollector(s)
            h_stats = hc.collect_all()
            h_ok = sum(1 for r in h_stats if "error" not in r)
            logger.info(f"[scheduler] hourly collect done: {h_ok}/{len(h_stats)} symbols")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] hourly collect failed: {e}")


def _extend_index_8888() -> None:
    """补 XXXX8888 指数层分钟（CL-20261107-05）。

    指数层是**唯一不在采集链路里**的数据：akshare 只给 ``*888`` 主连，8888 由
    「合约分钟 → 按日末持仓量选主力 → 换月 carry 累计 → back-adjust」合成。
    这条合成原来只存在于一次性 CSV 导入脚本里，导入结束后就没有任何环节再产出，
    于是 L1 的 8888 停在导入那天，``sp_build_l2_roll_segment`` 的 ratio 门
    （``coalesce(idx_delta,1e9) < 0.40*|cc|``）因为 idx_delta 恒为 NULL 而**永不成立**
    —— 换月段静默不再追加，后复权价在换月处保留原始跳空。**没有报错、没有告警。**

    失败只 warning 不抛：指数层坏掉不该连带 bar 合成停摆，但必须每次可见。
    """
    import sys as _sys

    try:
        p = subprocess.run(
            [_sys.executable, "scripts/ops/extend_index_8888.py"],
            cwd=str(Path(__file__).resolve().parents[2]),
            capture_output=True, text=True, timeout=1800,
        )
        tail = (p.stdout or "").strip().splitlines()[-3:]
        if p.returncode == 0:
            logger.info(f"[scheduler] index_8888 扩展完成: {' | '.join(tail)}")
        else:
            # CL-20261107-19 的有意例外：本函数是 _minute_and_bars_job 内部的一个
            # 步骤，**不是独立作业**，抛异常会连带中断整条 bar 合成链路（更糟）。
            # 它有独立的机器兜底：扩展失败 ⇒ L0 index 层停更 ⇒
            # DATA-L0-LAYERS-FRESH + DATA-L0-INDEX-COVERAGE（block）
            # 次日 09:10 必报 FAIL，不是静默绿。
            # exit 2（CL-20261110-01）= 有品种接缝价格真不一致（主力选错），
            # 这些品种本轮未写入、**其余品种照常写入**；锚点异常与休眠品种
            # 已降级为逐品种 warning，不再让整条链路每 30 分钟刷 ERROR。
            logger.error(f"[scheduler] index_8888 扩展返回 {p.returncode}: "
                         f"{' | '.join(tail)}")
            if p.returncode == 2:
                logger.error("[scheduler] 8888 接缝校验失败 → 该品种换月检测本轮无参照，"
                             "检查合约层（contract）当日是否含主力合约")
    except Exception as e:  # noqa: BLE001
        logger.error(f"[scheduler] index_8888 扩展异常（不影响 bar 合成）：{e}")


def _minute_and_bars_job() -> None:
    """#5 分钟优先管线：实时 1 分钟入库 → 增量合成 5/15/30/60 分钟。

    使 minute_bar 成为唯一事实来源（历史 CSV + 实时 akshare 1 分钟同口径），
    bar_*（含 bar_60m = 小时数据）随调度低成本刷新。hourly_bar（akshare 直拉）的去留
    取决于 #5 分叉决策——本作业只负责 bar_* 一侧，互不冲突。

    ★错峰（2026-10-06）：整个「采集 + 合成」持会话级 advisory 锁
    ``LOCK_MINUTE_PIPELINE``，与并发实例（本作业另一副本 / 手动脚本 /
    其它进程写 minute_bar）互斥。并发是 bar_* 最新交易日**静默整段漏桶**的根因：
    DELETE 已删最近桶、INSERT 却读到 minute_bar 未提交快照，脚本 rowcount 仍为正
    不报错（实测 09-30 一度回退到 09-29）。拿不到锁则等待，超时抛错而非带病运行。
    合成函数内部另有「落库后追平校验 + 重试」作为第二道防线。
    """
    logger.info("[scheduler] minute_and_bars start")
    try:
        from app.core.config import get_settings
        # ★ CL-20261109-04（2026-11-09）：本作业此前**无任何时段门**，每小时 :07/:37
        # 无条件拉 akshare。而新浪在休市期会返回时间戳落在非交易时段的合成 bar
        # （实测 ag0 在 11-07 02:30 收盘后紧跟一根 2026-11-09 00:00、volume=121），
        # 于是周一凌晨 00:07 这一轮就把 11 根幽灵 bar 写进 l0 → 60m → bar_60m_ba，
        # 占住 V5X 状态机上一根的位置，全程不报错。
        # 与 cron_fetch_1min 用同一个 is_collection_window（它早已正确排除周一凌晨）。
        # 采集器内部另有逐根判定做第二道防线，防其他调用方绕过本门。
        from app.ingest.trading_window import (
            is_bucket_close_boundary, is_collection_window,
        )

        if not is_collection_window():
            logger.info("[scheduler] minute_and_bars 跳过：非采集窗口（休市期无新 bar）")
            return
        # CL-20261215-10：只在会话 5m 闭合桶时点合成。午休(11:35-13:30)、小节休息
        # (10:20-10:30)、开盘瞬间(09:00/13:30/21:00) 没有新桶收盘，继续跑只会：
        #   ① 把在途分钟合成半截桶；② 采集重试空转；③ 与冷层任务抢锁/抢 CPU。
        now = datetime.now(_SH_TZ)
        if not is_bucket_close_boundary(now):
            logger.debug(
                f"[scheduler] minute_and_bars 跳过：{now:%H:%M} 非 5m 闭合桶时点")
            return
        target_min = now.replace(second=0, microsecond=0)  # 刚闭合桶的终点分钟标签
        # 注意：IngestConfig 挂在 YamlConfig 下（Settings 只有 env/yaml 两个顶层字段），
        # 必须走 .yaml.ingest；写成 .ingest 会在本作业首次触发时抛 AttributeError，
        # 被外层 except 吞掉后表现为「作业静默不干活」，正是本次要根治的那类故障。
        mode = get_settings().yaml.ingest.bar_synth_mode
        with session_scope() as s:
            from app.ingest.minute_collector import MinuteCollector
            from app.ingest.synthesizer import minute_pipeline_lock

            with minute_pipeline_lock():   # 2026-10-08 起锁走独立连接（PR review I1）
                # CL-20261215-10：热路径只做「并发采集 + 合成」。
                # 原实现串行采集 53 品种(≈37s) + extend_index_8888 子进程(≈33s) +
                # 合成(≈10s) ≈ 60-80s，且与扫描同在 */5 整点同秒触发 → 扫描必然读到
                # 上一桶或在途桶。现在采集 6 并发(≈7s)，且以「目标闭合桶的最后一分钟
                # 已从源到达」为完成条件短重试，保证合成输入是完整桶而不是 4/5 残桶。
                mc = MinuteCollector(s)
                m_stats: list[dict] = []
                attempts = 0
                known_latest: dict[str, datetime] = {}
                # CL-20261215-17：新浪分钟是非落定数据，首次返回的边界分钟可能
                # 是残值（后续几十秒仍修订 OHLC/volume）。判据从「ts 已到达」升级
                # 为「ts 已到达 且 逐品种最新分钟 OHLC 连续两轮采集一致」，未落定
                # 品种 2s 后定向重抓（最多 5 轮，且不超过边界后 45s 的采集时限，
                # 给合成留足时间、不拖爆扫描的 75s 水位等待）。
                known_ohlc: dict[str, tuple] = {}
                settled_syms: set[str] = set()
                pending_syms: list[str] | None = None
                collect_deadline = target_min + timedelta(seconds=45)
                while True:
                    attempts += 1
                    m_stats = mc.collect_all(workers=6, symbols=pending_syms)
                    # CL-20261215-11：全局 max_ts 只证明「至少一个品种到了目标分钟」，
                    # 单品种源延迟/空返回会被其它品种掩盖 → 闭合桶缺最后一分钟。改为
                    # 逐品种校验：本轮活跃（15 分钟内仍有分钟）且未到目标分钟的品种
                    # 2s 后定向重抓（最多 5 轮）；已收盘品种不拖累重试。
                    for _sym, _ts in (mc.collected_symbol_latest() or {}).items():
                        if _ts is not None and (
                                known_latest.get(_sym) is None or _ts > known_latest[_sym]):
                            known_latest[_sym] = _ts
                    # CL-20261215-17：目标分钟 OHLC 连续两轮一致才算落定。
                    for _sym, _row in (mc.collected_symbol_ohlc() or {}).items():
                        if not _row or _row[0] is None or _row[0] < target_min:
                            continue
                        _sample = (_row[0], _row[1], _row[2], _row[3], _row[4])
                        if known_ohlc.get(_sym) == _sample:
                            settled_syms.add(_sym)
                        else:
                            settled_syms.discard(_sym)
                        known_ohlc[_sym] = _sample
                    active_floor = target_min - timedelta(minutes=15)
                    active_syms = [k for k, v in known_latest.items()
                                   if v is not None and v >= active_floor]
                    lagging = sorted(k for k in active_syms
                                     if known_latest[k] < target_min)
                    unsettled = sorted(k for k in active_syms
                                       if known_latest[k] >= target_min
                                       and k not in settled_syms)
                    retry_syms = sorted(set(lagging) | set(unsettled))
                    got = mc.collected_max_ts()
                    if got is not None and got >= target_min and not retry_syms:
                        break
                    past_deadline = datetime.now(_SH_TZ) >= collect_deadline
                    if attempts >= 5 or past_deadline:
                        _bad_syms = sorted(set(lagging) | set(unsettled))
                        logger.warning(
                            f"[scheduler] minute_and_bars 目标分钟 {target_min:%m-%d %H:%M} "
                            f"未落定（max_ts={got}，滞后 {len(lagging)}，未稳定 "
                            f"{len(unsettled)}/{len(active_syms)}：{_bad_syms[:6]}，"
                            f"已重试 {attempts} 次{'（达采集时限）' if past_deadline else ''}）"
                            f"→ 按现有数据合成")
                        break
                    logger.info(
                        f"[scheduler] minute_and_bars 等待目标分钟 {target_min:%H:%M} 落定 "
                        f"（当前 max_ts={got}，滞后 {len(lagging)}，未稳定 "
                        f"{len(unsettled)}/{len(active_syms)}，第 {attempts} 次采集）")
                    pending_syms = retry_syms or None
                    time.sleep(2.0)
                m_ok = sum(1 for r in m_stats if "error" not in r)
                # 2026-10-09 起改用健壮的块化 procedure 兜底 L1 聚合：
                # sp_build_l1_from_minute 增量起点 = target.max(bucket)+interval，
                # 故任何缺口（含>3天）下次运行都会自动补齐；纯 upsert、1天/块，
                # 无 synthesize_bars_incremental 的 DELETE 静默漏桶问题。
                synth_stats = {}
                # 2026-10-14：存储过程也纳入 ops.scheduled_task 字典控制与流水记录
                # （用户要求"存储过程也需要"）。字典禁用则跳过 CALL 并显式记日志。
                from app.ops.task_registry import record_execution, sp_enabled
                from app.ingest.synthesizer import (
                    purge_recent_buckets, synthesize_bars_incremental,
                    resolve_synth_window)

                # ★ 2026-11-03 口径回归修复（docs/V2样本外崩塌排查.md §36）：
                #   10-09 起本作业改成 CALL sp_build_l1_from_minute，而该 SP 用
                #   time_bucket 以**自然整点**切桶（09:00/10:00/11:00/13:00…），
                #   与回测/盘面使用的会话网格（10:00/11:15/14:15/15:00）不一致；
                #   synthesizer 里已修好的 dedup 与网格定义（4bce7fd，11-01）
                #   因此从未被调用 —— 修在了死代码上。
                #   现改回 Python 增量合成：先 purge 最近 N 天旧桶（纯 upsert 不会
                #   删掉另一套网格的旧桶，否则两套并存、一天 15 根），再重算。
                #   回滚开关：config 里 ingest.bar_synth_mode="sp"。
                if mode == "python":
                    # CL-20261107-01 S2：口径只读一次，purge 与 synth 共用。
                    # 两者范围必须严格一致（purge ⊇ synth 的删除边界），否则会出现
                    # 「删了不补」的静默丢数据；此处用同一个 Scope 对象保证这一点。
                    from app.data.tradable_scope import load_scope
                    scope = load_scope(s)
                    # ★ CL-20261107-05：先补 XXXX8888 指数层的分钟。
                    #   指数层不在任何增量采集里（akshare 只给 *888 主连），过去完全
                    #   依赖一次性 CSV 导入；源一停，L1 的 8888 就停，换月检测的
                    #   ratio 门因为 idx_delta 为 NULL 而**恒不成立**，换月段从此
                    #   静默不再追加（实测卡了 8 天没人发现）。
                    #   失败只告警不抛：它坏了不等于 bar 合成要停摆，但必须看得见。
                    #   CL-20261129-16 曾把指数层限到 minute%30==0（:00/:30 两轮），
                    #   理由：当时 subprocess ≈110s，每轮跑会让 5 分钟链路逼近 300s。
                    #   CL-20261208-04 已把脚本压到 ≈33s（窗口化 + 去 ts::date），
                    #   限频前提消失：现在 33s + 采集/合成 ≈30s = ≈63s，远低于 300s。
                    #   CL-20261209-02：恢复每轮补——指数层写入者唯一（src=
                    #   incr_synth_8888），30 分钟节奏导致盘中滞后 12~27 分钟，
                    #   5m 新鲜度门对指数符号周期性误报 NO_MINUTE，换月 ratio 门
                    #   输入也随之陈旧。脚本幂等，多跑只补实变行。
                    # ★ CL-20261215-10：原在此处的 _extend_index_8888()（≈33s、
                    #   依赖全市场合约分钟）移出热路径 → 改由冷层维护
                    #   scripts/fetch_contract_1min.py --cold-only --with-index
                    #   在休盘窗口（02:30-08:50 / 12:00-13:00 / 16:00-20:00）执行。
                    #   热路径只保留采集+合成（实测 ≈20s），保证闭合桶 ≤90s 可用于
                    #   决策且不被 33s 指数扩展拖到越过扫描窗口。
                    #   CL-20261125-04：purge 与 synth 共用同一会话对齐窗口。
                    # 有水位→窗口收缩到 overlap(1.5天)；无水位→逐位回退旧的 4/3 天口径。
                    since_sess, wm_src = resolve_synth_window(s, days_back=3)
                    logger.info(f"[scheduler] L1 合成窗口起点 {since_sess:%Y-%m-%d %H:%M}（{wm_src}）")
                    purge_recent_buckets(s, days_back=4, scope=scope,
                                         since_session=since_sess)
                    synth_stats = synthesize_bars_incremental(
                        s, days_back=3, scope=scope, since_session=since_sess)
                elif not sp_enabled("sp_build_l1_from_minute"):
                    logger.warning(
                        "[scheduler] sp_build_l1_from_minute 被字典禁用"
                        "（ops.scheduled_task.enabled=false），跳过 L1 聚合"
                    )
                else:
                    with record_execution(
                        "sp_build_l1_from_minute",
                        payload={"freqs": ["min5", "min15", "min30", "min60"]},
                    ):
                        for _f in ("min5", "min15", "min30", "min60"):
                            s.execute(text("CALL public.sp_build_l1_from_minute(:f)"), {"f": _f})
                            synth_stats[_f] = "ok"
                        s.flush()
            logger.info(
                f"[scheduler] minute_and_bars done: minute_ok={m_ok}/{len(m_stats)} "
                f"synth={synth_stats}"
            )
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] minute_and_bars failed: {e}")


def _l0_eod_reconcile_job() -> None:
    """CL-20261112-09：每交易日 15:20 校验全天 L0 分钟，只补缺失键。

    非交易日（周六/周日）由 ``trading_session_bounds`` 返回 None 直接跳过；
    法定节假日会多跑一轮，接口无当日数据时结果记 ``no_source`` 并告警，
    无正确性风险（与 trading_window.py 的取舍一致）。

    ⚠ 整体失败时**向上抛出**，让 ``ops.scheduled_task_run`` 记 failed 并触发
    ``OPS-JOB-FAILURE-LOUD``。单品种异常已在 reconcile 内部隔离，不会走到这里。
    即便流水被误记 success，``DATA-L0-EOD-RECONCILE`` 也会因结果表缺行而 FAIL，
    两道防线不依赖同一判据。
    """
    logger.info("[scheduler] l0_eod_reconcile start")
    try:
        from app.core.db import session_scope
        from app.ingest.l0_eod_reconcile import reconcile

        with session_scope() as s:
            res = reconcile(session=s)
        logger.info(f"[scheduler] l0_eod_reconcile done: {res}")
    except Exception:
        logger.exception("[scheduler] l0_eod_reconcile failed")
        raise

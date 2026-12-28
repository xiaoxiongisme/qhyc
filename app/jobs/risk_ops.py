"""运维风控（组合熔断、盘前门、备份、告警、补发、自检、KPI 快照与云地同步）handler。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import os
import subprocess
from datetime import datetime
from app.core.db import session_scope
from app.core.logging import logger
from app.notify import send_notify
from app.jobs.runtime import (
    _SH_TZ,
    _require_subprocess_success,
    _scripts_dir,
)


def _sync_cloud_local_job() -> None:
    """统一云地同步链路（PRD §14）：subprocess 隔离跑 scripts/sync_cloud_local.py。

    通过环境变量启用/配置（默认关闭，避免影响线上云调度）：
      CLOUD_SYNC_ENABLED=1          启用本作业
      CLOUD_SYNC_TABLES=...         逗号表名（默认见下）
      CLOUD_SYNC_DIRECTION=cloud2local
      CLOUD_SYNC_MODE=incremental   首次自动全量，之后增量
      CLOUD_SYNC_CRON_HOUR/MINUTE   默认 03:15
      CLOUD_SYNC_CHUNK_MONTHS=3
      CLOUD_SYNC_LOOKBACK_DAYS=30   增量时额外重放的回看窗口（修云端历史回补分歧）
    DSN 由脚本自身按 CLOUD_PG*/LOCAL_PG* 解析（CB 经隧道 15432 连云）。
    """
    import sys as _sys
    from pathlib import Path

    script = (Path(__file__).resolve().parents[2] / "scripts" / "sync_cloud_local.py")
    if not script.exists():
        logger.error(f"[scheduler] 找不到同步脚本 {script}")
        return
    direction = os.getenv("CLOUD_SYNC_DIRECTION", "cloud2local")
    mode = os.getenv("CLOUD_SYNC_MODE", "incremental")
    tables = os.getenv(
        "CLOUD_SYNC_TABLES",
        "bar_15m,bar_30m,bar_60m,daily_bar,factor_value,"
        "warehouse_receipt,inventory,member_position_rank_summary",
    )
    cmd = [_sys.executable, str(script), "--tables", tables,
           "--direction", direction, "--mode", mode]
    chunk = os.getenv("CLOUD_SYNC_CHUNK_MONTHS")
    if chunk:
        cmd += ["--chunk-months", chunk]
    # 回看窗口：云端重建会往历史回补旧行，纯水位增量补不回来（见脚本头注释）
    lb = os.getenv("CLOUD_SYNC_LOOKBACK_DAYS")
    cmd += ["--lookback-days", lb or "30"]
    logger.info(f"[scheduler] cloud_local_sync start: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        logger.info(f"[scheduler] cloud_local_sync exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-600:]}")
        _require_subprocess_success(proc, "cloud_local_sync")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] cloud_local_sync timeout>7200s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("[scheduler] cloud_local_sync failed")
        raise


def _kpi_daily_snapshot_job() -> None:
    """每日冻结六维优化 KPI 基线（CL-20261209-06）。

    为什么在 08:55（守卫 09:10 之前）：快照一旦成为优化假设卡的「前值」，
    就必须先于当天守卫轮次落库，否则同一天里守卫看到的是新行为、快照记录的
    是旧状态，前后对照会错位一天。频率单一真相在 ops.scheduled_task.schedule
    （迁移 107），本处 CronTrigger 与之保持一致，resync 覆盖后语义不变。

    失败必须大声：subprocess 非 0 一律经 _require_subprocess_success 抛异常，
    否则 ops.scheduled_task_run 会把「脚本挂了」记成 success（skill 坑 #9）。
    """
    import sys as _sys

    # CL-20261215-03：路径必须含 ops/ 子目录。原 `scripts/kpi_daily_snapshot.py`
    # 从上线起就不存在（脚本实际在 scripts/ops/ 下），作业每天 08:55 走到
    # is_file()=False 分支 logger.error 后静默 return，无异常 → 流水记 success
    # 假绿（0.06s），快照一直靠人工手跑，守卫 OPS-KPI-SNAPSHOT-FRESH 反复告警。
    script = _scripts_dir() / "ops" / "kpi_daily_snapshot.py"
    if not script.is_file():
        logger.error(f"[scheduler][KPI] 找不到快照脚本 {script}")
        raise RuntimeError(f"[fail-loud] KPI 快照脚本缺失: {script}")
    cmd = [_sys.executable, str(script), "--apply"]
    logger.info(f"[scheduler] kpi_daily_snapshot start: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        logger.info(f"[scheduler] kpi_daily_snapshot exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-600:]}")
        _require_subprocess_success(proc, "kpi_daily_snapshot")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] kpi_daily_snapshot timeout>600s")
        raise
    except Exception:
        logger.exception("[scheduler] kpi_daily_snapshot failed")
        raise


def _preopen_gate_job(accounts: list[str], session_kind: str) -> None:
    """盘前门作业：逐账户跑一次并推送。任何异常只记日志（旁路，不拖垮调度）。"""
    from datetime import date as _date

    from app.core.db import session_scope
    from app.risk import preopen_gate as _pg

    with session_scope() as s:
        for acct in accounts:
            try:
                res = _pg.run_gate(s, account=acct, trade_date=_date.today(),
                                   session_kind=session_kind)
                _pg.persist(s, res)
                _pg.push(res)
                _u = f"{res['now'].usage:.1%}" if res["now"] else "n/a"
                logger.info(f"[preopen] {acct} {session_kind} → {res['verdict']} 占用 {_u}")
            except Exception as e:  # noqa: BLE001
                logger.exception(f"[preopen] {acct} 执行失败: {e}")


def _backup_daily_job() -> None:
    """运维 P1-1：每日定时备份（逻辑备份 + 保留策略 + 可选异地）。

    容器内没有 pg_dump / docker CLI（实测 2026-10-02），因此由 app.ops.backup
    用 psycopg COPY 流式导出关键小表（字典/配置/登记/权重/工单）。
    备份失败会主动告警——因为 rebuild 前的可回滚点是最后一道防线。
    """
    from app.ops.backup import backup_config_from_env, run_backup

    cfg = backup_config_from_env()
    try:
        with session_scope() as s:
            rep = run_backup(session=s, cfg=cfg)
        if not rep.get("ok"):
            send_notify("[qhyc] CRIT 备份异常",
                        "失败表：{0}\n目录：{1}".format(rep.get("failed"), rep.get("dir")))
        else:
            logger.info(f"[scheduler] backup ok rows={rep.get('total_rows')} "
                        f"dir={rep.get('dir')}")
    except Exception as e:
        logger.exception(f"[scheduler] backup failed: {e}")
        send_notify("[qhyc] CRIT 备份失败", str(e)[:500])


def _alert_check_job() -> None:
    """运维 P1-2：定期巡检（资源/数据新鲜度/DB uptime/静默），异常即告警。"""
    from app.ops.alerting import alert_config_from_env, check_all

    cfg = alert_config_from_env()
    try:
        with session_scope() as s:
            rep = check_all(session=s, cfg=cfg)
        n = len(rep.get("findings", []))
        if n:
            logger.warning(f"[scheduler] alert findings={n} :: {rep.get('summary')}")
        else:
            logger.info("[scheduler] alert check ok")
    except Exception as e:
        logger.exception(f"[scheduler] alert check failed: {e}")

    # CL-20261228-18：收盘后把盘中被拦下的非紧急消息合并为一条汇总发送。
    # 无积压或仍在交易时段 → 0 请求直接返回；失败不影响告警巡检本身。
    try:
        from app.notify.pushplus import flush_deferred_digest as _flush_deferred

        frep = _flush_deferred()
        if frep.get("flushed"):
            logger.info(f"[scheduler] 收盘汇总已发送: {frep}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[scheduler] 收盘汇总失败（不影响告警巡检）: {e}")


def _push_spool_replay_job() -> dict:
    """推送 spool 信箱重放（CL-20261129-11）。

    全部通道失败的消息由 ``notify.send_notify`` 落盘到 ``runtime/push_spool/``；
    本作业定期重放，送达即删，超 72h 移入 ``dead/`` 留证。

    为什么做成独立作业而不是塞进告警巡检：spool 里可能有**交易信号**，重放节奏
    不该被 ``ALERT_ENABLED`` 开关或告警间隔绑死。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "push_spool_replay.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return {"error": "script_missing"}

    try:
        proc = subprocess.run([_sys.executable, str(script)],
                              capture_output=True, text=True, timeout=600)
        tail = (proc.stdout or "")[-300:]
        logger.info(f"[scheduler] push_spool_replay exit={proc.returncode} tail={tail}")
        # 退出码 1 = 有积压且一条都没送出去（通道不可用）→ 必须外抛，
        # 否则「推送通道挂了」又会被记成 success（CL-20261109-06 同款失效模式）。
        _require_subprocess_success(proc, "push_spool_replay")
        return {"exit": proc.returncode, "tail": tail}
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] push_spool_replay timeout>600s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] push_spool_replay failed: {e}")
        raise


def _data_selfcheck_job() -> None:
    """数据自检（T19/V4）：缺失 / 零成交 / 尾部回退 → anomaly_ticket 工单。"""
    try:
        from app.ingest.data_selfcheck import SelfCheckConfig, run as _run
        from app.core.db import session_scope
    except Exception as e:  # noqa: BLE001
        logger.error(f"[scheduler] data_selfcheck 导入失败：{e}")
        return
    cfg = SelfCheckConfig(
        enabled=True,
        missing_pct_alarm=float(os.getenv("DATA_SELFCHECK_MISSING_PCT", "0.05")),
        zero_volume_days=int(os.getenv("DATA_SELFCHECK_ZERO_VOL_DAYS", "3")),
    )
    try:
        with session_scope() as s:
            res = _run(session=s, cfg=cfg)
        logger.info(f"[scheduler] data_selfcheck done: {res}")
        # ★ 2026-11-07：层间断层必须推送。这类故障的特征是「缺席者不在结果集里」——
        #   日志淹在每 30 分钟一轮的调度日志中，此前 index 层停更 6 天全程无人知。
        #   res 为 -1 表示检查本身未执行（同样需要人看见，不能当"通过"）。
        n_layer = res.get("layer_freshness", 0)
        if n_layer != 0:
            try:
                from app.ops.alerting import alert_config_from_env, send_alert

                ok, note = send_alert(
                    title="数据自检：层间断层",
                    content=(
                        f"data_selfcheck 检出 {n_layer} 处层/表断层"
                        f"（-1 表示检查未执行）。明细见 qhyc.err.log 中 "
                        f"[data_selfcheck] 的 error 行：\n"
                        f"· L0 各 layer 落后全库最新 >36h ⇒ 该层停止产出"
                        f"（如 index 层 8888 未接入增量合成）\n"
                        f"· l1_mkt/l2_adj 落后 L0 continuous >36h ⇒ 聚合/物化链断\n"
                        f"处置：先查该层数据源是否还在采集，再查合成/聚合作业是否注册。"),
                    cfg=alert_config_from_env(),
                    key="data_selfcheck_layer_gap",
                )
                if not ok:
                    logger.warning(f"[data_selfcheck] 层断层告警未发出：{note}")
            except Exception as e:  # noqa: BLE001 —— 告警失败不阻断自检结果记录
                logger.error(f"[data_selfcheck] 层断层告警异常（已忽略）：{e}")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] data_selfcheck failed: {e}")


_BRAKE_IDLE_ALERT_KEY: tuple[str, str] | None = None


def _alert_portfolio_brake_idle(status: dict) -> None:
    """风控空转告警：**按自然日 + 按原因**节流，走 pushplus 推给用户。

    ★ 2026-10-08 新增。此前该问题只 ``logger.warning``，而 warning 淹没在
    每 30 分钟一次的调度日志里，实际从未被人看见 —— 于是「开关显示开启、
    风控实际空转」持续运行而无人知晓。现在升级为真告警。

    刻意**不**阻断决策链：回测/研究需要能跑通，熔断缺失以「告警 + 状态可查」
    暴露，而不是让整条信号链路挂掉。

    ★★ 2026-10-08 二修（代码审查发现）：``send_alert`` 的契约是**永不抛异常**，
    失败一律以返回值 ``(ok, note)`` 表达（内部 try/except 兜住 pushplus）。
    若忽略返回值就写节流标记，则「推送 token 过期 / 网络中断 / 通道未启用」
    这些最需要告警的场景会**被记成「今天已告警」**，当天剩余时间不再重试
    —— 恰好退化成修复前「只有日志、无推送」的状态。故：
      · 只有 ``ok=True`` 才写节流标记；失败 → 记 error 且**下轮继续重试**。
      · 通道本身未启用（``enabled``/``notify`` 为假）也**不**写标记，
        否则通道修好后当天仍不会补发。
      · 节流键含 ``reason``：故障性质变了（表为空 → query_error）应重新提示，
        否则运维会照旧方向排查错。
    """
    global _BRAKE_IDLE_ALERT_KEY
    day = datetime.now(_SH_TZ).strftime("%Y-%m-%d")
    reason = str(status.get("reason"))
    key = (day, reason)
    if key == _BRAKE_IDLE_ALERT_KEY:
        return
    try:
        from app.ops.alerting import alert_config_from_env, send_alert

        cfg_alert = alert_config_from_env()
        if not (cfg_alert.enabled and cfg_alert.notify):
            # 通道关着 → 记 error 但**不写标记**（通道修好后立刻能补发）
            logger.error(
                f"[portfolio_brake] 风控空转告警**无法送达**：ALERT_ENABLED={cfg_alert.enabled} "
                f"ALERT_NOTIFY={cfg_alert.notify}。熔断开关开着但告警通道关闭，此风险目前只有日志可查。"
                "请修好告警通道，或关闭 cfg_feature_switch.portfolio_brake_enabled "
                "让状态与实际一致。")
            return
        ok, note = send_alert(
            "⚠️ 风控空转：组合回撤熔断实际未生效",
            "**熔断开关是开的，但没有任何仓位级风控在起作用。**\n\n"
            "- `cfg_feature_switch.portfolio_brake_enabled = true`\n"
            "- 但权益曲线不可用 → 恒等放行（scalar ≡ 1.0）\n"
            "- 后果：回撤超 15%/25% 时**不会**降仓/清仓，等于没有熔断保护\n\n"
            f"诊断：reason=`{reason}` "
            f"样本={status.get('n_days')}/{status.get('need_days')} 交易日\n\n"
            "处置二选一：\n"
            "1. 补 `portfolio_equity` 权益曲线（需 ≥{need} 个交易日；"
            "注意 `fusion_signal_log.pnl` 是**收益率**不是金额，且样本极少，"
            "不能直接累加）\n"
            "2. 把 `portfolio_brake_enabled` 置 false，让状态与实际一致".format(
                need=status.get("need_days")),
            cfg_alert,
        )
        if not ok:
            # ★ 不写节流标记 → 下轮 fusion_scan 会重试（这是本函数存在的意义）
            logger.error(
                f"[portfolio_brake] 风控空转告警**未送达**（note={note}）；未写入节流标记，"
                "下轮 fusion_scan 将重试。请检查 PUSHPLUS_TOKEN / 网络 / "
                "ALERT_ENABLED / ALERT_NOTIFY。")
            return
        _BRAKE_IDLE_ALERT_KEY = key
    except Exception as e:  # noqa: BLE001 —— 告警失败绝不阻断信号链路
        logger.error(f"[portfolio_brake] 空转告警发送异常（已忽略，不阻断信号链）: {e}")


def _apply_portfolio_brake(session, results: list[dict]) -> list[dict]:
    """V5 组合回撤熔断：按当前回撤缩放「期望手数」（Phase 5）。

    设计要点
    * 默认**关闭**（PORTFOLIO_BRAKE_ENABLED），打开前必须先在 portfolio_equity 里
      有真实权益曲线（migrations/004 建表），否则恒等返回；
    * 手数取整用 ceil：1 手 × 0.5 = 0.5 → 1 手（不把 1 手直接砍成 0，
      "清仓"只由 dd_stop 的 scalar=0.0 触发，语义必须唯一）；
    * 任何异常都只记录并恒等返回 —— 熔断失效可以，误杀不行。
    """
    if not results:
        return results
    try:
        import math

        from app.risk.portfolio_brake import (
            brake_scalar, load_brake_config, load_equity_curve,
        )
        # ★ 2026-11-06 接线：改用 load_brake_config()（库内 cfg_feature_switch 优先，
        #   env 兜底保留在函数内部），**不再**在此处自行拼 BrakeConfig。
        #   旧写法让库内 `portfolio_brake_enabled` 的 JSON（dd_warn/dd_stop/lookback）
        #   永远不生效 ——「配置显示可调、实际不生效」，属静默失效。
        #   口径等价性：库内无该行 → 走 env（与旧 _switch_on 的回退分支一致）；
        #   库内有该行 → 以库内 enabled 为准，阈值库内未给则回退 env。
        cfg = load_brake_config(env_fallback=True)
        if not cfg.enabled:
            return results
        equity = load_equity_curve(session=session, lookback=cfg.lookback)
        if not equity:
            # ⚠ fail-loud：熔断已开启但**无权益曲线** → 恒等放行等于熔断失效。
            #   这不是"正常降级"，是"风控空转"——必须告警而非 info 静默。
            #
            # ★ 2026-10-08：原来只 ``logger.warning``，结果运行期一直打 warning
            #   而**无人察觉**（开关显示开启、风控实际空转）。现升级为
            #   **真告警（推微信）+ 按 (自然日, reason) 节流**。
            #   注意**不**改为阻断决策链：回测/研究场景仍需能跑通，
            #   熔断失效以"告警 + 状态可查"的方式暴露，而非让整条链路挂掉。
            #
            # ⚠ **已知未覆盖边界**（勿以为已全覆盖）：本告警只覆盖两种情形 ——
            #   ① 权益曲线为空；② 调用抛异常（见下方兜底 except）。
            #   「口径异常」这一条走的是 :func:`brake_scalar` 内部的
            #   ``peak <= 0 → dd=inf`` 分支：**只记 logger.error，不推送、不置节流
            #   标记、也不改 ``LAST_EQUITY_STATUS``**，故读数层面仍显示 ok=True/"正常"。
            #   即"开着但在空转"仍有第二条通道，待补（需把该分支也接入本告警）。
            from app.risk.portfolio_brake import equity_curve_status

            st = equity_curve_status()
            logger.error(
                "[portfolio_brake] 熔断已开启但无可用权益曲线 → 恒等放行，"
                "**风控实际未生效**（非降级，是空转）。原因={} 样本={}/{}(交易日)。"
                "请补 portfolio_equity 或关闭 cfg_feature_switch.portfolio_brake_enabled。".format(
                    st.get("reason"), st.get("n_days"), st.get("need_days"))
            )
            _alert_portfolio_brake_idle(st)
            return results
        sc = brake_scalar(equity, cfg)
        if sc >= 1.0:
            return results
        n_cut = 0
        for r in results:
            lots = r.get("lots") or 0
            if not lots:
                continue
            if sc <= 0.0:
                # ★ 2026-10-08 修（PR review C1，致命）：原先只置``lots=0``，
                #   但下游三处都是 ``int(r.get("lots") or 1)`` —— **`0 or 1` → 1**，
                #   于是 dd_stop 的"清仓观望"被完全吞掉：
                #     · state 仍是 LONG/SHORT → 引擎不产生平仓信号 → 用户收不到清仓通知；
                #     · 心跳仍显示"×1手"，推送文案与真实风控状态相反（正在亏 25%
                #       却告诉用户"持多 1 手"）；
                #     · 若曾有 sc=0.5 把 lots 写成 1，熔断解除后引擎 lots=2 vs
                #       DB lots=1 → 判定"加码 1→2" → **推送一个不存在的加仓**。
                #   修法：清仓时同时把 state 置 0（让引擎产生真实平仓），
                #   并让下游能区分「0 = 目标清仓」与「None = 无值」。
                r["lots"] = 0
                r["state"] = 0
                r["brake_liquidated"] = True
            else:
                r["lots"] = max(1, int(math.ceil(float(lots) * sc - 1e-9)))
            n_cut += 1
        logger.warning(f"[portfolio_brake] 回撤熔断生效 scalar={sc} → 缩放 {n_cut} 个品种手数")
    except Exception as e:  # noqa: BLE001
        # ★ 2026-10-08 二修（代码审查 C4）：原实现只 logger.exception，**完全不告警**。
        #   但这个 try 覆盖了 load_equity_curve / equity_curve_status /
        #   _alert_portfolio_brake_idle —— 也就是说 **DB 层异常时（最需要告警的
        #   场景）告警代码根本不会被执行**，熔断空转 + 零推送。与被修的缺陷 A 同构。
        #   现在兜底路径同样告警，并标明是「异常」而非「无数据」。
        logger.exception(f"[portfolio_brake] 熔断异常，恒等放行：{e}")
        try:
            _alert_portfolio_brake_idle({
                "reason": f"brake_exception:{type(e).__name__}",
                "n_days": 0,
                "need_days": 0,
            })
        except Exception:  # noqa: BLE001 —— 告警再失败也不能掩盖原始异常
            logger.exception("[portfolio_brake] 熔断异常的告警亦失败")
    return results

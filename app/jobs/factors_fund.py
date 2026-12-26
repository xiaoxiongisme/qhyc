"""因子 v1v6/value/b/freshness、MPR、仓单库存、基差、展期收益与规则字典维护 handler。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import os
import subprocess
from datetime import datetime, timedelta
from sqlalchemy import text
from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import logger
from app.repositories.task_repo import TaskRepository
from app.jobs.runtime import (
    _SH_TZ,
    _require_subprocess_success,
    _scripts_dir,
)


def _seed_futures_rule_job() -> None:
    """每日补齐 futures_rule（保证金率 / 涨跌停板 / 合约乘数）。

    事故背景（2026-10-27）：本作业此前**不存在**，播种全靠人工；最后一次人工执行
    2026-10-08 后停更 19 天，盘前门因此把"规则过期"判为 UNKNOWN 而阻塞，G4 交易日历
    也退化为二义判定。故补每日调度。

    幂等性：脚本内部先取 `max(trade_date)`，从其后一天续跑到今天；已播种的日期
    `day_already_seeded()` 直接跳过。因此每日重跑安全、可重复。

    回看窗口：默认 14 天（SEED_RULE_LOOKBACK_DAYS），避免库被清空时从 2015 年全量重扫。

    前瞻窗口（CL-20261208-01，2026-12-08）：**必须显式传 ``--end``**。脚本 ``--end``
    默认取 ``today``，而 V5X 夜盘 bar 归属**下一交易日**（``assign_td`` 用 day+1），
    故 08:00 单点补种在结构上永远补不到今晚夜盘需要的那个交易日 —— 这是 M7 每天
    都会重演的根因，不是偶发数据源延迟。此处前瞻 ``SEED_RULE_FORWARD_DAYS`` 天
    （默认 3，覆盖周末+节假日），akshare 对未发布未来日返回 "No tables found"，
    脚本按非交易日跳过、且 ``seeded_through`` 取 ``min(actual_max, end)`` 不会把
    未获取到的日期伪装成"已确认休市"，因此前瞻是安全的。

    配合傍晚二次窗口（见注册处 cron）：数据源实测 20:25 前后才发布次日规则，
    08:00 那次拿不到属正常，20:00/20:25/20:45 三次窗口保证 21:00 夜盘开盘前就位。
    """
    import sys as _sys
    from datetime import date as _date, timedelta as _td

    script = _scripts_dir() / "seed_futures_rule.py"
    if not script.is_file():
        logger.error(f"[scheduler][ASSET] 找不到播种脚本 {script}")
        return
    lb = int(os.getenv("SEED_RULE_LOOKBACK_DAYS", "14"))
    fw = int(os.getenv("SEED_RULE_FORWARD_DAYS", "3"))
    since = (_date.today() - _td(days=lb)).isoformat()
    until = (_date.today() + _td(days=fw)).isoformat()
    cmd = [_sys.executable, str(script), "--since", since, "--end", until]
    logger.info(f"[scheduler] seed_futures_rule start: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        logger.info(f"[scheduler] seed_futures_rule exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-600:]}")
        _require_subprocess_success(proc, "seed_futures_rule")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] seed_futures_rule timeout>3600s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("[scheduler] seed_futures_rule failed")
        raise


def _collect_roll_yield_job() -> None:
    """每日补采 roll_yield（展期收益）。

    事故背景（2026-10-28 全库新鲜度排查）：roll_yield 最新只到 **2026-09-30**（停更 27 天），
    而 daily_bar / contract_daily / hourly_bar / spot_basis / warehouse_receipt / inventory
    全部停在 2026-10-27 —— 即主链路采集正常，**唯独 roll_yield 这一路从来没有调度**，
    与 futures_rule 同属"纯手工、无调度"家族。

    幂等性：app.ingest.roll_yield 内部 ``ON CONFLICT (report_date, symbol, version)
    DO UPDATE``，重复跑同一天只会覆盖为同值，安全。

    回看窗口：默认从 ``max(report_date) + 1`` 续跑；查库失败时回退
    ROLL_YIELD_LOOKBACK_DAYS（默认 30 天）。**刻意不使用脚本默认的 2018-01-01**——
    那会按交易日×品种全量重扫（约 2000 天 × 40 品种 × sleep，单次即数十分钟），
    放进每日调度窗口会挤占正常采集。
    """
    import sys as _sys
    from datetime import date as _date, timedelta as _td

    script = _scripts_dir() / "collect_roll_yield.py"
    if not script.is_file():
        logger.error(f"[scheduler][ASSET] 找不到脚本 {script}")
        return
    lb = int(os.getenv("ROLL_YIELD_LOOKBACK_DAYS", "30"))
    start = (_date.today() - _td(days=lb)).isoformat()
    try:
        from sqlalchemy import text as _text

        from app.core.db import session_scope

        with session_scope() as s:
            mx = s.execute(_text("SELECT max(report_date) FROM roll_yield")).scalar()
        if mx is not None:
            start = (mx + _td(days=1)).isoformat()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[scheduler] roll_yield 读 max(report_date) 失败，回退 {lb} 天窗口: {e}")
    today = _date.today().isoformat()
    if start > today:
        logger.info(f"[scheduler] roll_yield 已最新（start={start} > today），跳过")
        return
    # CL-20261110-15 E1：传入 --require-rows，让「整个交易日 0 行」退出码非 0。
    # 旧行为把 save_rows([])->0 当成成功，11-09 上游晚到时流水假绿（数据次日才补回）。
    cmd = [_sys.executable, str(script), "--start", start, "--end", today,
           "--sleep", os.getenv("ROLL_YIELD_SLEEP", "0.5"), "--require-rows"]
    logger.info(f"[scheduler] collect_roll_yield start: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        logger.info(f"[scheduler] collect_roll_yield exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-600:]}")
        _require_subprocess_success(proc, "collect_roll_yield")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] collect_roll_yield timeout>3600s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("[scheduler] collect_roll_yield failed")
        raise


def _sync_trading_cost_job() -> None:
    """每周同步 dim_trading_cost（手续费字典）。

    事故背景（2026-10-28 排查）：dim_trading_cost 的 ``max(updated_at)`` 停在
    **2026-10-08 15:05** —— 与 futures_rule 停更**同一天、几乎同一时刻**，可判定为
    同一次人工维护后再无人接手。该表是回测成本与盘前门保证金的口径来源，手续费变更
    （交易所通知 / 官网调费）漏采会让成本被系统性低估。

    执行方式：``sync_cost_from_exchange.py --apply``。不带 --apply 时为 dry-run，
    不会落库。脚本内部按 (品种, 动作, scope) UPSERT 并带 source 标记，可重复执行。

    频率取"每周"而非"每日"：手续费由交易所通知驱动，变更低频；且该脚本要抓郑商所官网，
    每日跑属无谓的外部请求压力。可用 SYNC_COST_CRON_* 覆盖。
    """
    import sys as _sys

    script = _scripts_dir() / "sync_cost_from_exchange.py"
    if not script.is_file():
        logger.error(f"[scheduler][ASSET] 找不到脚本 {script}")
        return
    cmd = [_sys.executable, str(script), "--apply"]
    logger.info(f"[scheduler] sync_cost_from_exchange start: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        logger.info(f"[scheduler] sync_cost_from_exchange exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-800:]}")
        _require_subprocess_success(proc, "sync_cost_from_exchange")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] sync_cost_from_exchange timeout>1800s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("[scheduler] sync_cost_from_exchange failed")
        raise


def _rebuild_dict_dryrun_job() -> None:
    """每周 dry-run 比对 akshare 权威口径与库内字典（**只报告，不落库**）。

    覆盖对象含 dim_variety_tick_history（最小变动价位）与 dim_trading_cost 固定值手续费。
    这两张表 2026-10-28 排查时分别停在 updated_at 2026-10-03 与 2026-10-08。

    ⚠ **刻意不加 --apply**：rebuild_dict_from_akshare 会用 akshare 口径**覆盖**已有
    有效行，而库内存在用户已裁定的值——
      · BZ/EB/PL 采用第三方文档基准（sync_cost_from_exchange.py 内 doc_rows）
      · 百分比(‰)手续费以交易所通知为权威（akshare 对 40 个百分比品种开仓费用恒为
        0.01，误用会让 49% 品种手续费近零）
    自动覆盖会静默抹掉这些裁定，风险远大于收益。故本作业只做**漂移检测**，
    有差异时输出 WARNING，由人工判断后再手动执行 --apply。
    """
    import sys as _sys

    script = _scripts_dir() / "rebuild_dict_from_akshare.py"
    if not script.is_file():
        logger.error(f"[scheduler][ASSET] 找不到脚本 {script}")
        return
    cmd = [_sys.executable, str(script)]  # 无 --apply：仅 dry-run
    logger.info(f"[scheduler] rebuild_dict(dry-run) start: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        out = (proc.stdout or "")
        logger.info(f"[scheduler] rebuild_dict(dry-run) exit={proc.returncode} tail={out[-800:]}")
        _require_subprocess_success(proc, "rebuild_dict(dry-run)")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] rebuild_dict(dry-run) timeout>1800s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("[scheduler] rebuild_dict(dry-run) failed")
        raise


def _factor_v1v6_job() -> None:
    """V1/V6 因子每日增量计算（T22）。

    增量口径：默认回溯 60 天（FACTOR_COMPUTE_LOOKBACK_DAYS），脚本 UPSERT 幂等；
    首次部署或修复历史时手工跑一次全量（--since 2015）。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "compute_factor_v1v6.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return
    lookback = os.getenv("FACTOR_COMPUTE_LOOKBACK_DAYS", "60")
    since = os.getenv("FACTOR_COMPUTE_SINCE") or (
        datetime.now() - timedelta(days=int(lookback))).date().isoformat()
    cmd = [_sys.executable, str(script), "--since", since]
    logger.info(f"[scheduler] factor_v1v6 start since={since}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        logger.info(f"[scheduler] factor_v1v6 exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-400:]}")
        _require_subprocess_success(proc, "factor_v1v6")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] factor_v1v6 timeout>3600s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] factor_v1v6 failed: {e}")
        raise


def _factor_ic_monitor_job() -> None:
    """因子滚动 IC 监控（T21）：写入 factor_ic_roll，异常因子进告警清单。"""
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "factor_ic_monitor.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return
    cmd = [_sys.executable, str(script), "--apply",
           "--window", os.getenv("FACTOR_IC_WINDOW", "20")]
    if os.getenv("FACTOR_IC_ONLY_ENABLED", "1") == "1":
        cmd.append("--enabled-only")
    logger.info("[scheduler] factor_ic_monitor start")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        logger.info(f"[scheduler] factor_ic_monitor exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-800:]}")
        _require_subprocess_success(proc, "factor_ic_monitor")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] factor_ic_monitor timeout>3600s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] factor_ic_monitor failed: {e}")
        raise


def _factor_value_job() -> None:
    """A 组因子日计算（scripts/compute_factor_value.py --groups A）。

    ★ 2026-11-06 接线（此前该脚本**从未被调度**）
      ------------------------------------------------
      实测（2026-11-06 云端库）：factor_value 里 26 个因子中，**11 个 A 组**
      （f_vwap_dev / f_close_loc / f_close_loc14 / f_mom_1h / f_mom_4h /
      f_gap / f_atr_pct / f_vol_surge / f_oi_dir / f_range_comp / f_amt_conc）
      全部停在 **2026-09-30** —— 「注册了、作业报 success、但没人算」，
      属本项目重点缺陷类型（开关看似生效、实则静默空转）。

      另一处根因：该脚本原先用 ``load_creds()``（内部硬编码 127.0.0.1），
      在**调度容器内必然连不上库** —— 本批已改走 scripts/pgconn.py。

    增量口径：默认回溯 ``FACTOR_VALUE_LOOKBACK_DAYS``（默认 30）天，UPSERT 幂等。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "compute_factor_value.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return
    lookback = os.getenv("FACTOR_VALUE_LOOKBACK_DAYS", "45")
    since = os.getenv("FACTOR_VALUE_SINCE") or (
        datetime.now() - timedelta(days=int(lookback))).date().isoformat()
    # ★ 2026-11-06 部署修正：脚本的 --until 默认值是 "2026"，而 factor_ic_scan._ymd
    #   会把「年」展开成 2026-01-01 → SQL 变成 bucket >= <since> AND bucket < 2026-01-01
    #   → **恒空**（A 组自 2026 年起永远 0 行，这就是它从没被调度过的第二重根因）。
    #   显式传「明天」（含当日），不改脚本默认值（避免影响其他按「年」语义调用它的脚本）。
    until = os.getenv("FACTOR_VALUE_UNTIL") or (
        datetime.now() + timedelta(days=1)).date().isoformat()
    cmd = [_sys.executable, str(script), "--groups", "A", "--since", since,
           "--until", until]
    logger.info(f"[scheduler] factor_value(A) start since={since}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        logger.info(f"[scheduler] factor_value(A) exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-400:]}")
        _require_subprocess_success(proc, "factor_value(A)")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] factor_value(A) timeout>3600s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] factor_value(A) failed: {e}")
        raise


def _factor_value_b_job() -> None:
    """B 组（基本面）+ C 组（基差时序）因子日计算。

    ★ 2026-11-06 接线：B 组 11 个因子（basis_rate_z / member_net_z /
      member_ls_z / member_trend_z / vol_concentration_z / inventory_z /
      warehouse_receipt_z / roll_yield_z / spot_mom_z / structure_slope_z /
      cross_rank_z）实测同样停在 2026-09-30 —— 与 A 组同因（脚本未被调度）。
      其中 member_* / vol_concentration_* 的**唯一上游** member_position_rank_summary
      也停在 09-30（其生产者 collect_member_rank_summary.py 从未被调度），
      故本作业排在 17:45 的汇总作业**之后**（18:00）。

    C 组为 §18.5 M6a ``basis_factors`` 派生的两个新因子（迁移 049 注册）。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "compute_factor_value.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return
    lookback = os.getenv("FACTOR_VALUE_LOOKBACK_DAYS", "45")
    since = os.getenv("FACTOR_VALUE_SINCE") or (
        datetime.now() - timedelta(days=int(lookback))).date().isoformat()
    until = os.getenv("FACTOR_VALUE_UNTIL") or (
        datetime.now() + timedelta(days=1)).date().isoformat()
    cmd = [_sys.executable, str(script), "--groups", "B,C", "--since", since,
           "--until", until]
    logger.info(f"[scheduler] factor_value(B,C) start since={since}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        logger.info(f"[scheduler] factor_value(B,C) exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-400:]}")
        _require_subprocess_success(proc, "factor_value(B,C)")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] factor_value(B,C) timeout>3600s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] factor_value(B,C) failed: {e}")
        raise


def _collect_member_rank_summary_job() -> None:
    """会员持仓排名汇总（member_position_rank_summary）。

    ★ 2026-11-06 接线：此前**从未被调度** → 上游 summary 停更到 2026-09-30
      （82245 行），连带 B 组 member_net_z / member_ls_z / member_trend_z /
      vol_concentration_z 四个因子全部停更。

    依赖链：rank_position（17:30，产出 member_position_rank）→ 本作业（17:45）
      → factor_value(B,C)（18:00）。**排在上游之后**是硬约束：提前跑只会
      拿旧数据重算一遍（幂等但无意义）。

    另一处根因：该脚本原先 ``os.environ["PGPASSWORD"]``（下标取值）在容器内
    **必然 KeyError** → 本批已改走 scripts/pgconn.py。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "collect_member_rank_summary.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return
    cmd = [_sys.executable, str(script)]
    logger.info("[scheduler] collect_member_rank_summary start")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        logger.info(f"[scheduler] collect_member_rank_summary exit={proc.returncode} "
                    f"tail={(proc.stdout or '')[-400:]}")
        _require_subprocess_success(proc, "collect_member_rank_summary")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] collect_member_rank_summary timeout>1800s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] collect_member_rank_summary failed: {e}")
        raise


def _factor_freshness_job() -> None:
    """因子级新鲜度巡检 + **自动补算**（每日 19:30）。

    ★ 2026-11-07 新增（用户诉求：因子数据每天采集/调用）
      ----------------------------------------------------
      事故背景：`app/ops/alerting.py::_check_freshness` 是**表级**检查（只看
      ``factor_value`` 整表的 max(trade_date)）⇒ **发现不了「某个因子停更」**。
      实测：22 个已注册因子里 16 个停在 **2026-09-30**，而整表 max 是 11-06
      （v1v6 的 4 个新因子在更新）⇒ **表级巡检一直显示「正常」，断更 40 天无人发现**。
      这正是本项目「开关看似生效、实则静默空转」的又一例。

    本作业做三件事：①**因子级**新鲜度（逐个 factor_registry.factor_id 查 max）
      ②断供则**按组自动补算**（幂等 UPSERT；`f_atr_pctile` 需要 250 交易日历史，
      补算时自动放宽到 420 自然日）③补后仍断供 → **硬告警**。
      排在 19:10 collect_roll_yield 之后、20:00 pre_night 之前（依赖链末端）。
    """
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "factor_freshness_check.py"
    if not script.exists():
        logger.error(f"[scheduler] 找不到脚本 {script}")
        return
    cmd = [_sys.executable, str(script)]
    logger.info("[scheduler] factor_freshness start")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5400)
        out = (proc.stdout or "")[-2500:]
        logger.info(f"[scheduler] factor_freshness exit={proc.returncode}\n{out}")
        # exit=1 = 有因子仍断供（脚本内部已发硬告警），是业务状态不是脚本崩溃；
        # 其余非 0 一律 raise，否则 ops.scheduled_task_run 会记成 success。
        _require_subprocess_success(proc, "factor_freshness", tolerated=(1,))
        if proc.returncode == 1:
            logger.warning(f"[scheduler] factor_freshness 有因子仍断供（已告警）: "
                           f"{(proc.stderr or '')[-400:]}")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] factor_freshness timeout>5400s")
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] factor_freshness failed: {e}")
        raise


def _archive_nontradable_job() -> None:
    """S5：非白名单历史月度归档（CL-20261107-01）。

    每月 1 日 03:20 以 subprocess 调 ``scripts/ops/archive_nontradable.py``，
    把「上次水位 → 现在」的非白名单行增量导出到 ``/Docker/qhyc_archive/nontradable``。
    水位线落 ``l3_ref.nontradable_archive_log``，``(table_name, batch_key)`` 唯一，
    失败重跑不会重复导出。

    ⚠ **本作业不删任何数据**。方案 v3 / D1 定案是「只导出不删，观察 1 个月」——
    删除不可逆，且 L0 分钟是唯一可再生源，删了就只能靠归档还原。
    删除必须由用户单独拍板，不在本作业职责内。

    选 03:20 的理由：早于 06:30 的权重月更与日间采集，磁盘 IO 最空；
    且月度归档是纯读操作，与分钟管线（:07/:37）不冲突。
    """
    import sys as _sys

    script = _scripts_dir() / "ops" / "archive_nontradable.py"
    if not script.is_file():
        logger.error(
            f"[scheduler] 找不到归档脚本 {script} —— 本月归档未执行"
            "（典型原因：scripts/ops 未随镜像/仓库同步）")
        return
    batch = datetime.now(_SH_TZ).strftime("%Y-%m")
    cmd = [_sys.executable, str(script), "--batch-key", batch]
    logger.info(f"[scheduler] archive_nontradable start: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        logger.info(
            f"[scheduler] archive_nontradable exit={proc.returncode} "
            f"batch={batch} tail={(proc.stdout or '')[-600:]}")
        _require_subprocess_success(proc, "archive_nontradable")
    except subprocess.TimeoutExpired:
        logger.warning("[scheduler] archive_nontradable timeout>7200s")
        raise
    except Exception:  # noqa: BLE001
        logger.exception("[scheduler] archive_nontradable failed")
        raise


def _inventory_job() -> None:
    """库存 / 仓单自动采集（决策 2，周频周五，akshare futures_inventory_em）。

    覆盖全部主连品种；单品种失败隔离，不阻塞其余。
    """
    logger.info("[scheduler] inventory collect start")
    try:
        from app.ingest import inventory as INV

        settings = get_settings()
        if not settings.inventory_config.enabled:
            # 采集类作业关闭必须告警：静默 skip 会让 inventory 数据断供（曾发生同类事故）
            logger.warning(
                "[scheduler] inventory 已被配置关闭（inventory.enabled=false），本次跳过采集；"
                "若非有意停采请检查 config/cloud.yaml 与 app/core/config.py 的默认值")
            return
        products = [spec.product for spec in settings.main_contracts]
        with session_scope() as s:
            repo = TaskRepository(s)
            run = repo.start("inventory", label="weekly")
            try:
                stats = INV.collect_inventory_em(s, products)
                repo.finish(run, "success", str(stats))
                logger.info(f"[scheduler] inventory done: {stats}")
            except Exception as e:  # noqa: BLE001
                repo.finish(run, "failed", str(e))
                logger.exception("[scheduler] inventory failed")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] inventory job error: {e}")


def _spot_basis_job() -> None:
    """基差 / 现货自动采集（决策 2，日频，akshare futures_spot_price_daily）。

    每轮回填空品种最近 window_days 天增量窗口；products=None 拉全品种。
    """
    logger.info("[scheduler] spot_basis collect start")
    try:
        import datetime as _dt

        from app.ingest import spot_basis as SB

        settings = get_settings()
        if not settings.spot_basis_config.enabled:
            # 同 inventory：采集类作业关闭必须告警，不得静默 skip
            logger.warning(
                "[scheduler] spot_basis 已被配置关闭（spot_basis.enabled=false），"
                "本次跳过采集；pipeline readiness 依赖 spot_basis 新鲜度，"
                "若非有意停采请检查 config/cloud.yaml 与 app/core/config.py 的默认值")
            return
        end = _dt.date.today()
        start = end - _dt.timedelta(days=settings.spot_basis_config.window_days)
        with session_scope() as s:
            repo = TaskRepository(s)
            run = repo.start("spot_basis", label="daily")
            try:
                # ★ CL-20261118-01：17:10 时 akshare 当日数据可能尚未发布。
                # 主作业不 fail-loud（否则每个发布偏晚的交易日都误报），但必须把
                # 「当日 0 行」显式写进流水 message，不许再以静默 success 掩盖。
                # 真正的兜底与硬失败判据在 20:30 的 daily_derived_reconcile。
                stats = SB.collect_spot_basis(s, start, end, products=None)
                today_rows = int(stats.get("today_rows", 0))
                # 周末/节假日「当日 0 行」是合法的，不许记 WARN 制造噪音。
                # 交易日真源 futures_rule（禁止 weekday 猜测，CL-20261107-18）。
                is_trade_day = bool(s.execute(
                    text("SELECT EXISTS(SELECT 1 FROM futures_rule "
                         "WHERE trade_date = :d)"), {"d": end}).scalar())
                if today_rows == 0 and is_trade_day:
                    repo.finish(run, "success",
                                f"{stats} | WARN 当日 0 行，待 20:30 "
                                "daily_derived_reconcile 收敛（CL-20261118-01）")
                    logger.warning("[scheduler] spot_basis 当日 0 行（上游晚发布），"
                                   "由 20:30 收敛作业兜底: {}", stats)
                else:
                    repo.finish(run, "success", str(stats))
                logger.info(f"[scheduler] spot_basis done: {stats}")
            except Exception as e:  # noqa: BLE001
                repo.finish(run, "failed", str(e))
                logger.exception("[scheduler] spot_basis failed")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"[scheduler] spot_basis job error: {e}")

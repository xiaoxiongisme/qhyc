# -*- coding: utf-8 -*-
"""misc 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _c_5m_bar_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """逐品种 bar_5m 必须追平该品种 minute_bar 的「最后一根已收完桶」。

    CL-20261121-04：合成作业的聚合 max 追平校验会被一个活跃品种"代表"过去，
    CU888/SC888 停更 14 天照样全绿。这里按策略池逐 symbol 比对，且拒绝
    bar 标签跑到已收完桶之后（在途半截桶）。

    ★ 2026-12-14（CL-20261214-13）：期望桶改为「**已收盘且留足合成宽限**的最后一根」。
    旧式把 ``max(minute_bar.ts)`` 所在桶当「已收完桶」，但 09:10:0x 写的是 09:10 分钟的
    **在途**分钟行，其所属 5m 桶要到 09:15:00 才收盘 → 每个 5 分钟边界后必有 4 分钟
    结构性假红（实测 2026-12-11 09:10 对 UR888 期望 09:10、实际 09:05，同日 22:02
    全量 PASS）。现口径：``exp = min(floor5(minute_bar.max), floor5(now-180s)-5min)``
    —— 只要求「收盘满 180s 且分钟层已支撑」的桶，跨边界不再必然红，同时保留真落后检测。
    """
    try:
        rows = c.rows("""
            WITH p(symbol) AS (VALUES """ + ",".join(f"('{s}')" for s in FIVE_MIN_POOL) + """),
            m AS (SELECT p.symbol, max(b.ts) AS ts FROM p
                  LEFT JOIN public.minute_bar b ON b.symbol = p.symbol
                      AND b.ts >= now() - interval '3 days' GROUP BY 1),
            k AS (SELECT p.symbol, max(b.bucket) AS bk FROM p
                  LEFT JOIN l1_mkt.bar_5m b ON b.symbol = p.symbol
                      AND b.bucket >= now() - interval '3 days' GROUP BY 1)
            SELECT p.symbol, m.ts, k.bk
            FROM p JOIN m USING(symbol) JOIN k USING(symbol)
            WHERE m.ts IS NULL OR k.bk IS NULL
               OR k.bk <> date_trunc('hour', m.ts)
                    + floor(extract(minute from m.ts)::int / 5) * interval '5 minutes'
            ORDER BY 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
            "查询失败", f"{type(exc).__name__}: {str(exc)[:180]}"

    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz

    def _floor5(dt):
        return dt.replace(minute=(dt.minute // 5) * 5, second=0, microsecond=0)

    def _aware(dt):
        return dt if getattr(dt, "tzinfo", None) else dt.replace(tzinfo=_tz.utc)

    # ★ 2026-12-15（CL-20261215-07）：期望基准与容差口径三次修正后定稿。
    # 旧口径 now-180s-5min（"理论实时"）：合成作业按 :07/:37 跑 → 守卫 :20 跑时
    # :10 桶必然未合成（结构性假红；09:20 实测 FG888/MA888 bar=09:05 vs 期望 09:10）。
    # 改锚合成水位后仍假红：合成器**写在途桶**，水位领先已收完桶一根
    # （14:23 实测 MA888 bar=14:05 vs 水位 14:15）。
    # 定稿口径（与在途状态、时段、与日历都无关）：
    #   exp = 该品种分钟层已支撑的最后一根桶；
    #   bar 滞后 ≤ 30 分钟（= 合成作业一轮节奏，6 格）→ 不红（正常中间态）；
    #   bar 滞后 > 30 分钟 → 真落后，红；
    #   合成停摆（分钟层领先水位 > 75 分钟）→ 独立判红（避免"水位停摆→全绿"）；
    #   水位落后于已产出 bar > 10 分钟 → 水位记账滞后，红。
    try:
        now = _dtm.now(_tz.utc)
    except Exception:  # noqa: BLE001
        now = None
    if now is None:
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", "时钟不可用", ""
    try:
        water = c.scalar(
            "SELECT covered_until FROM ops.bar_synth_watermark WHERE key = 'l1_bar_synth'")
    except Exception:  # noqa: BLE001
        water = None
    try:
        # 最后一根「已收盘且过合成宽限」的桶（保留为水位缺失时的兜底基准）
        ref = _floor5(now - _td(seconds=180)) - _td(minutes=5)
    except Exception:  # noqa: BLE001
        ref = None
    if water is None:
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
            "合成水位缺失", "ops.bar_synth_watermark 无 l1_bar_synth 行 → 合成作业异常"
    w_rows = _aware(water)
    # 「合成水位停滞」改用**与日历无关**的双锚判定（CL-20261215-07 修正）：
    #   A. 水位落后于**已实际产出**的 bar 超过 10 分钟 → 水位记账滞后（FAIL）；
    #   B. 某品种的**分钟层**领先水位超过 75 分钟 → 合成作业停摆（FAIL）。
    # 为什么不按"距今多少分钟"判：午间休市（11:30-13:30）与非交易时段本来就不产
    # bar，水位不前进是正常的（2026-12-15 12:46/12:50 实测误判「停滞 73/78 分钟」）；
    # 而 is_hourly_collection_allowed 是小时线采集窗口，不含午休语义，不可直接用。
    try:
        max_bar = c.scalar("SELECT max(bucket) FROM l1_mkt.bar_5m")
    except Exception:  # noqa: BLE001
        max_bar = None
    if max_bar is not None:
        mb = _aware(max_bar)
        if _floor5(mb) - w_rows > _td(minutes=10):
            return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
                "合成水位落后于已产出的 bar", \
                f"bar_5m 最新={mb:%Y-%m-%d %H:%M} 而水位 covered_until={w_rows:%Y-%m-%d %H:%M}（差>10min）→ 水位记账滞后"
    # CL-20261124-02：合成器 DO UPDATE 写在途桶（bar 领先已收完桶）属正常中间态：
    # 不可出信号，但不算 block 故障。扫描器已由 require_fresh_safe 跳过这类品种。
    in_progress = []
    hard_bad = []
    for r in rows:
        sym, mts, bk = r[0], r[1], r[2]
        if mts is None or bk is None or ref is None:
            hard_bad.append((sym, mts, bk, ref))
            continue
        m_rows = _aware(mts)
        # 期望桶 = 该品种**分钟层已支撑**的最后一根（与在途状态无关）。
        # 容差 6 格 = 30 分钟 = 合成作业 minute_and_bars 的一轮节奏（:07/:37）：
        # 合成只在 :07/:37 跑两轮，期间分钟层会继续走（:40/:45/:50/:55…），
        # 而 bar_5m 停在上一轮写到的桶 → 固有滞后最大可达 5~6 格，属正常中间态。
        # 合成器还会在 :37 写入**在途桶**（水位领先已收完桶一根），所以水位不能直接
        # 当期望桶用（2026-12-15 14:23 实测 MA888 bar=14:05 vs 水位 14:15 假红）。
        # 真落后 = 滞后超过一整轮合成节奏；停摆 = 由下面的双锚 B 单独判定。
        exp = _floor5(m_rows)
        bk_f = _floor5(bk)
        # 合成停摆双锚 B：分钟层已领先水位 75 分钟以上 → 水位根本没跟着分钟走
        # （必须在"追平判定"之前独立评估，否则会被 continue 跳过）
        if _floor5(m_rows) - w_rows > _td(minutes=75):
            hard_bad.append((sym, mts, bk, f"分钟层 {_floor5(m_rows):%m-%d %H:%M} 领先水位 75min+"))
            continue
        if bk_f >= exp - _td(minutes=30):
            if bk_f < exp:
                in_progress.append((sym, mts, bk, exp))
            continue
        hard_bad.append((sym, mts, bk, exp))
    # CL-20261124-04：不再单独 logger.info —— 本文件无 logger 定义，
    # 盘中 in_progress 非空时会 NameError；在途数量已在下方返回值 observed 中。
    if hard_bad:
        bad = ", ".join(f"{r[0]}(bar={r[2]}, expected={r[3]})" for r in hard_bad[:6])
        return False, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
            f"异常 {len(hard_bad)} 个", bad + " → 5m 策略必须跳过（CL-20261121-04）"
    return True, "策略池 10 品种 bar_5m 逐品种追平已收完桶", \
        f"{len(FIVE_MIN_POOL)}/{len(FIVE_MIN_POOL)} 追平(在途{len(in_progress)}, 基准桶={ref:%H:%M})", ""


def _c_5m_bar_grid(c: Ctx) -> tuple[bool, str, str, str]:
    """5m 桶标签必须落在 5 分钟网格（含时区），杜绝半截桶被当成完整 K 线。"""
    try:
        bad = c.scalar("""
            SELECT count(*) FROM l1_mkt.bar_5m
            WHERE symbol = ANY(:syms) AND bucket >= now() - interval '14 days'
              AND (extract(minute FROM (bucket AT TIME ZONE 'Asia/Shanghai'))::int % 5 <> 0
                   OR extract(second FROM bucket) <> 0)
        """, syms=list(FIVE_MIN_POOL))
    except Exception as exc:  # noqa: BLE001
        return False, "策略池 bar_5m 标签全在合法网格", "查询失败", f"{type(exc).__name__}"
    n = int(bad or 0)
    return n == 0, "策略池 bar_5m 标签全在合法网格", f"非法标签 {n} 根", \
        ("" if n == 0 else f"{n} 根非网格标签 → CL-20261121-04 完备性门失效")


def _c_5m_freshness_isolated(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-08：扫描新鲜度门逐品种隔离，严格门与独立数据守卫仍保留。"""
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    safe = gate[gate.find("def require_fresh_safe"):gate.find("def load_minute_max")]
    strict = gate[gate.find("def require_fresh("):gate.find("def require_fresh_safe")]
    checks = {
        "safe_no_raise": "raise BarFreshnessError" not in safe,
        "safe_warns_each": "for row in rows" in safe and "logger.warning" in safe,
        "safe_returns_ok_only": "return [r.symbol for r in checked if r.ok], checked" in safe,
        "runner_uses_safe": "require_fresh_safe(" in runner,
        "strict_gate_kept": "raise BarFreshnessError" in strict,
        "independent_guard_kept": "def _c_5m_bar_fresh" in guard_source(),
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 扫描新鲜度门逐品种隔离且严格门保留", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_gate_index_layer(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-02：新鲜度门按层取分钟 + 盘中时段跨零点判据正确。

    实证 2026-12-15：日盘 09:00-16:00 共 75 条 ERROR、夜间每 5 分钟 27/76
    「XXXX8888:NO_MINUTE」刷屏。根因：load_minute_max 只查 public.minute_bar
    （仅 continuous 层），scope 里指数符号恒无分钟；且 in-session 判据
    `(st<=now<et) or (nd and (now>=st or now<et))` 对 next_day_flag=t 但
    非跨零点时段（21:00-23:00）恒真。本断言锁住两处修复 + 指数层有近期数据。
    """
    label = "5m 新鲜度门指数层分层取值且跨零点时段判据正确"
    gate = _5m_src("app", "data", "bar5m_gate.py")
    synth = _5m_src("app", "ingest", "synthesizer.py")
    checks = {
        "gate.index_sql": "_INDEX_MINUTE_SQL" in gate
                          and "layer = 'index' AND symbol = ANY(:syms)" in gate,
        "gate.splits_8888": 'str(s).endswith("8888")' in gate,
        "synth.wrap_window": "(st <= _now < et) if et > st" in synth,
        "synth.next_day_guard": "nd and (_now >= st or _now < et)" in synth,
    }
    try:
        n = int(c.scalar(
            "SELECT count(DISTINCT symbol) FROM l0_raw.minute_bar "
            "WHERE layer='index' AND ts > now() - interval '3 days'") or 0)
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    checks["index_layer_recent_symbols"] = n > 0
    bad = [k for k, v in checks.items() if not v]
    return not bad, label, \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f", idx_syms={n}", \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_complete_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """完备性门必须真实接线：判定模块存在、扫描器调用、守卫逐品种（防建了没人读）。"""
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    checks = {
        "gate.complete_bucket": "def complete_bucket" in gate,
        "gate.require_fresh": "def require_fresh" in gate,
        # CL-20261124-02：扫描器改用 require_fresh_safe（跳过在途桶），
        # 严格版 require_fresh 仍在门模块中保留，供严格口径调用方使用。
        "runner.calls_gate": "require_fresh_safe(" in runner,
        "gate.has_safe": "def require_fresh_safe" in gate,
        "guard.per_symbol": "FIVE_MIN_POOL" in guard_source(),
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 完备性门存在且被扫描器真实调用", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_exit_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """5m 离场口径（CL-20261129-02）：fixed 模式 1R≙3ATR/TP1.5R/tp1禁用（白盘逐字不变）；
    evx 模式（S2）1.75ATR初损+2ATR吊灯+1ATR保本、无止盈。两条路径必须同时在线且互斥。"""
    src = _5m_src("app", "strategies", "five_min", "engine.py")
    checks = {
        "r_unit_sl_atr": bool(re.search(r"sl_atr\s*\*\s*self\.atr", src)),
        "fixed_tp_1_5r": "return self.tp_atr / self.sl_atr" in src,
        "tp1_disabled": '"tp1_r": None' in src,
        "risk_lots": bool(re.search(r"risk_r\s*/\s*\(sl_atr\s*\*\s*atr\s*\*\s*mult\)", src)),
        # EVX 分支（CL-20261129-02）真实存在且互斥
        "evx_mode_branch": 'exit_mode == "evx"' in src,
        "evx_no_tp": '"tp2_r": None' in src,
        "evx_trail": "trail_atr" in src and "be_atr" in src,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 离场口径 fixed(1R=3ATR/TP1.5R) + evx(吊灯+保本) 双路互斥", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("口径漂移：" + ",".join(bad) + " → fixed 误改或 EVX 分支缺失" if bad else "")


def _c_5m_limit_order(c: Ctx) -> tuple[bool, str, str, str]:
    """price_type 必须贯穿 API → DB → payload；DB 未迁移且开关关闭时记为待办通过。"""
    api = _5m_src("app", "api", "routers", "execution.py")
    runtime = _5m_src("app", "execution", "execution_runtime.py")
    checks = {
        "api_field": 'price_type: str = Field("LIMIT"' in api,
        "payload": '"price_type": order.get("price_type") or "LIMIT"' in runtime,
    }
    bad = [k for k, v in checks.items() if not v]
    db_state = "列未迁移"
    try:
        rows = c.rows("""
            SELECT column_default FROM information_schema.columns
            WHERE table_schema='public' AND table_name='execution_order'
              AND column_name='price_type'
        """)
        if rows:
            db_state = f"列存在 default={rows[0][0]}"
            if "LIMIT" not in str(rows[0][0] or ""):
                bad.append("db_default_not_limit")
        elif _5m_switch(c, "five_min_pool_position_enabled"):
            bad.append("migration_083_pending_while_switch_on")
    except Exception as exc:  # noqa: BLE001
        db_state = f"查询失败 {type(exc).__name__}"
    return not bad, "限价单 price_type 全链路（API/DB/payload）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + ";" + db_state, \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_exec_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """上线门禁：开关打开时 EXECUTION_ENABLED=1 且 broker 不能是 sim。"""
    api = _5m_src("app", "api", "routers", "execution.py")
    on = _5m_switch(c, "five_min_pool_position_enabled")
    enabled = os.getenv("EXECUTION_ENABLED", "0") == "1"
    broker = os.getenv("EXECUTION_BROKER", "sim").lower()
    wired = "def _require_enabled" in api and "503" in api
    obs = (f"5m_switch={'on' if on else 'off'} EXECUTION_ENABLED={enabled} "
           f"broker={broker} gate_wired={wired}")
    if not on:
        return wired, "5m 实盘门禁存在；策略未启用", obs + "（未启用，允许 sim）", \
            ("" if wired else "_require_enabled 丢失")
    bad = []
    if not enabled:
        bad.append("EXECUTION_ENABLED!=1")
    if broker in ("sim", "simnow", "paper"):
        bad.append("broker=sim（不可真盘下单）")
    if not wired:
        bad.append("门禁未接线")
    return not bad, "5m 启用时实盘门禁与 broker 非 sim", obs, ";".join(bad)


def _c_5m_schedule_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """调度真源一致：five_min_scan 作业一旦注册，DB/代码/函数三处必须齐。

    CL-20261123-02 修正：原实现有两个缺陷——
      1) 只在实盘开关 open 时才校验，导致 sim 作业注册后守卫仍显示"尚未注册"；
      2) SQL 查 ``job_id`` 列（不存在，真列是 ``task_id``），异常被吞后 db_job 恒 N。
    现改为：只要三处任一出现 five_min_scan 痕迹（DB 行 / JobSpec / 函数），
    就要求三处齐全；三处都没有返回 fail-closed（G-2 起不再真空放行）。实盘开关语义由 5M-EXEC-GATE 管。
    """
    from app.scheduler_jobs import build_job_registry as _bjr
    jobs = {j.job_id for j in _bjr()}
    sched = _5m_src("app", "scheduler.py")
    try:
        rows = c.rows("SELECT enabled, schedule FROM ops.scheduled_task "
                      "WHERE task_id = 'five_min_scan'")
    except Exception:  # noqa: BLE001
        rows = []
    checks = {
        "db_job": bool(rows),
        "job_spec": "five_min_scan" in jobs,
        "scheduler_fn": "def _five_min_scan_job(" in sched,
    }
    if not any(checks.values()):
        return False, "5m 扫描调度注册与开关一致", "三处均未注册（fail-closed）", \
            "five_min_scan 在 DB/JobCatalog/scheduler 三处均无痕迹，拒绝空集真空通过"
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 扫描作业 DB/代码/函数三处一致", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_single_pos(c: Ctx) -> tuple[bool, str, str, str]:
    """池级单持仓：开关打开时同一 pool_id 不能有两笔未终态 OPEN 单。"""
    if not _5m_switch(c, "five_min_pool_position_enabled"):
        return True, "池级单持仓闸默认关闭，现状逐位不变", "switch off", ""
    try:
        rows = c.rows("""
            SELECT pool_id, count(*) FROM execution_order
            WHERE pool_id IS NOT NULL AND action = 'OPEN'
              AND status IN ('NEW','SENT','PARTIAL','FILLED')
            GROUP BY 1 HAVING count(*) > 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "同一 5m 池最多一笔在场单", "查询失败", f"{type(exc).__name__}"
    bad = [f"{r[0]}={r[1]}" for r in rows]
    return not bad, "同一 5m 池最多一笔在场单", f"越界池 {len(bad)} 个", \
        ("；".join(bad) if bad else "")


def _c_5m_risk_r(c: Ctx) -> tuple[bool, str, str, str]:
    """单笔风险 R=500 且成本含 mult（P0 漏乘 bug 的防复发断言）。"""
    cfg = _5m_src("app", "strategies", "five_min", "indicators.py")
    eng = _5m_src("app", "strategies", "five_min", "engine.py")
    checks = {
        "r500": '"risk_r": 500.0' in cfg,
        "lots_floor": bool(re.search(r"floor\(risk_r\s*/\s*\(sl_atr", eng)),
        "cost_mult": "slip_ticks * tick * mult" in eng,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m 单笔 R=500 / 整数手 / 成本含 mult", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("漂移：" + ",".join(bad) if bad else "")


def _c_5m_sim_scan_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261123-02：5m 模拟盘必须走 sim 端点、作业复用端点、实盘开关不动。

    真实引用断言（防「端点建了没人读」与「配置漂移送单到真柜」两类静默失效）：
      * sim 端点存在且强制 channel=SIM + broker==sim 校验；
      * 扫描作业函数存在、DB 任务登记、JobSpec 三处齐；
      * 作业源码真实调用 scan_once 与 submit_sim_order（同源，非另起落单逻辑）；
      * 实盘开关 five_min_pool_position_enabled 必须仍 off（模拟盘不得打开实盘闸）。
    """
    api = _5m_src("app", "api", "routers", "execution.py")
    sched = _5m_src("app", "scheduler.py")
    from app.scheduler_jobs import build_job_registry as _bjr
    jobs = {j.job_id for j in _bjr()}
    checks = {
        "sim_endpoint": "def submit_sim_order(" in api and '@router.post("/sim/orders"' in api,
        "force_sim_channel": 'channel = "SIM"' in api and "非 sim → 拒绝模拟盘下单" in api,
        "job_fn": "def _five_min_scan_job(" in sched,
        "job_spec": "five_min_scan" in jobs,
        "uses_scan_once": "from app.strategies.five_min.runner import" in sched
                          and "scan_once(" in sched,
        "reuses_endpoint": "submit_sim_order" in sched,
        "broker_guard_in_job": "EXECUTION_BROKER" in sched and "非 sim" in sched,
    }
    try:
        rows = c.rows("SELECT enabled FROM ops.scheduled_task WHERE task_id='five_min_scan'")
        checks["db_job"] = bool(rows)
        live = c.rows(SQL_COMMON['K12'])
        checks["live_switch_off"] = bool(live) and not bool(live[0][0])
        sim_sw = c.rows("SELECT enabled FROM cfg_feature_switch "
                        "WHERE switch_key='five_min_sim_scan_enabled'")
        checks["sim_switch_registered"] = bool(sim_sw)
    except Exception:  # noqa: BLE001
        checks["db_job"] = checks["live_switch_off"] = checks["sim_switch_registered"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m 模拟盘 sim 端点/作业同源且实盘隔离", obs, \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_exit_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261124-06：5m 离场执行链路两环真实接线（防「建了没人读」）。

    真实引用断言：
      * migration 087 建 five_min_exit_plan / five_min_exit_action 两表 + 开关 + 任务；
      * 开仓作业落单成功后真实调用 persist_plan 写计划；
      * 离场作业 _five_min_exit_job 存在、DB 任务登记、JobSpec 三处齐；
      * 作业真实调用 exit_executor.decide 与 submit_sim_order(action=CLOSE)；
      * 口径未污染：exit_executor 固定 tp_r=1.5（CL-20261128-01）、tp1/time_stop/trail 置空；
      * 平仓只走 sim（EXECUTION_BROKER 非 sim fail-loud）+ 实盘池闸开关仍 off。
    """
    sched = _5m_src("app", "scheduler.py")
    from app.scheduler_jobs import build_job_registry as _bjr
    jobs = {j.job_id for j in _bjr()}
    executor = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    api = _5m_src("app", "api", "routers", "execution.py")
    # migration 全文：087 建表/任务登记 + 088 开关改名（错位避双开关冲突）
    mig = ""
    try:
        from pathlib import Path as _P
        mdir = _P(__file__).resolve().parents[2] / "migrations"
        for _mn in ("087_five_min_exit_chain.sql", "088_five_min_exit_switch_name.sql"):
            mp = mdir / _mn
            if mp.exists():
                mig += mp.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    checks = {
        "table_plan": "CREATE TABLE IF NOT EXISTS five_min_exit_plan" in mig,
        "table_action": "CREATE TABLE IF NOT EXISTS five_min_exit_action" in mig,
        "switch": "_switch_on(\"five_min_exit_sim_enabled\"" in sched,
        "switch_decoupled": "five_min_exit_sim_enabled" in mig,
        "task_seed": "five_min_exit_scan" in mig,
        "open_writes_plan": "persist_plan(sp, plan)" in sched,
        "job_fn": "def _five_min_exit_job(" in sched,
        "job_spec": "five_min_exit_scan" in jobs,
        "uses_decide": "exit_executor.decide(" in sched,
        "action_close": "action=close_action" in sched and 'close_action = "CLOSE_TODAY"' in sched,
        "reuses_sim_endpoint": "submit_sim_order(req)" in sched,
        "broker_guard": "EXECUTION_BROKER" in sched and "离场扫描 broker 非 sim" in sched,
        "caliber_tp_1_5": "abs(float(tp_r) - 1.5)" in executor,
        "tp1_disabled": '"tp1_px": None' in executor and '"rest_lots": 0' in executor,
        "sim_endpoint_exists": "def submit_sim_order(" in api,
    }
    try:
        rows = c.rows("SELECT enabled FROM ops.scheduled_task WHERE task_id='five_min_exit_scan'")
        checks["db_task"] = bool(rows)
        sw = c.rows("SELECT enabled FROM cfg_feature_switch "
                    "WHERE switch_key='five_min_exit_sim_enabled'")
        checks["db_switch"] = bool(sw)
        # 双开关错位：开关映射后的 task 名不得真实存在（否则 OPS-SWITCH-JOB-CONSIST 冲突）
        checks["switch_not_collide"] = not bool(c.rows(
            "SELECT 1 FROM ops.scheduled_task WHERE task_id='five_min_exit_sim'"))
        live = c.rows(SQL_COMMON['K12'])
        checks["live_switch_off"] = bool(live) and not bool(live[0][0])
        checks["plan_table_db"] = bool(c.rows(
            "SELECT to_regclass('five_min_exit_plan') IS NOT NULL"))
    except Exception:  # noqa: BLE001
        checks["db_task"] = checks["db_switch"] = False
        checks["live_switch_off"] = checks["plan_table_db"] = False
        checks["switch_not_collide"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m 离场执行两环接线且口径/实盘隔离", obs, \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_s2_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-02：S2 口径改成「最终策略」= W_TREND + EVX + 38 品种（用户拍板）。

    实证来源：生产库只读 216 组原子规则对拍，W_TREND|NO|EVX 为收益/回撤最优
      （IS +92,617 / OOS +112,399 / 回撤 7,588 / Calmar 5.12）。
    新口径（与旧 EB 夜盘动能逐条相反）：
      * S2_PRESET：families=trend_pullback、session=(9,15)、MACD12/27、
        sl=1.75、tp=None、exit_mode=evx、trail=2、be=1、limit_off=0；
      * S2_SYMBOLS：白名单全 38 品种（不再 EB 独有）；
      * engine/runner/exit_executor 真实消费 EVX 参数；
      * 默认白盘两族（DEFAULT_CFG）逐字不污染。
    """
    ind = _5m_src("app", "strategies", "five_min", "indicators.py")
    eng = _5m_src("app", "strategies", "five_min", "engine.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    executor = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    signals = _5m_src("app", "strategies", "five_min", "signals.py")
    # 提取 S2_PRESET 与 S2_SYMBOLS 定义体做字面断言
    preset = ind[ind.find("S2_PRESET"):ind.find("S2_SYMBOLS")] if "S2_PRESET" in ind else ""
    syms = ind[ind.find("S2_SYMBOLS"):] if "S2_SYMBOLS" in ind else ""
    syms = syms[:syms.find("def ")] if "def " in syms else syms
    checks = {
        "s2_preset": 'S2_PRESET: dict[str, Any]' in ind,
        "trend_pullback": '"families": ("trend_pullback",)' in preset,
        "session_white": '"session": (9, 15)' in preset,
        "macd_12_27": bool(re.search(r'"macd_fast":\s*12,\s*"macd_slow":\s*27', preset)),
        "sl_1_75": '"sl_atr": 1.75' in preset,
        "tp_none": '"tp_atr": None' in preset,
        "exit_mode_evx": '"exit_mode": "evx"' in preset,
        "trail_be": '"trail_atr": 2.0' in preset and '"be_atr": 1.0' in preset,
        "limit_off_0": '"limit_off_atr": 0.0' in preset,
        # 38 品种：数 S2_SYMBOLS 里的 888 代码个数
        "symbols_38": syms.count('888') == 38,
        "engine_evx_branch": 'exit_mode == "evx"' in eng,
        "runner_evx_payload": 'exit_mode = str(p.get("exit_mode"' in runner,
        "executor_evx_update": "update_evx_stop" in executor and "decide_evx" in executor,
        # CL-20261129-09 · 白盘时段门必须是半开区间 [9,15)：bar 是收盘标签，
        # 15:00 那根是当日最后一根，其 next_open 落到夜盘 21:05（跨夜跳空）。
        "session_half_open": ("(hours >= lo) & (hours < hi)" in signals
                              and "(hours <= hi)" not in signals),
        # CL-20261129-09 · 全池并发上限 10（历史峰值 9，cap=10 零扣减）。
        "max_open_10": '"max_open": 10' in preset,
        "runner_cap_wired": ("apply_open_cap" in runner
                             and "count_open_plans" in runner),
        "executor_count_open": "def count_open_plans" in executor,
        # CL-20261129-17 · 信号时效门：缺它时 sigs[-1] 会把几周前的旧信号当本轮
        # 信号反复下单（靠订单幂等兜住），并建出无人看管的裸仓（6 笔 5m-sim
        # 计划即此产物，实测多亏约 3.08 万）。两处 cfg 都必须显式写 2。
        "signal_age_gate": ("max_signal_age_bars" in runner and "age_cap" in runner
                            and ind.count('"max_signal_age_bars": 2') == 2),
        # 默认两族不被污染：仍含 macd_cross
        "default_unpolluted": '"families": ("trend_pullback", "macd_cross")' in ind,
    }
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m S2 口径（W_TREND+EVX+38品种）真接线且默认两族未污染", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_s2_exec_parity(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-04/05：S2 执行链必须与回测同源，且 EVX 计划可真实落库。"""
    from app.jobs.source_tree import get_function_source
    _root = Path(__file__).resolve().parents[2]
    fn = get_function_source(_root, "_five_min_s2_scan_job") + get_function_source(_root, "_submit_five_min_sim_order")
    helper = get_function_source(_root, "_submit_five_min_sim_order")
    api = _5m_src("app", "api", "routers", "execution.py")
    runtime = _5m_src("app", "execution", "execution_runtime.py")
    broker = _5m_src("app", "execution", "sim_broker.py")
    persistence = _5m_src("app", "execution", "persistence.py")
    executor = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    mig = ""
    try:
        from pathlib import Path as _P
        mp = _P(__file__).resolve().parents[2] / "migrations" / "099_s2_execution_parity.sql"
        if mp.exists():
            mig = mp.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    checks = {
        "intent_lots": fn.count('lots=int(it["lots"])') >= 2,
        "no_target_risk_override": "if s2_caliber:" in helper
                                   and 'lots=int(it["lots"])' in helper
                                   and "s2_caliber=True" in fn,
        "next_open_guard": "S2 fill_mode 漂移" in fn and '!= "next_open"' in fn,
        "market_order": 'price_type="MARKET"' in fn,
        "sim_slip_wired": "sim_slip_ticks=" in fn and "sim_tick_size=" in fn,
        "open_fee_contract_date": "contract=order.real_symbol, on_date=date.today()" in helper,
        "actual_fill_plan": "filled_lots = int(res.get(\"filled_lots\")" in fn
                            and "entry_px=float(fill_px)" in fn,
        "duplicate_fill_lookup": "get_fill_summary" in fn,
        "open_plan_upsert": "ON CONFLICT (signal_id) DO UPDATE SET" in executor,
        "evx_state_preserved": "THEN five_min_exit_plan.peak_px" in executor
                               and "THEN five_min_exit_plan.be_done" in executor
                               and "THEN five_min_exit_plan.cur_stop" in executor,
        "api_sim_fields": "sim_slip_ticks" in api and "sim_tick_size" in api,
        "runtime_sim_payload": '"sim_slip_ticks": order.get("sim_slip_ticks"' in runtime
                              and '"sim_tick_size": order.get("sim_tick_size")' in runtime,
        "persist_sim_fields": "sim_slip_ticks, sim_tick_size" in persistence,
        "broker_market_slip": 'ptype == "MARKET"' in broker and "sim_slip_ticks" in broker,
        "migration_tp_nullable": "ALTER COLUMN tp_px DROP NOT NULL" in mig,
        "migration_tp_mode_check": "five_min_exit_plan_tp_mode_chk" in mig,
        "migration_sim_columns": mig.count("ADD COLUMN IF NOT EXISTS sim_") == 2,
    }
    db_obs = []
    try:
        rows = c.rows("""
            SELECT is_nullable FROM information_schema.columns
            WHERE table_schema='public' AND table_name='five_min_exit_plan'
              AND column_name='tp_px'
        """)
        checks["db_tp_nullable"] = bool(rows) and rows[0][0] == "YES"
        db_obs.append(f"tp_nullable={rows[0][0] if rows else 'missing'}")
        checks["db_tp_mode_check"] = bool(c.rows("""
            SELECT 1 FROM pg_constraint
            WHERE conrelid='public.five_min_exit_plan'::regclass
              AND conname='five_min_exit_plan_tp_mode_chk'
        """))
        n_sim_cols = int(c.scalar("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema='public' AND table_name='execution_order'
              AND column_name IN ('sim_slip_ticks','sim_tick_size')
        """) or 0)
        checks["db_sim_columns"] = n_sim_cols == 2
        db_obs.append(f"sim_cols={n_sim_cols}")
        orphan = int(c.scalar("""
            SELECT count(*) FROM execution_order o
            WHERE o.pool_id='5m-s2-sim' AND o.action='OPEN'
              AND o.status IN ('FILLED','PARTIAL')
              AND NOT EXISTS (
                SELECT 1 FROM five_min_exit_plan p WHERE p.open_order_id=o.id
              )
        """) or 0)
        checks["no_orphan_filled"] = orphan == 0
        db_obs.append(f"orphan_filled={orphan}")
        mismatch = int(c.scalar("""
            SELECT count(*) FROM five_min_exit_plan p
            JOIN execution_order o ON o.id=p.open_order_id
            LEFT JOIN LATERAL (
                SELECT fill_lots AS lots, fill_price AS avg_px
                FROM execution_fill WHERE order_id=o.id ORDER BY id DESC LIMIT 1
            ) f ON true
            WHERE p.pool_id='5m-s2-sim'
              AND (p.lots <> COALESCE(f.lots,0)
                   OR abs(p.entry_px - f.avg_px) > 0.000001)
        """) or 0)
        checks["plan_matches_fill"] = mismatch == 0
        db_obs.append(f"plan_fill_mismatch={mismatch}")
    except Exception as exc:  # noqa: BLE001
        for k in ("db_tp_nullable", "db_tp_mode_check", "db_sim_columns",
                  "no_orphan_filled", "plan_matches_fill"):
            checks[k] = False
        db_obs.append(f"db_error={type(exc).__name__}")
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    if db_obs:
        obs += ";" + ",".join(db_obs)
    return not bad, "S2 手数/成交/离场计划与回测同源且 EVX 可落库", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_dt_beijing_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261130-02 · 5m 时间戳必须按北京墙钟判时段，且夜盘不出订单意图。

    实证实错（2026-11-30）：
      * DB ``bar_5m.bucket = 2026-11-27 23:00+08 close=8781``，barstore 读成
        ``15:00+00 close=8781``（pandas ``pd.read_sql`` 把 timestamptz 归一 UTC）；
      * 研究脚本 ``prod_combo_research.py:127`` 用 ``tz_localize(None)`` 得
        北京墙钟；生产 ``signals.py``/``indicators.py`` 却直接取 ``.dt.hour``
        → 白盘门 [9,15) 实际选中北京 17–23 的 bar；
      * 生产 6 笔 5m-sim 计划 signal_id 全为 13/14 点 UTC（北京 21/22 点）可证。

    真引用断言：必须看到归一函数被 indicators/signals **实际调用**、runner
    有扫描时段硬门；另用当前 DB 最新桶做一次数据级校验（防 pandas 行为漂移）。
    """
    ind = _5m_src("app", "strategies", "five_min", "indicators.py")
    sig = _5m_src("app", "strategies", "five_min", "signals.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    checks = {
        "beijing_helper": ("def beijing_naive(" in ind
                           and 'BEIJING_TZ = "Asia/Shanghai"' in ind),
        "indicators_normalized": 'd["dt"] = beijing_naive(d["dt"])' in ind,
        "trading_date_tz": "t.tz_convert(BEIJING_TZ)" in ind,
        "signals_hour_tz": 'beijing_naive(ctx["dt"]).dt.hour' in sig,
        "signals_dt_tz": 'list(beijing_naive(ctx["dt"]))' in sig,
        "runner_session_gate": (
            "def session_now_ok(" in runner
            and "trade_now = session_now_ok(now, p)" in runner
            and "if not trade_now:" in runner),
        "db_bucket_beijing": False,
    }
    try:
        import pandas as pd

        from app.strategies.five_min.indicators import beijing_naive

        raw = c.scalar("SELECT bucket FROM public.bar_5m "
                       "WHERE symbol='PP888' ORDER BY bucket DESC LIMIT 1")
        local_h = c.scalar(
            "SELECT to_char(bucket AT TIME ZONE 'Asia/Shanghai','HH24')::int "
            "FROM public.bar_5m WHERE symbol='PP888' ORDER BY bucket DESC LIMIT 1")
        if raw is not None and local_h is not None:
            got_h = int(beijing_naive(pd.Series([raw])).iloc[0].hour)
            checks["db_bucket_beijing"] = got_h == int(local_h)
    except Exception:  # noqa: BLE001 —— 数据不可判定时 FAIL，不用豁免掩盖
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m dt 按北京墙钟判时段且夜盘扫描不出订单意图", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_exit_poll_cadence(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-09：离场作业每 5 分钟轮询，与回测的 5m bar 决策粒度对齐。

    实证（2026-11-29）：离场作业原 cron 为 ``5,35 * * * *``，而分钟管线
    ``minute_and_bars`` 在 ``:07/:37`` 才落库（akshare 1min → bar_5m 视图）。
    作业恒**早于**当轮采集触发，于是每轮都在消费上一批数据，止损/吊灯的实际
    决策延迟≈30 分钟；回测里同一信号是按每根 5m bar 收盘判定离场。

    本守卫钉三处（缺一即漂移）：
      1. 代码 ``CronTrigger(minute="*/5")``，且不再出现 30 分钟写法；
      2. 任务字典 ``ops.scheduled_task.schedule='*/5 * * * *'``（频率单一真相，
         ``scheduler_resync`` 每 30 分钟用字典覆盖代码）；
      3. 字典 ``meta.switch_key`` 指向真实开关名 ``five_min_exit_sim_enabled``
         （087 旧名 ``five_min_exit_scan_enabled`` 已被 088 改名，历史漂移）。
    """
    from app.jobs.source_tree import get_job_decl_source
    # 只取本作业自己的声明块：固定窗口会把上一个作业的 :05/:35 写法带进来
    block = get_job_decl_source(Path(__file__).resolve().parents[2], "five_min_exit_scan")
    checks = {
        "job_block_found": bool(block),
        "cron_every5": 'CronTrigger(minute="*/5"' in block,
        "no_30min_cron": 'minute="5,35"' not in block,
        "db_schedule": False,
        "db_switch_key": False,
    }
    try:
        rows = c.rows("SELECT schedule, coalesce(meta->>'switch_key','') "
                      "FROM ops.scheduled_task WHERE task_id='five_min_exit_scan'")
        if rows:
            checks["db_schedule"] = str(rows[0][0] or "").strip() == "*/5 * * * *"
            checks["db_switch_key"] = str(rows[0][1] or "") == "five_min_exit_sim_enabled"
    except Exception:  # noqa: BLE001
        checks["db_schedule"] = checks["db_switch_key"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m 离场作业每 5 分钟轮询（代码/字典一致，开关名对齐）", obs, \
        ("漂移：" + ",".join(bad) if bad else "")


def _c_5m_data_cadence(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-16：bar_5m 的刷新粒度必须与 5m 决策作业同为 5 分钟。

    这是本轮改造的核心事实：``public.bar_5m`` 是 ``l1_mkt.bar_5m`` 的实体表视图，
    由 ``minute_and_bars`` 从 ``minute_bar`` 合成 —— **作业频率就是数据刷新粒度**。
    原 30 分钟节奏下，离场作业与扫描作业即使都改成 */5，读到的仍是同一批 bar，
    「止损被打穿 30 分钟才发现」依旧成立。故三处必须同频：

      1. 代码 ``minute_and_bars`` 的 ``CronTrigger(minute="*/5")``；
      2. 字典 ``ops.scheduled_task.minute_and_bars.schedule='*/5 * * * *'``
         （resync 每 30 分钟用字典覆盖代码）；
      3. 指数层 ``_extend_index_8888``：CL-20261129-16 曾限到 30 分钟一次，
        CL-20261209-02 恢复每轮；CL-20261215-10 因热路径必须无阻塞，把指数层
        扩展（≈33s、依赖全市场合约分钟）移出 */5 热路径，改由冷层窗口
        （02:45-08:50 / 12:00-13:00 / 16:00-20:00）的
        ``fetch_contract_1min.py --cold-only --with-index`` 执行。
        本守卫钉死「热路径无内联调用 + 冷脚本已接线」。

    另附：S2 扫描作业同频（*/5），否则「信号在下一轮被消费」不成立。
    """
    from app.jobs.source_tree import get_job_decl_source
    sched = _5m_src("app", "scheduler.py")

    def _block(job_id: str) -> str:
        return get_job_decl_source(Path(__file__).resolve().parents[2], job_id)

    mb = _block("minute_and_bars")
    s2 = _block("five_min_s2_scan")
    fetch = _5m_src("scripts", "fetch_contract_1min.py")
    mb_job = _5m_fn(sched, "_minute_and_bars_job")
    checks = {
        "mb_cron_every5": 'CronTrigger(minute="*/5"' in mb,
        "mb_no_30min": 'minute="7,37"' not in mb,
        # CL-20261215-10：指数层扩展（≈33s，依赖全市场合约分钟）已移出 5 分钟热路径，
        # 改由冷层窗口（02:45-08:50 / 12:00-13:00 / 16:00-20:00）的
        # fetch_contract_1min.py --cold-only --with-index 执行。热路径只留采集+合成。
        "hot_no_index_extend": (
            _5m_calls(sched, "_minute_and_bars_job", "_extend_index_8888") is False),
        "mb_hot_fast_collect": "workers=6" in mb_job and "collected_max_ts" in mb_job,
        "cold_index_wired": ("--cold-only" in fetch and "--with-index" in fetch
                             and "extend_index_8888.py" in fetch),
        "s2_cron_every5": 'CronTrigger(minute="*/5"' in s2,
        "s2_no_30min": 'minute="5,35"' not in s2,
        "db_mb_every5": False,
        "db_s2_every5": False,
    }
    try:
        rows = c.rows("SELECT task_id, schedule FROM ops.scheduled_task "
                      "WHERE task_id IN ('minute_and_bars','five_min_s2_scan')")
        d = {str(r[0]): str(r[1] or "").strip() for r in rows}
        checks["db_mb_every5"] = d.get("minute_and_bars") == "*/5 * * * *"
        checks["db_s2_every5"] = d.get("five_min_s2_scan") == "*/5 * * * *"
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "数据刷新与 5m 决策同频（*/5），指数层转冷层窗口", obs, \
        ("漂移：" + ",".join(bad) if bad else "")


def _c_5m_closed_bar_lag(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-10：策略池 bar_5m 必须在闭合桶后 90s 内追平分钟层最后一根收完桶。

    ``minute_and_bars`` 改为「闭合桶时点采集 + 6 并发 + 目标分钟短重试」后，正常
    一轮应在桶收盘后 60-90s 内完成；扫描作业另等水位就绪再评估。本守卫独立于
    5M-BAR-FRESH（30 分钟容差，防旧作业节奏假红），把「热路径不阻塞」变成数据断言：
      * 期望桶 = 该品种 minute_max 推得的最后一根已收完桶（complete_bucket）；
      * 距期望桶收盘已 >90s 而 bar_5m 仍落后 → FAIL（合成/等待链路停摆）；
      * bar 领先期望桶 1 格（在途桶）只计入 in_progress 观测；领先 >=2 格 FAIL。
    非采集时段跳过（休市不产 bar，避免午休/收盘后误判）。
    """
    try:
        from app.ingest.trading_window import is_collection_window  # noqa: PLC0415
        in_window = bool(is_collection_window())
    except Exception:  # noqa: BLE001  取不到时段判据时不跳过，按 DB 实况判
        in_window = True
    label = "策略池闭合桶 90s 内合成追平（热路径不阻塞）"
    if not in_window:
        return True, label, "非采集时段，跳过", ""
    try:
        rows = c.rows("""
            WITH p(symbol) AS (VALUES """ + ",".join(f"('{s}')" for s in FIVE_MIN_POOL) + """),
            m AS (SELECT p.symbol, max(b.ts) AS ts FROM p
                  LEFT JOIN public.minute_bar b ON b.symbol = p.symbol
                      AND b.ts >= now() - interval '3 days' GROUP BY 1),
            k AS (SELECT p.symbol, max(b.bucket) AS bk FROM p
                  LEFT JOIN l1_mkt.bar_5m b ON b.symbol = p.symbol
                      AND b.bucket >= now() - interval '3 days' GROUP BY 1)
            SELECT p.symbol, m.ts, k.bk
            FROM p JOIN m USING(symbol) JOIN k USING(symbol)
            ORDER BY 1
        """)
        now_db = c.scalar(SQL_COMMON['K07'])
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:160]}"
    if not rows:
        return False, label, "查询空结果", "策略池查询返回 0 行"
    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz
    from zoneinfo import ZoneInfo as _ZI

    _sh = _ZI("Asia/Shanghai")

    def _naive(dt):
        if dt is None:
            return None
        if getattr(dt, "tzinfo", None) is not None:
            return dt.astimezone(_sh).replace(tzinfo=None)
        return dt

    def _floor5(dt):
        return dt.replace(minute=(dt.minute // 5) * 5, second=0, microsecond=0)

    now_sh = _naive(now_db) or _dtm.now(_sh).replace(tzinfo=None)
    bad: list[str] = []
    in_prog = 0
    ok_n = 0
    max_lat = 0.0
    for r in rows:
        sym, mts, bk = str(r[0]), _naive(r[1]), _naive(r[2])
        if mts is None or bk is None:
            bad.append(f"{sym}(无分钟/bar)")
            continue
        exp = _floor5(mts)
        bkf = _floor5(bk)
        lat = (now_sh - exp).total_seconds()
        if bkf < exp:
            max_lat = max(max_lat, lat)
            if lat > 90.0:
                bad.append(
                    f"{sym}(bar={bkf:%H:%M} 落后收完桶 {exp:%H:%M} {lat:.0f}s>90s)")
            continue
        if bkf == exp:
            ok_n += 1
            continue
        if bkf == exp + _td(minutes=5):
            ok_n += 1
            in_prog += 1
            continue
        bad.append(f"{sym}(bar={bkf:%H:%M} 领先期望 {exp:%H:%M} ≥2 格)")
    obs = f"追平={ok_n}/{len(rows)} 在途={in_prog} 最大落后={max_lat:.0f}s"
    if bad:
        return False, label, obs, "；".join(bad[:6])
    return True, label, obs, ""


def _c_5m_hot_contract_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-10：热路径合约分钟必须每 5 分钟跟上（主力+离场计划 real_symbol）。

    合约抓取全市场 629 合约（70-150s/轮）移冷层后，热路径只采 S2∪默认池当前
    主力合约 + 开放离场计划 ``real_symbol``（约 50 个）。本守卫防「热层漏接导致
    离场取价/换月推断读到隔夜合约分钟」：
      1. 采集时段内，每个热路径解析出的真实合约（与 ``resolve_hot_contracts`` 同源，
         不再盲信可能停更的 ``dim_main_contract_inferred``）的最新 contract 分钟，
         与同品种 continuous 最新分钟差距 ≤15 分钟（continuous 停更的品种跳过）；
      2. 最近一个 5m 闭合桶时点之后，``ops.l0_ingest_audit`` 必须有 ``mode=hot``
         的新记录（本轮进行中留 120s 宽限；开盘首 20 分钟宽限）；
      3. 最近一次热抓取 ``diag.missing_varieties`` 必须为空（有品种解析不到主力）。
    非采集时段跳过（休市无新分钟，cold 层负责补齐）。
    """
    label = "热路径合约分钟 5m 新鲜（主力+离场计划）"
    try:
        from app.ingest.trading_window import (
            is_bucket_close_boundary, is_collection_window,
        )
        from app.ingest.contract_hot import hot_varieties
    except Exception as exc:  # noqa: BLE001
        return False, label, "导入失败", f"{type(exc).__name__}: {exc}"
    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz
    from zoneinfo import ZoneInfo as _ZI

    _sh = _ZI("Asia/Shanghai")
    now_sh = _dtm.now(_sh)
    if not is_collection_window(now_sh):
        return True, label, "非采集时段，跳过", ""

    def _aware(dt):
        if dt is None:
            return None
        if getattr(dt, "tzinfo", None) is None:
            return dt.replace(tzinfo=_tz.utc).astimezone(_sh)
        return dt.astimezone(_sh)

    vs = list(hot_varieties())
    try:
        from app.core.db import session_scope as _scope
        from app.ingest.contract_hot import resolve_hot_contracts as _resolve
        with _scope() as _s:
            contracts, diag = _resolve(_s, varieties=tuple(vs))
        targets: list[tuple[str, str]] = []
        for ct in contracts:
            sym = str(ct.get("symbol") or "").strip().upper()
            vc = str(ct.get("variety_code") or "").strip().upper()
            if sym and vc:
                targets.append((vc, sym))
        # 去重后保持稳定
        targets = sorted(set(targets))
        all_vs = sorted({v for v, _ in targets} | set(vs))
        cont_syms = [f"{v}888" for v in all_vs]
        krow = c.rows(
            "SELECT symbol, max(ts) FROM l0_raw.minute_bar "
            "WHERE layer='contract' AND symbol = ANY(:syms) "
            "AND ts >= now() - interval '2 days' GROUP BY symbol",
            syms=sorted({s for _, s in targets}))
        km = {str(s).upper(): _aware(t) for s, t in krow if t is not None}
        crow = c.rows(
            "SELECT symbol, max(ts) FROM public.minute_bar "
            "WHERE symbol = ANY(:syms) AND ts >= now() - interval '2 days' "
            "GROUP BY symbol", syms=cont_syms)
        cm = {str(s)[:-3].upper(): _aware(t) for s, t in crow if t is not None}
        hot_last = c.rows("""
            SELECT run_at, coalesce(extra->>'missing_varieties', '[]')
            FROM ops.l0_ingest_audit
            WHERE chain = 'contract' AND extra->>'mode' = 'hot'
            ORDER BY run_at DESC LIMIT 1
        """)
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:160]}"

    bad: list[str] = []
    missing_var = list(diag.get("missing_varieties") or []) if isinstance(diag, dict) else []
    if missing_var:
        bad.append(f"热主力解析缺 {len(missing_var)} 品种：{','.join(map(str, missing_var[:8]))}")
    fresh_n = recent_n = 0
    max_gap = 0.0
    for v, csym in targets:
        cont = cm.get(v)
        if cont is None:
            continue
        if (now_sh - cont).total_seconds() > 20 * 60:
            continue  # 该品种自身已收盘/停牌（非交易时段），不做热新鲜要求
        recent_n += 1
        con = km.get(csym)
        if con is None:
            bad.append(f"{v}/{csym} 无 contract 分钟")
            continue
        gap = (cont - con).total_seconds() / 60.0
        max_gap = max(max_gap, gap)
        if gap > 15.0:
            bad.append(f"{v}/{csym} contract 落后 continuous {gap:.0f}min")
        else:
            fresh_n += 1

    hm = now_sh.hour * 60 + now_sh.minute
    grace = (530 <= hm < 550) or (1250 <= hm < 1270)  # 08:50-09:10 / 20:50-21:10
    lb = now_sh.replace(second=0, microsecond=0)
    for _ in range(288):
        if is_bucket_close_boundary(lb):
            break
        lb -= _td(minutes=5)
    else:
        lb = None
    heartbeat = "skip"
    if not grace and lb is not None and (now_sh - lb).total_seconds() >= 120:
        if not hot_last:
            bad.append("ops.l0_ingest_audit 无 mode=hot 采集记录")
            heartbeat = "missing"
        else:
            audit_at = _aware(hot_last[0][0])
            miss_txt = str(hot_last[0][1] or "").strip()
            heartbeat = "ok"
            if audit_at is not None and audit_at < lb - _td(seconds=30):
                bad.append(
                    f"最近热抓取 {audit_at:%H:%M:%S} 早于最近闭合桶 {lb:%H:%M}")
                heartbeat = "stale"
            if miss_txt not in ("", "[]", "null"):
                bad.append(f"热抓取 missing_varieties={miss_txt[:120]}")
                heartbeat = "missing_var"
    elif grace:
        heartbeat = "grace"

    obs = (f"热品种={len(vs)} 合约数={len(targets)} 活跃中={recent_n} 新鲜={fresh_n} "
           f"最大落后={max_gap:.0f}min 心跳={heartbeat}")
    if bad:
        return False, label, obs, "；".join(bad[:8])
    return True, label, obs, ""


def _c_5m_minute_value_settled(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-17：源分钟非落定值必须被拦/修订，且热路径等值落定再合成。

    事故根因（2026-12-15）：新浪 ``futures_zh_minute_sina(period='1')`` 返回的
    分钟是**非落定数据**：
      1. 在途/未来分钟（实测 22:35:34 已返回 22:36 行，volume 仅 8/590）被旧
         ``_valid_minute_row``（允许 now+2min）放行；
      2. 边界分钟首次返回残值，后续几十秒~几分钟仍修订 volume/OHLC；
      3. 两链路 ``ON CONFLICT DO NOTHING`` 把首写残值永久冻结 → 日盘逐品种
         36-73/225 根分钟与源最终值不一致，bar_5m / 5m 信号失真。
    本守卫钉死修复接线：
      * 两条采集器都存在同源近期 ``DO UPDATE``（带上值差异 WHERE，跨源 keep-first）；
      * 连续采集器暴露 ``collected_symbol_ohlc``；
      * ``minute_and_bars`` 用目标分钟 OHLC 连续两轮一致判定落定（5 轮/45s 上限）；
      * 合约热路径就绪判据为 5/5 分钟齐全 + 目标 OHLC 连续两轮一致；
      * 运行时 ``minute_bar`` 不得出现未来戳行（在途行过滤真生效）。
    """
    label = "5m 分钟值落定（在途丢弃/同源修订/热路径两轮一致）"
    mc = _5m_src("app", "ingest", "minute_collector.py")
    cc = _5m_src("app", "ingest", "contract_minute_collector.py")
    sched = _5m_src("app", "scheduler.py")
    fetch = _5m_src("scripts", "fetch_contract_1min.py")
    mb_body = _5m_fn(sched, "_minute_and_bars_job")
    hot_body = _5m_fn(fetch, "_run_hot")
    checks = {
        "mc_drop_inprogress": "now_floor" in mc and "on_conflict_do_update" in mc,
        "mc_ohlc_exposed": "def collected_symbol_ohlc(" in mc,
        "mc_update_diff_guard": "is_distinct_from" in mc,
        "cc_update_diff_guard": ("DO UPDATE" in cc and "REVISION_WINDOW" in cc
                                 and "IS DISTINCT FROM EXCLUDED" in cc),
        "mb_settle_gate": ("collected_symbol_ohlc" in mb_body
                           and "settled_syms" in mb_body
                           and "attempts >= 5" in mb_body
                           and "time.sleep(2.0)" in mb_body),
        "hot_settle_gate": ("prev_target_ohlc" in hot_body
                            and "expected.issubset" in hot_body),
        "hot_retry_5": "range(1, 6)" in hot_body,
        "no_future_rows": False,
    }
    obs_f = "future_rows=?"
    try:
        r = c.rows("SELECT count(*) FROM l0_raw.minute_bar "
                   "WHERE ts > now() + interval '5 seconds'")
        n_future = int(r[0][0] or 0) if r else 0
        checks["no_future_rows"] = n_future == 0
        obs_f = f"future_rows={n_future}"
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f" {obs_f}"
    return not bad, label, obs, ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_scan_timing_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261215-10：热路径（5m 扫描/离场/采集/合成）必须无阻碍、无错位接线。

    实证 2026-12-15：``minute_and_bars`` 每轮 60-80s（串行采集 53 品种 37s +
    extend_index 33s），与 ``five_min_s2_scan`` / ``five_min_exit_scan`` 同在
    ``*/5`` 整点同秒触发 → 扫描读上一桶/在途桶，14 次整池空扫（67-72/76 品种被
    IN_PROGRESS 跳过）。本守卫钉死修复的真实接线：
      1. 闭合桶门 + 合成水位等待存在，且在 ``scan_once`` 之前（S2 与离场都接）；
      2. 等不到水位超时 fail-loud（raise），``round_done`` 干净跳过；
      3. 采集 6 并发 + 目标分钟到达短重试（``collected_max_ts``）；
      4. 热路径不再内联调 ``_extend_index_8888()``（移冷层）；
      5. 离场合约价按 ``complete_bucket`` 截断 + 回看 6 桶；
      6. 合约采集 CLI 具备 ``--hot`` / ``--cold-only`` / ``--with-index`` 与
         ``contract_hot`` 模块；
      7. 字典 ``cron_fetch_contract_hot`` 存在且 ``*/5`` 启用；
         ``cron_fetch_1min`` 冷层命令含 ``--cold-only --with-index`` 且启用。
    """
    label = "5m 热路径闭合桶定时/采集/等待/离场接线完整"
    sched = _5m_src("app", "scheduler.py")
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    fetch = _5m_src("scripts", "fetch_contract_1min.py")
    hot = _5m_src("app", "ingest", "contract_hot.py")
    tw = _5m_src("app", "ingest", "trading_window.py")
    mc = _5m_src("app", "ingest", "minute_collector.py")
    s2_body = _5m_fn(sched, "_five_min_s2_scan_job")
    exit_body = _5m_fn(sched, "_five_min_exit_job")
    mb_body = _5m_fn(sched, "_minute_and_bars_job")
    wait_pos = s2_body.find("wait_closed_bucket_ready(")
    scan_pos = s2_body.find("scan_once(")
    checks = {
        "boundary_fn": "def is_bucket_close_boundary(" in tw,
        "cold_window_fn": "def is_cold_layer_window(" in tw,
        "cold_window_0245": "165 <= hm < 530" in tw,
        "wait_fn": "def wait_closed_bucket_ready(" in gate,
        "s2_gate_wired": ("is_bucket_close_boundary(" in s2_body
                          and wait_pos >= 0 and scan_pos >= 0 and wait_pos < scan_pos),
        "s2_fail_loud": "round_done" in s2_body and "fail-loud" in s2_body,
        "exit_gate_wired": ("is_bucket_close_boundary(" in exit_body
                            and "wait_closed_bucket_ready(" in exit_body
                            and "complete_bucket(" in exit_body
                            and ("candidate_contract_buckets(" in exit_body
                                 or "range(6)" in exit_body or "range(1, 6)" in exit_body)
                            and "fail-loud" in exit_body),
        "mb_gate_wired": ("is_bucket_close_boundary(" in mb_body
                          and "workers=6" in mb_body
                          and "collected_max_ts" in mb_body),
        "mb_fast_retry": "attempts >= 5" in mb_body and "time.sleep(2.0)" in mb_body,
        "mb_no_inline_extend": (
            _5m_calls(sched, "_minute_and_bars_job", "_extend_index_8888") is False),
        "runner_closed_truncate": ("complete_bucket(" in runner
                                   and "beijing_naive" in runner),
        "collector_max_ts": "def collected_max_ts(" in mc,
        "hot_contract_module": ("def resolve_hot_contracts(" in hot
                                and "def hot_varieties(" in hot),
        "cli_hot_cold": all(x in fetch for x in (
            "--hot", "--cold-only", "--with-index", "extend_index_8888.py",
            "resolve_hot_contracts")),
        "gate_in_progress_pass": ("session is not None" in gate
                                  and "IN_PROGRESS" in gate),
        # CL-20261228-02：活跃合成轮次自适应延长等待，收掉 75s vs 约80s 周期错配
        # 的 fail-loud 假失败；僵尸 running 不算活跃，真停摆仍 fail-loud。
        "active_round_wait": ("def _active_synth_round(" in gate
                              and "active_round_timeout_sec" in gate
                              and "ops.scheduled_task_run" in gate),
        # CL-20261228-05：barstore.load(limit) 必带时间下界触发 chunk 剪枝，
        # 防 5m 热路径逐品种解压 11 年历史把 PG 打到 cgroup OOM。
        "limit_chunk_prune": ("make_interval(days => :lookback_days)" in _5m_src(
            "app", "data", "barstore.py")
            and "def _limit_lookback_days(" in _5m_src("app", "data", "barstore.py")),
        "db_hot_task": False,
        "db_cold_task": False,
    }
    try:
        rows = c.rows(
            "SELECT task_id, schedule, enabled, coalesce(target,'') "
            "FROM ops.scheduled_task "
            "WHERE task_id IN ('cron_fetch_contract_hot','cron_fetch_1min')")
        d = {str(r[0]): (str(r[1] or "").strip(), bool(r[2]), str(r[3] or ""))
             for r in rows}
        hot_row = d.get("cron_fetch_contract_hot", ("", False, ""))
        cold_row = d.get("cron_fetch_1min", ("", False, ""))
        checks["db_hot_task"] = bool(
            hot_row[0] == "*/5 * * * *" and hot_row[1] and "--hot" in hot_row[2])
        checks["db_cold_task"] = bool(
            cold_row[1] and "--cold-only" in cold_row[2]
            and "--with-index" in cold_row[2])
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, label, obs, ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_orphan_plan_free(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-17：不得残留「建了没人托管」的离场计划。

    失效模式（本项目 2026-11-29 真实发生，非假设）：
      ``five_min_exit_plan`` 里 6 笔 ``pool_id='5m-sim'`` 的计划，用 11-02~11-20
      的**旧信号**在 11-25~11-27 建仓（runner.scan_once 当时取 ``sigs[-1]`` 且无
      信号时效门），而 ``five_min_exit_sim_enabled`` 直到 11-29 16:59（CL-20261129-03）
      才打开 ⇒ 建了但没人管；5 笔击穿 init_stop 也没平，按 11-27 收盘结算
      毛浮亏 -37,950，比按止损结算的 -7,144 多亏约 **3.08 万**。

    断言（任一不满足即 FAIL）：
      1. 旧白盘池 ``5m-sim`` 无 OPEN 残留（migration 097 已清空）；
      2. 任何 OPEN 计划的 ``created_at`` 不得早于 7 天前 —— 策略最长持仓
         240 根 5m bar（≈1 个交易日），7 天足够宽松，只用来抓「挂死的僵尸计划」
         （离场作业停摆/计划没被任何作业消费）。
    """
    checks = {"no_5msim_open": False, "no_zombie_open": False}
    try:
        rows = c.rows(
            "SELECT "
            " count(*) FILTER (WHERE pool_id='5m-sim') AS orphan, "
            " count(*) FILTER (WHERE created_at < now() - interval '7 days') AS zombie "
            "FROM five_min_exit_plan WHERE status='OPEN'")
        if rows:
            orphan = int(rows[0][0] or 0)
            zombie = int(rows[0][1] or 0)
            checks["no_5msim_open"] = orphan == 0
            checks["no_zombie_open"] = zombie == 0
    except Exception:  # noqa: BLE001
        pass
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "无无人托管的离场计划残留（旧白盘池清空、无超 7 天僵尸计划）", obs, \
        ("残留：" + ",".join(bad) if bad else "")


def _c_5m_s2_scan_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-02：S2 独立扫描作业真接线（防「预设建了没人扫」与「污染白盘」）。

    实证来源：CL-20261128-02@592aad7 上线 S2 独立扫描作业；CL-20261129-02
    把 S2 口径改成最终策略后，扫描接线机制不变（仍独立作业 + pool 隔离），
    仅离场计划要写 EVX 字段。本守卫钉死：
      * 三处注册齐：DB task five_min_s2_scan / JobSpec / scheduler 函数；
      * 作业源码真实调用 scan_once(s, S2_SYMBOLS, cfg=S2_PRESET, pool_id=5m-s2-sim)
        与 submit_sim_order（同一落单端点，非另起逻辑）；
      * 独立开关 five_min_s2_sim_enabled 注册（默认 off，打开由 CL-20261129-03 控制）；
      * broker 非 sim fail-loud、信号前缀 5M-S2: 隔离、离场前缀 5M-S2-EXIT:；
      * EVX 离场计划字段真实落库（exit_mode=evx + trail/be/atr）；
      * **白盘未被污染**：_five_min_scan_job 仍传 DEFAULT_SYMBOLS、开关名未变。
    """
    import ast as _ast

    sched = _5m_src("app", "scheduler.py")
    from app.scheduler_jobs import build_job_registry as _bjr
    jobs = {j.job_id for j in _bjr()}
    checks = {
        "s2_job_fn": "def _five_min_s2_scan_job(" in sched,
        "job_spec": "five_min_s2_scan" in jobs,
        "cron_register": __import__("app.jobs.source_tree", fromlist=["has_registered_job"]).has_registered_job(Path(__file__).resolve().parents[2], "five_min_s2_scan"),
        # CL-20261129-16：新增 watch_out 后调用跨两行，改为分两段断言（口径不变）
        "passes_s2_symbols": ("scan_once(s, S2_SYMBOLS, cfg=S2_PRESET" in sched
                              and 'pool_id="5m-s2-sim"' in sched),
        "watch_out_wired": "watch_out=watch" in sched and "brief.push_near(" in sched,
        "imports_s2_preset": "from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS" in sched,
        "reuses_submit_sim": "submit_sim_order(req)" in sched,
        "switch_guard": '_switch_on("five_min_s2_sim_enabled"' in sched,
        "broker_fail_loud": "5m S2 模拟盘 broker 非 sim" in sched,
        "signal_prefix_isolated": '"signal_id": f"5M-S2:' in sched or 'signal_id=f"5M-S2:' in sched,
        "exit_prefix_isolated": "5M-S2-EXIT:" in sched,
        "pool_isolated": 'pool_id="5m-s2-sim"' in sched,
        "exit_plan_written": "build_exit_plan(" in sched and 'pool_id="5m-s2-sim"' in sched,
        # CL-20261129-02 · EVX 离场字段真实落库 + 盘中动态更新
        "evx_plan_written": 'exit_mode="evx"' in sched and "trail_atr=float(ep" in sched,
        "evx_dynamic_update": "update_evx_stop" in sched and "persist_evx_stop" in sched,
        # CL-20261202-06：白盘时段门必须在 scan_once 之前（夜盘 STALE 误报）。
        # 用 s2_fn 函数体内源码位置断言真实顺序，防「import 了但在 gate 之后」。
        "session_gate_wired": "session_now_ok(now, S2_PRESET)" in sched
        and "from app.strategies.five_min.runner import scan_once, session_now_ok" in sched,
    }
    # 白盘作业逐位不动：函数仍在，且仍传 DEFAULT_SYMBOLS（未被改成 S2_SYMBOLS）。
    checks["white_job_intact"] = "def _five_min_scan_job(" in sched and \
        "scan_once(s, DEFAULT_SYMBOLS, pool_id=\"5m-sim\")" in sched
    # AST 级：_five_min_s2_scan_job 函数体内必须真实出现 S2_PRESET/S2_SYMBOLS
    # 与 submit_sim_order 调用（防注释/字符串糊弄字面匹配）。
    try:
        tree = _ast.parse(sched)
        s2_fn = next((n for n in _ast.walk(tree)
                      if isinstance(n, _ast.FunctionDef)
                      and n.name == "_five_min_s2_scan_job"), None)
        if s2_fn is None:
            checks["ast_s2_fn"] = False
            checks["ast_s2_cfg"] = False
            checks["ast_reuse_endpoint"] = False
        else:
            checks["ast_s2_fn"] = True
            names = {x.id for x in _ast.walk(s2_fn) if isinstance(x, _ast.Name)}
            checks["ast_s2_cfg"] = "S2_PRESET" in names and "S2_SYMBOLS" in names
            checks["ast_reuse_endpoint"] = "_submit_five_min_sim_order" in names
            # CL-20261202-06：函数体内白盘门必须先于 scan_once 调用
            _body = "\n".join(sched.splitlines()[s2_fn.lineno - 1:s2_fn.end_lineno])
            checks["ast_session_gate_before_scan"] = (
                "session_now_ok(now, S2_PRESET)" in _body
                and "session_now_ok" in names
                and _body.index("session_now_ok(now, S2_PRESET)")
                < _body.index("scan_once(s, S2_SYMBOLS")
            )
    except SyntaxError:
        checks["ast_s2_fn"] = checks["ast_s2_cfg"] = checks["ast_reuse_endpoint"] = False
        checks["ast_session_gate_before_scan"] = False
    try:
        sw = c.rows("SELECT enabled FROM cfg_feature_switch "
                    "WHERE switch_key='five_min_s2_sim_enabled'")
        checks["switch_registered"] = bool(sw)
        # CL-20261129-03 打开开关后 enabled=true 属预期；守卫只要求注册，不再要求 off
        task = c.rows("""
            SELECT expected_gap_days,
                   coalesce(jsonb_array_length(meta->'symbols'), 0) AS n_sym,
                   coalesce(meta->>'exit_mode', '') AS exit_mode
            FROM ops.scheduled_task WHERE task_id='five_min_s2_scan'
        """)
        checks["db_job"] = bool(task)
        if task:
            gap, n_sym, ex_mode = task[0]
            checks["db_gap_kept"] = gap is not None            # 高频作业保留心跳
            checks["db_symbols_38"] = int(n_sym) == 38          # 口径同步：38 品种
            checks["db_exit_evx"] = str(ex_mode) == "evx"
        else:
            checks["db_gap_kept"] = checks["db_symbols_38"] = checks["db_exit_evx"] = False
    except Exception:  # noqa: BLE001
        checks["switch_registered"] = checks["db_job"] = False
        checks["db_gap_kept"] = checks["db_symbols_38"] = checks["db_exit_evx"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "5m S2 独立扫描作业真接线且白盘未污染", obs, \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_startup_recovery_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-06：启动恢复必须在真实启动链被调用，且 SIM 按进程归属隔离。"""
    rt = _5m_src("app", "execution", "execution_runtime.py")
    main = _5m_src("app", "main.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "role_policy": "def recover_on_startup" in rt and "SIM_MODES" in rt,
        "api_sim_skip": 'str(role).lower() == "api"' in rt,
        "api_wired": "recover_on_startup(role=settings.env.ROLE or \"api\")" in main,
        "scheduler_wired": "recover_on_startup(role=settings.env.ROLE or \"scheduler\")" in sched,
        "api_before_yield": main.find("recover_on_startup(role=") >= 0
                              and main.find("recover_on_startup(role=") < main.find("    yield"),
        "scheduler_before_start": sched.find("recover_on_startup(role=") >= 0
                                   and sched.find("recover_on_startup(role=") < sched.find("        sched.start()"),
        "no_auto_resubmit": "submit_order(" not in rt[rt.find("def recover_on_boot"):],
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "启动恢复在 API/scheduler 真实接线且 SIM 不跨进程回查", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_exec_cost_audit_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-07：费用来源可区分，SIM 估算落库，订单汇总跟随最新成交快照。"""
    ps = _5m_src("app", "execution", "persistence.py")
    rt = _5m_src("app", "execution", "execution_runtime.py")
    sim = _5m_src("app", "execution", "sim_broker.py")
    api = _5m_src("app", "api", "routers", "execution.py")
    bridge = _5m_src("app", "api", "routers", "execution_bridge.py")
    reporting = _5m_src("app", "execution", "reporting.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "fee_source_enum": '"actual", "estimated", "unknown"' in ps,
        "actual_not_overwritten": "WHEN execution_fill.fee_source = 'actual' THEN execution_fill.fee" in ps,
        "order_summary_latest": "UPDATE execution_order o" in ps and "max(f2.id)" in ps,
        "sim_fee_payload": '"sim_fee_per_side": order.get("sim_fee_per_side", 0.0)' in rt,
        "sim_fee_estimated": 'fee_source = "estimated" if fee is not None else "unknown"' in sim,
        "api_field": "sim_fee_per_side: float" in api,
        "bridge_actual": "fee_source=req.fee_source" in bridge and "fee_source=src" in reporting,
        "scheduler_intent_fee": "sim_fee_per_side=sim_fee" in sched and "fee_yuan_per_lot(" in sched,
    }
    try:
        cols = {r[0] for r in c.rows(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name IN ('execution_fill','execution_order')")}
        checks["db_columns"] = {"fee", "fee_source", "sim_fee_per_side"}.issubset(cols)
        mismatches = c.rows("""
            SELECT o.id FROM execution_order o
            JOIN LATERAL (
                SELECT fill_lots, fill_price, fee, fee_source FROM execution_fill
                WHERE order_id=o.id ORDER BY id DESC LIMIT 1
            ) f ON true
            WHERE o.filled_lots <> f.fill_lots
               OR o.avg_fill_price IS DISTINCT FROM f.fill_price
               OR o.fee IS DISTINCT FROM f.fee
               OR o.fee_source <> f.fee_source
            LIMIT 20
        """)
        checks["summary_consistent"] = not mismatches
    except Exception:  # noqa: BLE001
        checks["db_columns"] = checks["summary_consistent"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "费用来源与订单成交汇总闭环", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_fill_writeback_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261123-03：成交回报必须在 ACK 与查单**两个入口**都写 execution_fill。

    真实引用断言（防「save_fill 函数存在但没人调用」与「写了 fill 却没幂等键」）：
      * submit_order 的 ACK 分支调用 _record_broker_fill；
      * reconcile_order 的 FILLED/PARTIAL 分支也调用（挂单 on_tick / 重启回查入口）；
      * 幂等键由 broker_order_id + 累计手数 + 均价 合成，persistence 侧 ON CONFLICT；
      * DB 侧 UNIQUE(order_id, broker_fill_id) 约束真实存在；
      * 运行时不碰 position_sync（持仓同步默认 false，口径未变）。
    """
    rt = _5m_src("app", "execution", "execution_runtime.py")
    ps = _5m_src("app", "execution", "persistence.py")
    checks = {
        "ack_entry": "filled_saved = _record_broker_fill(order, resp)" in rt,
        "reconcile_entry": "fill_lots_saved = _record_broker_fill(order, resp)" in rt,
        "idempotent_key": "_broker_fill_id(" in rt and "broker_order_id" in rt,
        "save_call": "persistence.save_fill(" in rt,
        "db_conflict_guard": "ON CONFLICT (order_id, broker_fill_id) DO UPDATE" in ps,
        "no_position_write": "position_sync.sync_from_fill(" not in rt
                             and "from app.execution import position_sync" not in rt,
    }
    try:
        rows = c.rows(
            "SELECT 1 FROM pg_constraint "
            "WHERE conname='execution_fill_order_id_broker_fill_id_key' "
            "AND conrelid='execution_fill'::regclass")
        checks["db_unique"] = bool(rows)
    except Exception:  # noqa: BLE001
        checks["db_unique"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "成交回报 ACK/查单双入口写库且幂等", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失：" + ",".join(bad) if bad else "")


def _c_5m_s2_variety_exposure(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：S2 同品种门在扫描与最终落单两层真实接线。"""
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    exposure = _5m_src("app", "strategies", "five_min", "exposure.py")
    api = _5m_src("app", "api", "routers", "execution.py")
    pool = _5m_src("app", "strategies", "five_min", "pool_position.py")
    checks = {
        "scan_gate": 'pool_id == "5m-s2-sim"' in runner and "check_open(" in runner,
        "rebuild": "def rebuild_exposures" in exposure and "reserved.add" in exposure,
        "submit_gate": 'req.pool_id == "5m-s2-sim"' in api and "VARIETY_POSITION_BLOCKED" in api,
        "atomic_lock": "pg_advisory_xact_lock" in api and "save_order(order, session=s)" in api,
        "legacy_pool_not_enabled": "PoolPositionGuard" in api and "five_min_pool_position_enabled" in pool,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "S2 same-variety exposure gate wired at scan and submit",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_s2_time_exit(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：S2 240 根 TIME 在预设、回测、计划与调度四处同源。"""
    ind = _5m_src("app", "strategies", "five_min", "indicators.py")
    eng = _5m_src("app", "strategies", "five_min", "engine.py")
    ex = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "preset_240": '"max_bars": 240' in ind,
        "replay_shared": "bars_held=k - fill_i)" in eng and '"max_bars": cap_bars' in eng
                          and 'kind == "TIME"' in eng,
        "decision": 'return "TIME"' in ex and "int(bars_held) >= int(cap)" in ex,
        "plan_fields": '"max_bars": int(max_bars)' in ex and '"entry_bar_ts": entry_bar_ts' in ex,
        "scheduler_eval": "persist_eval(" in sched and "bars_held=held" in sched
                          and "entry_bar_ts=floor_5m(now) + timedelta(minutes=5)" in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "S2 240-bar TIME shared by replay and production",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_exit_fill_closed(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：ACK 不关计划，累计成交覆盖 remaining 才 CLOSED。"""
    ex = _5m_src("app", "strategies", "five_min", "exit_executor.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "apply_service": "def apply_close_order_state" in ex and "get_fill_summary(order_id, session=session)" in ex,
        "full_fill_only": "if remain == 0" in ex and '"state": "CLOSED"' in ex,
        "partial_stays_pending": 'if order["status"] not in ("REJECTED", "CANCELED")' in ex
                                 and "if delta > remaining" in ex,
        "terminal_partial_rejected": 'order["status"] in ("FILLED", "CLOSED")' in ex
                                     and "终态 {order['status']} 成交未覆盖剩余手数" in ex,
        "fill_avg_returned": '"avg_px": summary["avg_fill_price"]' in ex,
        "fill_idempotent": "delta = filled - already" in ex
                           and "close_order_filled_lots" in ex,
        "open_fill_reconciles": "lots_open = EXCLUDED.lots - five_min_exit_plan.exit_filled_lots" in ex,
        "plan_failure_isolated": "单计划失败不得饿死整池离场" in sched,
        "pending_state": '"state": "EXIT_PENDING"' in ex,
        "scheduler_uses_service": "apply_close_order_state(" in sched,
        "no_ack_close": "exit_executor.close_plan(" not in sched,
        "no_double_subtract": 'lots_open - int(plan.get("exit_filled_lots")' not in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "exit plan closes only after cumulative fill covers remaining",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_bucket_minute_set(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-04：完整桶必须校验五个分钟标签集合，入场/离场都调用。"""
    gate = _5m_src("app", "data", "bar5m_gate.py")
    runner = _5m_src("app", "strategies", "five_min", "runner.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "set_check": "def bucket_minute_status" in gate and "expected - actual" in gate,
        "missing_detected": '"MINUTE_SET_MISSING"' in gate,
        "entry_wired": "max_age_min=max_age_min, session=session" in runner,
        "exit_wired": "max_age_min=90, session=s" in sched and "data gate blocked" in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "5m bucket minute-set gate wired at entry and exit",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_5m_exit_real_contract_price(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-03：CLOSE 价格来自 contract 层完整桶并显式带费用/滑点。"""
    cp = _5m_src("app", "data", "contract_price.py")
    sched = _5m_src("app", "scheduler.py")
    checks = {
        "contract_layer": "layer='contract'" in cp and "len(rows) != 5" in cp,
        "exit_uses_contract": "load_contract_5m_close(" in sched,
        "market_and_slip": 'price_type="MARKET"' in sched and "sim_slip_ticks=1.0" in sched,
        "close_fee": "sim_fee_per_side=close_fee" in sched and "contract=plan[\"real_symbol\"]" in sched,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "CLOSE uses real-contract 5m price plus explicit cost",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_bridge_scope(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-02：桥接 pending/claim/report/health 必须绑定服务端作用域。"""
    b = _5m_src("app", "api", "routers", "execution_bridge.py")
    checks = {
        "scope_helper": "def _bridge_scope" in b and "def _scope_sql" in b,
        "pending_scoped": "WHERE status = 'NEW'" in b and "_scope_sql()" in b,
        "claim_scoped": "AND COALESCE(retry_count, 0) = 0" in b and "_scope_sql()" in b,
        "report_service": "reporting.apply_bridge_report" in b,
        "no_bridge_direct_write": "persistence.update_status(" not in b and "persistence.save_fill(" not in b,
        "health_scoped": '"channel": channel' in b and '"account": account' in b,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "bridge channel+account scope on every endpoint",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_fill_atomic(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-02：订单锁、累计fill、状态、持仓增量必须同事务且幂等。"""
    r = _5m_src("app", "execution", "reporting.py")
    p = _5m_src("app", "execution", "position_sync.py")
    pm = _5m_src("app", "execution", "position_manager.py")
    checks = {
        "row_lock": "get_order(order_id, session=s, lock=True)" in r,
        "same_session": r.count("session=s") >= 4,
        "previous_snapshot": "get_fill_summary(order_id, session=s)" in r,
        "delta": "delta = cumulative - previous_lots" in r and "previous_filled_lots=previous_lots" in r,
        "position_lock": "pg_advisory_xact_lock" in r,
        "position_delta": "delta = cumulative - previous" in p and "fill_lots=delta" in p,
        "regression_guard": "fill_snapshot_regression" in p and "累计成交回退" in r,
        # CL-20261206-13：订单快照价按增量加权；持仓同步必须传增量价 px，
        # 传 snapshot_px 会让 apply_fill 二次加权（旧断言固化了这个 bug，已纠正）。
        "weighted_snapshot_price": "snapshot_px = (" in r and "fill_price=px," in r,
        "sync_rejection_atomic": "成交已受理但持仓同步被拒" in r,
        "trading_day_rollover": "get_latest_position" in pm and "snapshot_date=snapshot_date" in p,
        "close_quantity_guard": "超过可平" in pm and "超过今仓" in pm and "超过昨仓" in pm,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "atomic report with cumulative snapshot delta",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_fill_idempotent(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-13：成交快照幂等键只含 broker 单号+累计手数，重复回报沿用落库均价。

    价格是派生量，绝不能进幂等键：broker 重发带不同 avg_price 时若生成新快照行，
    订单均价被覆盖但 delta=0 不触发持仓同步，账实立即分叉。
    """
    r = _5m_src("app", "execution", "reporting.py")
    p = _5m_src("app", "execution", "persistence.py")
    checks = {
        "key_no_price": 'fill_id = f"{bid}#{cumulative}"' in r,
        "no_price_in_key": "@{snapshot_px}" not in r and "@{px}" not in r,
        "duplicate_keeps_prev": 'elif delta == 0 and previous["avg_fill_price"] is not None' in r,
        "duplicate_uses_prev_px": 'snapshot_px = float(previous["avg_fill_price"])' in r,
        "incremental_semantics": "本次增量均价" in r,
        "persistence_doc_aligned": "broker 单号+累计手数" in p,
        # apply_fill 按增量价自行加权，桥报必须传 px 而非累计快照价，否则二次加权。
        "incremental_px_to_position": "fill_price=px," in r and "fill_price=snapshot_px," not in r,
    }
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "fill idempotency key excludes price; duplicate reuses stored snapshot",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_exec_bridge_fill_units(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-01 哨兵：桥接停运期不得出现「口径未对齐却已启用」的静默漂移。

    真实网关 `QhycBridge.onTrade` 上报 filled_lots=trade.volume（本次成交手数），
    而服务端 `apply_bridge_report` 把 filled_lots 当**累计**手数用（累计回退判定、
    delta 增量、FILLED 要求累计==订单手数）。多笔成交的第二笔按「本次手数」上报
    会与累计假设冲突。该契约尚未对齐，故桥接必须保持停运。

    本断言钉住「现在的行为」（不是历史流水凑数）：
      1. 网关源码不在当前工作树（停运）；
      2. execution_fill 无新幂等键（bid#cumulative，不含 @）的真实成交；
      3. 近 30 天无非 SIM 通道的成交回报（真实桥接一旦启用必落此类行）。
    任一「桥接已恢复」信号出现 → FAIL，强制先完成 filled_lots 口径对齐（CL-20261207-01）。
    服务端累计口径本身也被钉住：若有人改成「本次增量」却没同步网关，同样漂移告警。
    """
    repo = _FIVE_MIN_ROOT
    gateway = repo / "scripts" / "infinitrader" / "QhycBridge.py"
    r = _5m_src("app", "execution", "reporting.py")
    # 事实锚点：网关停运（源码已删）+ 服务端仍是累计口径 + 增量均价口径未变。
    checks = {
        "gateway_absent": not gateway.exists(),
        "server_cumulative_lots": "累计成交手数" in r
                                  and "累计成交回退" in r
                                  and "FILLED 必须累计成交全部" in r,
        "server_incremental_price": "本次增量均价" in r,
    }
    bad_src = [k for k, v in checks.items() if not v]
    # 流量锚点：新幂等键成交（bid#cumulative 无 @）= 桥接恢复的硬证据；
    # 近 30 天非 SIM 通道订单 = 真实网关回报的硬证据。二者都不该在停运期出现。
    try:
        new_key = int(c.scalar(
            "SELECT count(*) FROM execution_fill "
            "WHERE broker_fill_id NOT LIKE '%@%'") or 0)
        non_sim = int(c.scalar(
            "SELECT count(*) FROM execution_order "
            "WHERE upper(coalesce(channel,'')) <> 'SIM' "
            "AND created_at >= now() - interval '30 days'") or 0)
    except Exception:  # noqa: BLE001 —— 查询失败不伪装成 PASS
        return (False, "bridge fill units sentinel: DB probe failed",
                "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
                "数据库探测失败，无法判定桥接是否停运")
    checks["no_new_key_fills"] = new_key == 0
    checks["no_recent_non_sim"] = non_sim == 0
    bad = [k for k, v in checks.items() if not v]
    observed = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) \
               + f"; new_key_fills={new_key}, recent_non_sim={non_sim}"
    if bad:
        detail = ("桥接口径未对齐却出现启用信号（" + ",".join(bad)
                  + "）：须先按真实网关实测统一 filled_lots 本次/累计契约并加守卫，"
                    "再恢复桥接（CL-20261207-01）")
    else:
        detail = ""
    return (not bad, "bridge dormant; filled_lots units contract unresolved but gated",
            observed, detail)


def _c_exec_fill_no_orphan(c: Ctx) -> tuple[bool, str, str, str]:
    """近 30 天 FILLED/PARTIAL 订单必须在 execution_fill 有对应明细。"""
    try:
        rows = c.rows("""
            SELECT o.id, o.status FROM execution_order o
            WHERE o.status IN ('FILLED','PARTIAL')
              AND o.created_at >= now() - interval '30 days'
              AND NOT EXISTS (SELECT 1 FROM execution_fill f WHERE f.order_id = o.id)
            ORDER BY o.id
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "近30天成交订单均有成交明细", "查询失败", f"{type(exc).__name__}"
    bad = [f"id={r[0]}:{r[1]}" for r in rows]
    return not bad, "近30天成交订单均有成交明细", f"缺明细 {len(bad)} 笔", \
        ("；".join(bad[:10]) if bad else "")


def _c_flow_exec_gate(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-05：流畅策略默认隔离，不接实盘下单/生产调度，且门禁代码存在。"""
    try:
        n_on = c.scalar("SELECT count(*) FROM l3_ref.flow_params WHERE execution_enabled = true")
        n_task = c.scalar("""
            SELECT count(*) FROM ops.scheduled_task
            WHERE enabled = true AND (task_id LIKE 'flow%' OR name LIKE 'flow%')
        """)
        adp = (_REPO_ROOT / "app/strategies/flow/adapter.py").read_text(
            encoding="utf-8", errors="ignore")
        prm = (_REPO_ROOT / "app/strategies/flow/params.py").read_text(
            encoding="utf-8", errors="ignore")
        gate_ok = ("FLOW-EXEC-GATE" in adp and "assert_execution_allowed" in adp
                   and "execution_enabled: bool = False" in prm
                   and "paper_only: bool = True" in prm
                   and "require_pre_entry_proof: bool = True" in prm)
        ok = n_on == 0 and n_task == 0 and gate_ok
        return ok, "流畅策略 execution_enabled 全 false、无生产调度、门禁代码在位", \
            f"enabled_params={n_on}, flow_tasks={n_task}, gate_code={gate_ok}", (
                "" if ok else "隔离被打破：须另立CL并过事前信号关后才允许实盘启用")
    except Exception as exc:  # noqa: BLE001
        return False, "流畅策略实盘门禁", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_5m_exit_price_session_aware(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261231-01：离场合约参考价必须按真实交易会话回看，禁跨休市陈旧价。

    根因（2026-12-30 13:35 AP2705 / 2026-12-17 13:35 V2705 实证）：
    旧实现按自然时间 ``latest_dt - 5*back`` 回退 6 桶，午后首桶 13:35 时
    13:30/13:25/.../13:10 全落在 11:30~13:30 午休，空桶耗尽回看名额，
    既制造「近 6 个合约 5m 桶均不完整」结构性误报，又可能跨休市取 2 小时前
    的陈旧价发平仓单。本守卫做行为级对拍 + AST 真实接线断言，钉住新口径，
    同时保留 load_contract_5m_close 的 5/5 完整性门与 fail-loud。
    """
    label = "离场合约参考价按交易会话回看（不跨休市、不放宽 5/5 完整性门）"
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.jobs.source_tree import get_function_source
    from app.data.contract_price import candidate_contract_buckets

    sh = ZoneInfo("Asia/Shanghai")
    cases = {
        "2026-12-30 13:35": ["13:35"],                       # 午后首桶：绝不跨午休
        "2026-12-30 13:40": ["13:40", "13:35"],
        "2026-12-30 10:35": ["10:35"],                       # 小节休市后首桶
        "2026-12-30 14:05": ["14:05", "14:00", "13:55", "13:50", "13:45", "13:40"],
        "2026-12-30 23:00": ["23:00", "22:55", "22:50", "22:45", "22:40", "22:35"],
    }
    obs = {}
    bad = []
    for stamp, want in cases.items():
        dt = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=sh)
        got = [x.strftime("%H:%M") for x in candidate_contract_buckets(dt, max_buckets=6)]
        obs[stamp[5:]] = ",".join(got) or "EMPTY"
        if got != want:
            bad.append(f"{stamp}: got={got} want={want}")
    seg = get_function_source(_REPO_ROOT, "_five_min_exit_job")
    wired = ("candidate_contract_buckets(" in seg
             and "load_contract_5m_close(" in seg
             and "range(1, 6)" not in seg
             and "fail-loud" in seg)
    if not wired:
        bad.append("five_min_exit 未真实接线会话感知回看或回退自然空桶计数")
    return not bad, label, f"wired={wired} cases={obs}", (
        "；".join(bad) if bad else "")

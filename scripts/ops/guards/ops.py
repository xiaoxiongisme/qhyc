# -*- coding: utf-8 -*-
"""ops 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _c_roll_yield_zero_loud(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-15 E1：roll_yield 整日 0 行不得再记 success。

    11-09 上游 contract_daily 晚到，``save_rows([]) -> 0``，旧脚本只认
    字符串「失败」→ fails=0 → 退出码 0 → ``_require_subprocess_success`` 放行
    → ``scheduled_task_run`` 假绿。数据次日才靠续跑补回。这里做行为对拍
    （真实 ``day_written_rows``）+ 判据接线 + 调度传参三查。
    """
    label = "roll_yield 整交易日零写入必须非零退出且调度已接线"
    bad: list[str] = []
    try:
        import inspect  # noqa: PLC0415

        m = _load_script_module("_g_roll_yield_check", "scripts/collect_roll_yield.py")
        fn = m.day_written_rows
        cases = [
            ("全零", {"RB": 0, "CU": 0}, 0),
            ("正常", {"RB": 47, "CU": 0}, 47),
            ("db_fallback 字符串", {"RB": "47(db_fallback)"}, 47),
            ("双失败字符串", {"RB": "失败: Timeout"}, 0),
            ("空字典", {}, 0),
        ]
        for name, res, want in cases:
            got = fn(res)
            if got != want:
                bad.append(f"{name}: got={got} want={want}")
        src = inspect.getsource(m.main)
        if not all(k in src for k in ("--require-rows", "written == 0", "fails += 1")):
            bad.append("main() 未把 0 行接入失败计数")
        from app import scheduler  # noqa: PLC0415

        if "--require-rows" not in inspect.getsource(scheduler._collect_roll_yield_job):
            bad.append("_collect_roll_yield_job 未传 --require-rows（定义了没人用）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"导入/对拍失败 {type(exc).__name__}: {str(exc)[:150]}")
    return not bad, label, f"5 例对拍 / 违规 {len(bad)}", "；".join(bad)


def _c_factor_freshness_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-15 E2/E3：因子巡检必须看逐交易日覆盖，且断供能触发长窗口补算。

    只看 ``max(trade_date)`` 时，``f_atr_pctile`` 11-07 残留 11 行把 max 顶住，
    lag=3 不满足 ``lag > 3``，420 天补算永不触发，11-09/10 逐日 0 行无人发现。
    """
    label = "因子新鲜度巡检按交易日出覆盖判据且补算链路真实接线"
    bad: list[str] = []
    try:
        import inspect  # noqa: PLC0415
        from datetime import date, timedelta  # noqa: PLC0415

        m = _load_script_module("_g_factor_fresh_check", "scripts/factor_freshness_check.py")
        d0 = date(2026, 11, 3)
        days = [d0 + timedelta(days=i) for i in range(5)]

        def cov(vals):
            return [("f_atr_pctile", d, n) for d, n in zip(days, vals)]

        cases = [
            ("正常逐日完整", cov([80, 81, 80, 80, 79]), 1, 0),
            ("某日 0 行必报", cov([80, 81, 80, 80, 0]), 1, 1),
            ("多日 0 行必报", cov([80, 0, 80, 0, 0]), 1, 1),
            ("全窗口 0 行交表级判据", cov([0, 0, 0, 0, 0]), 1, 0),
            ("部分行可按阈值报", cov([80, 11, 80, 80, 80]), 20, 1),
            ("部分行不低于阈值不报", cov([80, 11, 80, 80, 80]), 1, 0),
        ]
        for name, rows, mn, want in cases:
            got = len(m.coverage_gaps(rows, mn))
            if got != want:
                bad.append(f"{name}: got={got} want={want}")
        if m._group_of("f_atr_pctile") != "v1v6" or "f_atr_pctile" not in m.LONG_HISTORY_FACTORS:
            bad.append("f_atr_pctile 未归入 v1v6 长窗口组，补算窗口不会放宽")

        # 集成对拍：lag=3 恰好不报，但逐日 0 行必须把它送进需补算列表。
        class _Cur:
            def __init__(self): self.sql = ""
            def execute(self, sql, params=None): self.sql = sql
            def fetchall(self):
                if "CROSS JOIN td" in self.sql:
                    return cov([80, 81, 80, 80, 0])
                return [("f_atr_pctile", date(2026, 11, 7), 137647)]
        need = m.needs_attention(_Cur(), 3, date(2026, 11, 10))
        if "f_atr_pctile" not in [x["factor_id"] for x in need]:
            bad.append("needs_attention 漏掉逐日 0 行因子（巡检盲区未修）")
        src = inspect.getsource(m.main)
        if "needs_attention" not in src or "backfill(stale" not in src:
            bad.append("main() 未接入逐日覆盖判据或补算（定义了没人用）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"导入/对拍失败 {type(exc).__name__}: {str(exc)[:150]}")
    return not bad, label, f"6 例对拍 + 集成对拍 / 违规 {len(bad)}", "；".join(bad)


def _c_mpr_exit_exemption_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261122-04：退场豁免必须真接线，且只能放过退场、不能放过坏值。

    直接 import 主守卫调用的 `_is_mpr_delivery_exit` 做六例对拍——这是对
    「豁免逻辑真实生效、且没被改宽」的真实引用断言，而非只检查源码里有
    这个函数名（防止「定义了没人用」或「条件被悄悄放宽」两类静默失效）。
    """
    label = "DCE 腰斩守卫的退场豁免真接线且坏值不放行"
    bad: list[str] = []
    try:
        from scripts.ops.guard_invariants import (  # noqa: PLC0415
            _is_mpr_delivery_exit as pred,
            _c_mpr_dce_contract_continuity as main_guard,
        )
        src = inspect.getsource(main_guard)
        if "_is_mpr_delivery_exit" not in src:
            bad.append("主守卫未调用豁免判据（定义了没人用）")
        if "future_max" not in src:
            bad.append("主守卫未把后续持仓传给豁免判据")
        cases = [
            ("L2612 退场后消失", "L2612", date(2026, 11, 17), 19321, 73257, None, True),
            ("M2612 退场后递减", "M2612", date(2026, 11, 17), 55647, 197063, 33388, True),
            ("P2705 坏值会反弹", "P2705", date(2026, 11, 6), 11955, 220849, 200792, False),
            ("PP2701 坏值会反弹", "PP2701", date(2026, 11, 6), 26249, 447868, 413880, False),
            ("临近交割但反弹", "L2612", date(2026, 11, 17), 19321, 73257, 100000, False),
            ("暴涨方向不豁免", "L2701", date(2026, 11, 17), 300000, 100000, None, False),
        ]
        for name, sym, d, sl, prev, fut, want in cases:
            got = pred(sym, d, sl, prev, fut)
            if got != want:
                bad.append(f"{name}: 期望豁免={want} 实际={got}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"导入/对拍失败 {type(exc).__name__}: {str(exc)[:150]}")
    return not bad, label, f"6 例对拍 + 真实引用 / 违规 {len(bad)}", "；".join(bad)


def _c_mpr_dce_contract_continuity(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-12：DCE 会员持仓必须**逐合约**检查规模连续性。

    ``OPS-MPR-EXCHANGE-COVERAGE`` / ``OPS-MPR-DCE-COVERAGE`` 只数品种数，
    2026-11-06 官网 87 个 DCE 合约里 11 个数值腰斩/行数不足（P2705
    long 220849→11955、PP2701 447868→26249），品种覆盖照样 16/16 PASS。
    判据：每个合约逐日 ``sum(long_pos)`` 相对**上一个有数据交易日**，
    腰斩 <0.3× 或暴涨 >3× 即违规；11-06 的坏值还会在 11-09 制造
    「暴涨 17×」的二次假象，修复后两者一并消失。

    窗口 = 近 10 天 + 事故区间 11-05~11-09（永久锚点，防靠时间衰减转 PASS）。
    只查小表 member_position_rank，不做 minute_bar 全表聚合。
    """
    label = "DCE 会员持仓逐合约规模连续（无腰斩/暴涨）"
    try:
        rows = c.rows("""
            WITH daily AS (
              SELECT trade_date, symbol, sum(long_pos) sl
              FROM l0_raw.member_position_rank
              WHERE exchange='DCE'
                AND (trade_date >= CURRENT_DATE - INTERVAL '10 days'
                     OR trade_date BETWEEN DATE '2026-11-05' AND DATE '2026-11-09')
              GROUP BY 1,2
            ),         lagd AS (
              SELECT trade_date, symbol, sl,
                     lag(sl) OVER (PARTITION BY symbol ORDER BY trade_date) prev_sl,
                     lag(trade_date) OVER (PARTITION BY symbol ORDER BY trade_date) prev_dt,
                     max(sl) OVER (
                       PARTITION BY symbol ORDER BY trade_date
                       ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING
                     ) AS future_max
              FROM daily
            )
            SELECT trade_date, symbol, sl, prev_sl, prev_dt, future_max,
                   round(sl::numeric / nullif(prev_sl, 0), 3) ratio
            FROM lagd
            -- CL-20261215-03：lag 前后两行必须时间上真正接近。窗口由
            -- 「近10天」与「11-05~11-09 锚点」拼接而成，两段之间有 28 天
            -- 缝隙：2026-12-15 起窗口滑过 12-04 后，锚点末日 11-09（EG2702
            -- sum=78749）被当成 12-07（243672）的"上一交易日" → ratio=3.09
            -- 假阳性（EG 持仓一个月涨 3 倍是真实行情）。允许 ≤12 天断档
            -- （覆盖春节 9 天休市），28 天缝隙不再参与对比。
            WHERE prev_sl > 10000
              AND (trade_date - prev_dt) <= 12
              AND (sl < prev_sl * 0.3 OR sl > prev_sl * 3.0)
            ORDER BY 1,2 LIMIT 40
        """)
    except Exception as exc:  # noqa: BLE001
        return False, label, f"查询失败 {type(exc).__name__}", str(exc)[:200]
    bad: list[str] = []
    exempt: list[str] = []
    for r in rows:
        d, sym, sl, prev, prev_dt, future, ratio = (
            r[0], r[1], r[2], r[3], r[4], r[5], r[6])
        if _is_mpr_delivery_exit(sym, d, sl, prev, future):
            exempt.append(f"{d} {sym} long={sl} prev={prev} ratio={ratio}(交割退场豁免)")
        else:
            bad.append(f"{d} {sym} long={sl} prev={prev} ratio={ratio}")
    detail = "；".join(bad[:10]) or "无"
    if exempt:
        detail += "｜豁免：" + "；".join(exempt[:5])
    return not bad, label, f"逐合约腰斩/暴涨 {len(bad)} 处（退场豁免 {len(exempt)}）", detail


def _c_daily_refresh_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """日频刷新链必须真的接通，且失败必须冒泡（CL-20261109-21）。

    `235711a` 按文件名清理「未使用脚本」时删掉了仍被
    `scripts/daily_futures_refresh.py` import 的 `refresh_main_contract_map.py`，
    而编排脚本的 main() 只 logger.error 后 return 0 → 调度器按「作业函数有没有
    抛异常」记 success，流水全绿、main_contract_map 从 11-06 静默停更。
    三项都衡量「此刻」：模块在不在、代码会不会吞异常、两表最新交易日对不对。
    """
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    mcm = root / "scripts" / "refresh_main_contract_map.py"
    if not mcm.is_file():
        bad.append("scripts/refresh_main_contract_map.py 不存在（再次被清理？）")
    refresh_src = (root / "scripts" / "daily_futures_refresh.py").read_text(
        encoding="utf-8", errors="ignore")
    if "import refresh_main_contract_map" not in refresh_src:
        bad.append("daily_futures_refresh.py 未引用 main_contract_map 步骤")
    if "raise RuntimeError" not in refresh_src:
        bad.append("daily_futures_refresh.main() 失败不抛异常 → 流水会假绿")

    exp = c.scalar("""
        SELECT max(trade_date) FROM futures_rule WHERE trade_date <= CURRENT_DATE
    """)
    # 日频刷新作业在 17:00（inventory）/ 18:10（daily_futures_refresh）跑。
    # 白天把「今天」当期望日会每天上午误报：两表本来就该等收盘后才有数。
    # 19:00 之前期望前一交易日；19:00 之后作业该跑完，仍缺就是真断更。
    # （CL-20261110-01 验收时实测 09:54 全天守卫被这条判据误判为 FAIL。）
    now_sh = c.scalar(SQL_COMMON['K07'])
    if exp is not None and now_sh.hour < 19:
        prev = c.scalar(
            "SELECT max(trade_date) FROM futures_rule WHERE trade_date < :d", d=exp)
        if prev is not None:
            exp = prev
    for tbl, col in (("main_contract_map", "trade_date"), ("inventory", "report_date")):
        got = c.scalar(f"SELECT max({col}) FROM {tbl}")
        if exp is None or got is None or got < exp:
            bad.append(f"{tbl} 最新 {got} < 期望交易日 {exp}")

    # CL-20261215-12：AO/AP/PK/CJ/LU/SC 不在 spot_basis（akshare 基差只有 50 品种），
    # 必须由 contract_universe 兜底保持 contract_daily 日更；且 main_contract_map 不能
    # 再用「历史出现过」永久豁免 OI 推断。并做逐品种新鲜度断言：凡 contract_daily
    # 近 7 天仍有更新的品种，main_contract_map 最新日不得落后全局最新日 7 天以上。
    mcm_src = mcm.read_text(encoding="utf-8", errors="ignore") if mcm.is_file() else ""
    if ("fresh_existing" in mcm_src or "| existing" in mcm_src
            or "spot_covered" not in mcm_src or "covered = spot_covered" not in mcm_src):
        bad.append("refresh_main_contract_map 的 covered 不是仅按近期 spot_basis 覆盖判定")
    cb_path = root / "app" / "ingest" / "contract_bars.py"
    cb_src = cb_path.read_text(encoding="utf-8", errors="ignore") if cb_path.is_file() else ""
    if "l3_ref.contract_universe" not in cb_src:
        bad.append("contract_bars 缺 spot_basis 未覆盖品种的 universe 合约兜底")
    try:
        stale = c.rows("""
            WITH cd AS (
              SELECT upper(product) AS product, max(trade_date) AS d
              FROM contract_daily WHERE product IS NOT NULL GROUP BY 1),
            mm AS (
              SELECT upper(product) AS product, max(trade_date) AS d
              FROM main_contract_map GROUP BY 1),
            g AS (SELECT max(trade_date) AS d FROM main_contract_map)
            SELECT cd.product, mm.d, cd.d
            FROM cd LEFT JOIN mm USING (product) CROSS JOIN g
            WHERE cd.d >= g.d - 7 AND (mm.d IS NULL OR mm.d < g.d - 7)
            ORDER BY 1
        """)
        if stale:
            bad.append("contract_daily 在更而 main_contract_map 停更: "
                       + ",".join(f"{r[0]}={r[1]}/{r[2]}" for r in stale[:8]))
    except Exception as exc:  # noqa: BLE001
        bad.append(f"逐品种新鲜度查询失败 {type(exc).__name__}: {str(exc)[:120]}")
    return not bad, "日频刷新链接通 / 失败冒泡 / 两表当日有数 / 缺基差品种不断更", (
        f"期望交易日 {exp}，模块存在={mcm.is_file()}，失败冒泡="
        f"{'raise RuntimeError' in refresh_src}，universe兜底={'l3_ref.contract_universe' in cb_src}，"
        f"违规 {len(bad)} 项"), (
        "; ".join(bad) if bad else "")


def _c_bt_run_complete(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-02：最新回测 run 必须是完整整批，或仍处于活跃写入中。

    2026-11-08 事故：B0 全量回测跑在 qhyc-api 容器内，被一次「消除 C4 漂移」
    的容器重启误杀，停在 16/50 品种。系统里没有任何断言或告警能发现，
    全靠人工挂的只读轮询 65 分钟才定位。更关键的是
    ``app/backtest/weights.py::update_model_weights`` 默认取
    「n_sym >= min_symbols_in_run(=10) 且 created_at 最新」的 run ——
    16 个品种的半成品足以冒充整批，直接污染模型权重月更。

    判据只衡量此刻，不看历史流水：
      · 参考规模 = **当前有效白名单品种数**（口径真源，ctx.whitelist）；
      · 最新 run 的 n_sym >= 0.8 × 参考规模 → 完整，PASS；
      · 否则若最后一笔写入距今 < 2 小时 → 仍在跑，PASS（不打扰进行中的回测）；
      · 否则 → 停滞的半成品，FAIL。
    代价：手工单品种验证 run 若成为最新 run 且超过 2 小时，会报 warn。
    这是刻意保留的——它同样会让权重月更取错 run，属于真实风险。
    只查 backtest_result（小表），不触碰 l0_raw 全表。

    ★ 2026-11-15（CL-20261115-01）：原参考规模取「近 90 天所有 run 的最大
    n_sym」，该窗口跨了 11-07 的品种口径收窄（53 → 38）。于是口径收窄后
    **唯一正确**的 38 品种整批被判成 71.7% 半成品，告警还建议「清理半成品
    批次」—— 照做会删掉唯一正确的回测结果。改以 ctx.whitelist（带
    effective_from/to 过滤）为真源；白名单不可用时退回旧判据，且由
    VAR-WHITELIST-NONEMPTY 单独报红，绝不静默放行。
    """
    rows = c.rows("""
        WITH runs AS (
            SELECT run_id, count(DISTINCT symbol) AS n_sym,
                   max(created_at) AS last_at
            FROM public.backtest_result
            WHERE created_at >= now() - interval '90 days'
            GROUP BY run_id
        ), ref AS (SELECT max(n_sym) AS n_max FROM runs)
        SELECT r.run_id, r.n_sym, r.last_at, f.n_max,
               extract(epoch FROM now() - r.last_at) / 3600.0 AS idle_h
        FROM runs r CROSS JOIN ref f
        ORDER BY r.last_at DESC LIMIT 1
    """)
    expected = "最新回测 run 为完整整批，或仍在活跃写入（<2h）"
    if not rows:
        return False, expected, "近 90 天无任何回测 run", (
            "周度回测链路从未产出结果，检查 _backtest_weekly_job")
    run_id, n_sym, last_at, n_max, idle_h = rows[0]
    n_sym = int(n_sym or 0)
    n_ref = len(c.whitelist)
    if n_ref > 0:
        threshold = int(n_ref * 0.8)
        ref_desc = f"当前白名单 {n_ref}"
    else:
        threshold = int((n_max or 0) * 0.8)
        ref_desc = f"历史最大 {n_max}（白名单不可用，退回旧判据）"
    idle_h = float(idle_h or 0)
    complete = threshold > 0 and n_sym >= threshold
    active = idle_h < 2.0
    ok = complete or active
    state = "完整整批" if complete else ("写入中" if active else "停滞半成品")
    return ok, expected, (
        f"run={run_id} n_sym={n_sym} 参考={ref_desc} 历史最大={n_max} "
        f"(门槛{threshold}) last={last_at} idle={idle_h:.2f}h state={state}"), (
        "" if ok else
        "最新 run 是停滞的半成品 → update_model_weights 会把它当整批用于权重月更；"
        "确认回测进程是否被中断，必要时整批重跑并清理半成品批次")


def _c_lstm_snapshot_write(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-03：LSTM 快照写入必须能覆盖跨 UID 的只读目标文件。

    09:07 容器内 B0(appuser uid=10001) 留下 85 个 644 快照，宿主
    ubuntu(uid=1000) 重跑时 torch.save 覆盖报 Permission denied，
    被 engine.py 的 warning 吞掉，17/53 品种快照悄悄不生成。
    共享卷天然混合 UID，所以判据不是「文件当前可写」（从容器视角看
    uid=1000/644 的历史快照也不可写，会误报），而是**实测原子写能力**：
    让目标文件 mode=0444，仍须能被替换。同时静态检查 train_symbol
    未回退到直接 torch.save。
    """
    import glob                                           # noqa: PLC0415
    import os                                             # noqa: PLC0415
    import shutil                                         # noqa: PLC0415
    import tempfile                                       # noqa: PLC0415

    label = "LSTM 快照写入可跨 UID 覆盖只读目标"
    d = os.getenv("LSTM_WEIGHT_DIR", "/app/runtime/lstm")
    if not os.path.isdir(d):
        return True, label, f"{d} 不存在（非生产环境）", ""
    files = glob.glob(os.path.join(d, "*.pt"))
    uid_set = sorted({os.stat(f).st_uid for f in files})
    try:
        import ast                                        # noqa: PLC0415
        from app.predictors import lstm_train as m        # noqa: PLC0415
        with open(m.__file__, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

        def _calls_torch_save(node):
            # 用 AST 而非字符串：docstring 里出现 torch.save(...) 不应误判。
            return any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "save" and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "torch"
                for n in ast.walk(node))

        atomic = ("train_symbol" in defs and "_atomic_torch_save" in defs
                  and hasattr(m, "_atomic_torch_save")
                  and not _calls_torch_save(defs["train_symbol"])
                  and _calls_torch_save(defs["_atomic_torch_save"]))

        class _FakeTorch:
            @staticmethod
            def save(state, path):
                with open(path, "wb") as fh:
                    fh.write(b"guard-probe")

        probe_dir = tempfile.mkdtemp(prefix="lstm_guard_")
        try:
            target = os.path.join(probe_dir, "probe.pt")
            with open(target, "wb") as fh:
                fh.write(b"old")
            os.chmod(target, 0o444)
            m._atomic_torch_save(_FakeTorch(), {"k": 1}, target)
            with open(target, "rb") as fh:
                cap_ok = fh.read() == b"guard-probe"
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "检查 CL-20261108-03：app.predictors.lstm_train 不可用")
    ok = atomic and cap_ok
    return ok, label, (
        f"files={len(files)} uids={uid_set} atomic={atomic} "
        f"overwrite_0444={cap_ok} dir={d}"), (
        "" if ok else
        "train_symbol 未走原子写，或原子写无法覆盖 0444 目标 → "
        "跨 UID 共享卷会让回测快照静默失败（CL-20261108-03）")


def _c_fusion_profile_pinned(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-1：生产实跑的 fusion 参数必须与已登记 V3.4 基线逐位一致。

    审计报告 §4④ 的隐患是「回测报告的参数」与「生产在跑的参数」可能不是同一套，
    而此前没有任何机器断言在盯这件事。本断言直接解析**当前磁盘 + 当前进程 env**
    的完整覆盖链（复用 scripts/ops/dump_fusion_profile.py，避免两处实现分叉），
    衡量的是「此刻的行为」而非历史流水。

    注：常驻服务的配置缓存由 P0-1 的 C4 运行态断言负责，两者互补。
    """
    label = "实际生效 fusion 参数 = 已登记 V3.4 基线"
    try:
        import contextlib
        import importlib.util
        import io

        path = Path(__file__).with_name("dump_fusion_profile.py")
        spec = importlib.util.spec_from_file_location("_qhyc_fusion_profile", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载 {path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # app 首次 import 会打一行 INFO 到 stdout，别污染守卫的人读表格
        with contextlib.redirect_stdout(io.StringIO()):
            prof = mod.build_profile()
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "生效参数 profile 无法解析 → 参数口径处于不可验证状态（CL-20261108-07）")

    h = prof["hashes"]["signal_params_hash"]
    env = prof["layers"]["L3_env"]
    reg = prof["layers"]["L4_registry"]
    bad: list[str] = []
    if h != PINNED_FUSION_SIGNAL_HASH:
        bad.append(f"signal_params_hash={h[:12]}… != 基线 {PINNED_FUSION_SIGNAL_HASH[:12]}…")
    if not prof["equals_code_default"]:
        bad.append("生效值不等于代码默认（L2/L3/L4 有覆盖）")
    if env.get("profile_candidate_active") or env.get("granular"):
        bad.append(f"env 覆盖未登记：profile={env.get('QH_FUSION_PROFILE')} "
                   f"granular={env.get('granular')}")
    if reg.get("overrides"):
        bad.append(f"注册表覆盖非空：{reg['overrides']} → 两个消费者可能分叉")
    if not prof["profile_label"].startswith("V3.4"):
        bad.append(f"profile_label={prof['profile_label']}")

    observed = (
        f"hash={h[:12]}… label={prof['profile_label']} "
        f"equals_default={prof['equals_code_default']} "
        f"env={env.get('QH_FUSION_PROFILE') or 'none'} "
        f"registry_overrides={len(reg.get('overrides') or {})}"
    )
    return not bad, label, observed, (
        "" if not bad else
        "；".join(bad) + "。参数口径发生漂移：须在 ops.change_log 登记、重新过回测闸门，"
        "并由人显式更新 PINNED_FUSION_SIGNAL_HASH 后才允许放行（CL-20261108-07 / M4）"
    )


def _c_config_snapshot_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-2：启动快照 / 信号流水必须绑定**当前生效**的 params_hash。

    与 OPS-FUSION-PROFILE-PINNED 的分工：那条钉住「参数不许漂移」，
    这条钉住「每次运行、每条信号都能追溯到参数」。衡量的都是此刻可判的状态：
      · 每个 role 的**最新**快照 hash == 当前生效 hash（不查时间新鲜度，
        避免「靠历史衰减才能转 PASS」——进程没重启时旧快照依然有效）；
      · 信号表列存在、写入方源码确实在写（防「加了列没人填」）；
      · 近 30 天所有非 NULL 的 signal params_hash 都属于当前 hash。
    """
    label = "启动快照与信号流水绑定当前生效 params_hash"
    try:
        from app.core.config_snapshot import current_params_hash
        cur = current_params_hash()
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "无法解析当前生效 params_hash → 参数追溯链不可用（CL-20261108-10）")
    if not cur:
        return False, label, "current_params_hash=None", (
            "当前生效参数 hash 为空，快照/信号无法绑定（CL-20261108-10）")

    try:
        snaps = c.rows("""
            SELECT DISTINCT ON (role) role, signal_params_hash::text, captured_at::text
            FROM ops.config_snapshot ORDER BY role, captured_at DESC
        """)
        col = c.scalar("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'fusion_signal_log'
              AND column_name = 'params_hash'
        """) or 0
        signal_hashes = c.rows("""
            SELECT DISTINCT params_hash FROM fusion_signal_log
            WHERE params_hash IS NOT NULL
              AND signal_at > now() - interval '30 days'
        """)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"{type(exc).__name__}: {exc}", (
            "ops.config_snapshot / fusion_signal_log 查询失败 → 057 可能未应用"
            "（CL-20261108-10）")

    try:
        src = (Path(__file__).resolve().parents[2]
               / "app" / "strategies" / "fusion_signal.py").read_text(encoding="utf-8")
        writer_wired = "params_hash=_params_hash" in src
    except OSError:
        writer_wired = False

    by_role = {r[0]: str(r[1]) for r in snaps}
    bad: list[str] = []
    for role in ("api", "scheduler"):
        if role not in by_role:
            bad.append(f"缺 {role} 启动快照")
        elif by_role[role] != cur:
            bad.append(f"{role} 最新快照 hash={by_role[role][:12]}… != 当前 {cur[:12]}…")
    if col == 0:
        bad.append("fusion_signal_log 缺 params_hash 列（057 未应用）")
    if not writer_wired:
        bad.append("persist_signals 未写 params_hash（写入方被回退）")
    foreign = sorted({str(r[0]) for r in signal_hashes if str(r[0]) != cur})
    if foreign:
        bad.append(f"近 30 天信号含 {len(foreign)} 个异参数 hash："
                   + ", ".join(x[:12] + "…" for x in foreign[:3]))

    observed = (
        f"cur={cur[:12]}… roles={{{','.join(sorted(by_role))}}} "
        f"col={col} writer_wired={writer_wired} "
        f"signal_hash_kinds={len(signal_hashes)}"
    )
    return not bad, label, observed, (
        "" if not bad else
        "；".join(bad) + "。参数追溯链断裂：确认 057 已应用、api/scheduler 已重启，"
        "并检查 ops.config_snapshot 最新行（CL-20261108-10）"
    )


def _c_ops_data_lag_trade_day(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-01：日线滞后必须按**交易日**计，不得回退到自然日差。

    历史误报（2026-11-09 00:00）：「日线数据滞后 3 天（最新 2026-11-06）」，
    而 daily_bar 与交易日真源 futures_rule 的 max(trade_date) 同为 2026-11-06，
    数据零滞后 —— 纯粹是 (today - db_max).days 在周末被顶到 3。

    衡量此刻的行为（不查历史流水）：
      · ops_monitor.collect 的 AST 中存在以 ``DATA_LAG_TRADE_WARN`` 为比较对象的
        If 判据（证明交易日阈值真的接进了判定，而不只是定义了常量）；
      · 期望值来源为 ``futures_rule`` + ``expected_trade_date``（不用已死的
        ``l3_ref.trade_calendar``，见 CL-20261107-18）。
    """
    import ast

    label = "日线滞后按交易日计（CL-20261109-01）"
    root = Path(__file__).resolve().parents[2]
    mon = root / "scripts" / "ops" / "ops_monitor.py"
    bad: list[str] = []
    observed: list[str] = []
    if not mon.is_file():
        return False, label, "ops_monitor.py 缺失", "文件不存在"
    src = mon.read_text(encoding="utf-8")
    observed.append("futures_rule={0}".format("futures_rule" in src))
    if "futures_rule" not in src:
        bad.append("真源未使用 futures_rule（可能回退到已死的 l3_ref.trade_calendar）")
    if "expected_trade_date" not in src:
        bad.append("缺 expected_trade_date（未输出期望交易日，无法解释滞后口径）")
    try:
        tree = ast.parse(src)
        used = False
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                names = {x.id for x in ast.walk(node.test) if isinstance(x, ast.Name)}
                if "DATA_LAG_TRADE_WARN" in names:
                    used = True
                    break
        observed.append("判据引用 DATA_LAG_TRADE_WARN={0}".format(used))
        if not used:
            bad.append("交易日阈值未接进判定（仅定义常量不算生效）")
    except SyntaxError as e:
        bad.append("ops_monitor 语法错误: {0}".format(str(e)[:60]))
    return (not bad), label, " · ".join(observed), "；".join(bad)


def _c_ops_fresh_ready_hour(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-10：session 类新鲜度的「按表就绪时刻」必须真接线且真生效。

    这条断言针对 qhyc 两类最隐蔽的失效：

    * **配置写了没人读**：只加 ``session_ready_hour`` 字典、``_check_freshness``
      却仍用统一的 ``session_open_hour`` ⇒ 假告警照旧；
    * **消除假告警时把真告警一起消掉**：把 BA 表直接移出巡检，
      或把全局 ``session_open_hour`` 一并推迟 ⇒ 11:55 重建作业真失败时无人知。

    ★ CL-20261228-03：旧版把覆盖集合钉死为「三张 BA」，漏掉
      ``l2_adj.bar_60m_ba``（12-28 10:00 CRIT 告警汇总实证其每交易日 10:00-11:55
      必报无效 WARN）。改为按 ``freshness_tables`` 中全部 BA session 表动态推导，
      防止下次新增频率再次漏配。

    三面同时验（**全部衡量此刻的行为**，不查历史流水）：

    1. 配置层：恰好覆盖全部 BA session 表、值 12、均为 session 且在巡检表内；
       ``session_open_hour`` 仍为 10（其余 session 表的盘中灵敏度不变）。
    2. AST 真实引用：``_check_freshness`` 函数体读 ``session_ready_hour``，
       且把它传给 ``_expected_trade_day``（不是签名里挂个参数）。
    3. 行为级对拍：用**生产日历真源** ``futures_rule``，构造「全部 BA 停在
       夜盘 01:00」的假 session，真跑两遍 ``_check_freshness``：
       10:05 不许报（假告警已消除）、12:05 必须报全部 BA（真断更仍抓得到），
       并把一张未覆盖的 session 表也设为陈旧，确认 10:05 照样报。
    """
    import ast

    label = "新鲜度按表就绪时刻真接线且真生效"
    bad: list[str] = []
    observed: list[str] = []
    late = {
        "l2_adj.bar_5m_ba", "l2_adj.bar_15m_ba",
        "l2_adj.bar_30m_ba", "l2_adj.bar_60m_ba",
    }

    try:
        from app.ops import alerting
        cfg = alerting.AlertConfig()
    except Exception as exc:                                  # noqa: BLE001
        return False, label, f"AlertConfig 不可导入 {type(exc).__name__}: {exc}", (
            "新鲜度配置不可读 → 断言不可用（不要当成通过）")

    # ---- 1) 配置层 ----
    ready = getattr(cfg, "session_ready_hour", None)
    if not isinstance(ready, dict) or not ready:
        bad.append("AlertConfig 缺 session_ready_hour（按表就绪时刻未配置）")
    else:
        observed.append("ready={0}".format(
            ",".join("{0}:{1}".format(k.split(".")[-1], v)
                     for k, v in sorted(ready.items()))))
        if set(ready) != late:
            bad.append("session_ready_hour 覆盖集合不是四张 BA 表：{0}".format(
                sorted(ready)))
        if any(int(v) != 12 for v in ready.values()):
            bad.append("就绪时刻不是 12（11:55 作业 + 5 分钟余量）")
        for t in ready:
            if t not in cfg.freshness_tables:
                bad.append("{0} 不在 freshness_tables（覆盖了无效表）".format(t))
            if cfg.freshness_cadence.get(t) != "session":
                bad.append("{0} 不是 session 节奏".format(t))
    if cfg.session_open_hour != 10:
        bad.append("session_open_hour 被改动（其余 session 表 10 点灵敏度下降）")

    # ---- 2) AST 真实引用 ----
    try:
        root = Path(__file__).resolve().parents[2]
        src = (root / "app" / "ops" / "alerting.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(nd for nd in ast.walk(tree)
                  if isinstance(nd, ast.FunctionDef) and nd.name == "_check_freshness")
        body = ast.dump(fn)
        if "session_ready_hour" not in body:
            bad.append("_check_freshness 函数体未读 session_ready_hour（配置没人用）")
        calls = [nd for nd in ast.walk(fn)
                 if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
                 and nd.func.id == "_expected_trade_day"]
        wired = any(
            any(isinstance(a, ast.Name) and a.id == "ready_hour" for a in call.args)
            for call in calls
        )
        observed.append("ast_wired={0}".format(wired))
        if not wired:
            bad.append("ready_hour 未传给 _expected_trade_day（判据仍走统一时刻）")
    except Exception as exc:                                  # noqa: BLE001
        return False, label, f"AST 检查失败 {type(exc).__name__}: {exc}", (
            "源码解析失败 → 无法判定")

    # ---- 3) 行为级对拍（生产日历真源 + 真跑 _check_freshness）----
    try:
        from datetime import datetime as _dt, time as _time, timedelta as _td

        days = alerting._trading_days(c.session)
        if not days:
            return False, label, "futures_rule 无交易日，无法做行为级对拍", (
                "交易日真源不可用")
        d = days[-1]
        cst = alerting.CST
        night = _dt.combine(d, _time(1, 0), tzinfo=cst)     # 01:00 桶属前一交易日
        at10 = _dt.combine(d, _time(10, 5), tzinfo=cst)
        at12 = _dt.combine(d, _time(12, 5), tzinfo=cst)

        class _R:
            def __init__(self, v):
                self.v = v

            def scalar(self):
                return self.v

            def scalars(self):
                return self

            def all(self):
                return self.v

        class _S:
            def __init__(self, maxima):
                self.maxima = maxima

            def execute(self, stmt, params=None):
                sql = str(stmt)
                if "futures_rule" in sql:
                    return _R(sorted(days))
                for tbl, val in self.maxima.items():
                    if " FROM " + tbl in sql:
                        return _R(val)
                return _R(None)

        base = {t: d for t in cfg.freshness_tables}
        for t in late:
            base[t] = night
        early = {x["key"] for x in alerting._check_freshness(_S(base), cfg, now=at10)}
        noon = {x["key"] for x in alerting._check_freshness(_S(base), cfg, now=at12)}
        want = {"fresh_" + t for t in late}
        observed.append("at10_ba={0}/at12_ba={1}".format(
            len(early & want), len(noon & want)))
        if early & want:
            bad.append("10:05 仍报四张 BA（周期性假告警未消除）")
        if not want <= noon:
            bad.append("12:05 未报四张 BA（11:55 作业真失败时会静默）")

        # 未覆盖的 session 表：10 点仍必须抓得住盘中停采
        stale = dict(base)
        stale["minute_bar"] = _dt.combine(d - _td(days=1), _time(23, 0), tzinfo=cst)
        e2 = {x["key"] for x in alerting._check_freshness(_S(stale), cfg, now=at10)}
        observed.append("at10_minute_bar={0}".format("fresh_minute_bar" in e2))
        if "fresh_minute_bar" not in e2:
            bad.append("未覆盖的 session 表在 10:05 不再报（盘中灵敏度被削弱）")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"行为级对拍失败 {type(exc).__name__}: {exc}")

    if bad:
        return False, label, "；".join(bad[:4]), "；".join(observed[:6])
    return True, label, "；".join(observed[:6]), (
        "按表就绪时刻已接线：10:05 免除、12:05 仍抓、其余表 10 点不变")


def _c_ops_fresh_trade_day(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-02：新鲜度巡检必须按表节奏分类，不得回退「一律自然日」。

    历史误报：15 张表共用 ``(today - max).days > 3`` 的自然日判据，国庆/春节
    长假必然让全部表同时越线（2026-11-09 00:00 那条「日线滞后 3 天」是周末两天
    顶出来的，同源缺陷）。

    衡量此刻的行为（不查历史流水）：
      · ``freshness_tables`` 每张表都在 ``freshness_cadence`` 里有分类
        （漏分类会静默落到 natural → 长假立刻误报，必须显式）；
      · 分类取值 ⊆ {trade_day, session, natural}，且 trade_day 与 session 都有成员；
      · AST 中存在以 ``data_lag_trade_days`` 为比较对象的判定（阈值真接进判定）；
      · 交易日真源为 ``futures_rule``（不用已死的 l3_ref.trade_calendar，
        CL-20261107-18），且存在夜盘映射 ``_session_trade_day``。
    """
    import ast

    label = "新鲜度按交易日/时间戳分类（CL-20261109-02）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []

    try:
        from app.ops.alerting import AlertConfig
        cfg = AlertConfig()
        tables = set(cfg.freshness_tables)
        cad = dict(cfg.freshness_cadence)
    except Exception as e:
        return False, label, "AlertConfig 不可导入", str(e)[:120]

    missing = sorted(tables - set(cad))
    extra = sorted(set(cad) - tables)
    kinds = sorted(set(cad.values()))
    observed.append("表={0} 已分类={1}".format(len(tables), len(tables) - len(missing)))
    observed.append("kinds={0}".format(",".join(kinds)))
    if missing:
        bad.append("未分类表（会静默落 natural，长假必误报）: {0}".format(",".join(missing)))
    if extra:
        bad.append("分类里有不存在的表: {0}".format(",".join(extra)))
    if not set(kinds) <= {"trade_day", "session", "natural"}:
        bad.append("非法节奏取值: {0}".format(",".join(kinds)))
    if "trade_day" not in kinds or "session" not in kinds:
        bad.append("trade_day/session 两类必须都有成员（否则退化为单一口径）")

    src_path = root / "app" / "ops" / "alerting.py"
    if not src_path.is_file():
        return False, label, " · ".join(observed), "alerting.py 缺失"
    src = src_path.read_text(encoding="utf-8")
    if "futures_rule" not in src:
        bad.append("交易日真源未使用 futures_rule（可能回退到已死的 l3_ref.trade_calendar）")
    if "_session_trade_day" not in src:
        bad.append("缺 _session_trade_day（夜盘 02:30 的桶会被算成新交易日）")
    try:
        tree = ast.parse(src)
        wired = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                # 可能是 data_lag_trade_days（Name）或 cfg.data_lag_trade_days（Attribute）
                names = {x.id for x in ast.walk(node) if isinstance(x, ast.Name)}
                attrs = {x.attr for x in ast.walk(node) if isinstance(x, ast.Attribute)}
                if "data_lag_trade_days" in names | attrs:
                    wired = True
                    break
        observed.append("判据引用 data_lag_trade_days={0}".format(wired))
        if not wired:
            bad.append("交易日阈值未接进判定（仅定义字段不算生效）")
    except SyntaxError as e:
        bad.append("alerting.py 语法错误: {0}".format(str(e)[:60]))
    return (not bad), label, " · ".join(observed), "；".join(bad)


def _c_v5x_two_batch(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261111-10：V5X 收盘链的两批次推送必须真接线，且安全阀真生效。

    这条断言防的是 qhyc 最隐蔽的失效模式：**机制写好了但没接线**，
    或者接线了但被别的参数悄悄绕过。三面同时验：

    1. **AST 真实引用**（防「表建了没人读」）：
       ``run_close_chain`` 必须真的调用 ``split_ready`` 与
       ``expected_minute_counts``，并把 ``emit_symbols`` 传给 ``run_v5x_scan``；
       ``scan_once`` 必须真的有 ``finalized`` 参数并在判定里用它。
    2. **行为级对拍**（防「接了线但过滤不生效」）：
       拿真实生产数据构造一个「已定稿集合」，
       验证 ``scan_once(finalized=...)`` **确实**把集合外的品种信号压住，
       而集合内的品种不受影响。
    3. **就绪判据与合成器同源**（防口径漂移）：
       ``bucket_window`` 的窗口起点必须与合成器的
       ``_SESSION_DAY_BOUNDS[60]`` 逐位一致 —— 否则「就绪」判的是另一个窗口，
       判据会与实际落库的桶对不上号（比不设判据更危险）。
    """
    label = "V5X 两批次推送真接线且安全阀真生效"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import ast
        from pathlib import Path
        from app.ingest import close_pipeline as cp
        from app.strategies.v5x import live as lv
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "两批次模块不可导入 → 断言不可用（CL-20261111-10）")

    # ---- 1) AST 真实引用 ----
    try:
        root = Path(__file__).resolve().parents[2]
        cp_src = (root / "app" / "ingest" / "close_pipeline.py").read_text(
            encoding="utf-8")
        lv_src = (root / "app" / "strategies" / "v5x" / "live.py").read_text(
            encoding="utf-8")
        tree = ast.parse(cp_src)
        fn = next(nd for nd in ast.walk(tree)
                  if isinstance(nd, ast.FunctionDef) and nd.name == "run_close_chain")
        called = {nd.func.id for nd in ast.walk(fn)
                  if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)}
        kws = {kw.arg for nd in ast.walk(fn) if isinstance(nd, ast.Call)
               for kw in nd.keywords if kw.arg}
        observed.append(f"wired={sorted(called & {'split_ready', 'expected_minute_counts'})}"
                        f"/emit={'emit_symbols' in kws}")
        for need in ("split_ready", "expected_minute_counts"):
            if need not in called:
                bad.append(f"run_close_chain 未真实调用 {need}（机制写了没人用）")
        if "emit_symbols" not in kws:
            bad.append("run_close_chain 未把 emit_symbols 传给扫描（分批没接线）")

        ltree = ast.parse(lv_src)
        sfn = next(nd for nd in ast.walk(ltree)
                   if isinstance(nd, ast.FunctionDef) and nd.name == "scan_once")
        argnames = {a.arg for a in sfn.args.args + sfn.args.kwonlyargs}
        if "finalized" not in argnames:
            bad.append("scan_once 没有 finalized 参数（安全阀不存在）")
        else:
            # finalized 必须真的参与判定，而不只是签名里挂着
            body = ast.dump(sfn)
            observed.append(f"valve={'finalized' in body}")
            if "finalized" not in body:
                bad.append("finalized 只在签名里，函数体没用到（安全阀是摆设）")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"AST 检查失败 {type(exc).__name__}: {exc}", (
            "源码解析失败 → 无法判定（不要当成通过）")

    # ---- 2) 行为级对拍：安全阀真的压得住 ----
    #
    # 手法：拿**真实生产数据**跑两遍 scan_once（同一 now、同一个品种池）：
    #   · A 组 finalized=None（不限）        → 记下出了信号的品种集合 S_all
    #   · B 组 finalized = 全池 − {X}       → 记下出了信号的品种集合 S_valve
    # 若 X 确实出了信号（A 组有、B 组无），且其余品种不受影响
    # （S_valve == S_all − {X}），则安全阀**行为级生效**。
    #
    # 为什么必须真跑一遍：只看签名/源码，只能证明「参数存在」，
    # 证不了「过滤真的生效」—— 而后者正是这类安全阀最常见的假绿。
    try:
        import inspect
        sig = inspect.signature(lv.scan_once)
        if "finalized" not in sig.parameters:
            bad.append("scan_once 实际签名里没有 finalized（安全阀不存在）")
        else:
            observed.append("valve_sig=ok")
            from datetime import datetime, timedelta, timezone
            from app.core.db import session_scope
            from app.data.tradable_scope import load_tradable_pool

            sh = timezone(timedelta(hours=8))
            with session_scope() as s:
                pool = [f"{v}888" for v in sorted(load_tradable_pool(s))]
                if not pool:
                    return False, label, "品种池为空，无法做行为级对拍", (
                        "l3_ref.tradable_variety 无有效品种")
                # 取官方日历覆盖内最后一根 bar。未来日历尚未播种时，最新周五夜盘
                # 的下一交易日本来就必须 fail-closed；不能拿这个真实边界当守卫故障。
                seeded = s.execute(text(
                    SQL_COMMON['K08']
                )).scalar()
                row = s.execute(text(
                    "SELECT max(bucket) FROM l2_adj.bar_60m_ba "
                    " WHERE symbol = ANY(:syms) AND bucket < CAST(:cutoff AS timestamp)"
                ), {"syms": pool, "cutoff": str(seeded)[:10] if seeded else "9999-12-31"}).first()
                if not row or row[0] is None:
                    return False, label, "BA 无任何桶，无法做行为级对拍", (
                        "l2_adj.bar_60m_ba 为空")
                bucket = row[0]
                now = bucket + timedelta(seconds=30)

            with session_scope() as s:
                s_all = lv.scan_once(s, now=now)
            syms_all = {x.symbol for x in s_all}
            if not syms_all:
                observed.append("valve_behavior=skip(该时点无信号)")
            else:
                probe = sorted(syms_all)[0]
                with session_scope() as s:
                    s_valve = lv.scan_once(s, now=now,
                                           finalized=set(pool) - {probe})
                syms_valve = {x.symbol for x in s_valve}
                observed.append(
                    f"valve_behavior=all={len(syms_all)}/valve={len(syms_valve)}")
                if probe in syms_valve:
                    bad.append(
                        f"安全阀无效：{probe} 在 finalized 集合外仍出了信号"
                        f"（残缺 bar 的错信号会被 dedupe_key 永久固化）")
                if syms_valve != syms_all - {probe}:
                    bad.append(
                        f"安全阀误伤：集合外的 {probe} 被压住是对的，"
                        f"但集合内品种也变了（{sorted(syms_all)} → {sorted(syms_valve)}）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"行为级对拍失败 {type(exc).__name__}: {exc}")

    # ---- 3) 就绪判据与合成器同源 ----
    try:
        from app.ingest.synthesizer import _SESSION_DAY_BOUNDS
        bounds = _SESSION_DAY_BOUNDS[60]
        # 合成器：日盘从 09:00 起，桶标签 = 09:00 + bounds 的分钟偏移
        exp_labels = {(9 + b // 60, b % 60) for b in bounds}
        got_labels = set(cp._DAY_BUCKET_STARTS)
        observed.append(f"grid={sorted(exp_labels)}")
        if got_labels != exp_labels:
            bad.append(
                f"就绪窗口的日盘桶标签 {sorted(got_labels)} 与合成器 "
                f"{sorted(exp_labels)} 不一致（口径漂移）")
        # 窗口起点也必须一致：桶标签 L 的窗口起点 = 前一根桶的标签
        ordered = sorted(exp_labels)
        for i, hm in enumerate(ordered):
            prev = ordered[i - 1] if i else (9, 0)
            got = cp._DAY_BUCKET_STARTS.get(hm)
            if got != prev:
                bad.append(f"桶 {hm} 的窗口起点 {got} 应为 {prev}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"同源性检查失败 {type(exc).__name__}: {exc}")

    # ---- 4) 批次标签与稳定期常量存在 ----
    for name in ("BATCH_FIRST", "BATCH_LATE", "BATCH_FALLBACK"):
        if not getattr(cp, name, ""):
            bad.append(f"批次标签 {name} 未定义")
    if not getattr(cp, "STABLE_ROUNDS_TO_RELEASE", 0):
        bad.append("稳定期放行常量缺失（永久缺根的品种会丢信号）")

    if bad:
        return False, label, "；".join(bad[:4]), "；".join(observed[:6])
    return True, label, "；".join(observed[:6]), (
        "两批次接线 + 安全阀 + 同源窗口口径均在位")


def _c_mpr_exchange_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """会员持仓排名：每所品种覆盖不得相对**自身**近期中位数腰斩（CL-20261110-05）。

    2026-11-10 体检发现 11-09 总行数 -26%，逐所拆开才看清：CZCE/SHFE/GFEX
    全部正常，只有 DCE 从 11-06 的 1710 行/87 品种塌到 240 行/12 品种
    （只剩 V/Y）。``OPS-FRESH-TRADE-DAY`` 只看「最新交易日有没有数」，
    四个所里只要有一个写进了行整条就 PASS —— 典型的分母掩盖。

    按交易所各与自身近 30 天品种数中位数比（不能用全局中位数：GFEX 天生
    只有 9 个品种，拿全局比会永远报它）。定 warn 而非 block：DCE 官网受
    瑞数防护、只能经 Scrapling 真浏览器采集，是**已知可能失败的外部依赖**，
    不该阻断发布，但必须每轮可见。
    """
    label = "各交易所会员持仓排名覆盖未塌陷（≥ 自身中位数 60%）"
    try:
        latest = c.scalar(
            "SELECT max(trade_date) FROM public.member_position_rank "
            "WHERE trade_date >= now() - interval '30 days'")
        rows = c.rows("""
            WITH d AS (
              SELECT trade_date, exchange, count(DISTINCT symbol) AS syms
              FROM public.member_position_rank
              WHERE trade_date >= now() - interval '30 days'
              GROUP BY 1, 2
            ), base AS (
              SELECT exchange,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY syms) AS med
              FROM d WHERE trade_date < CAST(:latest AS date)
              GROUP BY 1
            )
            SELECT b.exchange, coalesce(x.syms, 0), b.med
            FROM base b
            LEFT JOIN (SELECT exchange, syms FROM d
                       WHERE trade_date = CAST(:latest AS date)) x USING (exchange)
            ORDER BY 1
        """, latest=latest)
    except Exception as e:  # noqa: BLE001
        return False, label, f"查询失败 {type(e).__name__}", str(e)[:200]
    bad, obs = [], []
    for exch, syms, med in rows:
        med = float(med or 0)
        ratio = (syms / med) if med else 0
        obs.append(f"{exch}={syms}/{med:.0f}({ratio:.0%})")
        if med and ratio < 0.60:
            bad.append(f"{exch} {syms} 品种仅为中位数 {med:.0f} 的 {ratio:.0%}")
    return (not bad), label, f"基准日 {latest}: " + " ".join(obs), (
        "" if not bad else "；".join(bad)
        + " → 见 CL-20261110-05/11：17:30 rank_position 已自动用新浪单合约补齐；"
          "若仍缺可跑 scripts/ops/backfill_dce_rank_sina.py --start ... --apply")


def _c_dce_sina_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-11：DCE 新浪单合约通道必须**真实接线**且保持正确对齐口径。

    防四种复发（都是本项目踩过的坑）：
      1) 改回「按会员名合并三表」→ 31 行/合约，member 与 short_pos 错配；
      2) 改回 ``match_main_contract('dce')`` 批量清单 → 返回非 DCE 品种，
         历史 393 行 ``src='sina_cot'`` 污染即此因；
      3) 只把模块放进仓库、``rank_position`` 没人调用 → 「表建了没人读」；
      4) 新浪接口改为忽略 ``date`` 恒返回最新一天 → 把未来数据写进历史。
    为此额外锁住门 0（date 敏感性）与门 2（跨日增减自洽）在补数主流程里
    被真实调用，而不只是「函数定义存在」。
    """
    label = "DCE 新浪单合约通道真实接线（按名次对齐 + 三道质量门）"
    bad, obs = [], []
    root = Path(__file__).resolve().parents[2]
    try:
        mod = (root / "app/ingest/dce_sina.py").read_text(
            encoding="utf-8", errors="ignore")
        rp = (root / "app/ingest/rank_position.py").read_text(
            encoding="utf-8", errors="ignore")
        cli = (root / "scripts/ops/backfill_dce_rank_sina.py").read_text(
            encoding="utf-8", errors="ignore")
    except OSError as e:
        return False, label, "读源码失败", str(e)[:200]

    body = mod.split("def backfill_missing", 1)[-1]

    # 用 AST 判「有没有真的调用」而不是字符串匹配：docstring 里必须能写明
    # 「禁止使用 match_main_contract」而不被误判成违规。
    import ast

    def has_call(src: str, name: str) -> bool:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return True  # 解析不了就按违规处理，保守
        return any(
            isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Attribute) and n.func.attr == name)
                or (isinstance(n.func, ast.Name) and n.func.id == name))
            for n in ast.walk(tree))

    def has_sina_cot_src(src: str) -> bool:
        """只看真实的 ``SRC = "sina_cot"`` 赋值；注释里说明旧标记不算违规。"""
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return True
        return any(
            isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "SRC" for t in n.targets)
            and isinstance(n.value, ast.Constant)
            and n.value.value == "sina_cot"
            for n in ast.walk(tree))

    checks = [
        ("futures_hold_pos_sina" in mod, "调用 futures_hold_pos_sina"),
        ('SRC_TAG = "sina:futures_hold_pos_sina"' in mod, "src 为新标记（非 sina_cot）"),
        ("range(1, 21)" in mod and "for i in range(20)" in mod, "按名次 1..20 横向拼三表"),
        (not has_call(mod, "match_main_contract"), "模块无批量合约清单调用"),
        ("verify_date_sensitive(" in body, "门0 date 敏感性在主流程被调用"),
        ("cross_day_selfcheck(" in body, "门2 跨日增减自洽在主流程被调用"),
        ("l0_raw.member_position_rank" in mod, "候选合约来自库内 DCE 真实合约"),
        ("ON CONFLICT" in mod, "幂等写入（不覆盖官网行）"),
    ]
    for ok, tag in checks:
        obs.append(f"{tag}={'yes' if ok else 'NO'}")
        if not ok:
            bad.append(tag)
    rp_checks = [
        ("from app.ingest import dce_sina" in rp, "rank_position 真实 import dce_sina"),
        ("_run_dce(date)" in rp, "DCE 分支调用 _run_dce"),
        ("merged[member]" not in rp, "已删除按会员合并逻辑"),
        (not has_call(rp, "match_main_contract"), "已删除批量合约清单调用"),
        (not has_sina_cot_src(rp), "不再写旧污染 src"),
    ]
    for ok, tag in rp_checks:
        obs.append(f"{tag}={'yes' if ok else 'NO'}")
        if not ok:
            bad.append(tag)
    obs.append(f"cli_backfill={'yes' if 'backfill_missing' in cli else 'NO'}")
    if "backfill_missing" not in cli:
        bad.append("补数 CLI 未引用 backfill_missing")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-11")


def _eval_mpr_dce_rows(rows: list) -> tuple[list[str], int, float]:
    """纯判据：rows=[(trade_date, v, med)]，返回 (违规描述, 最低品种数, 中位数)。

    独立成纯函数便于单测直接喂「交易日存在但 0 行」的样本，防回归。
    """
    if not rows:
        return ["近30天无交易日历样本（fail-closed，拒绝空集假 PASS）"], 0, 0.0
    bad: list[str] = []
    for d, v, med in rows:
        v, med = int(v or 0), float(med or 0)
        if med <= 0:
            bad.append(f"{d} 基准中位数为 0（历史无正常基准）")
        elif v < med * 0.9:
            bad.append(f"{d} 仅 {v} 品种（中位数 {med:.0f} 的 {v / med:.0%}）")
    mins = min(int(v or 0) for _, v, _ in rows)
    med = float(rows[0][2] or 0)
    return bad, mins, med


def _c_mpr_dce_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-11 / CL-20261226-22：近 30 天**每个** DCE 交易日（含 0 行缺席日）覆盖不得塌陷。

    修复前失明根因：直接从 ``member_position_rank`` ``GROUP BY trade_date``，当某日 DCE
    完全断流（0 行，如 2026-12-25）时结果集里根本没有该日期分组，守卫报「20 个交易日
    最低 16 品种」假 PASS。
    现改为以 ``public.futures_rule`` 交易日历 ``LEFT JOIN`` 实际品种数（缺席日补 0），
    中位数只在非零日上求（避免多日 0 行拉低基准自我放水），排除 ``CURRENT_DATE``。
    """
    label = "DCE 会员持仓排名逐日品种覆盖完整（≥ 中位数 90%，日历锚定含 0 行日）"
    try:
        rows = c.rows("""
            WITH cal AS (
              SELECT DISTINCT trade_date FROM public.futures_rule
              WHERE trade_date >= CURRENT_DATE - interval '40 days'
                AND trade_date < CURRENT_DATE
            ), d AS (
              SELECT trade_date,
                     count(DISTINCT upper(regexp_replace(symbol,'[0-9]+$',''))) v
              FROM public.member_position_rank
              WHERE exchange = 'DCE'
                AND trade_date >= CURRENT_DATE - interval '40 days'
                AND trade_date < CURRENT_DATE
              GROUP BY 1
            ), j AS (
              SELECT cal.trade_date, coalesce(d.v, 0) AS v
              FROM cal LEFT JOIN d ON d.trade_date = cal.trade_date
            ), m AS (
              SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY v) med
              FROM j WHERE v > 0
            )
            SELECT j.trade_date, j.v, m.med FROM j CROSS JOIN m ORDER BY 1
        """)
    except Exception as e:  # noqa: BLE001
        return False, label, f"查询失败 {type(e).__name__}", str(e)[:200]
    bad, mins, med = _eval_mpr_dce_rows(rows)
    obs = f"近30天 {len(rows)} 个日历交易日，最低 {mins} 品种（正常日中位 {med:.0f}）"
    return (not bad), label, obs, (
        "" if not bad else "；".join(bad[:6]) + " → 见 CL-20261110-05/11 与 CL-20261226-22")


def _eval_factor_mpr_rows(rows: list) -> tuple[list[str], list[str]]:
    """纯判据：rows=[(d, n_summary, fac_n, min_n, s_med)]。分子与独立基线双锚定。"""
    if not rows:
        return ["近 7 个已完成交易日无样本（fail-closed）"], []
    bad: list[str] = []
    obs: list[str] = []
    for d, n_summary, fac_n, min_n, s_med in rows:
        n_summary, fac_n, min_n, s_med = int(n_summary or 0), int(fac_n or 0), int(min_n or 0), float(s_med or 0)
        obs.append(f"{d}:{min_n}/{n_summary}({fac_n}f,基线{s_med:.0f})")
        if n_summary <= 0:
            bad.append(f"{d} summary 当日 0 品种/缺席")
        elif s_med <= 0 or n_summary < s_med * 0.9:
            bad.append(f"{d} summary {n_summary} 品种 < 自身近期中位数 {s_med:.0f} 的 90%")
        if fac_n < 5 or (n_summary > 0 and min_n < n_summary * 0.9):
            bad.append(f"{d} 会员因子未同步（{fac_n} 因子/最少 {min_n} 品种 vs summary {n_summary}）")
    return bad, obs


def _c_factor_mpr_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-08 / CL-20261226-22：上游补数后，会员类因子必须按 trade_date 同步重算。

    修复前失明根因有二：① ``JOIN s`` 把 summary 缺席日直接过滤掉；② 分母 ``n_summary``
    与分子因子同为当日值，二者一起缩水到 40 时比值 40/40 仍 PASS（12-25 实证）。
    现改为 ``futures_rule`` 最近 7 个已完成交易日 ``LEFT JOIN``，summary 与因子分别
    与该日比值比较，且 summary 自身还须 ≥ 近 30 天非零日中位数的 90%。
    """
    label = "会员类因子逐日品种覆盖与 summary 及近期基线一致（补数后须重算）"
    try:
        rows = c.rows("""
            WITH d AS (
              SELECT DISTINCT trade_date FROM public.futures_rule
              WHERE trade_date < CURRENT_DATE
                AND trade_date >= CURRENT_DATE - interval '14 days'
              ORDER BY trade_date DESC LIMIT 7
            ), s AS (
              SELECT report_date AS trade_date, count(DISTINCT symbol) AS n
              FROM l1_mkt.member_position_rank_summary
              WHERE report_date >= CURRENT_DATE - interval '30 days'
              GROUP BY 1
            ), smed AS (
              SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY n) AS med
              FROM s WHERE n > 0
            ), f AS (
              SELECT trade_date, count(DISTINCT factor_id) AS fac_n, min(n) AS min_n
              FROM (
                SELECT trade_date, factor_id, count(DISTINCT symbol) AS n
                FROM l2_adj.factor_value
                WHERE factor_id IN ('member_net_z','member_net_ts_z','member_ls_z',
                                    'member_trend_z','vol_concentration_z')
                  AND trade_date >= CURRENT_DATE - interval '14 days'
                GROUP BY 1,2
              ) x GROUP BY 1
            )
            SELECT d.trade_date, coalesce(s.n, 0), coalesce(f.fac_n, 0),
                   coalesce(f.min_n, 0), coalesce(smed.med, 0)
            FROM d CROSS JOIN smed
            LEFT JOIN s ON s.trade_date = d.trade_date
            LEFT JOIN f ON f.trade_date = d.trade_date
            ORDER BY 1 DESC
        """)
    except Exception as e:  # noqa: BLE001
        return False, label, f"查询失败 {type(e).__name__}", str(e)[:200]
    bad, obs = _eval_factor_mpr_rows(rows)
    return (not bad), label, f"近 {len(rows)} 个交易日 " + " ".join(obs[:4]), (
        "" if not bad else "；".join(bad[:5]) + " → 见 CL-20261110-08 与 CL-20261226-22，按 trade_date 重算 B 组")


def _eval_wr_rows(rows: list) -> tuple[list[str], list[str]]:
    """纯判据：仓单 rows=[(d, exchange, v, med)]。逐交易所对比自身中位数 50%。"""
    if not rows:
        return ["仓单近 7 个交易日无交易日历样本（fail-closed）"], []
    bad: list[str] = []
    latest_obs: dict[str, str] = {}
    seen_latest: set[str] = set()
    for d, ex, v, med in rows:
        v, med = int(v or 0), float(med or 0)
        if med <= 0:
            bad.append(f"{d} {ex} 无历史覆盖中位数基准")
        elif v < med * 0.5:
            bad.append(f"{d} {ex} 仅 {v} 品种（自身中位数 {med:.1f} 的 {v / med:.0%}）")
        if ex not in seen_latest:  # rows 已按 trade_date DESC 排序
            seen_latest.add(ex)
            latest_obs[ex] = f"{ex}={v}/{med:.0f}"
    return bad, [latest_obs[k] for k in sorted(latest_obs)]


def _c_warehouse_receipt_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-22：四所仓单逐日覆盖不得整所断流（日历锚定，含 0 行交易日）。

    背景：2026-12-25 因宿主机 Chromium 被删，``collect_warehouse_receipt.py`` 对
    DCE（16→0）与 GFEX（5→0）整所跳过，``warehouse_receipt_z`` 从 61 掉到 40 品种，
    而仓单此前没有任何覆盖守卫，且采集脚本返回 0 被调度记为 success。
    阈值取各所自身近 35 天非零日中位数的 50%（历史 DCE 在 13~19 间正常波动，最小
    74% 不误报；0 行/1 品种必被抓）。只查最近 7 个已完成交易日，排除 CURRENT_DATE。
    """
    label = "仓单逐日四所覆盖未塌陷（≥ 各所自身中位数 50%，日历锚定含 0 行日）"
    try:
        rows = c.rows("""
            WITH d AS (
              SELECT DISTINCT trade_date FROM public.futures_rule
              WHERE trade_date < CURRENT_DATE
                AND trade_date >= CURRENT_DATE - interval '14 days'
              ORDER BY trade_date DESC LIMIT 7
            ), exs AS (
              SELECT unnest(ARRAY['DCE','GFEX','CZCE','SHFE']) AS exchange
            ), w AS (
              SELECT report_date, exchange, count(DISTINCT symbol) AS n
              FROM l0_raw.warehouse_receipt
              WHERE report_date >= CURRENT_DATE - interval '35 days'
                AND report_date < CURRENT_DATE
              GROUP BY 1, 2
            ), med AS (
              SELECT exchange, percentile_cont(0.5) WITHIN GROUP (ORDER BY n) AS m
              FROM w WHERE n > 0 GROUP BY 1
            )
            SELECT d.trade_date, exs.exchange, coalesce(w.n, 0) AS v, coalesce(med.m, 0) AS med
            FROM d CROSS JOIN exs
            LEFT JOIN w ON w.report_date = d.trade_date AND w.exchange = exs.exchange
            LEFT JOIN med ON med.exchange = exs.exchange
            ORDER BY d.trade_date DESC, exs.exchange
        """)
    except Exception as e:  # noqa: BLE001
        return False, label, f"查询失败 {type(e).__name__}", str(e)[:200]
    bad, latest_obs = _eval_wr_rows(rows)
    return (not bad), label, "最新交易日 " + " ".join(latest_obs) + f"（共检 {len(rows)} 个所-日格）", (
        "" if not bad else "；".join(bad[:6]) + " → 见 CL-20261226-22，查 warehouse_receipt 18:40 采集")


def _c_factor_retired_consist(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-16：因子退役必须「代码真接线 + 库里有标记 + 历史不删」。

    防的是反复出现的「改一半」：退役只写进注释/台账，巡检照样每天告警、
    补算照样每天白跑；或者干脆删掉历史行，让断供看起来消失。
    用 AST 判真实赋值与真实引用（字符串 count 会被注释骗过，见 OPS-DCE-SINA-WIRED）。
    """
    import ast  # noqa: PLC0415

    label = "退役因子 f_amt_conc 在巡检中真接线且历史数据保留"
    p = Path(__file__).resolve().parents[2] / "scripts" / "factor_freshness_check.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]

    # 1) RETIRED_FACTORS 必须是真实赋值（不是注释），且真包含 f_amt_conc
    retired_vals: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(isinstance(t, ast.Name) and t.id == "RETIRED_FACTORS" for t in targets):
            continue
        val = node.value
        if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) \
                and val.func.id in ("frozenset", "set", "tuple", "list"):
            containers = [a for a in val.args if isinstance(a, (ast.Set, ast.List, ast.Tuple))]
        else:
            containers = [val] if isinstance(val, (ast.Set, ast.List, ast.Tuple)) else []
        for cont in containers:
            for el in cont.elts:
                if isinstance(el, ast.Constant) and isinstance(el.value, str):
                    retired_vals.add(el.value)
    if "f_amt_conc" not in retired_vals:
        bad.append("RETIRED_FACTORS 未真实包含 f_amt_conc")
    else:
        obs.append("常量含 f_amt_conc")

    # 2) needs_attention 两个判据入口必须各有一次真实过滤
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "needs_attention"), None)
    n_ref = 0
    if fn is not None:
        for n in ast.walk(fn):
            if isinstance(n, ast.Compare) and any(
                    isinstance(x, ast.Name) and x.id == "RETIRED_FACTORS"
                    for x in [n.left] + list(n.comparators)):
                n_ref += 1
    if n_ref < 2:
        bad.append(f"needs_attention 的 RETIRED_FACTORS 过滤仅 {n_ref} 处（应 2 处）")
    else:
        obs.append(f"过滤 {n_ref} 处")

    # 3) registry 有退役标记；4) 历史行不得被删
    try:
        rows = c.rows("""
            SELECT (SELECT count(*) FROM factor_registry
                     WHERE factor_id='f_amt_conc' AND description LIKE '%CL-20261110-16%'),
                   (SELECT count(*) FROM l2_adj.factor_value WHERE factor_id='f_amt_conc')
        """)
        n_mark, n_hist = int(rows[0][0]), int(rows[0][1])
        if n_mark < 1:
            bad.append("factor_registry 缺退役标记")
        else:
            obs.append("registry 已标记")
        if n_hist < 120000:
            bad.append(f"历史行仅 {n_hist}（疑似误删）")
        else:
            obs.append(f"历史 {n_hist:,} 行保留")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]

    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-16")


def _c_vwap_caliber_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-17：f_vwap_dev 必须真用成交量加权典型价，且数值不再退化。

    旧式 ``(cl - amt/vol)/atr*100`` 在 X888 的 amount 全 NULL 时静默变成
    ``cl/atr*100``：有值、有逐日覆盖，所有新鲜度巡检都看不出语义失真。
    所以这里同时锁「源码真实接线（AST，防注释蒙混）」和「库内数值量级」，
    并要求历史行仍在（防删数据让断言转绿）。
    """
    import ast  # noqa: PLC0415

    label = "f_vwap_dev 采用成交量加权典型价口径且数值未退化"
    p = Path(__file__).resolve().parents[2] / "scripts" / "factor_ic_scan.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]

    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "build_factors"), None)
    if fn is None:
        return False, label, "build_factors 不存在", "factor_ic_scan.py 结构已变"
    expr = None
    has_tpv = False
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) \
                        and t.value.id == "out" and isinstance(t.slice, ast.Constant) \
                        and t.slice.value == "f_vwap_dev":
                    expr = ast.unparse(n.value)
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) \
                        and t.value.id == "ds" and isinstance(t.slice, ast.Constant) \
                        and t.slice.value == "tpv":
                    has_tpv = True
    if expr is None or "vwap_vol" not in expr:
        bad.append("f_vwap_dev 未真实引用 vwap_vol（旧 amt/vol 口径可能回来了）")
    elif "amt" in expr:
        bad.append("f_vwap_dev 仍引用 amt")
    else:
        obs.append("AST: 赋值仅用 vwap_vol")
    if not has_tpv:
        bad.append("build_factors 未构造逐根 tpv（典型价×成交量）")
    else:
        obs.append("tpv 已构造")

    try:
        rows = c.rows("""
            SELECT count(*) AS n,
                   coalesce(max(abs(raw_value)), 0) AS mx,
                   coalesce(percentile_cont(0.99) WITHIN GROUP
                            (ORDER BY abs(raw_value)), 0) AS p99
            FROM l2_adj.factor_value
            WHERE factor_id = 'f_vwap_dev'
              AND trade_date >= current_date - interval '30 days'
              AND symbol IN (SELECT symbol FROM l3_ref.v_tradable_scope)
        """)
        n, mx, p99 = int(rows[0][0]), float(rows[0][1]), float(rows[0][2])
        # 旧口径近 30 天均值 >5,000、最大 >30,000；新口径是「收盘价偏离 VWAP
        # 几个 ATR」，p99 应远小于 1,000。阈值留了一个数量级余量。
        if n < 100:
            bad.append(f"近 30 天仅 {n} 行（疑似删数据或因子断供）")
        elif p99 >= 1000 or mx >= 5000:
            bad.append(f"数值量级异常 p99={p99:.1f} max={mx:.1f}（疑似退化成 cl/atr*100）")
        else:
            obs.append(f"近30天 {n:,} 行 p99={p99:.1f} max={mx:.1f}")
        mark = c.rows("""SELECT count(*) FROM factor_registry
                         WHERE factor_id='f_vwap_dev'
                           AND description LIKE '%CL-20261110-17%'""")
        if int(mark[0][0]) < 1:
            bad.append("factor_registry 缺口径变更标记")
        else:
            obs.append("registry 已声明口径")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]

    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-17")


def _c_git_sync_env_guard(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-20：一致性检查必须先判宿主环境。

    qhyc-api 容器内无 git/docker，误跑会抛 Errno 2 并推「一致性检查失败」
    假告警；宿主 09:00 crontab 本身 success。环境不适用 ≠ 仓库漂移。
    """
    import ast  # noqa: PLC0415

    label = "一致性检查有宿主环境自检，容器内误跑不推假告警"
    p = Path(__file__).resolve().parents[2] / "scripts" / "check_git_prod_sync.py"
    bad, obs = [], []
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:  # noqa: BLE001
        return False, label, f"源码读取失败 {type(e).__name__}", str(e)[:200]
    main = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                 and n.name == "main"), None)
    envfn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_host_env_precheck"), None)
    if envfn is None or not any(
            isinstance(n, ast.Constant) and isinstance(n.value, str)
            and "/.dockerenv" in n.value for n in ast.walk(envfn)):
        bad.append("环境自检未判断 /.dockerenv")
    else:
        obs.append("容器判据存在")
    if main is None:
        bad.append("main 不存在")
    else:
        if not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == "_host_env_precheck" for n in ast.walk(main)):
            bad.append("main 未调用环境自检")
        else:
            obs.append("main 真接线")
        skip_ok = False
        for n in ast.walk(main):
            if not isinstance(n, ast.If):
                continue
            body_calls = [y.func.id for x in n.body for y in ast.walk(x)
                          if isinstance(y, ast.Call) and isinstance(y.func, ast.Name)]
            has_ret0 = any(isinstance(y, ast.Return)
                           and isinstance(y.value, ast.Constant)
                           and y.value.value == 0
                           for x in n.body for y in ast.walk(x))
            if has_ret0 and "_alert" not in body_calls:
                skip_ok = True
                break
        if not skip_ok:
            bad.append("容器 SKIP 分支仍会推告警或不存在")
        else:
            obs.append("SKIP 分支不推告警")
    try:
        n = int(c.rows("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE task_id='cron_git_sync_check'
              AND started_at >= now() - interval '24 hours'
              AND status <> 'success'
              AND (message ILIKE '%无法 fetch%' OR message ILIKE '%Errno 2%')
        """)[0][0])
        if n:
            bad.append(f"近 24h 仍有 {n} 条 Errno 2 假告警流水")
        else:
            obs.append("近24h 无 Errno2 失败")
    except Exception as e:  # noqa: BLE001
        return False, label, f"库内核查失败 {type(e).__name__}", str(e)[:200]
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-20/22")


def _c_v5x_brake_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """V5X 必须**真消费**组合级回撤熔断（CL-20261111-13 / A 接线）。

    背景：熔断模块 ``app/risk/portfolio_brake.py`` 早已齐备、开关
    ``portfolio_brake_enabled=t``、代码审查也过关，但唯一生产消费点
    ``scheduler._apply_portfolio_brake`` 位于 ``_fusion_scan_job`` 里
    ``fusion_v34`` 关闭时的 early return 之后 —— 推送源唯一化为 V5X 后
    **永不可达**，投产链路从未被保护。典型「什么都写了，就是没人读」。

    本断言用 AST 锁四层「现在的行为」，防止再次退化成死代码：
      ① risk 层有 ``brake_state_for_session`` 入口
      ② live.py 有独立消费点且真调用该入口
      ③ 消费点在 ``run_v5x_scan`` 里 ``_persist`` **之前**被调用（落库后再缩放无效）
      ④ 消费点有 fail-open 异常兜底，且 ``format_message`` 收到 ``brake_note``
    """
    import ast  # noqa: PLC0415

    label = "V5X 组合熔断真接线（独立消费点 + 落库前 + fail-open + 文案可见）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        risk = ast.parse((root / "app" / "risk" / "portfolio_brake.py").read_text(
            encoding="utf-8", errors="ignore"))
        if not any(isinstance(n, ast.FunctionDef)
                   and n.name == "brake_state_for_session" for n in ast.walk(risk)):
            bad.append("risk 层缺 brake_state_for_session 入口")
        else:
            obs.append("risk 层入口存在")

        tree = ast.parse((root / "app" / "strategies" / "v5x" / "live.py").read_text(
            encoding="utf-8", errors="ignore"))
        fn = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                   and n.name == "_apply_v5x_portfolio_brake"), None)
        if fn is None:
            bad.append("live.py 缺 _apply_v5x_portfolio_brake 消费点")
        else:
            calls = {x.func.id for x in ast.walk(fn)
                     if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
            if "brake_state_for_session" not in calls:
                bad.append("消费点未真调用 brake_state_for_session")
            else:
                obs.append("消费点真调用 risk 层")
            if not any(isinstance(x, ast.ExceptHandler) for x in ast.walk(fn)):
                bad.append("消费点缺 fail-open 异常兜底（可能误杀信号链）")
            else:
                obs.append("fail-open 兜底")

        run = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                    and n.name == "run_v5x_scan"), None)
        if run is None:
            bad.append("run_v5x_scan 不存在")
        else:
            brake_ln = [x.lineno for x in ast.walk(run)
                        if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                        and x.func.id == "_apply_v5x_portfolio_brake"]
            persist_ln = [x.lineno for x in ast.walk(run)
                          if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                          and x.func.id == "_persist"]
            if not brake_ln:
                bad.append("run_v5x_scan 未调用熔断消费点")
            elif persist_ln and brake_ln[0] > min(persist_ln):
                bad.append("熔断在 _persist 之后（落库后再缩放无效）")
            else:
                obs.append("熔断在落库前生效")
            fm = [x for x in ast.walk(run)
                  if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                  and x.func.id == "format_message"]
            if not fm or not any(k.arg == "brake_note" for k in fm[0].keywords):
                bad.append("format_message 未传 brake_note（用户看不到熔断）")
            else:
                obs.append("文案带熔断警示")

        row = c.rows("""
            SELECT (SELECT enabled::text FROM cfg_feature_switch
                    WHERE switch_key='portfolio_brake_enabled'),
                   (SELECT count(*) FROM portfolio_equity)
        """)
        if row:
            obs.append(f"开关={row[0][0]} 权益样本={int(row[0][1])} 行"
                       "（门槛 20 交易日）")
    except Exception as exc:  # noqa: BLE001
        return False, label, f"检查失败 {type(exc).__name__}", str(exc)[:200]
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_job_failure_loud(c: Ctx) -> tuple[bool, str, str, str]:
    """cron 作业真实失败必须被**集中**汇总进告警 digest（B-1）。

    用 AST 锁「现在的行为」而不是查历史流水：``check_all`` 必须真的调用
    ``_check_job_failures``，且该函数的 SQL 必须同时覆盖 failed/aborted、
    排除 reaped 自愈与守卫自身。防止重演「表建好了没人读」——
    2026-11-12 实测近 3 天 19 条 failed 全静默，正是因为没有任何调用点。
    """
    import ast  # noqa: PLC0415

    label = "cron 作业失败集中汇总进告警 digest（真接线 + 噪声排除）"
    root = Path(__file__).resolve().parents[2]
    bad, obs = [], []
    try:
        code = (root / "app" / "ops" / "alerting.py").read_text(
            encoding="utf-8", errors="ignore")
        tree = ast.parse(code)
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef)
                   and n.name == "_check_job_failures"), None)
        if fn is None:
            bad.append("alerting.py 缺 _check_job_failures")
        else:
            seg = ast.get_source_segment(code, fn) or ""
            for token in ("ops.scheduled_task_run", "'failed'", "'aborted'",
                          "[reaped:", "cron_invariant_guard",
                          "ops.invariant_run"):
                if token not in seg:
                    bad.append(f"失败汇总缺关键判据 {token}")
            if not any(isinstance(x, ast.ExceptHandler) for x in ast.walk(fn)):
                bad.append("失败汇总查询异常时不告警（会静默）")
            else:
                obs.append("查询失败不静默")
        ca = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "check_all"), None)
        if ca is None:
            bad.append("check_all 不存在")
        else:
            calls = {x.func.id for x in ast.walk(ca)
                     if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)}
            if "_check_job_failures" not in calls:
                bad.append("check_all 未调用失败汇总（等于没接线）")
            else:
                obs.append("check_all 真调用")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"AST 检查失败 {type(exc).__name__}: {str(exc)[:100]}")
    try:
        n = c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE started_at >= now() - interval '24 hours'
              AND status IN ('failed','aborted')
              AND coalesce(message,'') NOT LIKE '%[reaped:%'
              AND task_id <> 'cron_invariant_guard'
        """)
        obs.append(f"近24h真实失败 {int(n or 0)} 条")
    except Exception as exc:  # noqa: BLE001
        obs.append(f"流水统计不可用({type(exc).__name__})")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_v5x_brake_close_safe(c: Ctx) -> tuple[bool, str, str, str]:
    """组合熔断不得误伤 CLOSE 平仓手数（CL-20261112-06 P0-2，行为级）。

    直接 import 纯函数跑一次 scalar=0，比「源码里有没有 if」更可信；
    同时锁消费点真调用、CLOSE 文案真展示手数（否则用户看不出被清零）。
    """
    from types import SimpleNamespace  # noqa: PLC0415

    label = "组合熔断 scalar=0 时平仓手数保持不变（行为探针 + 真接线）"
    bad, obs = [], []
    try:
        from app.strategies.v5x.live import scale_signal_lots

        sigs = [SimpleNamespace(action="OPEN", lots=2.0),
                SimpleNamespace(action="ADD", lots=2.0),
                SimpleNamespace(action="CLOSE", lots=2.0)]
        n_scaled, n_exempt = scale_signal_lots(sigs, 0.0)
        if (n_scaled, n_exempt) != (2, 1):
            bad.append(f"缩放计数异常 scaled={n_scaled} exempt={n_exempt}")
        if sigs[2].lots != 2.0:
            bad.append("scalar=0 把 CLOSE 平仓手数清零（清仓观望时禁止离场）")
        else:
            obs.append("scalar=0 CLOSE lots 2.0 保持")
        if sigs[0].lots != 0.0 or sigs[1].lots != 0.0:
            bad.append("scalar=0 未把开仓/加仓手数清零")
        else:
            obs.append("OPEN/ADD lots 归零")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"熔断行为探针失败 {type(exc).__name__}: {str(exc)[:140]}")
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "strategies"
               / "v5x" / "live.py").read_text(encoding="utf-8", errors="ignore")
        if "scale_signal_lots(sigs" not in src:
            bad.append("消费点未调用纯函数（函数写好了没人用）")
        else:
            obs.append("消费点真调用")
        if "平仓手数" not in src:
            bad.append("CLOSE 文案不展示手数，用户看不出异常")
        else:
            obs.append("CLOSE 文案展示手数")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"静态接线检查失败 {type(exc).__name__}: {str(exc)[:100]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_infer_after_map_refresh(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261113-03：反推推断作业必须排在 main_contract_map 上游刷新**之后**。

    11-13 实证：``daily_futures_refresh``(18:10) 才把当日 50 行写进
    ``main_contract_map``（created_at 18:10:19），而 ``infer_main_contract_daily``
    (17:25) 早 45 分钟跑——脚本取「最近 5 个交易日」时当日行还不存在，日志只会
    处理 11-06/09/10/11/12，于是字典永远停在 T-1，INFER-FRESH / FOLLOW 每交易日
    18:10 后必 FAIL。旧 CL-20261112-11 收口时靠 22:23 手动补跑掩盖，**没有锁住
    这条依赖**，一天之后就回归。

    三段衡量的都是「此刻」，不靠历史窗口衰减：
      1. DB 字典两作业均 enabled，且 infer 的 cron 时刻严格晚于 refresh；
      2. 最近一次 infer **实际运行**的上海本地时刻也晚于 refresh —— 这条专抓
         「字典改了、宿主 crontab 没改」：真正执行推断的是宿主 task_runner，
         只改字典会照样假绿（skill 坑 #2/#9 的同款陷阱）；
      3. 推断脚本仍在，防写入方再次被清理。
    """
    label = "主连反推推断排在上游 main_contract_map 刷新之后"
    bad: list[str] = []
    obs: list[str] = []

    def _hhmm(sched: str) -> "int | None":
        """5 段 cron 的前两段（分 时）→ 当日绝对分钟数。"""
        p = (sched or "").split()
        if len(p) < 2:
            return None
        try:
            return int(p[1]) * 60 + int(p[0])
        except ValueError:
            return None

    mr: "int | None" = None
    try:
        cfg = {r[0]: (r[1], r[2]) for r in c.rows(
            "SELECT task_id, enabled, schedule FROM ops.scheduled_task "
            "WHERE task_id IN ('infer_main_contract_daily','daily_futures_refresh')")}
        inf, ref = cfg.get("infer_main_contract_daily"), cfg.get("daily_futures_refresh")
        if not inf or not ref:
            bad.append("ops.scheduled_task 缺 infer/daily_futures_refresh 字典行")
        else:
            if inf[0] is not True or ref[0] is not True:
                bad.append("推断或上游刷新作业未 enabled")
            mi, mr = _hhmm(inf[1]), _hhmm(ref[1])
            obs.append(f"cron infer={inf[1]} refresh={ref[1]}")
            if mi is None or mr is None:
                bad.append("两作业 schedule 不是 5 段 cron，无法判时序")
            elif mi <= mr:
                bad.append(f"推断 cron 时刻不晚于上游刷新"
                           f"（infer={mi}min / refresh={mr}min）")
            else:
                obs.append(f"字典时序 OK（+{mi - mr}min）")

        # 2) 实际运行时刻（宿主 crontab 才是真执行者）
        last = c.scalar(
            "SELECT (max(started_at) AT TIME ZONE 'Asia/Shanghai') "
            "FROM ops.scheduled_task_run "
            "WHERE task_id='infer_main_contract_daily' AND status='success'")
        if last is None:
            bad.append("流水无 infer_main_contract_daily 成功记录")
        else:
            obs.append(f"最近实跑 {last:%m-%d %H:%M} CST")
            if mr is not None and (last.hour * 60 + last.minute) <= mr:
                bad.append(f"最近一次推断实跑 {last:%H:%M} 仍早于上游刷新 "
                           "→ 宿主 crontab 漏改（只改字典不生效）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询失败 {type(exc).__name__}: {str(exc)[:160]}")

    # 3) 写入方仍在
    root = Path(__file__).resolve().parents[2]
    if not (root / "scripts" / "ops" / "infer_main_contract.py").exists():
        bad.append("scripts/ops/infer_main_contract.py 消失（写入方再次被清理）")
    else:
        obs.append("写入脚本在库")

    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_l0_cross_src_quiet(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-09：改造后不得再新增跨源冲突留痕。

    078 触发器 22:00 上线后捕获 337 行历史留痕，migration 079 把当时的
    ``max(last_seen)`` / ``sum(n_attempts)`` 钉成基线。本断言衡量「此刻」：
    只要冲突表比基线更新/累加，就说明实时链路又去重写了已被其它 src 占据的键。

    同时要求**目标交易日内**有 continuous 采集审计且 guard_failed=false ——
    否则「采集停了」也会让冲突表安静，那是最典型的假绿。

    ★ 2026-11-15（CL-20261115-01）：原用「近 24h」硬窗，周末/长假必然零轮次
    而误报。改按 futures_rule 交易日归属，并保留日历新鲜度硬判据。
    """
    label = "实时采集不再反复重写跨源占位键（CL-20261112-09）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        b = c.rows(
            "SELECT value_ts, value_num FROM ops.l0_guard_baseline "
            "WHERE key='conflict_last_seen'"
        )
        if not b:
            bad.append("缺 ops.l0_guard_baseline 基线（migration 079 未执行）")
            base_ts, base_num = None, None
        else:
            base_ts, base_num = b[0][0], b[0][1]
        cur_ts = c.scalar("SELECT max(last_seen) FROM ops.l0_src_conflict")
        cur_num = c.scalar(
            "SELECT coalesce(sum(n_attempts), 0) FROM ops.l0_src_conflict"
        )
        obs.append(f"基线 last_seen={base_ts} attempts={base_num}")
        obs.append(f"当前 last_seen={cur_ts} attempts={cur_num}")
        if base_ts is not None:
            if cur_ts is not None and cur_ts > base_ts + timedelta(minutes=5):
                bad.append(
                    f"改造后新增跨源冲突留痕（{cur_ts} 晚于基线 {base_ts}）"
                )
            if base_num is not None and int(cur_num or 0) > int(base_num) + 2:
                bad.append(f"n_attempts 仍在累加：{cur_num} > 基线 {base_num}")
        d, cal_note = _l0_session_day(c)
        if cal_note:
            bad.append(cal_note)
        if d is None:
            obs.append("交易日窗口=不可用")
        else:
            win = f"({_L0_SESSION_DAY_SQL}) = :d"
            n_audit = c.scalar(
                "SELECT count(*) FROM ops.l0_ingest_audit "
                f"WHERE chain='continuous' AND {win}", d=d)
            n_failed = c.scalar(
                "SELECT count(*) FROM ops.l0_ingest_audit "
                f"WHERE chain='continuous' AND {win} "
                "  AND extra->>'guard_failed' = 'true'", d=d)
            obs.append(
                f"目标交易日={d} continuous 审计={n_audit} guard_failed={n_failed}")
            if int(n_audit or 0) == 0:
                bad.append(
                    f"交易日 {d} 无 continuous 采集审计：无法排除「采集停了所以没冲突」")
            if int(n_failed or 0) > 0:
                bad.append(f"交易日 {d} 有 {n_failed} 轮跨源占位查询降级（guard_failed=true）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_l0_replay_bounded(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261112-09：实时窗口必须真的被裁切，且两条采集链都真接了护栏。

    不只看配置里有没有参数 —— 查 ``ops.l0_ingest_audit`` 的实测
    ``max_lookback_bars``，并核对源码里 ``tail_bars`` /
    ``filter_cross_src_occupied`` 是否仍被真实调用（防「表建了没人读」）。
    """
    import os

    label = "实时重放窗口受控且两条采集链真接护栏（CL-20261112-09）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        try:
            limit = int(os.getenv("QHYC_L0_REALTIME_BARS", "120") or 120)
        except ValueError:
            limit = 120
        # 2026-11-15（CL-20261115-01）：周末/长假「近 24h 零轮次」是休市而非
        # 护栏停摆，按交易日归属取窗口；日历未播种超过 10 天则显式报出。
        d, cal_note = _l0_session_day(c)
        if cal_note:
            bad.append(cal_note)
        if d is None:
            mx = n_cand = n_runs = 0
            obs.append("交易日窗口=不可用")
        else:
            r = c.rows(
                "SELECT coalesce(max(max_lookback_bars) FILTER "
                "(WHERE extra->>'full_window' IS DISTINCT FROM 'true'), 0), "
                "       coalesce(max(max_lookback_bars) FILTER "
                "(WHERE extra->>'full_window' = 'true'), 0), "
                "       coalesce(sum(n_candidates), 0), count(*) "
                "FROM ops.l0_ingest_audit "
                f"WHERE chain='continuous' AND ({_L0_SESSION_DAY_SQL}) = :d",
                d=d,
            )
            mx, mx_full, n_cand, n_runs = (tuple(r[0]) if r else (0, 0, 0, 0))
            obs.append(
                f"目标交易日={d} 实时最大候选={mx} 全窗口重采最大={mx_full} "
                f"候选总数={n_cand} 轮次={n_runs}")
        obs.append(f"配置上限={limit}")
        if int(n_runs or 0) == 0:
            bad.append("目标交易日无 continuous 采集审计（护栏可能从未运行）")
        if int(n_cand or 0) == 0:
            bad.append("目标交易日候选行数恒为 0（采集空转）")
        if int(mx or 0) > limit + 5:
            bad.append(f"实时窗口未被裁切：实测 {mx} 根 > 上限 {limit}+5")
        # CL-20261228-14：收盘后 3 天窗口幂等重采是合法全窗口链路，但不能
        # 突破新浪 period=1 的 1023 根物理上限；实时链路 120+5 门槛不放宽。
        if int(mx_full or 0) > 1023 + 5:
            bad.append(f"全窗口重采突破 1023 根源上限：{mx_full}")

        root = Path(__file__).resolve().parents[2]
        mc = (root / "app" / "ingest" / "minute_collector.py").read_text(
            encoding="utf-8", errors="ignore"
        )
        cc = (root / "app" / "ingest" / "contract_minute_collector.py").read_text(
            encoding="utf-8", errors="ignore"
        )
        if "tail_bars(" not in mc or "filter_cross_src_occupied(" not in mc:
            bad.append("continuous 链路不再真实调用裁切/跨源跳过")
        if "filter_cross_src_occupied(" not in cc:
            bad.append("contract 链路不再真实调用跨源跳过")
        obs.append("两条链路源码真实引用护栏")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/读源码失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


EXIT_SCAN_MIN_CONSEC_OK = 6       # CL-20261231-02 事前锁定：最近失败后连续成功 >=6 次（5min 调度×6）
EXIT_SCAN_MAX_STALE_MIN = 15      # 事前锁定：最新运行距今 <=15 分钟（容忍 3 个调度周期，防作业停摆）
EXIT_SCAN_LOOKBACK_HOURS = 48     # 只读查询窗口，防无界扫表；判定本身不依赖窗口滑出


def _exit_scan_consecutive_ok(rows, now) -> tuple[bool, str, str, str]:
    """纯函数判定：最近失败后已连续成功 >=6 次，且当前 15min 内仍在运行。

    CL-20261231-02 替换原「近 24h 滚动错误窗口」。旧口径有两个结构性缺陷：
      ① 靠时间衰减转绿（单次历史失败要等满 24h），属「拿历史窗口凑数」；
      ② 作业停摆后 24h 内无失败记录仍判 PASS，空集假等价。
    新口径只认「此刻可判定」的真实行为，且严格不弱于旧口径：
      · 成功 = status='success' 且 message 中 exit_plan_failed 显式解析出 0；
      · 任何 status 异常 / 缺计数字段 / exit_plan_failed>0 均记为失败并打断连续段；
      · 无运行记录、连续成功 <6、最后失败后仍有失败、或最新运行距今 >15min 一律 FAIL。
    """
    import re as _re
    from datetime import timedelta, timezone

    label = "离场扫描最近失败后已连续成功 >=6 次且当前未停摆（当下可判定）"
    expect = f"连续成功>={EXIT_SCAN_MIN_CONSEC_OK}次且最新运行距今<={EXIT_SCAN_MAX_STALE_MIN}min；失败判据不放宽"
    pat = _re.compile(r"['\"]?exit_plan_failed['\"]?\s*[:=]\s*(\d+)")
    if not rows:
        return False, label, "窗口内零运行记录（禁空集假等价）", expect
    parsed = []
    for r in rows:
        ts, status, msg = r[0], str(r[1] or "").strip().lower(), str(r[2] or "")
        m = pat.search(msg)
        failed_n = int(m.group(1)) if m else None
        ok_row = (status == "success" and failed_n == 0)
        parsed.append((ts, ok_row, failed_n, msg[:160]))
    last_fail = max((i for i, p in enumerate(parsed) if not p[1]), default=None)
    after = parsed[last_fail + 1:] if last_fail is not None else parsed
    streak = 0
    for p in after:
        if not p[1]:
            break
        streak += 1
    now_utc = now.astimezone(timezone.utc)
    last_ts = parsed[-1][0]
    if last_ts.tzinfo is None:
        last_ts = last_ts.replace(tzinfo=timezone.utc)
    stale_min = (now_utc - last_ts.astimezone(timezone.utc)).total_seconds() / 60.0
    fail_desc = (f"最近失败 {parsed[last_fail][0]} failed={parsed[last_fail][2]} "
                 f"| {parsed[last_fail][3]}") if last_fail is not None else "窗口内无失败"
    obs = (f"last_fail={fail_desc} | 连续成功={streak}/{len(after)} "
           f"| 总运行={len(rows)} | 最新运行距今={stale_min:.1f}min")
    reasons = []
    if last_fail is not None and streak != len(after):
        reasons.append("最近失败后仍有失败运行")
    if streak < EXIT_SCAN_MIN_CONSEC_OK:
        reasons.append(f"连续成功仅 {streak} 次 < {EXIT_SCAN_MIN_CONSEC_OK}")
    if stale_min > EXIT_SCAN_MAX_STALE_MIN:
        reasons.append(f"最新运行距今 {stale_min:.1f}min > {EXIT_SCAN_MAX_STALE_MIN}min（作业停摆）")
    return (not reasons), label, obs, ("；".join(reasons) + (" | " + fail_desc if reasons else ""))


def _c_exit_scan_fail(c: Ctx) -> tuple[bool, str, str, str]:
    """离场扫描失败当下可判定：最近失败后必须连续 >=6 次成功且当前未停摆。

    ★ 2026-12-15（CL-20261215-09）
    2026-12-14 夜盘 five_min_exit_scan 连续 4 次失败（SH888 计划，5m 桶不完整），
    原实现只留 ERROR 日志后「跳过并继续下一计划」，而 ops_monitor 与守卫都没有
    这一项 → 持仓离场保护可静默缺失，无人知晓。fail-loud 只写日志不算防护。
    作业现在把失败计数随返回值写入运行流水 message，本守卫据此判定。

    ★ 2026-12-31（CL-20261231-02）
    CL-20261231-01 修复跨午休空桶误报后，12-30 13:35 单次历史失败仍使全量守卫
    停在 291/292、须等 24h 窗口自然滑出。按反告警疲劳纪律改为「最近失败后已连续
    成功」的当下可判定断言：不放宽 exit_plan_failed 判据、不修改历史流水、不 WAIVE，
    且新增「最新运行距今 <=15min」防停摆空集假绿。
    """
    try:
        rows = c.rows(f"""
            SELECT started_at, status, coalesce(message, '')
            FROM ops.scheduled_task_run
            WHERE task_id = 'five_min_exit_scan'
              AND started_at > now() - interval '{EXIT_SCAN_LOOKBACK_HOURS} hours'
            ORDER BY started_at ASC
        """)
    except Exception as exc:  # noqa: BLE001
        return False, "离场扫描最近失败后已连续成功 >=6 次且当前未停摆（当下可判定）", \
            "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    from datetime import datetime, timezone
    return _exit_scan_consecutive_ok(rows, datetime.now(timezone.utc))


def _c_ops_qhyc_pipeline_off(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-02：已下线的简报管线任务字典保持 disabled（防监控假绿）。

    qhyc-pipeline.service 12-03 stop+disable（CL-20261215-04 多空策略简报下线），
    但 11 个 pipeline_* 作业字典曾仍 enabled=t，v_scheduled_task_status 不标 stale
    → 13:30/14:00 等未触发也看不出。字典与服务状态必须同向。
    """
    label = "已下线简报管线(pipeline_* ×11 + 服务行)字典保持 disabled"
    try:
        rows = c.rows("""
            SELECT task_id, enabled FROM ops.scheduled_task
            WHERE task_id = 'qhyc-pipeline.service'
               OR task_id ~ '^pipeline_signal_'
               OR task_id IN ('pipeline_daily', 'pipeline_check')
            ORDER BY task_id
        """)
    except Exception as exc:  # noqa: BLE001
        return False, label, "查询失败", f"{type(exc).__name__}: {str(exc)[:150]}"
    on = [str(r[0]) for r in rows if r[1]]
    if not rows:
        return False, label, "字典缺失", "未找到 pipeline_* 字典行（不可判定，fail-closed）"
    if on:
        return False, label, f"仍启用 {len(on)} 项", "已下线服务对应任务仍 enabled=true: " + ",".join(on[:8])
    return True, label, f"全部 disabled({len(rows)}行)", "与 qhyc-pipeline.service disabled 对齐"


def _c_logger_bound(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261125-01：凡真实调用 logger.xxx(...) 的模块必须绑定 logger。

    生产实证：runner.py:103 的 logger.warning 从未导入 logger，no-fresh 分支
    每次触发 NameError，five_min_scan 近 24h failed=4。同类问题已在
    guard_invariants.py(CL-20261124-04) 与此处各出现一次——用 AST 全项目
    扫描一次性锁死「调用了却没绑定」，且只认真实 Call 节点，不把注释/
    docstring 里的 `logger.warning` 字样算进来（避免自判 FAIL）。
    """
    import ast as _ast

    root = _REPO_ROOT
    missed: list[str] = []
    n_calls = 0
    n_files = 0
    for sub in ("app", "scripts"):
        base = root / sub
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            try:
                tree = _ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
            except Exception:  # noqa: BLE001
                continue
            calls = [
                n for n in _ast.walk(tree)
                if isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                and isinstance(n.func.value, _ast.Name) and n.func.value.id == "logger"
            ]
            if not calls:
                continue
            n_files += 1
            n_calls += len(calls)
            bound = False
            for n in _ast.walk(tree):
                if isinstance(n, _ast.ImportFrom) and any(a.name == "logger" for a in n.names):
                    bound = True
                if isinstance(n, _ast.Import) and any(a.asname == "logger" for a in n.names):
                    bound = True
                if isinstance(n, _ast.Assign) and any(
                    isinstance(t, _ast.Name) and t.id == "logger" for t in n.targets
                ):
                    bound = True
                if isinstance(n, _ast.AnnAssign) and isinstance(n.target, _ast.Name) \
                        and n.target.id == "logger":
                    bound = True
            if not bound:
                missed.append(str(path.relative_to(root)))
    # runner.py 是本次故障点，额外做精确回归：必须存在绑定且其 no-fresh 分支保留 logger 调用。
    runner_path = root / "app" / "strategies" / "five_min" / "runner.py"
    runner_ok = False
    if runner_path.is_file():
        src = runner_path.read_text(encoding="utf-8", errors="ignore")
        runner_ok = ("from app.core.logging import logger" in src
                     and "logger.warning(" in src
                     and "%s" not in src)  # loguru 只认 {}，%s 会丢参数（CL-20261125-01）
    ok = not missed and runner_ok
    obs = f"logger_calls={n_calls}/files={n_files}/unbound={len(missed)}/runner_ok={runner_ok}"
    return ok, "所有 logger.xxx 调用模块均绑定 logger", obs, \
        ("" if ok else "未绑定模块：" + ",".join(missed)
         + ("；runner.py 导入/调用缺失" if not runner_ok else ""))


def _c_auth_fail_closed(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261201-01：鉴权必须 fail-closed（未配 key 拒绝，而非放行）。

    历史漏洞（安全审查 H1+H2）：security.verify_api_key 在未配置真实 key 时
    ``return None`` 放行全部路由；且前端把共享 key 打进浏览器 bundle。这里用
    源码级断言锁死「未启用即拒绝」语义，防将来被改回放行。
    """
    root = Path(__file__).resolve().parents[2]
    sec = root / "app" / "core" / "security.py"
    label = "鉴权 fail-closed（未配 key 拒绝）+ 会话 Cookie 双通道"
    if not sec.exists():
        return False, label, "缺 security.py", "文件缺失"
    src = sec.read_text(encoding="utf-8", errors="ignore")
    bad: list[str] = []
    # 1) 未启用分支必须抛 503（不是 return None / pass）
    if "status_code=503" not in src:
        bad.append("未配 key 未返回 503（可能 fail-open）")
    if "return None  # 鉴权未启用" in src or "return None  # 放行" in src:
        bad.append("残留旧 fail-open 注释/返回")
    # 2) 会话 Cookie 通道存在
    if "SESSION_COOKIE" not in src or "qhyc_session" not in src:
        bad.append("会话 Cookie 通道缺失")
    if "verify_session_token" not in src:
        bad.append("会话校验函数缺失")
    # 3) 前端不再打包 VITE_API_KEY（杜绝密钥进 bundle）。
    #    CL-20261216-18：只认非注释代码里的真实构建期读取，避免整改说明注释
    #    触发误报。web/ 只在镜像构建阶段存在，容器内是 ro bind mount；
    #    文件不存在时跳过，正确性由 Dockerfile 断言兜底。
    web_api = root / "web" / "src" / "api.jsx"
    if web_api.exists():
        wajs = web_api.read_text(encoding="utf-8", errors="ignore")
        if _frontend_bundles_api_key(wajs):
            bad.append("前端 api.jsx 仍打包 VITE_API_KEY（密钥会泄露进 bundle）")
    dockerfile = root / "Dockerfile"
    if dockerfile.exists():
        dk = dockerfile.read_text(encoding="utf-8", errors="ignore")
        if "ARG VITE_API_KEY" in dk or "ENV VITE_API_KEY" in dk:
            bad.append("Dockerfile 仍注入 VITE_API_KEY")
    obs = "fail-closed=503/会话Cookie/前端不打包key"
    return (not bad), label, obs, ("" if not bad else "；".join(bad))


def _c_gap_backfill_lock_guard(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261216-21：补数作业不得把无界 CTE 长时间关在分钟管线锁里。

    2026-12-16 21:53 实证：预检/写入合并在锁内执行，持锁 214.8s 并堵住
    ``minute_and_bars``。这里用源码断言锁死：锁外同口径预检、锁内
    statement_timeout 硬超时、持锁超阈值告警、流水留痕持锁时长。
    CL-20261217-02 补：ranked 的 c 侧时间窗 + g.ts=c.ts 直接等值（否则
    contract 全历史 JOIN 慢查询 120s 超时，每 5 分钟一轮全 failed）。
    """
    root = Path(__file__).resolve().parents[2]
    p = root / "app" / "scheduler.py"
    label = "补数作业锁外预检 + 语句超时 + 持锁时长告警"
    if not p.exists():
        return False, label, "缺 scheduler.py", "文件缺失"
    from app.jobs.source_tree import get_function_source, read_scheduler_sources
    src = read_scheduler_sources(root)
    job = get_function_source(root, "_continuous_gap_backfill_job")
    # CL-20261221-03：两处 SQL 改为 text(f"""...) 以插入 _GAP_TS_WINDOW_CLAUSE，
    # 这里同时兼容 text(""" 与 text(f""" 两种前缀，否则切割失败会让 detect/main
    # 变空串 → 全部子检查假 FAIL（断言本身坏，不是口径坏）。
    def _sql_body(marker: str) -> str:
        i = src.find(marker)
        if i < 0:
            return ""
        tail = src[i + len(marker):]
        j = tail.find('""")')
        return tail[:j] if j >= 0 else tail

    detect = _sql_body("_CONTINUOUS_GAP_DETECT_SQL = text(")
    main = _sql_body("_CONTINUOUS_GAP_SQL = text(")
    bad: list[str] = []
    if "_CONTINUOUS_GAP_DETECT_SQL).first()" not in job:
        bad.append("作业无锁外预检")
    if "with minute_pipeline_lock()" not in job:
        bad.append("作业不再持有分钟管线锁（口径变更须复核）")
    elif (job.find("_CONTINUOUS_GAP_DETECT_SQL")
          > job.find("with minute_pipeline_lock()")):
        bad.append("预检发生在加锁之后（慢查询仍被关进锁里）")
    if not all(k in detect for k in (
            "bool_or(layer = 'contract') AS hc",
            "bool_or(layer = 'continuous') AS h888",
            "WHERE hc AND NOT h888")):
        bad.append("预检与写入缺口口径不一致")
    if "SELECT v, ts FROM m WHERE hc AND NOT h888" not in main:
        bad.append("主 SQL gaps 口径变更，预检可能漏判")
    # CL-20261217-02：ranked 的 c 侧必须有与 m 相同的时间窗、JOIN 用直接等值，
    # 否则 contract 全历史参与 JOIN+row_number，实测 120s 超时、每轮 failed 并堵管线。
    if "c.ts >= now() - interval '1 day'" not in main:
        bad.append("主 SQL ranked 的 c 侧无时间窗（会全历史 JOIN 慢查询超时）")
    if "g.ts = c.ts" not in main:
        bad.append("主 SQL JOIN 未用 g.ts=c.ts 直接等值（date_trunc 阻止索引下推）")
    if "SET LOCAL statement_timeout" not in job:
        bad.append("锁内语句无 statement_timeout 硬超时")
    if "_GAP_LOCK_WARN_SEC" not in job or "logger.warning" not in job:
        bad.append("持锁超阈值无告警")
    if "lock_held_sec" not in job:
        bad.append("流水未留痕 lock_held_sec")
    obs = "锁外预检/锁内超时/持锁告警/流水留痕"
    return (not bad), label, obs, ("" if not bad else "；".join(bad))


def _c_ops_plf_mi_auto_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-03：盘立方影子层自动刷新已挂 crontab 且异常不吞 returncode。

    1. 字典 cron_plf_mi_map_daily enabled=true、executor=crontab、schedule 钉死；
    2. 近 7 日有 success 流水且 task_runner 回填的 host_cron 与字典 schedule 一致；
    3. 近 7 日不存在 status=success 但 exit_code<>0 的吞码假绿流水。
    """
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        d = c.rows("""
            SELECT enabled::text, executor, schedule
            FROM ops.scheduled_task WHERE task_id='cron_plf_mi_map_daily'
        """)
        if not d:
            return False, "自动刷新任务已登记", "缺字典行", "补 ops.scheduled_task 行"
        enabled, executor, schedule = d[0]
        r = c.rows("""
            SELECT count(*) FILTER (WHERE status='success' AND exit_code=0
                                     AND payload->>'host_cron' = :sched) AS n_ok,
                   count(*) FILTER (WHERE status='success'
                                     AND (exit_code IS NULL OR exit_code <> 0)) AS n_swallow
            FROM ops.scheduled_task_run
            WHERE task_id='cron_plf_mi_map_daily'
              AND started_at >= now() - interval '7 days'
        """, sched=schedule)
        n_ok, n_swallow = r[0]
        ok = (enabled in ("t", "true", "1") and executor == "crontab"
              and schedule == "45 18 * * 1-5" and n_ok >= 1 and n_swallow == 0)
        return (ok, "影子层自动刷新已挂 crontab 且异常不吞 returncode",
                f"enabled={enabled} executor={executor} schedule={schedule} "
                f"ok_runs_7d={n_ok} swallowed_rc={n_swallow}",
                "" if ok else "检查 crontab / ops.scheduled_task 与 task_runner 退出码传播")
    except Exception as exc:  # noqa: BLE001
        return False, "影子层自动刷新已挂 crontab 且异常不吞 returncode", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_ops_synth_l1_stale_window(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-10：指数层 stale 检查 l1 分支必须带时间窗下界。

    只读对拍（4 表）证明新旧 SQL 的 stale 集合逐位一致，耗时 8556.6ms → 347.9ms；
    此处仅做静态钉死，不约束运行时查询结果，避免非交易日误报。
    """
    label = "指数层 stale 检查 l1 时间窗下界（CL-20261226-10）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "app/ingest/synthesizer.py").read_text(encoding="utf-8")
    start = src.find("def _index_layer_stale(")
    end = src.find("\ndef _synth_one(", start)
    blk = src[start:end] if start >= 0 and end > start else ""
    bad: list[str] = []
    if not blk:
        bad.append("找不到 _index_layer_stale 函数体")
    else:
        if "bucket >= :since_lo" not in blk:
            bad.append("l1 分支缺 bucket >= :since_lo 下界")
        if '"since_lo"' not in blk and "'since_lo'" not in blk:
            bad.append("params 缺 since_lo 绑定")
        if "timedelta(days=2)" not in blk:
            bad.append("since_lo 未覆盖 1 天容忍窗口")
    return (not bad), label, "l1_window_bounded=" + str(not bad), "; ".join(bad)


def _c_ops_guard_modular_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-11：守卫按域拆模块接线与 3 个零引用研究脚本归档完整性。

    宽松判据：只钉域模块包存在、273 项注册与函数总量对齐、归档脚本不回流；
    不约束域划分与函数文本，避免误伤后续合法重构。
    """
    label = "守卫按域拆模块接线与死脚本归档（CL-20261226-11）"
    root = Path(__file__).resolve().parents[2]
    gdir = root / "scripts/ops/guards"
    need = ("__init__.py", "common.py", "aggregate.py", "scope.py", "data.py",
            "ops.py", "ops_schedule.py", "ops_alert.py", "ops_disk.py",
            "research.py", "plf.py", "evidence.py", "misc.py",
            "misc_v5x.py", "misc_5m.py", "misc_roll.py", "mkt_temp.py", "fund.py")
    bad = [f"缺域模块 {n}" for n in need if not (gdir / n).is_file()]
    archived = ("ab_s2_sl_atr.py", "analyze_top5_diversify.py")
    back = [n for n in archived if (root / "scripts/ops" / n).exists()]
    if back:
        bad.append("已归档零引用脚本回流：" + ", ".join(back))
    from scripts.ops import guard_invariants as gi
    import ast as _ast
    n_reg = len(gi.INVARIANTS)
    n_fn = 0
    for n in need:
        if n.endswith(".py") and n not in ("__init__.py", "common.py", "aggregate.py"):
            tree = _ast.parse((gdir / n).read_text(encoding="utf-8"))
            n_fn += sum(1 for x in tree.body
                        if isinstance(x, _ast.FunctionDef) and x.name.startswith("_c_"))
    if n_reg < 1 or n_reg != n_fn:
        bad.append(f"INVARIANTS 注册数 {n_reg} 与域模块 AST 函数数 {n_fn} 不对齐")
    obs = f"registered={n_reg} domain_funcs_ast={n_fn} modules={len(need)} archived_out={not back}"
    return (not bad), label, obs, "; ".join(bad)


def _c_ops_collect_concurrency_bounded(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-12：采集并发抓取/串行落库结构与并发度上界。

    并发化原落地于 CL-20261109-17（生产热路径 workers=6，影子对拍 8 品种
    串行 3.13s vs 并发 6 路 1.42s、逐行哈希 8/8 一致、0 写库）。此处仅钉
    结构与上界 [2,12]，允许合法调整并发度，不过严约束实现细节。
    """
    label = "采集并发度上界与并发抓取/串行落库结构（CL-20261226-12）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    from app.jobs.source_tree import read_scheduler_sources
    sched = read_scheduler_sources(root)
    bad: list[str] = []
    if "def _collect_parallel" not in src or "ThreadPoolExecutor" not in src:
        bad.append("并发抓取入口缺失")
    if "record_range_meta(" not in src:
        bad.append("采集取数元数据埋点缺失")
    import re as _re
    m = _re.search(r"mc\.collect_all\(workers=(\d+)", sched)
    w = int(m.group(1)) if m else None
    if w is None or not (2 <= w <= 12):
        bad.append(f"生产热路径 workers={w} 不在 [2,12]")
    obs = f"workers={w} parallel_fetch_serial_upsert=Y metadata_wired=Y"
    return (not bad), label, obs, "; ".join(bad)


def _c_ops_guard_split_ast_complete(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-14：守卫域模块 AST 结构完整性（不硬编码模块清单/数量）。

    钉住三件事：① 所有域模块 AST 可解析且保留 __file__ 重映射与 common 导入；
    ② 域函数定义无重名、无遗漏（与 INVARIANTS 注册回调逐名一一对应）；
    ③ 拆分可继续演进，不约束具体域划分与行数，避免误伤合法重构。
    """
    import ast as _ast
    from collections import Counter as _Counter

    label = "守卫域模块 AST 顶层节点完整与注册一一对应（CL-20261226-14）"
    root = Path(__file__).resolve().parents[2]
    gdir = root / "scripts/ops/guards"
    bad: list[str] = []
    seen: list[str] = []
    for p in sorted(gdir.glob("*.py")):
        if p.name in ("__init__.py", "common.py", "aggregate.py"):
            continue
        try:
            tree = _ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            bad.append(f"{p.name} AST 解析失败 {exc}")
            continue
        src = p.read_text(encoding="utf-8")
        if '__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")' not in src:
            bad.append(f"{p.name} 缺 __file__ 重映射")
        if "from .common import *" not in src:
            bad.append(f"{p.name} 缺 common 导入")
        seen += [n.name for n in tree.body if isinstance(n, _ast.FunctionDef) and n.name.startswith("_c_")]

    dup = [n for n, k in _Counter(seen).items() if k > 1]
    if dup:
        bad.append("重复定义域函数：" + ", ".join(sorted(dup)))
    from scripts.ops import guard_invariants as gi
    reg = sorted(getattr(fn, "__name__", "") for _, _, _, fn in gi.INVARIANTS)
    if len(reg) != len(gi.INVARIANTS):
        bad.append("INVARIANTS 存在重复回调")
    if sorted(seen) != reg:
        only_def = sorted(set(seen) - set(reg))
        only_reg = sorted(set(reg) - set(seen))
        bad.append(f"域函数与注册不对齐 def_only={only_def[:3]} reg_only={only_reg[:3]}")
    obs = f"modules={len([p for p in sorted(gdir.glob('*.py')) if p.name not in ('__init__.py','common.py','aggregate.py')])} funcs={len(seen)} registered={len(gi.INVARIANTS)} dup={len(dup)}"
    return (not bad), label, obs, "; ".join(bad)


def _c_ops_shadow_l2_boundary(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-18 / -21：L2 影子对拍隔离性、实验组接线与联合样本进度。

    只钉隔离性与进度，不把「尚未满 5 个交易日」误判为 FAIL：
    ① 脚本对拍阶段必须 READ ONLY，写入仅限 shadow_cl18.l2_recon_log 与 l2_recon_exp_log；
    ② 严禁任何 l2_adj.* 写操作，且实验组函数与实验表写入必须真实接线（表建了没人读坑#7）；
    ③ streak 升级为方案一联合门槛：对照 4/4 全等 + 实验 12/12 全等且 speedup>1
       + 水位不高于首日基线 +1.0pp 显式容差（容正常业务日增长，拒绝异常膨胀）。
    """
    label = "L2 后复权影子对拍隔离性、实验组接线与样本进度（CL-20261226-18/21）"
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts/ops/shadow_l2_recon.py"
    bad: list[str] = []
    if not script.is_file():
        bad.append("shadow_l2_recon.py 缺失")
    else:
        src = script.read_text(encoding="utf-8")
        if "SET TRANSACTION READ ONLY" not in src:
            bad.append("对拍阶段未设只读事务")
        if "shadow_cl18.l2_recon_log" not in src:
            bad.append("影子对照日志写入目标缺失")
        if "shadow_cl18.l2_recon_exp_log" not in src or "_run_e2_set_meta(" not in src:
            bad.append("实验组日志写入或 _run_e2_set_meta 未真接线")
        for forbidden in ("INSERT INTO l2_adj", "UPDATE l2_adj", "DELETE FROM l2_adj", "DROP TABLE l2_adj"):
            if forbidden in src.upper():
                bad.append(f"影子脚本含生产写操作 {forbidden}")
    exists = bool(c.scalar("SELECT to_regclass('shadow_cl18.l2_recon_log') IS NOT NULL"))
    exp_exists = bool(c.scalar("SELECT to_regclass('shadow_cl18.l2_recon_exp_log') IS NOT NULL"))
    if not exists:
        bad.append("shadow_cl18.l2_recon_log 不存在")
    if not exp_exists:
        bad.append("shadow_cl18.l2_recon_exp_log 实验表不存在")
    streak, rows_n, last_info = 0, 0, ""
    if exists and exp_exists:
        from scripts.ops.shadow_l2_recon import compute_streak
        streak, last_info = compute_streak(c.session)
        rows_n = int(c.scalar("SELECT count(DISTINCT as_of_date) FROM shadow_cl18.l2_recon_log") or 0)
    obs = (f"isolation=Y streak={streak}/5 sampled_days={rows_n} ready={streak >= 5} "
           f"{last_info[:120]}")
    return (not bad), label, obs, "; ".join(bad)


def _c_s2_manual_shadow_verify(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261227-05：S2 人工闭环影子对拍的物理隔离与对照/实验非空证据。

    此刻可判定，不靠历史窗口凑数：
      ① 脚本读取阶段 SET TRANSACTION READ ONLY，且禁止任何 manual_trading.* 写语句；
      ② 影子表所有行 channel='SHADOW' 且 live_effect='NONE'；
      ③ 最新 run_id 同时含 CONTROL/EXPERIMENT 两组，分母信号 >=1，
         放行样本中存在开仓费非零差异（主动证伪「全 REJECT 空集假等价」）。
    """
    label = "S2人工闭环影子验证隔离性与对照/实验非空（CL-20261227-05）"
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts/ops/s2_manual_shadow_verify.py"
    bad: list[str] = []
    if not script.is_file():
        bad.append("s2_manual_shadow_verify.py 缺失")
    else:
        src = script.read_text(encoding="utf-8", errors="replace")
        if "SET TRANSACTION READ ONLY" not in src:
            bad.append("读取阶段未设只读事务")
        if "ops.s2_manual_shadow_verify" not in src:
            bad.append("影子表写入目标缺失")
        if "evaluate_case" not in src or "_reported_open_fee" not in src:
            bad.append("对照/实验或实验组重算函数未接线")
        for forbidden in ("INSERT INTO manual_trading", "UPDATE manual_trading",
                          "DELETE FROM manual_trading", "TRUNCATE manual_trading"):
            if forbidden in src.upper():
                bad.append(f"影子脚本含生产写操作 {forbidden}")
    exists = bool(c.scalar("SELECT to_regclass('ops.s2_manual_shadow_verify') IS NOT NULL"))
    if not exists:
        bad.append("ops.s2_manual_shadow_verify 不存在")
        return False, label, "table=MISSING", "; ".join(bad)
    illegal = int(c.scalar(
        "SELECT count(*) FROM ops.s2_manual_shadow_verify "
        "WHERE channel <> 'SHADOW' OR live_effect <> 'NONE'") or 0)
    if illegal:
        bad.append(f"影子表含 {illegal} 行非 SHADOW/LIVE 声明")
    trig = int(c.scalar(
        "SELECT count(*) FROM pg_trigger t JOIN pg_class cl ON cl.oid=t.tgrelid "
        "JOIN pg_namespace ns ON ns.oid=cl.relnamespace "
        "WHERE ns.nspname='manual_trading' AND t.tgname ILIKE '%shadow%'") or 0)
    if trig:
        bad.append(f"manual_trading 存在影子相关触发器 {trig} 条")
    last = c.rows("""
        SELECT run_id,
               count(DISTINCT signal_id) n_sig,
               count(*) FILTER (WHERE group_name='CONTROL') n_ctl,
               count(*) FILTER (WHERE group_name='EXPERIMENT') n_exp,
               count(*) FILTER (WHERE group_name='CONTROL' AND decision <> 'REJECT') n_acc,
               count(*) FILTER (WHERE group_name='EXPERIMENT' AND decision <> 'REJECT'
                                  AND abs(fee_delta_yuan) > 0.000001) n_fee_diff,
               count(*) FILTER (WHERE group_name='CONTROL' AND decision <> 'REJECT'
                                  AND NOT stop_bound_ok) ctl_stop_bad,
               count(*) FILTER (WHERE group_name='EXPERIMENT' AND decision <> 'REJECT'
                                  AND NOT stop_bound_ok) exp_stop_bad
        FROM ops.s2_manual_shadow_verify
        WHERE run_id = (SELECT max(run_id) FROM ops.s2_manual_shadow_verify)
        GROUP BY run_id
    """)
    if not last:
        bad.append("影子表无验证记录（分母为空）")
        return False, label, "rows=0", "; ".join(bad)
    rid, n_sig, n_ctl, n_exp, n_acc, n_fee_diff, ctl_stop_bad, exp_stop_bad = [
        int(x) if i else str(x) for i, x in enumerate(last[0])]
    if min(n_sig, n_ctl, n_exp, n_acc, n_fee_diff) <= 0:
        bad.append(f"最新 {rid} 证据不全 n_sig={n_sig} ctl={n_ctl} exp={n_exp} "
                   f"accepted={n_acc} fee_diff={n_fee_diff}")
    obs = (f"isolation=Y illegal={illegal} trigger={trig} run={rid} "
           f"signals={n_sig} ctl={n_ctl} exp={n_exp} accepted={n_acc} fee_diff={n_fee_diff} "
           f"ctl_stop_bad={ctl_stop_bad} exp_stop_bad={exp_stop_bad}")
    return (not bad), label, obs, "; ".join(bad)


def _browser_health_problems(st: dict, age_hours: float | None,
                             last_wr_days: float | None) -> list[str]:
    """浏览器健康 JSON 与仓单成功流水的纯判据（供守卫与单测共用）。"""
    probs: list[str] = []
    if st.get("ok") is not True or st.get("binary_ok") is not True \
            or st.get("launch_persistent_ok") is not True \
            or st.get("consumer_browser_available") is not True:
        probs.append(f"浏览器自检标志位非全真(ok={st.get('ok')}, bin={st.get('binary_ok')}, "
                     f"launch={st.get('launch_persistent_ok')}, wr={st.get('consumer_browser_available')})")
    if age_hours is None:
        probs.append("缺 checked_at_epoch 时间戳")
    elif age_hours < -0.2 or age_hours > 26.0:
        probs.append(f"browser_health.json 超期/时钟异常 age_hours={age_hours:.2f}（阈值 0~26h）")
    if last_wr_days is None:
        probs.append("近 10 天无 warehouse_receipt 成功运行记录")
    elif last_wr_days > 10.0:
        probs.append(f"warehouse_receipt 距上次成功 {last_wr_days:.1f} 天超 10 天")
    return probs


def _c_browser_runtime_health(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-31（细项 4B）：浏览器运行时可用且仓单链路真实有成功，而非只查路径字符串。

    容器内无宿主 /opt/ms-playwright（已实测），故宿主 ensure_browser.py 每日
    17:35 做真实 patchright 冒烟 + 消费方 browser_available() 探测并写
    /app/runtime/browser_health.json；本守卫核对：
      ① 自检四项标志位全 True 且 checked_at_epoch 新鲜（≤26h）；
      ② DB 中 warehouse_receipt 近 10 天有真实 status='success' 运行（覆盖长假）。
    """
    import json  # noqa: PLC0415
    import time as _time  # noqa: PLC0415

    label = "仓单浏览器运行时健康（自检冒烟新鲜 + 仓单近期成功）"
    p = Path("/app/runtime/browser_health.json")
    if not p.exists():
        return False, label, "无 browser_health.json", "ensure_browser.py 尚未运行或未落盘"
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, label, "browser_health.json 解析失败", f"{type(exc).__name__}: {str(exc)[:120]}"

    ep = st.get("checked_at_epoch")
    try:
        age_hours = (_time.time() - float(ep)) / 3600.0 if ep is not None else None
    except (TypeError, ValueError):
        age_hours = None
    last_dt = c.scalar("""
        SELECT max(finished_at) FROM ops.scheduled_task_run
        WHERE task_id='warehouse_receipt' AND status='success'
          AND finished_at > now() - interval '10 days'
    """)
    last_wr_days = None
    if last_dt is not None:
        from datetime import datetime as _dt, timezone as _tz
        if getattr(last_dt, "tzinfo", None) is None:
            last_dt = last_dt.replace(tzinfo=_tz.utc)
        last_wr_days = (_dt.now(_tz.utc) - last_dt).total_seconds() / 86400.0

    probs = _browser_health_problems(st, age_hours, last_wr_days)
    age_txt = f"{age_hours:.1f}h" if age_hours is not None else "None"
    wr_txt = f"{last_wr_days:.2f}d" if last_wr_days is not None else "None"
    obs = (f"ok={st.get('ok')} binaries={len(st.get('binaries') or [])} "
           f"自检age={age_txt} 仓单上次成功={wr_txt}")
    return (not probs), label, obs, "；".join(probs)


def _exit_scan_return_violations(seg: str) -> tuple[list[str], int, list[str]]:
    """纯函数 AST 穷举 _five_min_exit_job 的所有 return 路径（供守卫与单测共用）。"""
    import ast as _ast

    tree = _ast.parse(seg)
    fn = next((n for n in tree.body if isinstance(n, _ast.FunctionDef)), None)
    if fn is None:
        return ["未找到 _five_min_exit_job AST 节点"], 0, []
    rets = [n for n in _ast.walk(fn) if isinstance(n, _ast.Return)]
    bad_rets = []
    reasons = set()
    for r in rets:
        v = r.value
        if v is None or (isinstance(v, _ast.Constant) and v.value is None):
            bad_rets.append("裸 return / return None")
        elif isinstance(v, _ast.Call) and isinstance(v.func, _ast.Name) and v.func.id == "_skip_result":
            if v.args and isinstance(v.args[0], _ast.Constant):
                reasons.add(v.args[0].value)
        elif not isinstance(v, _ast.Dict):
            bad_rets.append(f"非结构化返回 {type(v).__name__}")
    if bad_rets:
        bad_rets = [f"_five_min_exit_job 违规 return: {bad_rets}"]
    if not {"switch_off", "non_trading_session"} <= reasons:
        bad_rets.append(f"缺关键跳过原因: {sorted(reasons)}")
    return bad_rets, len(rets), sorted(reasons)


def _c_exit_scan_return_contract(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261231-03：离场扫描所有跳过路径必须返回结构化结果，禁写字符串 'None'。

    根因（2026-12-31 08:00~08:45 实证）：非交易时段 ``_five_min_exit_job`` 裸
    ``return`` 返回 None，``task_registry._on_done`` 用 ``repr(retval)`` 落库为
    字符串 ``'None'``（非 DB NULL），近 7 天波及 1274 条 five_min_exit_scan
    与全部 Python 作业的时段早退，使守卫无法区分「预期跳过」与「静默异常早退」。
    本守卫做 AST 穷举所有 return 路径 + 行为级对拍五类跳过原因 + 记账层源码断言。
    """
    from app.jobs.source_tree import get_function_source

    label = "离场扫描跳过返回结构化 dict 且记账层禁写字符串 'None'（CL-20261231-03）"
    bad = []
    n_rets = 0
    skip_reasons: list[str] = []
    try:
        seg = get_function_source(_REPO_ROOT, "_five_min_exit_job")
        ast_bad, n_rets, skip_reasons = _exit_scan_return_violations(seg)
        bad.extend(ast_bad)
    except Exception as exc:  # noqa: BLE001
        bad.append(f"AST 解析失败 {type(exc).__name__}: {exc}")

    try:
        from app.jobs.five_min_exit import _skip_result
        reasons = ("switch_off", "non_trading_session", "not_bucket_close_boundary",
                   "round_done", "session_close_boundary")
        wrong = [r for r in reasons
                 if (lambda d: not isinstance(d, dict)
                     or d.get("exit_plan_failed") != 0 or d.get("skipped") != r)(_skip_result(r))]
        if wrong:
            bad.append(f"_skip_result 行为不符: {wrong}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"_skip_result 导入失败 {type(exc).__name__}: {exc}")

    reg = (_REPO_ROOT / "app/ops/task_registry.py").read_text(encoding="utf-8", errors="replace")
    if 'message = "" if retval is None else' not in reg:
        bad.append("task_registry._on_done 未对 retval is None 写空消息")
    if "message = _truncate(repr(retval))" in reg:
        bad.append("task_registry._on_done 仍存在 repr(None) 直接落库")

    null_guard = 'message = "" if retval is None else' in reg
    return not bad, label, (
        f"returns={n_rets} skip_reasons={skip_reasons} "
        f"registry_null_guard={null_guard}"
    ), "; ".join(bad)

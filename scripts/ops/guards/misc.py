# -*- coding: utf-8 -*-
"""misc 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _c_futures_rule_fresh(c: Ctx) -> tuple[bool, str, str, str]:
    """官方交易日历真源 futures_rule 必须新鲜（CL-20261111-03 / P0-1）。

    诊断实证：遗留的 l3_ref.trade_calendar(INF) 止于 2026-10-08，但生产逻辑
    （data_selfcheck / extend_index_8888 / trading_window）早已改读 futures_rule 的
    distinct trade_date（akshare 每日 08:00 由 seed_futures_rule.py 播种，并回写
    cfg_calendar_seed_meta.seeded_through）。真源若停止播种，extend_index_8888 的坏日门
    会静默失能、换月检测停摆。本断言锁住「真源新鲜度」——这比修那张孤儿表更有价值。
    """
    cal_max = c.scalar("SELECT max(trade_date) FROM futures_rule")
    if cal_max is None:
        return (False, "futures_rule 已播种且覆盖到近 3 个自然日",
                "futures_rule 无数据", "先跑 scripts/seed_futures_rule.py")
    try:
        cal_max_d = date.fromisoformat(str(cal_max)[:10])
    except ValueError:
        return (False, "futures_rule 最新交易日可解析", str(cal_max), "日期格式异常")
    today = c.scalar("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date")
    if today is None:
        today = date.today()
    lag = (today - cal_max_d).days
    ok = lag <= 3
    return (ok, "futures_rule 覆盖到近 3 个自然日（容差含周末）",
            f"max(trade_date)={cal_max_d} lag={lag}d",
            "" if ok else
            f"官方日历真源落后 {lag} 天 → 指数扩展坏日门静默失能（CL-20261111-03）")


def _c_l0_no_offhours_bar(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-04：l0 不得出现时间戳落在**非交易时段**的 bar。

    休市期新浪 ``futures_zh_minute_sina`` 会返回一根「时间戳 = 当前时刻」的合成 bar
    （实测 ag0 末尾 11-07 02:30 后紧跟 2026-11-09 00:00，volume=121，OHLC 齐全），
    而 11-09 是周一、**周一凌晨无夜盘**。这根 bar 一路进 l0 → bar_60m → bar_60m_ba，
    占住 V5X 状态机「上一根」的位置参与 EMA/ATR/开平判定，且全程不报错。

    只看近 7 天：固定触发点是「每周一凌晨」，7 天足以覆盖一次；
    不让远古 CSV 导入残留常红（历史脏数据由清理脚本处理，不该挡住当前发布）。
    """
    label = "l0 无时间戳落在非交易时段的 bar（CL-20261109-04）"
    try:
        n = c.scalar("""
            SELECT count(*) FROM (
              SELECT (ts AT TIME ZONE 'Asia/Shanghai') AS lts
              FROM l0_raw.minute_bar
              WHERE layer='continuous' AND ts >= now() - interval '7 days'
            ) b
            WHERE extract(dow FROM lts) = 0                                  -- 周日全天
               OR (extract(dow FROM lts) = 1 AND lts::time < TIME '08:50')   -- 周一开盘前
               OR (lts::time > TIME '02:40' AND lts::time < TIME '08:50')
               OR (lts::time > TIME '15:20' AND lts::time < TIME '20:50')
        """)
        n = int(n or 0)
        ok = n == 0
        return ok, label, f"offhours_bars={n}", (
            "" if ok else
            f"{n} 根 bar 落在非交易时段 → 会污染 60m 与 V5X 状态机。"
            "先确认 _minute_and_bars_job 的 is_collection_window 门没被绕过，"
            "再清理 l0_raw.minute_bar 与 public.bar_60m 的对应行")
    except Exception as exc:                                    # noqa: BLE001
        return False, label, "", f"查询失败 {type(exc).__name__}: {exc}"


def _c_minute_collect_window_gated(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261109-04：两个采集入口都必须真实调用时段门（AST 级，防被删/被注释）。

    为什么要断言源码而不是只看数据：幽灵 bar 只在**每周一凌晨**出现，
    数据侧断言要等到下周一才会转红；若期间有人把门删了，中间几天全是假绿。
    这里直接钉住「作业层 + 采集器层」两处调用点，改坏了当场 FAIL。
    """
    label = "分钟采集作业与采集器都调用 is_collection_window（CL-20261109-04）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]

        def _calls_gate(path: Path, func: str) -> tuple[bool, int]:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and node.name == func:
                    hits = 0
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call):
                            fn = sub.func
                            name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                            if name == "is_collection_window":
                                hits += 1
                    return hits > 0, hits
            return False, -1            # 函数本身不存在

        ok_job, n_job = _calls_gate(root / "app" / "scheduler.py", "_minute_and_bars_job")
        ok_col, n_col = _calls_gate(root / "app" / "ingest" / "minute_collector.py",
                                    "_fetch_akshare")
        observed.append(f"job_calls={n_job} collector_calls={n_col}")
        if n_job == -1:
            bad.append("scheduler.py 找不到 _minute_and_bars_job（改名了？断言需同步）")
        elif not ok_job:
            bad.append("_minute_and_bars_job 未调用 is_collection_window → "
                       "休市期会再写幽灵 bar")
        if n_col == -1:
            bad.append("minute_collector.py 找不到 _fetch_akshare（改名了？）")
        elif not ok_col:
            bad.append("MinuteCollector._fetch_akshare 未逐根过滤非交易时段 bar → "
                       "其他调用方可绕过作业层门")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(observed), (
        "" if not bad else "；".join(bad))


def _c_exit_engine_nonzero_eval(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-01：离场作业必须真的推进评估，不能 success 却零评估。

    根因（2026-12-13 实证）：``_five_min_exit_job`` 用 ``bars["dt"]``，而
    ``barstore.load`` 返回列名 ``ts``（runner.py/brief.py 均显式 rename ts->dt，
    唯独离场作业 a640f4f 遗漏）→ ``"dt" not in bars`` 恒真 → 每个 plan 静默
    skip → 作业每 5min success 但 19 plan 全 ``bars_held=0``、``exit_action=0``。

    断言两面：
      A. 代码层（block，立即生效、不受非交易时段影响）：离场作业在 load 后
         必须存在 ts->dt 的 rename，且 gate 检查仍引用 dt。
      B. 数据层（detail 说明）：历史窗口内出现过评估写入证据（exit_action 或
         last_eval_bar_ts 非空）。修复前为 0，属已知欠债；修复后下一交易
         时段即产生记录。代码层回归是本守卫的核心拦截目标。
    """
    src = (_REPO_ROOT / "app" / "scheduler.py").read_text(encoding="utf-8", errors="replace")
    start = src.find("def _five_min_exit_job")
    seg = src[start:src.find("\ndef ", start + 10)] if start >= 0 else ""
    checks = {
        "rename_ts_to_dt": 'bars.rename(columns={"ts": "dt"})' in seg,
        "gate_checks_dt": '"dt" not in bars' in seg and 'bars["dt"].iloc[-1]' in seg,
    }
    try:
        n_action = int(c.scalar("SELECT count(*) FROM public.five_min_exit_action") or 0)
        n_eval = int(c.scalar(
            "SELECT count(*) FROM public.five_min_exit_plan WHERE last_eval_bar_ts IS NOT NULL") or 0)
        evidence = f"exit_action={n_action},last_eval_plans={n_eval}"
    except Exception:  # noqa: BLE001
        evidence = "evidence query failed"
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2离场作业评估真实推进（success非零评估）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f"[{evidence}]", \
        ("离场评估链路漂移：" + ",".join(bad) if bad else "")


def _c_fee_whitelist_unique(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-02：白名单品种的同条件 active 费率必须唯一。

    实证：dim_trading_cost 有 15 组同 (variety_code, action) 多条 active 费率，
    LU/AG/PS/SC 的 OPEN 费率相差 5~10 倍（如 LU OPEN 0.1% vs 1.0%，同
    effective_from 同源），cost.py 按 effective_from DESC,id DESC 取 id 最大者。
    这些冲突品种当前都不在 S2 白名单，故不影响 S2；但一旦扩散到白名单，
    成本会被静默放大/缩小。本守卫阻断扩散；非白名单冲突仅在 detail 展示。
    """
    try:
        wl = list(c.whitelist)
        if not wl:
            return False, "白名单费率同条件唯一", "白名单为空", "无法判定：白名单为空"
        rows = c.rows("""
            SELECT variety_code, action, count(*) AS n
            FROM l3_ref.dim_trading_cost
            WHERE effective_to IS NULL AND instrument_kind='FUTURE'
              AND upper(variety_code) = ANY(:wl)
            GROUP BY 1,2 HAVING count(*) > 1
        """, wl=wl)
        wl_bad = [(r[0], r[1], int(r[2])) for r in rows]
        all_bad = int(c.scalar("""
            SELECT count(*) FROM (
              SELECT variety_code, action FROM l3_ref.dim_trading_cost
              WHERE effective_to IS NULL AND instrument_kind='FUTURE'
              GROUP BY 1,2 HAVING count(*) > 1
            ) t
        """) or 0)
        obs = f"白名单冲突={len(wl_bad)},全表冲突组={all_bad}"
        detail = "" if not wl_bad else "白名单费率冲突：" + ",".join(f"{v}/{a}×{n}" for v, a, n in wl_bad)
        return not wl_bad, "白名单品种同条件 active 费率唯一", obs, detail
    except Exception as e:  # noqa: BLE001
        return False, "白名单品种同条件 active 费率唯一", "查询失败", str(e)[:200]


def _c_cfg_strategy_override(c: Ctx) -> tuple[bool, str, str, str]:
    """`strategies.<key>.params` 覆盖层必须真的生效（CL-20261108-09）。

    这条防的是「文档说能改、代码里没人读」：`YamlConfig` 一度**没有**
    `strategies` 字段，而 `registry.params_for` 用
    `getattr(get_settings(), "strategies", None)` 取覆盖 —— 恒为 None，
    于是 scheduler 里「只有 config 显式写了才会覆盖」的注释是反的。

    三面同时判（零 DB、零时间衰减）：
      1. **字段存在**：`YamlConfig.model_fields` 有 `strategies`，
         `Settings` 有同名属性；
      2. **返回纯 dict**：给 pydantic 模型会让 `registry` 的 `isinstance(ov, dict)`
         判假 → 覆盖再次静默失效（这比死代码更隐蔽）；
      3. **端到端合并**：临时替换 `get_settings`，验证 `params_for` 真的合并了
         覆盖值，且 `_fusion_params` 把它落到 FusionConfig。
    """
    label = "策略 config 覆盖层真实生效（strategies.<key>.params）"
    try:
        import app.core.config as cfgmod
        from app.core.config import EnvSettings, Settings, YamlConfig
        from app.strategies.registry import params_for
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "配置/注册表不可导入（CL-20261108-09）")

    bad: list[str] = []
    observed: list[str] = []

    if "strategies" not in YamlConfig.model_fields:
        bad.append("YamlConfig 缺 strategies 字段 → 覆盖层永远是 None")
    if not hasattr(Settings, "strategies"):
        bad.append("Settings 未暴露 strategies 属性")

    def _mk(strategies: dict | None) -> Settings:
        y = YamlConfig.model_validate({"strategies": strategies} if strategies else {})
        return Settings(env=EnvSettings(), yaml=y)

    try:
        s = _mk({"fusion_v34": {"params": {"sl_atr": 1.5}}})
        st = s.strategies
        plain = isinstance(st.get("fusion_v34"), dict)
        observed.append(f"plain_dict={plain}")
        if not plain:
            bad.append("Settings.strategies 返回的不是原生 dict → registry 会静默跳过")

        orig = cfgmod.get_settings
        try:
            cfgmod.get_settings = lambda: s
            merged = params_for("fusion_v34")
        finally:
            cfgmod.get_settings = orig
        observed.append(f"params_for={merged}")
        if merged.get("sl_atr") != 1.5:
            bad.append(f"params_for 未合并覆盖值：{merged!r}")

        # 无覆盖时必须为空（生产现状：cloud.yaml 没有 strategies 段）
        orig = cfgmod.get_settings
        try:
            cfgmod.get_settings = lambda: _mk(None)
            empty = params_for("fusion_v34")
        finally:
            cfgmod.get_settings = orig
        if empty:
            bad.append(f"无 strategies 段时 params_for 应为空，实得 {empty!r}")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"端到端合并异常 {type(exc).__name__}: {exc}", (
            "覆盖层接线不完整（CL-20261108-09）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。按注释改配置调参会静默无效（CL-20261108-09）")


def _c_factor_z_ts_distinct(c: Ctx) -> tuple[bool, str, str, str]:
    """A1 / CL-20261108-20：横截面 z 与时序 z 必须是两个因子、两种语义。

    为什么这条值得一条 block 断言
    ----------------------------
    `member_net_z`（横截面 z，groupby trade_date）长期被当成「单品种择时门」使用，
    拿错语义不报错、只静默失效。实测 38 白名单近 365 日：
    **19/38 个品种 |z|>=1 占比为 0%**（avg|z| 0.150~5.858），门控 100% 误杀。
    这种错配属于「同名不同义」——与 `dim_variety.is_active` 同一类坑，
    只靠 code review 挡不住，必须机器判定「两种 z 真的不是同一个东西」。

    断言分两层，全部衡量「此刻的行为」：
      · 行为级（零 DB）：AST 抽出 `_zscore` 真身，用确定性序列验证
        ① 横截面模式：每个 trade_date 的 z 均值≈0、std≈1；
        ② 时序模式：前 min_periods-1 期必须无值（不许拿不足样本硬算）；
        ③ 两模式在同一 (symbol, date) 上 >=90% 不相等（防又合并回一套）；
        ④ **无前视**：只用前 60 期算出的 z 与用全量算出的前 60 期逐位相同
           （防「用全样本均值/标准差」这种最隐蔽的前视）；
      · 数据级：`member_net_ts_z` 已注册（version=1.1）、近 90 日有值，
        且逐品种 |z|>=1 占比为 0 的品种数 < 一半（与横截面 19/38 形成对照）。
    """
    label = "因子 z 语义可辨：member_net_z=横截面 / member_net_ts_z=时序"
    bad: list[str] = []
    observed: list[str] = []

    # ---------- ① 行为级：AST 抽出 _zscore 真身（不 import 整个脚本）----------
    try:
        import ast
        from datetime import date as _date, timedelta as _td

        import numpy as np
        import pandas as pd

        path = (Path(__file__).resolve().parents[2] / "scripts"
                / "compute_factor_value.py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        node = next((nd for nd in tree.body
                     if isinstance(nd, ast.FunctionDef) and nd.name == "_zscore"), None)
        if node is None:
            return (False, label, "compute_factor_value.py 找不到 _zscore",
                    "_zscore 缺失说明 z 口径实现被删/改名（CL-20261108-20）")
        consts = {"TS_Z_WINDOW": 60, "TS_Z_MIN_PERIODS": 20}
        for nd in tree.body:
            if (isinstance(nd, ast.Assign) and len(nd.targets) == 1
                    and isinstance(nd.targets[0], ast.Name)
                    and nd.targets[0].id in consts):
                try:
                    consts[nd.targets[0].id] = int(ast.literal_eval(nd.value))
                except Exception:                            # noqa: BLE001
                    pass
        ns: dict = {"pd": pd, "np": np, **consts}
        exec(compile(ast.Module(body=[node], type_ignores=[]),
                     "<_zscore>", "exec"), ns)               # noqa: S102
        _zscore = ns["_zscore"]
        min_p = int(consts["TS_Z_MIN_PERIODS"])
        observed.append(f"ts_window={consts['TS_Z_WINDOW']} min_periods={min_p}")

        n_days = 90
        rows = []
        for k, sym in enumerate(("A888", "B888", "C888")):
            base = 100.0 * (k + 1)
            for d in range(n_days):
                # A 逐日 +1 陡升，B/C 近乎横盘 -> 两种 z 必然给出不同结论
                v = base + d * (1.0 if k == 0 else 0.1) + (d % 7) * 0.5
                rows.append({"symbol": sym,
                             "trade_date": _date(2026, 1, 1) + _td(days=d),
                             "raw": float(v)})
        df = pd.DataFrame(rows)

        cs = _zscore(df, "raw", mode="cross_section")
        ts = _zscore(df, "raw", mode="time_series")
        d0 = _date(2026, 1, 1)
        d59 = d0 + _td(days=59)
        _df = df[(df["trade_date"] == d0)]
        d0_cs = _df.merge(cs[["symbol", "trade_date", "z"]],
                          on=["symbol", "trade_date"])["z"]
        if abs(float(d0_cs.mean())) > 1e-9 or abs(float(d0_cs.std(ddof=0)) - 1.0) > 1e-6:
            bad.append("横截面模式未按 trade_date 标准化（day0 mean/std 偏离 0/1）")
        else:
            observed.append("cs_day0_mean0_std1")

        early = ts[ts["trade_date"] < d0 + _td(days=min_p - 1)]
        if early["z"].notna().any():
            bad.append(f"时序模式在 min_periods={min_p} 之前就给了 z（样本不足硬算）")
        else:
            observed.append(f"ts_first_{min_p - 1}_null")

        a = cs.set_index(["symbol", "trade_date"])["z"]
        b = ts.set_index(["symbol", "trade_date"])["z"]
        both = a.notna() & b.notna()
        if not bool(both.any()):
            bad.append("两模式无可比样本")
        else:
            diff_ratio = float((abs(a[both] - b[both]) > 1e-9).sum()) / int(both.sum())
            observed.append(f"cs_vs_ts_diff={diff_ratio:.3f}")
            if diff_ratio < 0.9:
                bad.append(f"横截面 z 与时序 z 几乎相同（差异比 {diff_ratio:.2f} < 0.9）"
                           "——疑似又合并回同一套实现")

        part_ts = _zscore(df[df["trade_date"] <= d59], "raw", mode="time_series")
        j = part_ts.set_index(["symbol", "trade_date"])["z"]
        k2 = ts.set_index(["symbol", "trade_date"])["z"]
        idx = j.index.intersection(k2.index)
        idx = [t for t in idx if t[1] <= d59]
        if not idx:
            bad.append("无前视校验无样本")
        else:
            m = float(np.nanmax(np.abs(j.loc[idx].to_numpy(float)
                                      - k2.loc[idx].to_numpy(float))))
            observed.append(f"no_lookahead_maxdiff={m:.2e}")
            if not np.isfinite(m) or m > 1e-9:
                bad.append(f"时序模式存在前视（截断重算 maxdiff={m:.2e}）"
                           "——窗口不得依赖未来样本")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"行为级对拍异常 {type(exc).__name__}: {exc}")

    # ---------- ② 数据级：注册 + 落库 + 分布对照 ----------
    try:
        reg = {r[0]: (r[1], r[2]) for r in c.rows(
            "SELECT factor_id, version, enabled FROM l2_adj.factor_registry "
            "WHERE factor_id IN ('member_net_z','member_net_ts_z')")}
        observed.append(f"registry={sorted(reg)}")
        if set(reg) != {"member_net_z", "member_net_ts_z"}:
            bad.append(f"factor_registry 缺注册项：实得 {sorted(reg)}（migrations/058）")
        elif str(reg["member_net_ts_z"][0]) != "1.1":
            bad.append(f"member_net_ts_z version={reg['member_net_ts_z'][0]!r} != '1.1'")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"注册表检查失败：{type(exc).__name__}: {exc}")

    try:
        n_ts = int(c.scalar(
            "SELECT count(*) FROM l2_adj.factor_value "
            "WHERE factor_id='member_net_ts_z' AND trade_date >= CURRENT_DATE - 90") or 0)
        observed.append(f"ts_rows_90d={n_ts}")
        if n_ts <= 0:
            bad.append("member_net_ts_z 近 90 日 0 行（口径注册了但从未计算）")
        else:
            row = c.rows("""
                WITH w AS (SELECT variety_code||'888' AS s FROM l3_ref.tradable_variety
                           WHERE effective_from <= CURRENT_DATE
                             AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)),
                v AS (SELECT f.symbol, f.z_value FROM l2_adj.factor_value f
                        JOIN w ON w.s = f.symbol
                       WHERE f.factor_id='member_net_ts_z'
                         AND f.trade_date >= CURRENT_DATE - 90),
                g AS (SELECT symbol, count(*) FILTER (WHERE abs(z_value) >= 1) AS k
                        FROM v GROUP BY symbol)
                SELECT count(*), count(*) FILTER (WHERE k = 0) FROM g
            """)[0]
            n_sym, n_zero = int(row[0]), int(row[1])
            observed.append(f"ts_syms={n_sym} zero_ratio_syms={n_zero}")
            if n_sym == 0:
                bad.append("member_net_ts_z 未覆盖白名单任何品种")
            elif n_zero * 2 >= n_sym:
                bad.append(f"{n_zero}/{n_sym} 个品种 |z|>=1 占比为 0 —— 时序 z 退化"
                           "（横截面 z 的历史症状是 19/38）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"分布检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。横截面 z / 时序 z 语义再次混用，单品种择时门会静默失效（CL-20261108-20）")


def _c_ci_same_source_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-4 / E3 / CL-20261108-17：CI 同源断言必须真接线且**此刻真通过**。

    衡量「现在的行为」，不查历史流水、也不只查字符串：
      · 两个 E3 测试文件存在，且 AST 里确有关键用例（防文件被掏空）；
      · 根 ``conftest.py`` 确实把 ``scripts/`` 加进 ``sys.path``
        （``235711a`` 误删它导致 GitHub 侧 pytest 整轮 0 用例）；
      · ``compute_factor_v1v6`` 顶层 import 的 ``factor_ic_scan`` / ``pgconn``
        在磁盘上可解析（防「清理未使用脚本」再次打断收集阶段）；
      · **直接执行 pytest 跑这两个文件**：rc=0、passed≥20、零 skipped。

    ⚠ 容器 ``/app`` 没有 ``.github/``，``ci.yml`` 的接线由 CI 自身的显式
      E3 step 自检，并由 C1–C5 三方同 sha 保证 GitHub/生产/本地配置一致。
    """
    import ast
    import subprocess

    label = "CI 同源断言已接线且真实通过（E3 / P2-4）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []
    tests = root / "tests"

    # ① 文件 + 关键用例（AST，防注释字符串假阳性）
    required = {
        "test_data_same_source.py": (
            "test_backtest_and_live_read_identical_bars",
            "test_source_drift_sentinel_fires",
            "test_both_chains_wired_to_single_entry",
        ),
        "test_signal_parity.py": (
            "test_same_params_hash_same_direction",
            "test_params_drift_is_detected",
            "test_execution_fork_contract_declared",
        ),
    }
    for name, funcs in required.items():
        p = tests / name
        if not p.is_file():
            bad.append(f"{name} 缺失")
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
            defined = {n.name for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef)}
            miss = [f for f in funcs if f not in defined]
            observed.append(f"{name}:{len(defined)}funcs")
            if miss:
                bad.append(f"{name} 关键用例缺失 {miss}")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"{name} 解析失败：{type(exc).__name__}: {exc}")

    # ② 根 conftest.py：scripts/ 必须在 sys.path 上
    cf = root / "conftest.py"
    if not cf.is_file():
        bad.append("根 conftest.py 缺失（235711a 误删事故复发）")
    else:
        try:
            src = cf.read_text(encoding="utf-8")
            has_insert = any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "insert"
                for n in ast.walk(ast.parse(src)))
            if not (has_insert and "scripts" in src):
                bad.append("conftest.py 未把 scripts/ 加进 sys.path")
            else:
                observed.append("conftest=sys.path+scripts")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"conftest.py 解析失败：{type(exc).__name__}: {exc}")

    # ③ 顶层 import 可达性：被误删一个就会让 pytest 收集整轮中断
    cf2 = root / "scripts" / "compute_factor_v1v6.py"
    if cf2.is_file():
        try:
            mods = {
                n.module for n in ast.walk(ast.parse(cf2.read_text(encoding="utf-8")))
                if isinstance(n, ast.ImportFrom)
                and n.module in ("factor_ic_scan", "pgconn")
            }
            for m in sorted(mods):
                ok = (root / "scripts" / f"{m}.py").is_file()
                observed.append(f"{m}.py={'ok' if ok else 'MISSING'}")
                if not ok:
                    bad.append(f"scripts/{m}.py 缺失 → pytest 收集会整轮中断")
            if not mods:
                bad.append("compute_factor_v1v6 顶层依赖清单为空，检查逻辑需复核")
        except Exception as exc:                              # noqa: BLE001
            bad.append(f"compute_factor_v1v6 解析失败：{type(exc).__name__}: {exc}")
    else:
        observed.append("compute_factor_v1v6=absent")

    # ④ 行为级：此刻真的执行 E3 两个测试文件
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest",
             str(tests / "test_data_same_source.py"),
             str(tests / "test_signal_parity.py"),
             "-q", "-rs", "-p", "no:cacheprovider"],
            cwd=str(root), capture_output=True, text=True, timeout=180)
        lines = [x for x in proc.stdout.strip().splitlines() if x.strip()]
        tail = lines[-1] if lines else "(no stdout)"
        observed.append(f"pytest_rc={proc.returncode} {tail[:90]}")
        if proc.returncode != 0:
            bad.append(f"E3 pytest rc={proc.returncode}：{tail[:160]}")
        m = re.search(r"(\d+) passed", proc.stdout)
        if not m or int(m.group(1)) < 20:
            bad.append("E3 passed 用例数 <20（疑似 0 用例假绿）")
        if re.search(r"\d+ skipped", proc.stdout):
            bad.append("E3 出现 skipped（CI/容器都不该跳过同源断言）")
    except Exception as exc:                                  # noqa: BLE001
        bad.append(f"E3 pytest 执行失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。CI 同源断言未真实生效，E3 结论不可信（CL-20261108-17）")


def _c_loguru_fmt_braces(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-24：loguru 只认 ``{}``，写成 ``%s`` 会原样打印占位符并丢参数。

    关键前提：**只检查 loguru 的调用方**。本项目同时存在标准库 ``logging``
    （``logger = logging.getLogger(__name__)``），那里 ``%s`` 是正确写法 ——
    盲改会把对的改坏（首版台账把 23 处标准库用法误计为缺陷，已订正）。

    ★ 2026-11-08 修守卫本身的漏检（CL-20261108-26 收尾时发现）：
      旧实现逐行跑正则，**跨行拼接的调用全部漏掉**——``logger.warning(\\n
      "第一段"\\n "（候选=%s）..."\\n, keys)`` 在这类写法下匹配不到，于是
      上一轮「已修复 4 处」其实还剩 6 处没修，而守卫一直 PASS。
      现改用 **AST**：隐式字符串拼接在 AST 里已合并成一个 Constant，跨行天然覆盖；
      并且只在**存在额外位置参数**时才判为「丢值」（单条消息里的 ``%`` 只是文本）。
    """
    import ast

    label = "loguru 调用不得使用 % 占位符（标准库 logging 不在此列）"
    bad: list[str] = []
    observed: list[str] = []
    _METHODS = ("info", "warning", "error", "debug", "exception", "critical", "trace")
    try:
        import re as _re

        root = Path(__file__).resolve().parents[2]
        pct = _re.compile(r"%[-+ 0#]*\d*(?:\.\d+)?[sdfr]")
        n_loguru = n_std = 0
        for p in list((root / "app").rglob("*.py")) + list((root / "scripts").rglob("*.py")):
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            try:
                tree = ast.parse(txt)
            except SyntaxError:
                continue
            # CL-20261124-04：旧实现用全文子串匹配 marks，而本守卫的
            # marks 常量与 docstring 自身就含 "from app.core.logging import"，
            # 导致本文件被误判为 loguru、把标准库 %s 误报为缺陷。
            # 改为 AST 检测真实 import（只认 from/import 语句，不看注释与字符串）。
            is_loguru = p.as_posix().endswith("app/core/logging.py") or any(
                (isinstance(n, ast.ImportFrom) and n.module
                 and ("app.core.logging" in n.module or n.module == "loguru"))
                or (isinstance(n, ast.Import)
                    and any(a.name == "loguru" or a.name.startswith("app.core.logging")
                            for a in n.names))
                for n in ast.walk(tree))
            rel = p.relative_to(root).as_posix()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if not (isinstance(fn, ast.Attribute) and fn.attr in _METHODS):
                    continue
                if not (isinstance(fn.value, ast.Name) and fn.value.id == "logger"):
                    continue
                if not node.args:
                    continue
                first = node.args[0]
                if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                    continue
                fmt = first.value
                if not pct.search(fmt) or "%(" in fmt:
                    continue
                if is_loguru:
                    # 只有「既有 % 占位符、又传了额外参数」才会真的丢值
                    if len(node.args) > 1:
                        n_loguru += 1
                        bad.append(f"{rel}:{node.lineno} 用 % 占位符并丢了 "
                                   f"{len(node.args) - 1} 个参数")
                else:
                    n_std += 1
        observed.append(f"loguru_bad={n_loguru}")
        observed.append(f"stdlib_ok={n_std}")
        if n_loguru:
            bad.insert(0, f"loguru 误用 {n_loguru} 处")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"扫描异常 {type(exc).__name__}: {exc}")
    return (not bad), label, " ".join(observed), (
        "" if not bad else "；".join(bad[:6])
        + "。日志会原样打印 %s 并丢掉变量值，事故排查时最需要的信息恰好丢失")


def _c_position_sync_single_entry(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-26：写实盘持仓只允许有一条路。

    2026-11-08 事故形状：``upsert_position`` 有两个同名实现（一个写
    ``execution_position``、一个写 ``fusion_position``），``apply_fill`` 零调用方，
    ``bridge_report`` 的注释却声称持仓已被维护。**没有一处报错**，因为「没接线」
    本身不会抛异常 —— 只有断言能发现。

    断言（此刻可判，不查历史流水）：
      · 写 ``execution_position`` 的调用（``persistence.upsert_position(``，或
        文件内已 import ``app.execution.persistence`` 后的裸调用）只能出现在
        ``app/execution/position_manager.py`` 与 ``app/execution/position_sync.py``；
      · ``apply_fill(`` 的调用点只能出现在 ``position_sync.py``；
      · 两者都不许出现在 ``app/api/`` / ``app/scheduler.py`` / ``app/strategies/``
        —— 接口层和策略层直接写持仓正是要收口掉的东西。

    ⚠ 必须区分两个同名函数（这是本断言最容易写错的地方）：
      ``app.execution.persistence.upsert_position`` 写 **execution_position**（实盘持仓），
      ``app.strategies.fusion_signal.upsert_position`` 写 **fusion_position**（V3.4
      策略意图台账）。后者是策略内部状态机，不属本次收口范围 —— 首版断言没区分，
      把 scheduler 里两处 fusion 台账写入误判成违规。
    """
    label = "写实盘持仓只有 position_sync 一个业务入口（CL-20261108-26）"
    root = Path(__file__).resolve().parents[2]
    bad: list[str] = []
    observed: list[str] = []

    allow_upsert = {"app/execution/position_manager.py",
                    "app/execution/position_sync.py"}
    allow_apply = {"app/execution/position_sync.py"}
    hits_upsert: list[str] = []
    hits_apply: list[str] = []

    for p in list((root / "app").rglob("*.py")):
        rel = p.relative_to(root).as_posix()
        txt = p.read_text(encoding="utf-8", errors="ignore")
        # 该文件是否把 execution 层持仓写函数带进了命名空间
        touches_exec_pos = (
            "from app.execution import persistence" in txt
            or "from app.execution.persistence import" in txt
            or "app.execution.position_manager" in txt
        )
        for i, line in enumerate(txt.splitlines(), 1):
            s = line.strip()
            if s.startswith("def ") or s.startswith("#"):
                continue
            if "upsert_position(" in s and "def upsert_position" not in s:
                is_exec_pos = ("persistence.upsert_position(" in s
                               or "position_manager.upsert_position(" in s
                               or touches_exec_pos)
                if not is_exec_pos:
                    continue                     # fusion_signal 的台账写入，不在此列
                hits_upsert.append(f"{rel}:{i}")
                if rel not in allow_upsert:
                    bad.append(f"{rel}:{i} 直接写 execution_position（应经 position_sync）")
            if "apply_fill(" in s and "def apply_fill" not in s:
                hits_apply.append(f"{rel}:{i}")
                if rel not in allow_apply:
                    bad.append(f"{rel}:{i} 绕过 position_sync 直接调 apply_fill")

    observed.append(f"upsert_calls={len(hits_upsert)} apply_fill_calls={len(hits_apply)}")
    if not hits_apply:
        bad.append("position_sync 里没有 apply_fill 调用 —— 收口了但没人用，等于没做")
    if (root / "app/execution/position_sync.py").is_file():
        observed.append("module=ok")
    else:
        bad.append("app/execution/position_sync.py 缺失（收口模块被删）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad[:6])
        + "。多入口写同一张持仓表，迟早出现「两个数都自称是真的」")


def _c_position_sync_switch_declared(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-26/27：两个新开关必须**在表里存在**，不能只靠代码默认值。

    区分两件事：①「故意关着」= 表里 enabled=false，是设计；②「行都不存在」=
    迁移没跑，此时 :func:`app.core.feature_switch.is_enabled` 回退默认值 false，
    **行为看起来一模一样**，但没人知道到底是哪一种。所以要断言行必须在。
    """
    label = "持仓同步/策略单源两个开关已在 cfg_feature_switch 登记"
    need = ("position_sync_enabled", "fusion_v34_live_enabled")
    rows = c.rows(
        "SELECT switch_key, enabled FROM cfg_feature_switch "
        "WHERE switch_key = ANY(:ks)", ks=list(need))
    got = {r[0]: bool(r[1]) for r in rows}
    miss = [k for k in need if k not in got]
    observed = " ".join(f"{k}={'on' if v else 'off'}" for k, v in sorted(got.items())) \
        or "(none)"
    bad = [f"开关缺失 {miss}（migrations/060 未应用？）"] if miss else []
    return not bad, label, observed, "" if not bad else "；".join(bad)


def _c_backfill_gap_calendar_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261110-07：5m 缺口探测必须接交易日历、按「前后夜盘形态」分组。

    旧判据按星期几求众数，把节后首日（2026-10-08）80 根误判成缺口，
    导致 AO/SS 被补进新浪凌晨合成脏 bar。断言做三件事：
      1) 动态加载判据模块，用真实历史交易日跑**正反哨兵**；
      2) 检查探测脚本真实 import 了该模块、且已不再用 ``extract(dow``；
      3) 检查真源 ``public.futures_rule`` 近 30 天确实有交易日
         （``l3_ref.trade_calendar`` 实测停更到 10-08，不可用）。
    """
    label = "5m 缺口探测接 futures_rule 日历（防节后首日假阳性）"
    bad, obs = [], []
    root = Path(__file__).resolve().parents[2]
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "trading_day_caliber", root / "scripts/ops/trading_day_caliber.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001
        return False, label, f"判据模块加载失败 {type(e).__name__}", str(e)[:200]

    # 用 2026-09-28~11-10 的**真实**交易日集合（futures_rule 实测），稀疏集合
    # 会让「下一交易日」距离失真，把普通周五也算成长假。
    td = {date.fromisoformat(s) for s in (
        "2026-09-28 2026-09-29 2026-09-30 2026-10-08 2026-10-09 "
        "2026-10-12 2026-10-13 2026-10-14 2026-10-15 2026-10-16 "
        "2026-10-19 2026-10-20 2026-10-21 2026-10-22 2026-10-23 "
        "2026-10-26 2026-10-27 2026-10-28 2026-10-29 2026-10-30 "
        "2026-11-02 2026-11-03 2026-11-04 2026-11-05 2026-11-06 "
        "2026-11-09 2026-11-10").split()}
    for d, exp, tag in ((date(2026, 10, 8), False, "节后首日"),
                        (date(2026, 10, 9), True, "节后次日"),
                        (date(2026, 10, 12), False, "周一"),
                        (date(2026, 11, 10), True, "周二")):
        got = bool(mod.has_prev_session(d, td))
        obs.append(f"{tag}={got}")
        if got != exp:
            bad.append(f"{tag} {d} 期望 {exp} 实得 {got}")
    for d, exp, tag in ((date(2026, 9, 30), (True, False), "节前末日"),
                        (date(2026, 10, 8), (False, True), "节后首日"),
                        (date(2026, 11, 6), (True, True), "周五"),
                        (date(2026, 11, 10), (True, False), "窗口末端")):
        got = tuple(mod.session_shape(d, td))
        obs.append(f"shape_{tag}={got}")
        if got != exp:
            bad.append(f"{tag} {d} 期望形态 {exp} 实得 {got}")
    obs.append(f"src={mod.TRADING_DAY_TABLE}")
    if mod.TRADING_DAY_TABLE != "public.futures_rule":
        bad.append("交易日真源不是 public.futures_rule（停更的 trade_calendar 不可用）")
    try:
        src = (root / "scripts/ops/backfill_bars_from_5m.py").read_text(
            encoding="utf-8", errors="ignore")
    except OSError as e:
        return False, label, "读探测脚本失败", str(e)[:200]
    # 四形态判据：只有 has_prev_session（二分）仍会把节前末日误判成缺口
    wired = "trading_day_caliber" in src and "session_shape(" in src
    legacy = "extract(dow" in src or "GROUP BY dow" in src
    obs.append(f"wired={wired} legacy_dow={legacy}")
    if not wired:
        bad.append("探测脚本未真实引用交易日历判据模块")
    if legacy:
        bad.append("探测脚本仍按星期几分组（节后首日会复发假阳性）")
    n = c.scalar("SELECT count(DISTINCT trade_date) FROM public.futures_rule "
                 "WHERE trade_date >= CURRENT_DATE - interval '30 days'") or 0
    obs.append(f"calendar_30d={n}")
    if n < 5:
        bad.append(f"futures_rule 近 30 天仅 {n} 个交易日 → 日历真源可能停更")
    return (not bad), label, " ".join(obs), (
        "" if not bad else "；".join(bad) + " → 见 CL-20261110-07")


def _c_bs_schema_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261116-01：blindspot 独立分区必须「表存在 + 有数据 + API 注册 + 视图存在」。

    专治「表建了没人读」——光有 schema 不算落地，必须证明数据进来了、
    API 路由在读、视图在聚合。任一环断裂即 block。
    """
    label = "少数面分区真实接线（表+数据+API+视图）"
    bad: list[str] = []
    obs: list[str] = []
    try:
        ns = c.scalar("SELECT to_regnamespace('blindspot') IS NOT NULL")
        if not ns:
            return False, label, "schema 不存在", "blindspot schema 缺失（082 未应用或被 DROP）"
        obs.append("schema 在")

        ntab = c.scalar(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema='blindspot' AND table_type='BASE TABLE'")
        if (ntab or 0) < 7:
            bad.append(f"基表仅 {ntab} 张（应 >=7）")
        else:
            obs.append(f"基表 {ntab}")

        nitems = c.scalar("SELECT count(*) FROM blindspot.items")
        if not nitems or nitems < 1:
            bad.append("items 无数据（同步脚本没跑过）")
        else:
            obs.append(f"items {nitems} 行")

        nview = c.scalar(
            "SELECT count(*) FROM information_schema.views WHERE table_schema='blindspot'")
        if not nview or nview < 1:
            bad.append("展示视图缺失")
        else:
            obs.append(f"视图 {nview}")

        # 真实引用：API 路由源码必须显式读 blindspot schema
        api_src = Path(__file__).resolve().parents[2] / "app" / "api" / "routers" / "blindspot.py"
        if not api_src.exists():
            bad.append("API 路由文件缺失")
        else:
            body = api_src.read_text(encoding="utf-8", errors="replace")
            if "blindspot." not in body:
                bad.append("API 路由未引用 blindspot schema")
            else:
                obs.append("API 在读")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询/读源码失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_bs_isolated_from_trading(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261116-01：blindspot（L0 阅读线索）不得渗入任何交易链路。

    检查两侧：① 交易 schema 的函数/视图定义不得引用 blindspot.*；
    ② blindspot API 路由不得写交易表（只读护栏）。避免「研究数据被当交易信号」。
    """
    label = "少数面分区与交易链路硬隔离"
    bad: list[str] = []
    obs: list[str] = []
    try:
        # ① 交易 schema 的函数/视图里不得出现 blindspot 引用
        hits = c.rows("""
            SELECT n.nspname, p.proname FROM pg_proc p
            JOIN pg_namespace n ON p.pronamespace=n.oid
            WHERE n.nspname IN ('l1_mkt','l2_adj','l3_ref','public')
              AND p.prokind IN ('f','p')
              AND pg_get_functiondef(p.oid) ILIKE '%blindspot.%'
            UNION ALL
            SELECT n.nspname, c.relname FROM pg_class c
            JOIN pg_namespace n ON c.relnamespace=n.oid
            WHERE c.relkind='v' AND n.nspname IN ('l1_mkt','l2_adj','l3_ref','public')
              AND pg_get_viewdef(c.oid) ILIKE '%blindspot.%'
        """)
        if hits:
            bad.append(f"交易对象引用 blindspot: {[tuple(r) for r in hits][:3]}")
        else:
            obs.append("交易对象零引用")

        # ② blindspot API 路由只读：不得出现 INSERT/UPDATE/DELETE 到交易表
        api_src = Path(__file__).resolve().parents[2] / "app" / "api" / "routers" / "blindspot.py"
        if api_src.exists():
            body = api_src.read_text(encoding="utf-8", errors="replace").upper()
            if any(kw in body for kw in ("INSERT INTO", "UPDATE ", "DELETE FROM", "L0_RAW.", "L1_MKT.", "L2_ADJ.", "L3_REF.")):
                bad.append("API 路由含写操作或交易表引用")
            else:
                obs.append("API 只读")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"查询失败 {type(exc).__name__}: {str(exc)[:160]}")
    return not bad, label, " / ".join(obs), "；".join(bad)


def _c_universe_not_stale(c: Ctx) -> tuple[bool, str, str, str]:
    """active 合约清单不得被陈旧批次污染（CL-20261126-02）。

    2026-11-25 22:15 上游快照返回 2024/2025 合约，覆盖正确的 2026 批次；
    watermarked 归零后单轮采集耗时超过调度间隔，flock 抢锁失败 11 次。
    这里同时锁三层：DB 中 active 合约近 8 日水位覆盖、``refresh()`` 真实调用
    闸门且 fail-loud、行为对拍（陈旧拒绝/正常放行）。
    """
    problems: list[str] = []
    seen: list[str] = []
    try:
        n_active = int(c.scalar(
            "SELECT count(*) FROM l3_ref.contract_universe WHERE is_active") or 0)
        recent = {str(r[0]) for r in c.rows(
            "SELECT DISTINCT symbol FROM l0_raw.minute_bar "
            "WHERE layer = 'contract' AND ts >= now() - interval '8 days'")}
        actives = {str(r[0]) for r in c.rows(
            "SELECT symbol FROM l3_ref.contract_universe WHERE is_active")}
    except Exception as exc:  # noqa: BLE001
        return False, "active 合约多数近8日有水位且 refresh 拒绝陈旧批次", \
            "查询失败", f"{type(exc).__name__}: {exc}"

    if n_active < 100:
        problems.append(f"active 仅 {n_active}")
    cover = len(actives & recent)
    ratio = cover / n_active if n_active else 0.0
    if ratio < 0.5:
        problems.append(f"水位覆盖 {cover}/{n_active}={ratio:.0%}")

    wired, has_gate, has_raise = False, False, False
    try:
        import ast  # noqa: PLC0415
        tree = ast.parse((_REPO_ROOT / "app/ingest/contract_universe.py").read_text(
            encoding="utf-8", errors="ignore"))
        fn = next((n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "refresh"), None)
        if fn is not None:
            calls = set()
            for n in ast.walk(fn):
                if isinstance(n, ast.Call):
                    if isinstance(n.func, ast.Attribute):
                        calls.add(n.func.attr)
                    elif isinstance(n.func, ast.Name):
                        calls.add(n.func.id)
            has_gate = "plausible_universe" in calls
            has_raise = any(isinstance(n, ast.Raise) for n in ast.walk(fn))
            wired = has_gate and has_raise
    except Exception as exc:  # noqa: BLE001
        problems.append(f"AST 检查失败 {type(exc).__name__}")

    behavior = False
    try:
        from datetime import timezone as _tz  # noqa: PLC0415
        from app.ingest.contract_universe import plausible_universe  # noqa: PLC0415
        probe_now = datetime(2026, 11, 26, tzinfo=_tz.utc)
        stale = [{"symbol": f"A{yy}03"} for yy in (24, 24, 25)] * 40
        fresh = ([{"symbol": "A2612"}] * 50 + [{"symbol": "A2701"}] * 50)
        ok_stale, _ = plausible_universe(stale, now=probe_now)
        ok_fresh, _ = plausible_universe(fresh, now=probe_now)
        behavior = (not ok_stale) and ok_fresh
    except Exception as exc:  # noqa: BLE001
        problems.append(f"行为探针失败 {type(exc).__name__}: {exc}")

    if not wired:
        problems.append(f"refresh 未接闸门(call={has_gate}/raise={has_raise})")
    if not behavior:
        problems.append("陈旧批次未被拒绝或正常批次被误拒")
    seen.append(f"active={n_active} 水位覆盖={cover}/{n_active}({ratio:.0%})")
    seen.append(f"wired={wired} behavior={behavior}")
    return not problems, "active 合约多数近8日有水位且 refresh 拒绝陈旧批次", \
        "; ".join(seen), ("；".join(problems) if problems else "")


def _c_spot_basis_unknown_variety(c: Ctx) -> tuple[bool, str, str, str]:
    """akshare 未知品种兜底补丁真实接线且只影响未知品种（CL-20261127-02）。

    2026-11-28 实证：akshare 1.18.94 的 chinese_list 缺「氢氧化锂」，
    futures_spot_price_daily 解析到该品种即抛 ValueError，重试 5 次返回 0 行，
    整个日频派生链停更。锁三层：①源码接线（fetch 调用包在 tolerant 上下文里、
    上下文有 finally 恢复）；②行为对拍（已知品种映射不变、未知品种占位、
    退出后原函数复原）；③历史口径（11-26 补丁后 spot 与库内逐位吻合，纯函数
    无需连库，用已知常量对拍占位逻辑）。
    """
    problems: list[str] = []
    seen: list[str] = []
    src_path = _REPO_ROOT / "app/ingest/spot_basis.py"
    try:
        import ast  # noqa: PLC0415
        src = src_path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)
        # fetch_spot_basis 函数体里必须With调用 tolerant 上下文，且调用 ak 接口
        fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == "fetch_spot_basis"), None)
        ctx_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)
                       and n.name == "_akshare_unknown_variety_tolerant"), None)
        called, uses_ctx, restored = False, False, False
        if fn is not None:
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                    if n.func.attr == "futures_spot_price_daily":
                        called = True
                if isinstance(n, ast.Name) and n.id == "_akshare_unknown_variety_tolerant":
                    uses_ctx = True
        if ctx_fn is not None:
            restored = any(isinstance(n, ast.Try) and n.finalbody
                           for n in ast.walk(ctx_fn))
        wired = called and uses_ctx and restored
        if not wired:
            problems.append(f"接线不全 call={called}/with={uses_ctx}/finally={restored}")
        seen.append(f"wired={wired}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"AST 检查失败 {type(exc).__name__}: {exc}")

    # 行为对拍：已知品种不变、未知品种占位、上下文退出后 orig 复原。
    # 用假函数模拟 sv.chinese_to_english 抛错，不依赖真实 akshare 版本。
    behavior = False
    try:
        import akshare.futures.symbol_var as sv  # noqa: PLC0415
        from app.ingest.spot_basis import (  # noqa: PLC0415
            _akshare_unknown_variety_tolerant,
            _AKSHARE_UNKNOWN_VARIETY_PLACEHOLDER as PH,
        )
        orig = sv.chinese_to_english
        known_before = orig("铜")
        with _akshare_unknown_variety_tolerant():
            known_inside = sv.chinese_to_english("铜")
            unknown_out = sv.chinese_to_english("氢氧化锂")
        after = sv.chinese_to_english
        restored = after is orig
        behavior = (known_before == known_inside and unknown_out == PH and restored)
        seen.append(f"known={known_before}/{known_inside} unknown={unknown_out} "
                    f"restored={restored}")
        if not behavior:
            problems.append(f"行为对拍失败 known={known_before}/{known_inside} "
                            f"unknown={unknown_out} restored={restored}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"行为探针失败 {type(exc).__name__}: {exc}")

    return not problems, \
        "akshare 未知品种兜底仅影响未知项且上下文退出后复原", \
        "; ".join(seen), ("；".join(problems) if problems else "")


def _c_cal_rule_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-03：V5X 交易日历不得被 futures_rule 的发布节奏掐死。

    为什么钉
    --------
    ``futures_rule`` 兼任「规则表」与「交易日历」，其当日行由 akshare 逐日发布。
    2026-12-07 上游漏发（``akshare.futures_rule(date='20261207')`` → ``No tables
    found``），表止于 12-04，而同一天明明有 152 根 60m bar —— 旧实现里
    ``assign_td`` 直接 fail-loud，``v5x_scan`` 全天 13 次失败、``v5x_close_scan``
    4 次、``v5x_hourly_brief`` 4 次，现役策略整天没有快照。

    断言（两道，都衡量**此刻**的行为）
      · ① 规则表滞后：近 15 天有 bar 的工作日里，晚于 ``max(futures_rule)`` 的
        不超过 2 个（超过 = seed 上游真的断了，系统正在靠 bar 证据兜底）；
      · ② 兜底真生效：对「有 bar 但表里没有」的最近一日调用
        ``context._open_day_set``，该日必须出现在返回集合中（防「补丁写了没接线」）。
    """
    from datetime import date, timedelta  # noqa: PLC0415

    label = "V5X 日历：futures_rule 未发布当日时由 bar 证据补齐"
    bad: list[str] = []
    obs: list[str] = []

    t_rule = c.scalar("SELECT max(trade_date) FROM public.futures_rule")
    rows = c.rows(
        "SELECT DISTINCT bucket::date AS d FROM l2_adj.bar_60m_ba "
        "WHERE bucket >= now() - interval '15 days'")
    bar_days = sorted({r[0] for r in rows if r[0] is not None})
    if not t_rule or not bar_days:
        return True, label, "规则表或 bar 为空，跳过", "规则表/bar 无数据，无法判定（不计失败）"

    t_bar = max(bar_days)
    missing = [d for d in bar_days if d.weekday() < 5 and d > t_rule]
    obs.append(f"rule≤{t_rule} / bar≤{t_bar} / 待补 {[str(x) for x in missing]}")
    if len(missing) > 2:
        bad.append(
            f"futures_rule 落后于 bar 证据 {len(missing)} 个交易日（{missing[-1]}），"
            "疑似 seed_futures_rule 上游断供，日历已在靠 bar 兜底")

    if missing:
        target = missing[-1]
        try:
            from app.strategies.v5x.context import _open_day_set  # noqa: PLC0415

            days, synth = _open_day_set(
                c.session, target - timedelta(days=1), target + timedelta(days=1), [target])
            if target in days:
                obs.append(f"{target} 由 bar 证据解析成功（synth={[str(x) for x in synth]}）")
            else:
                bad.append(f"{target} 有 bar 却仍解析不出交易日（补丁未接线）")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"兜底解析失败 {type(exc).__name__}: {str(exc)[:120]}")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_calendar_forward_coverage(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261207-04：夜盘 bar 映射到**下一交易日**，日历必须有前向覆盖。

    M7 盲点：旧 ``DATA-CALENDAR-FRESH`` 只比「日历 vs daily_bar」，12-07 白天
    两者同为 12-04 → lag=0 且播种新鲜 → PASS，但 V5X 夜盘 bar 需要 12-07/12-08
    映射，``assign_td`` fail-loud 全天失败。此处直接判「此刻」：夜盘窗口内必须
    有晚于今天的交易日，且近 2h 无日历未覆盖失败。
    """
    from datetime import date, datetime  # noqa: PLC0415
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    label = "交易日历前向覆盖（夜盘下一交易日映射）"
    bad: list[str] = []
    obs: list[str] = []
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    seeded = c.scalar(
        "SELECT value FROM cfg_calendar_seed_meta WHERE key='seeded_through'")
    cal_max = c.scalar("SELECT max(trade_date) FROM futures_rule")

    if not seeded or not cal_max:
        bad.append("日历种子或 futures_rule 为空")
    else:
        try:
            seed_d = date.fromisoformat(str(seeded)[:10])
            # CL-20261210-03：seeded_through 落后今天在白天是**结构性预期**——
            # akshare 次日规则 20:25 前后才发布（scheduler.py 补种窗口注释实证），
            # 白天 08:xx 补种拿不到次日、按非交易日跳过，seeded 停在昨天属正常；
            # 19–23 点每 15 分钟重试会在 21:00 夜盘前补齐。旧判据白天也硬卡
            # seeded>=today，与「夜盘双源并集」判据打架 → 每天白天假阳性 FAIL。
            # 真故障只在夜盘窗口内才有意义（那时才真需要次日映射），故把该检查
            # 下沉到夜盘分支（下方 in_night），白天只校验格式合法 + 非空。
            obs.append(f"seeded={seed_d} cal_max={cal_max}")
        except ValueError:
            bad.append(f"seeded_through 格式非法: {seeded}")

        # 夜盘窗口（20:45–02:40）必须有晚于今天的交易日，否则今晚映射必失败。
        # CL-20261208-01：阈值由 20:50 提前到 20:45 —— 补种的最后一个傍晚窗口是
        # 20:45，此后若仍无次日交易日，只剩 5 分钟就开盘，必须立刻阻断而非等 20:50。
        t = now.time()
        in_night = t >= __import__("datetime").time(20, 45) or t <= __import__("datetime").time(2, 40)
        if in_night:
            # CL-20261210-03：seeded_through 落后今天只在夜盘窗口内才是真故障
            # （此刻必须能映射下一交易日；白天落后是 akshare 发布时点所致，属预期）。
            try:
                _sd = date.fromisoformat(str(seeded)[:10])
                if _sd < now.date():
                    bad.append(
                        f"夜盘窗口内 seeded_through={_sd} 仍落后今天 {now.date()}"
                        "（19–23 点补种窗口未补上次日规则）")
            except ValueError:
                pass  # 格式非法已在上方 bad 登记
            # CL-20261209-12：判据必须与 context._open_day_set 的真实并集语义对齐。
            # 旧判据只查 futures_rule（规则源发布晚，20:45 常拿不到次日），但
            # CL-20261208-09 已把「日期存在性」解耦到独立日历 l3_ref.trade_date_calendar：
            # 它只并入 seeded_through 之后、非周末的日期（官方已确认区间仍以规则表为准）。
            # 因此夜盘映射的可用日 = 官方源次日 ∪ 独立日历次日，两源皆无才是真故障。
            n_official = c.scalar(
                "SELECT count(*) FROM futures_rule WHERE trade_date > :t",
                t=now.date())
            # 2026-12-09 实证：21:26 夜盘窗口内 futures_rule max=12-09、无次日 →
            # 旧判据 FAIL，但独立日历覆盖到 12-31（12-10/11 存在），v5x_scan
            # 20:05/20:35 success、近 3h 零 failed、assign_td 无 fail-loud → 假阳性。
            # psycopg3 坑：SQL 里写 `:seed IS NULL` 会让参数类型无法推断
            # （AmbiguousParameter），污染整个事务。NULL 分支改在 Python 侧处理。
            try:
                if seeded:
                    n_calendar = c.scalar("""
                        SELECT count(*) FROM l3_ref.trade_date_calendar
                        WHERE trade_date > :t
                          AND trade_date > CAST(:seed AS date)
                          AND extract(isodow FROM trade_date) < 6
                    """, t=now.date(), seed=str(seeded)[:10])
                else:
                    n_calendar = c.scalar("""
                        SELECT count(*) FROM l3_ref.trade_date_calendar
                        WHERE trade_date > :t
                          AND extract(isodow FROM trade_date) < 6
                    """, t=now.date())
            except Exception as exc:  # noqa: BLE001 —— 迁移 106 未应用时退化为官方源
                n_calendar = 0
                obs.append(f"独立日历查询失败={type(exc).__name__}")
            nxt = int(n_official or 0) + int(n_calendar or 0)
            if not nxt:
                bad.append(
                    "夜盘窗口内 futures_rule 与 l3_ref.trade_date_calendar "
                    "均无晚于今天的交易日（下一交易日映射必失败）")
            obs.append(f"夜盘前向交易日=官方{n_official}+独立日历{n_calendar}={nxt}")

    # 静态接线（CL-20261208-01）：补种作业**必须**前瞻 + 必须含傍晚窗口。
    # 根因教训：scheduler._seed_futures_rule_job 曾只传 --since，脚本 --end 默认
    # today → 结构上永远补不到「明天」，夜盘每晚必缺口。这是「代码里的一句话」，
    # 若不加断言，下次重构删掉 --end 又会静默复发。
    try:
        _root = Path(__file__).resolve().parents[2]
        _sched = (_root / "app/scheduler.py").read_text(encoding="utf-8")
        _need = {
            '"--end"': "补种未传 --end（无法前瞻到次日交易日）",
            "SEED_RULE_FORWARD_DAYS": "缺前瞻天数开关",
            # CL-20261208-08：窗口必须铺到 23:45。20:45 收尾的方案有真实盲区——
            # 源晚于 20:45 发布时当晚无任何补救窗口，而 assign_td 缺次日即 fail-loud
            # （is_futures_trading_day 的周一~周五兜底救不了它，是两套判据）。
            'SEED_RULE_CRON_HOURS", "8,19,20,21,22,23"':
                "傍晚补种窗口未覆盖到 23:45（源可能晚于 20:45 才发布次日规则）",
        }
        _miss = [msg for needle, msg in _need.items() if needle not in _sched]
        if _miss:
            bad.extend(_miss)
        obs.append("补种接线=前瞻(--end)+傍晚窗口" if not _miss else "补种接线缺失")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"补种接线静态核查异常 {type(exc).__name__}: {str(exc)[:60]}")

    # 静态：日历源分离接线（CL-20261208-09）。日期存在性不得被合约规则表绑架：
    # context 必须并集 l3_ref.trade_date_calendar，seed 必须同步 sina 源。
    try:
        _root = Path(__file__).resolve().parents[2]
        _ctx = (_root / "app/strategies/v5x/context.py").read_text(encoding="utf-8")
        _sd = (_root / "scripts/seed_futures_rule.py").read_text(encoding="utf-8")
        _need2 = {
            (_ctx, "l3_ref.trade_date_calendar"):
                "context 未并集独立交易日历（日期存在性仍被 futures_rule 绑架）",
            (_ctx, "seeded is not None and d <= seeded"):
                "日历并集未限定 seeded_through 之后（会反客为主覆盖官方休市判定）",
            (_sd, "tool_trade_date_hist_sina"):
                "播种脚本未同步 sina 交易日历源",
            (_sd, "l3_ref.trade_date_calendar"):
                "播种脚本未写入 l3_ref.trade_date_calendar",
        }
        _miss2 = [msg for (blob, needle), msg in _need2.items() if needle not in blob]
        if _miss2:
            bad.extend(_miss2)
        obs.append("日历源分离接线=calendar并集+sina播种" if not _miss2 else "日历源分离接线缺失")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"日历源分离接线静态核查异常 {type(exc).__name__}: {str(exc)[:60]}")

    # 动态：近 2h 不得有日历未覆盖导致的 V5X 失败（窗口化，不等历史衰减）
    try:
        n_fail = c.scalar("""
            SELECT count(*) FROM ops.scheduled_task_run
            WHERE started_at > now() - interval '2 hours'
              AND task_id LIKE 'v5x%'
              AND status = 'failed'
              AND message LIKE '%官方交易日历未覆盖%'
        """)
        if n_fail:
            bad.append(f"近 2h 有 {n_fail} 条 V5X 日历未覆盖失败")
        obs.append(f"近2h失败={n_fail}")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"失败流水核查异常 {type(exc).__name__}: {str(exc)[:80]}")

    return (
        not bad,
        "日历覆盖夜盘下一交易日且近 2h 无映射失败",
        "; ".join(bad) if bad else " | ".join(obs),
        "CL-20261207-04 前向覆盖 + CL-20261208-09 独立日历解耦 + CL-20261209-12 双源判据",
    )


def _c_calendar_coverage_horizon(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-11：交易日历确认边界必须领先今天 ≥ 30 天，且跨年锚点判定正确。

    为什么必须锁：`futures_rule` 对未来日期恒无表（实测 2026-12-16 起一律
    ValueError: No tables found），`seeded_through` 永远停在「今天+1」；旧三分判定
    对任何未来日期都落到「周一~周五」兜底，实测 is_trading_day(2027-01-01)=True
    （元旦·周五·休市）——节假日会继续跑盘前计划/复盘/扫描并推送无行情计划。

    四个子判据：① calendar_through horizon ≥ 30 天；② 派生日历与法定节假日不重叠；
    ③ 真跑 app 判定函数对 11 个 2027 锚点给出官方结果；④ 静态接线（模块真的读
    节假日表与边界键，防「表建了没人读」）。
    """
    bad: list[str] = []
    horizon = None
    ct = None
    try:
        ct = c.scalar(
            "SELECT value FROM cfg_calendar_seed_meta WHERE key='calendar_through'")
        if ct:
            from datetime import date as _d
            horizon = (_d.fromisoformat(str(ct)[:10]) - _d.today()).days
        if horizon is None:
            bad.append("calendar_through 缺失（无法判断日历确认边界）")
        elif horizon < 30:
            bad.append(
                f"日历仅确认到 {str(ct)[:10]}（距今 {horizon} 天 < 30 天，"
                "跨年/节假日必失守）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"读取 calendar_through 失败 {type(exc).__name__}")

    try:
        overlap = c.scalar("""
            SELECT count(*) FROM l3_ref.trade_date_calendar t
            JOIN l3_ref.calendar_holiday h ON h.holiday_date = t.trade_date
            WHERE t.trade_date >= date '2027-01-01'
        """)
        if int(overlap or 0):
            bad.append(f"{overlap} 个日期同时登记为交易日与法定节假日（口径自相矛盾）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"节假日/派生日历重叠核查失败 {type(exc).__name__}")

    anchors = [
        ("2027-01-01", False, "元旦·周五·休市"),
        ("2027-01-04", True, "元旦后首个交易日"),
        ("2027-02-05", False, "春节除夕·周五·休市"),
        ("2027-02-12", False, "春节初七·周五·休市"),
        ("2027-02-15", True, "春节后首个交易日"),
        ("2027-04-05", False, "清明·周一·休市"),
        ("2027-05-03", False, "劳动节·周一·休市"),
        ("2027-06-09", False, "端午·周三·休市"),
        ("2027-09-15", False, "中秋·周三·休市"),
        ("2027-10-01", False, "国庆·周五·休市"),
        ("2027-10-08", True, "国庆后首个交易日"),
    ]
    got: list[str] = []
    try:
        from app.data.trade_calendar import is_futures_trading_day

        for iso, want, why in anchors:
            v = bool(is_futures_trading_day(iso))
            got.append(f"{iso}={'T' if v else 'F'}")
            if v != want:
                bad.append(f"{iso} 判定 {v} ≠ 期望 {want}（{why}）")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"交易日判定真跑失败 {type(exc).__name__}: {str(exc)[:80]}")

    try:
        src = _repo_src("app", "data", "trade_calendar.py")
        for needle, msg in (
            ("l3_ref.calendar_holiday", "trade_calendar 未真实读取法定节假日表"),
            ("calendar_through", "trade_calendar 未使用 calendar_through 边界"),
            ("l3_ref.trade_date_calendar", "trade_calendar 未并集独立交易日历"),
        ):
            if needle not in src:
                bad.append(msg)
    except Exception as exc:  # noqa: BLE001
        bad.append(f"静态接线核查失败 {type(exc).__name__}")

    return (not bad), "交易日历确认边界≥30天且2027节假日判定正确", (
        f"calendar_through={str(ct)[:10] if ct else 'MISSING'} horizon={horizon}天 "
        f"锚点{len(anchors)}处={','.join(got[:3])}…"), (
        "" if not bad else "日历覆盖失守：" + "；".join(bad))


def _c_flow_overlay_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-05：路径 A/B 叠加视图真实引用影子换月视图与分档画像表，防「表建了没人读」。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        v = c.scalar("""
            SELECT count(*) FROM pg_views
            WHERE schemaname='l3_ref' AND viewname='v_flow_roll_overlay'
              AND replace(lower(definition),' ','') LIKE '%v_plf_mi_roll_events%'
              AND replace(lower(definition),' ','') LIKE '%flow_roll_gap_profile%'
        """)
        tbls = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref'
              AND table_name IN ('flow_margin_snapshot','flow_roll_gap_profile','flow_params')
        """)
        data_src = (_REPO_ROOT / "app/strategies/flow/data.py").read_text(
            encoding="utf-8", errors="ignore")
        code_wired = all(k in data_src for k in (
            "v_plf_mi_roll_events", "flow_roll_gap_profile", "flow_margin_snapshot"))
        if not v or tbls != 3 or not code_wired:
            return False, "叠加视图与取数源码真实引用影子换月视图+分档表+保证金快照", \
                f"view={v} tables={tbls}/3 code_wired={code_wired}", \
                "缺表/视图未引用/取数层未引用；检查 migrations/120 与 app/strategies/flow/data.py"
        wl = sorted(c.whitelist)
        stat = c.rows("""
            SELECT count(*) FILTER (WHERE gap_p90 IS NOT NULL) AS n_ok,
                   count(*) AS n_all,
                   count(*) FILTER (WHERE window_days =
                       CASE WHEN gap_p90 >= 0.05 THEN 3
                            WHEN gap_p90 >= 0.01 THEN 2 ELSE 1 END) AS n_tier
            FROM l3_ref.flow_roll_gap_profile WHERE product = ANY(:wl)
        """, wl=wl)
        n_ok, n_all, n_tier = stat[0]
        ok = (n_all >= int(len(wl) * 0.95) and n_ok == n_all and n_tier == n_all)
        return ok, "分档画像覆盖>=95%白名单且 W 与 gap_p90 分档一致", \
            f"gap_p90={n_ok}/{n_all}, 分档合规={n_tier}/{n_all}, 白名单={len(wl)}", (
                "" if ok else "画像缺失或分档漂移；执行 scripts/ops/build_flow_gap_profile.py --apply")
    except Exception as exc:  # noqa: BLE001
        return False, "路径 A/B 叠加真实引用", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_flow_margin_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-05：用户保证金率快照口径钉死（38 品种均值 14.61%，AO=12% 兜底）。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        wl = sorted(c.whitelist)
        stat = c.rows("""
            SELECT count(*) AS n_all,
                   avg(margin_rate) AS avg_m,
                   max(margin_rate) FILTER (WHERE variety_code='AO') AS ao,
                   max(margin_rate) FILTER (WHERE variety_code='FU') AS fu
            FROM l3_ref.flow_margin_snapshot WHERE variety_code = ANY(:wl)
        """, wl=wl)
        n_all, avg_m, ao, fu = stat[0]
        psrc = (_REPO_ROOT / "app/strategies/flow/params.py").read_text(
            encoding="utf-8", errors="ignore")
        code_ok = ("MARGIN_RATE_SNAPSHOT_20261204" in psrc and '"AO": 0.12' in psrc
                   and "禁止回退统一 10%" in psrc)
        ok = (n_all == len(wl) and avg_m is not None
              and abs(float(avg_m) - 0.14605) < 0.0005
              and ao is not None and abs(float(ao) - 0.12) < 1e-9
              and fu is not None and abs(float(fu) - 0.29) < 1e-9
              and code_ok)
        return ok, "用户保证金率快照覆盖全白名单且均值14.605%、AO=12%、FU=29%，源码口径一致", \
            f"n={n_all}/{len(wl)}, 均值={None if avg_m is None else round(float(avg_m), 5)}, " \
            f"AO={ao}, FU={fu}, code_ok={code_ok}", (
                "" if ok else "保证金率口径漂移（禁止统一10%或数据库多空分开均值）")
    except Exception as exc:  # noqa: BLE001
        return False, "用户保证金率快照口径钉死", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"


def _c_flow_plf_baseline(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261223-06：plf 基准统计已注入、与锁定口径一致且无逐根K线落库。"""
    try:
        clean, clean_msg = _plf_clean_state(c)
        if clean is True:
            return True, "CL-20261224-01 清理态：plf 派生数据已清空，原口径断言暂停", "clean", ""
        if clean is False:
            return False, "CL-20261224-01 清理态完整性：plf 派生表不得半清半留", clean_msg, \
                "请核对 CL-20261224-01 备份并重建或清空全部 6 张表"
        tbls = c.scalar("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema='l3_ref'
              AND table_name IN ('flow_plf_baseline','flow_plf_baseline_pervar')
        """)
        bad_cols = c.scalar("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema='l3_ref'
              AND table_name IN ('flow_plf_baseline','flow_plf_baseline_pervar')
              AND lower(column_name) IN ('close','open','high','low','volume','ts','bucket')
        """)
        v = c.scalar("""
            SELECT count(*) FROM pg_views
            WHERE schemaname='l3_ref' AND viewname='v_flow_plf_baseline'
              AND replace(lower(definition),' ','') LIKE '%flow_plf_baseline%'
              AND replace(lower(definition),' ','') LIKE '%flow_params%'
        """)
        rows = c.rows("""
            SELECT preset_key, n_segments, coverage_pct, products, valuation_basis
            FROM l3_ref.flow_plf_baseline
            WHERE window_key='B0' AND preset_key IN ('flow_15pct_plf','flow_20pct_plf')
        """)
        got = {r[0]: r for r in rows}
        expect = {"flow_15pct_plf": (19475, 33.41), "flow_20pct_plf": (12608, 24.31)}
        matched = True
        detail = []
        for k, (n_exp, cov_exp) in expect.items():
            r = got.get(k)
            if not r:
                matched = False
                detail.append(f"{k}=MISSING")
                continue
            n_ok = abs(int(r[1]) - n_exp) <= max(5, int(n_exp * 0.01))
            cov_ok = r[2] is not None and abs(float(r[2]) - cov_exp) <= 0.35
            matched = matched and n_ok and cov_ok and r[4] == "ideal_segment"
            detail.append(f"{k}={r[1]}段/{r[2]}%")
        n_pv = c.scalar("SELECT count(*) FROM l3_ref.flow_plf_baseline_pervar")
        bt = (_REPO_ROOT / "scripts/ops/flow_backtest.py").read_text(
            encoding="utf-8", errors="ignore")
        ij = (_REPO_ROOT / "scripts/ops/inject_flow_plf_baseline.py").read_text(
            encoding="utf-8", errors="ignore")
        code_ok = ("--bars-stdin" in bt and "_load_bars_stdin" in bt
                   and "_check_no_raw_bars" in ij and "inject_baseline" in ij)
        ok = (tbls == 2 and bad_cols == 0 and v == 1 and matched
              and n_pv >= int(len(c.whitelist) * 0.95) and code_ok)
        return ok, "plf基准统计已注入且与锁定口径一致、无逐根K线落库、内存管道代码在位", \
            f"tables={tbls}/2 bad_cols={bad_cols} view={v} pervar={n_pv} " \
            f"code={code_ok} | {', '.join(detail)}", (
                "" if ok else "执行 plf-cli history 内存管道 + flow_backtest.py --bars-stdin --inject-baseline")
    except Exception as exc:  # noqa: BLE001
        return False, "plf 基准统计注入与无K线落库", "查询失败", \
            f"{type(exc).__name__}: {str(exc)[:120]}"

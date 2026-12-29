# -*- coding: utf-8 -*-
"""research 域不变量守卫（CL-20261226-11）。"""
from __future__ import annotations

from pathlib import Path
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

from .common import *  # noqa: F401,F403
from .common import _REPO_ROOT, _COMPRESS_TARGETS, _L0_SESSION_DAY_SQL, _sh_day_utc_bounds, _hkey, _resolve_repo_path, _fire_weekdays, _load_script_module, _is_mpr_delivery_exit, _load_main_contract_infer, _l0_session_day, _5m_switch, _repo_src, _5m_fn, _5m_calls, _5m_src, _intraday_gap_ok, _weights_src, _vetoed_weight_models, _frontend_bundles_api_key, _plf_clean_state, _plf_src, _FIVE_MIN_ROOT  # noqa: F401


def _c_s2_manual_isolated(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-07：人工账本与SIM/券商物理隔离，不能借用人自动下单表。"""
    import ast as _ast
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    api = _5m_src("app", "api", "routers", "manual_signals.py")
    sql = ""
    try:
        tree = _ast.parse(src)
        sql = "\n".join(n.value for n in _ast.walk(tree)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str))
    except SyntaxError:
        pass
    checks = {
        "manual_schema_writes": "INSERT INTO manual_trading.signal" in sql
                                and "INSERT INTO manual_trading.position" in sql,
        "no_sim_order_write": "INSERT INTO execution_order" not in sql
                              and "INSERT INTO execution_position" not in sql
                              and "INSERT INTO five_min_exit_plan" not in sql,
        "no_sim_api_call": "submit_sim_order" not in src and "place_order(" not in src,
        "no_s2_preset_mutation": "S2_PRESET.update" not in src and "S2_PRESET[" not in src,
        "shared_evx_primitive": "update_evx_stop" in src and "decide_evx" in src,
        "records_isolated": "INSERT INTO manual_trading.execution_report" in sql,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2人工信号与SIM订单/券商物理隔离", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("隔离漂移：" + ",".join(bad) if bad else "")


def _c_s2_manual_push_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-07：扫描→账本→PushPlus→持仓提醒真实接线，默认关闭。"""
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    sched = _5m_src("app", "scheduler.py")
    from app.scheduler_jobs import build_job_registry as _bjr
    jobs = {j.job_id for j in _bjr()}
    checks = {
        # CL-20261214-04：末根bar宽限窗内 scan_cfg 由 MANUAL_CFG 派生（仅放宽
        # session 上界过 15:00 门）。守卫同时接受原始形态与派生形态，但必须
        # 钉住「MANUAL_CFG 是源头 + 派生处只放宽 session」，防止扫码被架空。
        "scan_real": "scan_once(session, S2_SYMBOLS" in src
                     and ("cfg=MANUAL_CFG" in src
                          or ("cfg=scan_cfg" in src
                              and "scan_cfg = MANUAL_CFG if" in src
                              and '"session": (9, 16)' in src)),
        "create_real": "create_from_intents(session, intents" in src,
        # CL-20261206-13：retries=0 避免锁内重试放大阻塞；失败由下轮扫描在有效期内重试。
        "pushplus_real": "send_pushplus(title, body, retries=0)" in src and "禁止进入通用spool" in src,
        "expiry_real": "expire_stale(session, now=n)" in src,
        "exit_real": "monitor_positions(session, now=n)" in src and "push_exit_alerts(session, alerts" in src,
        "enable_requires_url": "if enabled and not valid_base_url(base)" in src,
        "tick_fn": "def _s2_manual_tick_job(" in sched and "manual.scan_and_notify" in sched,
        "plan_review": "manual.build_plan" in sched and "manual.build_review" in sched,
        "registry": all(f"s2_manual_{x}" in jobs for x in ("tick", "plan", "review")),
        "registered": all(__import__("app.jobs.source_tree", fromlist=["has_registered_job"]).has_registered_job(Path(__file__).resolve().parents[2], f"s2_manual_{x}") for x in ("tick", "plan", "review")),
    }
    try:
        rows = c.rows("SELECT to_regclass('manual_trading.setting') IS NOT NULL")
        checks["schema_db"] = bool(rows and rows[0][0])
        st = c.rows(SQL_COMMON['K05'])
        checks["setting_db"] = bool(st)
        if st:
            checks["default_off_without_url"] = bool(st[0][0]) == bool(st[0][1]) or not bool(st[0][0])
        tasks = c.rows("SELECT task_id, enabled FROM ops.scheduled_task "
                       "WHERE task_id IN ('s2_manual_tick','s2_manual_plan','s2_manual_review')")
        checks["task_dict"] = len(tasks) == 3
        # CL-20261206-09：关闭态允许预配置 HTTPS 回执地址（隧道自动同步），
        # 但任何非空地址必须是 HTTPS；启用态必须有 HTTPS 地址。
        url = str(st[0][1] or "") if st else ""
        enabled = bool(st[0][0]) if st else False
        checks["url_https_gate"] = bool(st) and (url == "" or url.startswith("https://")) \
            and (not enabled or url.startswith("https://"))
    except Exception as exc:  # noqa: BLE001
        checks["schema_db"] = checks["setting_db"] = checks["task_dict"] = False
        checks["default_off_without_url"] = checks["url_https_gate"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2人工扫描/PushPlus/离场提醒真实接线且默认关闭", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _ast_fee_open_times_lots(src: str) -> bool:
    """CL-20261227-06：AST 断言 CLOSE 分支开仓费按真实开仓价重算且乘手数。

    拒绝旧口径 ``float(sig['fee_open']) * lots``（沿用信号价），
    也拒绝把平仓价 ``price`` 误传为 OPEN 费率查询价。
    """
    import ast
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return False
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "record_execution"), None)
    if fn is None:
        return False
    fee_vars: set[str] = set()
    for n in ast.walk(fn):
        if (isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
                and isinstance(n.value.func, ast.Name) and n.value.func.id == "_fee"
                and len(n.value.args) >= 4
                and isinstance(n.value.args[2], ast.Constant)
                and n.value.args[2].value == "OPEN"):
            px_arg = n.value.args[3]
            if isinstance(px_arg, ast.Name) and px_arg.id == "price":
                return False  # price 是平仓上报价，不得用于开仓费率
            fee_vars.update(t.id for t in n.targets if isinstance(t, ast.Name))
    if not fee_vars:
        return False
    for n in ast.walk(fn):
        if (isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "total_fee" for t in n.targets)):
            for sub in ast.walk(n.value):
                if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Mult):
                    names = {x.id for x in ast.walk(sub) if isinstance(x, ast.Name)}
                    if "lots" in names and (names & fee_vars):
                        return True
    return False


def _c_s2_manual_reply_safe(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-07：一次性回执不可枚举/重放，设置与记录上传必须鉴权。"""
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    api = _5m_src("app", "api", "routers", "manual_signals.py")
    agg = _5m_src("app", "api", "__init__.py")
    checks = {
        "entropy": "secrets.token_urlsafe(32)" in src,
        "hash_only": "hashlib.sha256" in src and "reply_token_hash" in src,
        "expiry": "reply_expires_at" in src and "cst_now(out[\"reply_expires_at\"]) < n" in src,
        "consume_once": "reply_token_hash=NULL" in src and "WHERE id=:i AND status='PUSHED'" in src,
        "unknown_exposure_blocked": "'PENDING','PUSHED','PLACED'" in src,
        # CL-20261206-12：同bar多信号择一（不能靠唯一索引兜底）；
        # EXIT_PENDING持仓须能上传CLOSE记录修正真实成本。
        "multi_signal_pick_one": "_event(session, int(sid), \"CREATED\"" in src
                                  and "break" in src[src.find("def create_from_intents"):src.find("def _has_active")],
        "close_after_exit": "pos[\"status\"] not in (\"OPEN\", \"EXIT_PENDING\")" in src,
        "public_no_api_key": "include_router(manual_signals.public_router" in agg
                             and "manual_signals.public_router, prefix=\"\", tags=[\"manual-reply\"])" in agg,
        "protected_commands": "@router.post(\"/manual/commands\", dependencies=_auth)" in api,
        "protected_records": "@router.post(\"/manual/records\", dependencies=_auth)" in api,
        "protected_upload": "@router.post(\"/manual/records/upload\", dependencies=_auth)" in api,
        "protected_setting": "@router.patch(\"/manual/setting\", dependencies=_auth)" in api,
        "html_escaped": "html.escape(row['symbol'])" in src and "html.escape(token)" in src,
        "no_get_write": "@public_router.post(\"/manual/reply/{token}\"" in api,
        "upload_bounded": "5 * 1024 * 1024" in api and "uuid.uuid4().hex" in api,
        # CL-20261206-13 + CL-20261227-06：开仓费必须「按真实开仓上报价重算」并乘手数；
        # 由旧脆弱字符串判据升级为 AST 判据，禁止退回信号价 fee_open 或误用平仓价 price。
        "close_fee_times_lots": _ast_fee_open_times_lots(src),
        "orphan_upload_cleaned": 'recorded_path = result.get("attachment_path")' in api
                                 and "target.unlink(missing_ok=True)" in api,
        "push_no_lock_retry": "send_pushplus(title, body, retries=0)" in src,
    }
    try:
        cols = c.rows("SELECT column_name FROM information_schema.columns "
                      "WHERE table_schema='manual_trading' AND table_name='signal'")
        names = {r[0] for r in cols}
        checks["no_plaintext_token_column"] = "reply_token_hash" in names and "reply_token" not in names
    except Exception:  # noqa: BLE001
        checks["no_plaintext_token_column"] = False
    bad = [k for k, v in checks.items() if not v]
    return not bad, "S2人工回执一次性/限时/哈希存储且管理入口鉴权", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("回执安全漂移：" + ",".join(bad) if bad else "")


def _c_s2_manual_reply_reachable(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-04：S2人工回执域名可达性加固真实接线且当前可达。

    实证：enabled=t 以来 5 条信号全 EXPIRED/NOT_SEEN；trycloudflare 临时域名
    漂移 + 隧道重启窗口会推送点不开的回执链接。加固三件套：
      A. 同步脚本写库前 curl /health=200 探测 + 漂移 PushPlus 告警；
      B. push_pending 生产路径（send 未注入）锁外探测回执域名可达后才推送；
      C. 当前 setting 里的回执域名此刻真实可达（/health=200）。
    网络探测不可达一律 FAIL（fail-closed），确保推出去的链接能点开。
    """
    src = _5m_src("app", "strategies", "five_min", "manual.py")
    sync = (_REPO_ROOT / "scripts" / "ops" / "manual_tunnel_url_sync.sh").read_text(
        encoding="utf-8", errors="replace")
    checks = {
        # A. 同步脚本：写库前 curl 探测 + 漂移告警
        "sync_health_probe": "curl -sS -o /dev/null -w '%{http_code}'" in sync
                             and '"${url}/health"' in sync,
        "sync_drift_alert": "S2回执域名已变更" in sync
                            and ("send_notify" in sync or "send_pushplus" in sync),
        # CL-20261229-03：同故障重复告警必须限频（12-28 每分钟直调推送 261 次击穿额度）
        "sync_alert_latch": "ALERT_COOLDOWN_SEC" in sync and "ALERT_STATE_FILE" in sync,
        # B. push_pending：探测函数存在 + 生产路径调用 + 探测在锁外
        "probe_fn": "def reply_url_reachable(" in src and '"/health"' in src,
        "push_probe_wired": "send=None, probe=None" in src
                            and "(probe or reply_url_reachable)(base)" in src,
        "probe_outside_lock": src.find("cfg_probe = _setting(session)") < src.find(
            "with serialized(session):", src.find("def push_pending")),
    }
    # C. 当前回执域名实测可达（仅在 enabled 且 URL 合法时要求；关闭态不强求）
    import urllib.request
    base = ""
    enabled = False
    try:
        rows = c.rows(SQL_COMMON['K05'])
        if rows:
            enabled = bool(rows[0][0])
            base = str(rows[0][1] or "")
    except Exception:  # noqa: BLE001
        pass
    if enabled and base.startswith("https://"):
        try:
            # CL-20261213-06: CF 拦截 urllib 默认 UA（403），必须用浏览器 UA。
            req = urllib.request.Request(
                base.rstrip("/") + "/health",
                headers={"User-Agent": "Mozilla/5.0 (compatible; QHYC-HealthProbe/1.0)"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                checks["live_reachable"] = int(getattr(resp, "status", 0)) == 200
        except Exception:  # noqa: BLE001
            checks["live_reachable"] = False
        # 生产探测函数同样必须带 UA，否则信号被误判不可达而拒推（防回归）。
        checks["prod_probe_ua"] = "urllib.request.Request(" in src and "User-Agent" in src
    else:
        checks["live_reachable"] = True  # 关闭态不要求公网可达
        checks["prod_probe_ua"] = "urllib.request.Request(" in src and "User-Agent" in src
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "S2人工回执域名可达性加固接线且当前可达", obs, \
        ("回执可达性漂移：" + ",".join(bad) if bad else f"base={base}")


def _c_s2_manual_fixed_domain(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-06：S2回执固定域名钉住——防止被同步脚本回写临时域名。

    实证：2026-12-13 用户提供固定域名 qh6688.ccwu.cc + Named Tunnel Token，
    回执域名从 trycloudflare 临时域名切换为固定域名。旧同步脚本每分钟从隧道
    日志抓 trycloudflare 域名写库，会把固定域名覆盖掉，必须改造为只读探测。
    断言三件事：
      A. setting.public_base_url 是钉住的固定域名（非 trycloudflare）；
      B. 同步脚本不再从隧道日志抓取/覆盖 DB（无 docker logs grep / UPDATE）；
      C. 同步脚本保留 /health 可达探测（fail-closed 告警链仍在）。
    """
    EXPECTED = "https://qh6688.ccwu.cc"
    sync = (_REPO_ROOT / "scripts" / "ops" / "manual_tunnel_url_sync.sh").read_text(
        encoding="utf-8", errors="replace")
    checks = {
        # A. DB 钉住固定域名
        "base_pinned": False,
        "not_ephemeral": False,
        # B. 同步脚本不再抓日志、不再写库覆盖
        "no_log_scrape": "docker logs" not in sync and "grep -oE" not in sync,
        "no_db_overwrite": "UPDATE manual_trading.setting" not in sync,
        # C. 保留 /health 探测
        "health_probe": "curl -sS -o /dev/null -w '%{http_code}'" in sync
                        and '"${url}/health"' in sync,
        # D. CL-20261214-07: 探测须有瞬态容错（连续失败才告警），防误报回归。
        #    实证: 单次 502/000（API 重启/网络抖动）曾误报域名不可达。
        "transient_retry": "PROBE_MAX=" in sync and "for ((i=1; i<=PROBE_MAX" in sync
                           and "after ${PROBE_MAX} tries" in sync,
    }
    base = ""
    enabled = False
    try:
        rows = c.rows(SQL_COMMON['K05'])
        if rows:
            enabled = bool(rows[0][0])
            base = str(rows[0][1] or "").rstrip("/")
            checks["base_pinned"] = base == EXPECTED
            checks["not_ephemeral"] = "trycloudflare.com" not in base
    except Exception:  # noqa: BLE001
        pass
    # 关闭态不强制钉域名（避免历史脏 setting 误伤）；当前生产 enabled=t。
    if not enabled:
        checks["base_pinned"] = True
        checks["not_ephemeral"] = True
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return not bad, "S2回执固定域名钉住且同步脚本不覆盖", obs, \
        ("固定域名漂移：" + ",".join(bad) if bad else f"base={base}")


def _c_s2_report_price_guard(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261213-09：上报价偏离校验接线（0.5R 拒绝 + 1% 告警，用户拍板口径）。

    静态断言 manual.py record_execution 内含三件：
      A. reject_limit = 0.5 * r_unit（拒绝线按 0.5R，非 ATR/百分比）；
      B. warn_limit = 0.01 * entry_px（告警线 = 信号价 1%）；
      C. 拒绝抛 ValueError（硬失败）、告警写 PRICE_DEVIATION_WARN 事件（留痕）。
    口径理由：ATR≈价格0.17%，0.5ATR≈0.08% 会比 1% 更早拒绝，告警级失效；
    r_unit 是 8.75~175×ATR 的风险距离，0.5R 才能让 1%→0.5R 形成真分级。
    """
    label = "上报价偏离校验接线完整（0.5R拒绝+1%告警）"
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        # 只取 record_execution 段，防止别处同名字符串误判
        start = src.find("def record_execution(")
        seg = src[start:src.find("\ndef ", start + 10)] if start >= 0 else ""
        checks = {
            "reject_0p5r": "reject_limit = 0.5 * r_unit" in seg,
            "warn_1pct": "warn_limit = 0.01 * entry_px" in seg,
            "reject_raises": "if deviation > reject_limit:" in seg
                             and "raise ValueError(" in seg,
            "warn_logged": "PRICE_DEVIATION_WARN" in seg,
        }
        bad = [k for k, v in checks.items() if not v]
        obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
        return (not bad), label, obs, \
            ("上报价校验缺：" + ",".join(bad) if bad else "0.5R拒绝/1%告警已接线")
    except Exception as exc:  # noqa: BLE001
        return False, label, "读取失败", f"{type(exc).__name__}: {str(exc)[:150]}"


def check_manual_reported_stop_fee_source(
    src: str, *, runtime_probe_fn=None,
) -> tuple[bool, str, str, str]:
    """CL-20261227-06 纯 AST 契约检查（供守卫与单测共用，可注入坏源码反向证伪）。

    断言（拒绝脆弱字符串切割）：
      A. record_execution 必须调用 reported_stop_px；禁止 Sub(price, ...r_unit...) 旧写法；
      B. reported_stop_px 函数体变量名须含 stop_px/entry_px 且不含 r_unit；
      C. record_execution 必须调用 _fee(..., 'OPEN', <非平仓 price>, ...)；
      D. 纯函数对拍：entry=4000, stop=3996.5, r_unit=35, reported=4002 → 3998.5。
    """
    import ast
    label = "S2上报价止损价格单位与开仓费按上报价重算接线（防P0回归）"
    tree = ast.parse(src)
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "record_execution"), None)
    stop_fn = next((n for n in tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "reported_stop_px"), None)
    if fn is None or stop_fn is None:
        return False, label, "AST_MISSING", "record_execution 或 reported_stop_px 不存在"
    nodes = list(ast.walk(fn))
    calls = [n for n in nodes if isinstance(n, ast.Call)]

    def _call_name(n: ast.Call) -> str:
        if isinstance(n.func, ast.Name):
            return n.func.id
        if isinstance(n.func, ast.Attribute):
            return n.func.attr
        return ""

    call_names = {_call_name(n) for n in calls}
    has_stop_call = "reported_stop_px" in call_names

    # 禁止在任何减法里以 price 为被减数、r_unit 为减数（旧口径的特征形态）
    bad_r_unit_sub = False
    for n in nodes:
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Sub):
            left_names = {x.id for x in ast.walk(n.left) if isinstance(x, ast.Name)}
            right_names = {x.id for x in ast.walk(n.right) if isinstance(x, ast.Name)}
            right_src = ast.unparse(n.right)
            if ("price" in left_names) and ("r_unit" in right_names or "r_unit" in right_src):
                bad_r_unit_sub = True
                break

    # sig["entry_px"] / sig["stop_px"] 在 AST 里是 Subscript 的常量键，不是 ast.Name
    stop_keys = {x.value for stmt in stop_fn.body[1:] for x in ast.walk(stmt)
                 if isinstance(x, ast.Constant) and isinstance(x.value, str)}
    stop_unit_ok = ("stop_px" in stop_keys and "entry_px" in stop_keys
                    and "r_unit" not in stop_keys)

    # _fee(session, real_symbol, action, px, day) → action=args[2], px=args[3]
    # 要求至少一处按真实开仓价重算，且不存在任何「以平仓价 price 查 OPEN 费率」的误用
    fee_px_args = [n.args[3] for n in calls
                   if _call_name(n) == "_fee" and len(n.args) >= 4
                   and isinstance(n.args[2], ast.Constant) and n.args[2].value == "OPEN"]
    fee_arg_desc = ",".join(ast.unparse(a) for a in fee_px_args) or "none"
    fee_open_ok = bool(fee_px_args) and all(
        not (isinstance(a, ast.Name) and a.id == "price") for a in fee_px_args)

    rt_ok = False
    if runtime_probe_fn is not None:
        probe = {"side": 1, "entry_px": 4000.0, "stop_px": 3996.5, "r_unit": 35.0}
        rt_ok = abs(float(runtime_probe_fn(probe, 4002.0)) - 3998.5) < 1e-9  # 旧口径会给 3967.0

    checks = {
        "stop_fn_called": has_stop_call,
        "no_r_unit_price_sub": not bad_r_unit_sub,
        "stop_uses_price_dist": stop_unit_ok,
        "fee_recomputed_by_open_px": fee_open_ok,
        "runtime_probe": rt_ok,
    }
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f" fee_px={fee_arg_desc}"
    return (not bad), label, obs, ("P0口径回归：" + ",".join(bad) if bad else "价格单位止损+上报价重算开仓费已接线")


def _c_s2_manual_reported_stop_fee(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261227-06：S2 上报价止损价格单位 + 开仓费重算防回归（AST 契约 + 纯函数对拍）。

    P0 根因（CL-20261227-05 影子实验组实证）：
      ① manual.py 旧口径用元/手 r_unit 直接作价格偏移建止损，12/12 信号初损偏 0.80~0.99R；
      ② CLOSE 分支沿用信号价 fee_open，未按真实开仓上报价重算开仓费。
    """
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        from app.strategies.five_min.manual import reported_stop_px
        return check_manual_reported_stop_fee_source(src, runtime_probe_fn=reported_stop_px)
    except Exception as exc:  # noqa: BLE001
        return False, "S2上报价止损价格单位与开仓费按上报价重算接线（防P0回归）", \
            "检查异常", f"{type(exc).__name__}: {str(exc)[:150]}"


# CL-20261226-27：一次性空仓验收断言 S2-FLAT-START（原 _c_s2_flat_start）已退役，
# 不再作为常驻 block 守卫（正常 S2 持仓期会误报）。历史源码与验收记录见
# git 092045e:scripts/ops/guards/research.py 及 ops.change_log CL-20261214-03。


def _c_s2_boundary_bar_window(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-04：时段末根bar的信号不得被静默丢弃。

    实证 2026-12-14：修复前 signal_window(10:10,10:15)/(11:25,11:30)/(14:55,15:00)
    全为 False——active_session(now) 在时段上界已 false，末根bar永久丢弃且无事件留痕。
    l0_raw.minute_bar 这三根各 600+ 条证实为真实完整bar；13:25 仅 22 条属午休零星数据。
    运行时实测 + 静态接线双断言，防「函数改了但没接到扫描路径」或后续漂移。
    """
    label = "S2时段末根bar信号窗口（3末根放行+午休反例+三道门接线）"
    checks: dict[str, bool] = {}
    try:
        from app.strategies.five_min.manual import (
            CST as _CST, session_scan_ok as _gate, signal_window as _win)

        def _d(h: int, m: int):
            return datetime(2026, 12, 14, h, m, tzinfo=_CST)

        for name, bar, now, expect in (
            ("bar1010", _d(10, 10), _d(10, 15), True),
            ("bar1125", _d(11, 25), _d(11, 30), True),
            ("bar1455", _d(14, 55), _d(15, 0), True),
            ("noon1325", _d(13, 25), _d(13, 30), False),
            ("late1010", _d(10, 10), _d(10, 20), False),
        ):
            try:
                checks[name] = (_win(bar, now) == expect)
            except Exception:  # noqa: BLE001
                checks[name] = False
        for hm, expect in (("1015", True), ("1130", True), ("1500", True), ("1325", False)):
            try:
                checks["gate" + hm] = (_gate(_d(int(hm[:2]), int(hm[2:]))) == expect)
            except Exception:  # noqa: BLE001
                checks["gate" + hm] = False
    except Exception:  # noqa: BLE001
        checks["import"] = False
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        sw = src.find("def signal_window(")
        sw_seg = src[sw:src.find("\ndef ", sw + 10)] if sw >= 0 else ""
        sn = src.find("def scan_and_notify(")
        sn_seg = src[sn:src.find("\ndef ", sn + 10)] if sn >= 0 else ""
        checks["bar_session"] = "active_session(b)" in sw_seg
        checks["scan_gate"] = "if not session_scan_ok(n):" in sn_seg
        checks["scan_cfg"] = '"session": (9, 16)' in sn_seg
    except Exception:  # noqa: BLE001
        checks["src"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return (not bad), label, obs, (
        "末根窗口缺：" + ",".join(bad) if bad
        else "3末根放行/午休与超时效拒绝/三道门接线完整")


def _c_s2_placed_no_deadlock(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-08：PLACED 回执状态不得永久占用唯一额度（死锁）。

    实证（第六轮盲区深扫）：用户回执 PLACED 后 reply() 清空 reply_token_hash，
    _proxy_position 对 PLACED 不建 position，expire_stale 不清理 PLACED，
    _has_active 把 PLACED 算在场 → 整轮跳过全部 38 品种且无告警。
    修复为 A+B：PLACED 按 reply_at 独立超时强制释放 + 保留 token 支持二次回执撤单。
    """
    label = "S2 PLACED回执无死锁（超时释放+二次回执接线）"
    checks: dict[str, bool] = {}
    try:
        # 数据断言：不存在「已超时但仍是 PLACED」的信号（死锁的直接证据）
        stuck = int(c.scalar("""
            SELECT count(*) FROM manual_trading.signal
             WHERE status='PLACED' AND reply_at IS NOT NULL
               AND reply_at < now() - interval '70 minutes'
        """) or 0)
        checks["no_stuck_placed"] = (stuck == 0)
        # 数据断言：PLACED 信号必须带 token 与有效回执窗口（否则二次回执不可达）
        no_token = int(c.scalar("""
            SELECT count(*) FROM manual_trading.signal
             WHERE status='PLACED' AND reply_token_hash IS NULL
               AND reply_at >= now() - interval '70 minutes'
        """) or 0)
        checks["placed_token_kept"] = (no_token == 0)
    except Exception:  # noqa: BLE001
        checks["data"] = False
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        ex = src.find("def expire_stale(")
        ex_seg = src[ex:src.find("\ndef ", ex + 10)] if ex >= 0 else ""
        rp = src.find("def reply(")
        rp_seg = src[rp:src.find("\ndef ", rp + 10)] if rp >= 0 else ""
        checks["hold_const"] = "PLACED_HOLD_MINUTES = 60" in src
        checks["expire_placed"] = "status='PLACED'" in ex_seg and "reply_at <= :cutoff" in ex_seg
        checks["expire_event"] = "PLACED_TIMEOUT" in ex_seg
        checks["reply_where"] = "status IN ('PUSHED','PLACED')" in rp_seg
        checks["reply_token_keep"] = "reply_expires_at=:e" in rp_seg and "was_placed" in rp_seg
    except Exception:  # noqa: BLE001
        checks["src"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items())
    return (not bad), label, obs, (
        "PLACED死锁防护缺：" + ",".join(bad) if bad
        else "无超时未清PLACED/token保留/超时释放与二次回执接线完整")


def _c_s2_manual_validity_caliber(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-10：validity_minutes 必须钉住「bar 起点起算」语义。

    第七轮盲区深扫实测：5 条历史信号全部 bar_ts+10min 过期、bar_ts+5min
    落库，用户实际回执窗口只有 5 分钟。系统行为正确，但配置名/文档会误导。
    方案①保持行为不变，仅补 DB 字段注释、代码注释/文案与机器守卫：
      · expires_at - bar_ts = validity_minutes × 1min（不是 now + validity）
      · created_at - bar_ts ≈ 5min（整桶收盘落库）
    任何一侧漂移都必须 block，防止「正名」被后续改回歧义口径。
    """
    label = "S2人工信号有效期口径（bar起点起算，用户窗口=配置-5min）"
    checks: dict[str, bool] = {}
    obs_sig = "无信号(静态已钉)"
    try:
        comment = str(c.scalar("""
            SELECT coalesce(col_description(
                'manual_trading.setting'::regclass,
                (SELECT attnum FROM pg_attribute
                  WHERE attrelid='manual_trading.setting'::regclass
                    AND attname='validity_minutes')), '')
        """) or "")
        checks["db_comment_bar_origin"] = "bar起点起算" in comment
        checks["db_comment_user_window"] = "用户实际回执窗口" in comment
    except Exception:  # noqa: BLE001
        checks["db"] = False
    try:
        rows = c.rows("""
            SELECT s.bar_ts, s.created_at, s.expires_at, t.validity_minutes
              FROM manual_trading.signal s
              CROSS JOIN manual_trading.setting t
             WHERE t.id = true
             ORDER BY s.created_at DESC
             LIMIT 1
        """)
        if rows:
            bar, created, expires, vm = rows[0]
            exp_min = (expires - bar).total_seconds() / 60.0
            lag_sec = (created - bar).total_seconds()
            checks["exp_bar_origin"] = abs(exp_min - float(vm)) < 0.01
            checks["create_bar_close"] = 299 <= lag_sec <= 310
            obs_sig = f"v={vm},exp-bar={exp_min:.2f}m,create-bar={lag_sec:.2f}s"
    except Exception:  # noqa: BLE001
        checks["runtime"] = False
        obs_sig = "query-error"
    try:
        src = (_REPO_ROOT / "app" / "strategies" / "five_min" / "manual.py").read_text(
            encoding="utf-8", errors="replace")
        sw = src.find("def signal_window(")
        sw_seg = src[sw:src.find("\ndef ", sw + 10)] if sw >= 0 else ""
        checks["src_bar_origin"] = (
            "从 bar 起点起算" in src and "用户实际回执窗口 = validity_minutes - 5 分钟" in src)
        checks["src_expires"] = (
            'expires = bar + timedelta(minutes=int(cfg["validity_minutes"]))' in src)
        checks["src_window"] = "n < b + timedelta(minutes=validity_minutes)" in sw_seg
        checks["src_plan_text"] = (
            "信号自bar起点起10分钟有效（用户回执窗口约5分钟）" in src)
    except Exception:  # noqa: BLE001
        checks["src"] = False
    bad = [k for k, v in checks.items() if not v]
    obs = "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + f"|{obs_sig}"
    return (not bad), label, obs, (
        "有效期口径缺：" + ",".join(bad) if bad
        else "字段注释/代码文案/bar起算过期/收盘落库四项口径一致")


def _c_bt_fill_mode_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-3 / CL-20261108-11：回测成交口径必须**真实**按 fill_mode 分叉。

    衡量的都是「此刻的行为」，不看历史流水、不靠时间衰减：
      · 默认 fill_mode = next_open（E1-C / CL-20261108-15 起），close 须可显式复现；
      · 合成对拍显式关闭跳空过滤，专测成交价分叉（过滤由
        BT-GAP-FILTER-WIRED 单独验）；
      · 合成 8 根 K 直接调 _simulate_trades，逐笔核对成交价与成交 bar 索引，
        多空两侧都验（防只改了一边）；
      · next_open 必须是「下一根开盘 ± 1tick」且成交 dt 落在下一根；
      · 未知 fill_mode 必须拒绝（防静默回退到 close）；
      · 源码里 next_open 分支必须把成本系数 slip_yuan 置 0（防滑点双计）。
        用 AST 找 Dict 节点，避免 docstring/注释里的字面量造成假阳性
        （OPS-LSTM-SNAPSHOT-WRITE 曾踩过字符串检查的坑）。
    """
    label = "回测成交口径 fill_mode 真实接线（默认 next_open +1tick / close 可复现）"
    try:
        import ast
        import pandas as pd
        from app.backtest import fusion_backtest as fb
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测模块不可导入 → 成交口径断言不可用（CL-20261108-11）")

    bad: list[str] = []
    observed: list[str] = []

    bp = fb.FusionBacktestParams()
    default_mode = getattr(bp, "fill_mode", None)
    default_gap = getattr(bp, "max_adverse_gap_atr", None)
    observed.append(f"default={default_mode!r} gap={default_gap!r}")
    if default_mode != "next_open":
        bad.append(f"默认 fill_mode={default_mode!r}，E1-C 起必须 'next_open'")
    if default_gap is None or abs(float(default_gap) - 0.5) > 1e-9:
        bad.append(f"默认 max_adverse_gap_atr={default_gap!r}，用户拍板 0.5 ATR")

    n = 8
    opens = [100.0 + 10.0 * i for i in range(n)]
    closes = [103.0 + 10.0 * i for i in range(n)]
    dts = pd.date_range("2026-01-01", periods=n, freq="h")

    def frame(side: int):
        return pd.DataFrame({
            "dt": dts,
            "open": opens,
            "close": closes,
            "state": [0, side, side, side, 0, 0, 0, 0],
            "lots": [0, 1, 1, 1, 0, 0, 0, 0],
            # 给有效 ATR：全 NaN 会让 _simulate_trades 的 np.nanmean 打
            # "Mean of empty slice" 到 stderr，污染每日 09:10 守卫日志。
            # 只影响 risk/R 字段，不影响成交价与成交 bar 的判据。
            "atr": [1.0] * n,
        })

    def run(mode: str, side: int, tick_size: float = 0.0):
        # 显式关闭跳空过滤：本断言只负责成交价分叉，过滤由
        # BT-GAP-FILTER-WIRED 单独验（否则合成网格的大跳空会拦掉多头开仓）。
        p = fb.FusionBacktestParams(fill_mode=mode, tick_size=tick_size,
                                    max_adverse_gap_atr=0.0)
        return fb._simulate_trades(frame(side), p, symbol=None)

    def hour(x) -> int:
        return int(pd.Timestamp(x).hour)

    try:
        # close：成交价 = 信号根收盘；成交 bar = 信号根
        for side in (1, 2):
            tr = run("close", side)
            if len(tr) != 1:
                bad.append(f"close side={side} 期望 1 笔，实得 {len(tr)}")
                continue
            t = tr[0]
            if abs(t["entry_px"] - 113.0) > 1e-9 or abs(t["exit_px"] - 143.0) > 1e-9:
                bad.append(f"close side={side} 成交价 "
                           f"{t['entry_px']}/{t['exit_px']} != 113/143")
            if (hour(t["entry_dt"]), hour(t["exit_dt"])) != (1, 4):
                bad.append(f"close side={side} 成交 bar "
                           f"{hour(t['entry_dt'])}/{hour(t['exit_dt'])} != 1/4")
        observed.append("close=113/143@bar1/4")

        # next_open：下一根开盘 ± 1tick；成交 bar = 下一根；多空分别验
        tick = 2.0
        for side, exp in ((1, (122.0, 148.0)), (2, (118.0, 152.0))):
            tr = run("next_open", side, tick_size=tick)
            if len(tr) != 1:
                bad.append(f"next_open side={side} 期望 1 笔，实得 {len(tr)}")
                continue
            t = tr[0]
            if (abs(t["entry_px"] - exp[0]) > 1e-9
                    or abs(t["exit_px"] - exp[1]) > 1e-9):
                bad.append(f"next_open side={side} 成交价 "
                           f"{t['entry_px']}/{t['exit_px']} != {exp[0]}/{exp[1]}")
            if (hour(t["entry_dt"]), hour(t["exit_dt"])) != (2, 5):
                bad.append(f"next_open side={side} 成交 bar "
                           f"{hour(t['entry_dt'])}/{hour(t['exit_dt'])} != 2/5")
        observed.append("next_open=L122/148,S118/152@bar2/5")

        # 未知 mode 必须拒绝，而不是静默回退
        try:
            run("bogus", 1)
            bad.append("未知 fill_mode 未拒绝（会静默回退 close）")
        except ValueError:
            observed.append("unknown_mode=rejected")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"行为级对拍异常 {type(exc).__name__}: {exc}", (
            "_simulate_trades 未按预期工作（CL-20261108-11）")

    # 源码：next_open 必须把成本系数 slip_yuan 置 0（AST 防 docstring 假阳性）
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        no_double = any(
            isinstance(node, ast.Dict)
            and any(isinstance(k, ast.Constant) and k.value == "slip_yuan"
                    for k in node.keys)
            and any(isinstance(v, ast.Constant)
                    and isinstance(v.value, (int, float)) and float(v.value) == 0.0
                    for v in node.values)
            for node in ast.walk(tree)
        )
        observed.append(f"slip_yuan_zero={no_double}")
        if not no_double:
            bad.append("next_open 未把成本系数 slip_yuan 置 0 → 滑点双计")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。成交口径接线被回退或改坏，回测结论不可信（CL-20261108-11）")


def _c_bt_v5x_fill_mode(c: Ctx) -> tuple[bool, str, str, str]:
    """C2b / CL-20261109-05：V5X 回测必须与 fusion 同口径（E1-C next_open）。

    为什么必须断言而不是只写文档

    改造前 ``v5x_backtest`` 的 docstring 明明写着「E1-C 未实现、偏乐观、
    不得并列引用」——文档是对的，但**没有任何东西阻止别人拿 +273,705 去和
    V3.4 比**。这正是本项目反覆出现的形状：口径只存在于文字里。

    所以这条断言同时量三件事（都是「此刻的行为」，零 DB、零时间衰减）：

      1. **默认声明**：``V5XBacktestParams().fill_mode == "next_open"``，
         跳空阈值 0.5 ATR —— 与 fusion 默认一致，两份回测才第一次可比；
      2. **真实接线**：AST 找到对 ``reprice_orders`` 的调用（防「字段加了没人读」），
         且 close 分支直接返回 ``eng.trades``（零回归锚点必须还在）；
      3. **行为级**：合成趋势序列跑真引擎 →
         · close 重定价 == 引擎自己的 trades（逐笔 P/X/net/R）；
         · next_open 首仓价 == ``open[i+1] + dir×tick``（不是信号根收盘）。
         两条同时成立，才算「同一份事件、两种成交口径」真的通了。
    """
    label = "V5X 回测成交口径接 E1-C（默认 next_open 且 close 零回归）"
    try:
        import ast

        import numpy as np
        import pandas as pd

        from app.backtest import v5x_backtest as vb
        from app.backtest.v5x_fill import reprice_orders
        from app.strategies.v5x.engine import CostCfg, DailyCtx, SymbolEngine, V5XConfig
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "V5X 回测或成交层不可导入 → C2b 断言不可用（CL-20261109-05）")

    bad: list[str] = []
    observed: list[str] = []

    p0 = vb.V5XBacktestParams()
    observed.append(f"default={p0.fill_mode!r} gap={p0.max_adverse_gap_atr!r}")
    if p0.fill_mode != "next_open":
        bad.append(f"默认 fill_mode={p0.fill_mode!r}，C2b 起必须 'next_open'")
    if abs(float(p0.max_adverse_gap_atr) - 0.5) > 1e-9:
        bad.append(f"默认 max_adverse_gap_atr={p0.max_adverse_gap_atr!r}，须与 E1-C 一致取 0.5")

    # ---------- 2) 源码接线（AST，防 docstring 假阳性）----------
    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "v5x_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        calls_reprice = any(
            isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Name) and n.func.id == "reprice_orders")
                or (isinstance(n.func, ast.Attribute) and n.func.attr == "reprice_orders"))
            for n in ast.walk(tree))
        observed.append(f"calls_reprice={calls_reprice}")
        if not calls_reprice:
            bad.append("v5x_backtest 未调用 reprice_orders（成交口径只声明未接线）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    # ---------- 3) 行为级：同一份事件、两种口径 ----------
    n = 120
    closes = np.linspace(100.0, 130.0, 60).tolist() + np.linspace(130.0, 104.0, 60).tolist()
    closes = np.asarray(closes, dtype=float)
    opens = closes - 0.15
    bars = pd.DataFrame({
        "bucket": pd.date_range("2026-01-05 09:00", periods=n, freq="h"),
        "open": opens, "high": closes + 0.5, "low": closes - 0.5,
        "close": closes, "volume": 1000.0, "raw_c": closes,
    })
    cost = CostCfg(fee_row={"OPEN": (3.0, 0.0001), "CLOSE_TODAY": (3.0, 0.0001),
                            "CLOSE_YEST": (3.0, 0.0001)},
                   slip_price=1.0, mult=10.0, tick=1.0)

    def _run(mode: str, tick: float, gap: float):
        eng = SymbolEngine("RB888", V5XConfig(M5_ON=False, M1A_ON=False), cost)
        eng.set_daily_ctx(DailyCtx(td=None))
        orders: list[dict] = []
        atr: list[float] = []
        for k, row in enumerate(bars.itertuples(index=False)):
            evs = eng.on_bar(row.bucket, float(row.open), float(row.high),
                             float(row.low), float(row.close), float(row.volume),
                             float(row.raw_c), allow=True)
            for ev in evs:
                ev["bar_i"] = k
            orders.extend(evs)
            atr.append(float(eng.atr.v) if eng.atr.v is not None else float("nan"))
        tr, _ = reprice_orders(
            orders, opens=bars["open"].to_numpy(dtype=float),
            closes=closes, raw_closes=closes, tds=[0] * n,
            tss=bars["bucket"].tolist(), atr=atr, cost=cost,
            fill_mode=mode, tick=tick, gap_lim=gap, sl_atr=1.75)
        return tr, eng.trades

    try:
        tr_close, eng_tr = _run("close", 1.0, 0.0)
        if not eng_tr:
            bad.append("合成趋势序列未触发开仓（信号层被改坏）")
        elif len(tr_close) != len(eng_tr):
            bad.append(f"close 重定价 {len(tr_close)} 笔 != 引擎 {len(eng_tr)} 笔（零回归破了）")
        else:
            diffs = [abs(a["net"] - b["net"]) for a, b in zip(tr_close, eng_tr)]
            observed.append(f"close_parity_maxdiff={max(diffs):.2e}")
            if max(diffs) > 1e-6:
                bad.append(f"close 重定价与引擎 trades 不一致（maxdiff={max(diffs):.3g}）")

        tr_no, _ = _run("next_open", 1.0, 0.0)
        if not tr_no:
            bad.append("next_open 未产出成交（成交层未接线）")
        else:
            fill_ok = all(
                abs(t["P0"] - (opens[t["fill_i"]] + t["dir"] * 1.0)) < 1e-9
                and t["fill_i"] == t["signal_i"] + 1
                for t in tr_no)
            observed.append(f"next_open_fill={fill_ok} n={len(tr_no)}")
            if not fill_ok:
                bad.append("next_open 首仓价不是「下一根开盘 ± 1tick」（仍是同根收盘）")
            if len(tr_no) > 0 and abs(tr_no[0]["net"] - eng_tr[0]["net"]) < 1e-9:
                bad.append("next_open 净盈亏与 close 完全相同 → 口径没真的换")
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"行为级对拍异常 {type(exc).__name__}: {exc}", (
            "V5X 成交层未按预期工作（CL-20261109-05）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。V5X 与 fusion 成交口径分叉，两份回测不可比（CL-20261109-05）")


def _c_bt_live_like_profile(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261117-02：live-like 回测入口的默认口径必须与生产 V5X 常量逐位一致。

    为什么值得单独一条 block
    ======================
    ``V5XBacktestParams()`` 类是**历史归档口径**（gate_lag=0 / regime_mode=frozen，
    含前视），生产 V5X 实盘却是 ``SRC=bar_60m_ba / GATE_LAG=1 / REGIME_MODE=strict``。
    全仓库唯一「live-like 回测入口」是 ``scripts/ops/ab_v5x_backtest.py``——它在
    argparse 默认值上显式钉住 1/strict、在 run() 里写死 src=bar_60m_ba +
    next_open + 1tick + 0.5ATR。任何人只要把某个默认值改回 0/frozen，或把 src
    换成复现口径，报告数字就悄悄回到「含前视、与实盘不可比」，而没有任何断言
    会拦——这正是 qhyc 反复出现的「口径只存在文字里」失效模式。

    本断言量三件事（零 DB、零时间衰减、纯当前磁盘代码）：
      1. **默认值对齐**：ab 脚本 argparse 的 --gate-lag / --regime-mode 默认值
         必须等于 live.py 的 GATE_LAG / REGIME_MODE；
      2. **构造写死**：run() 里 V5XBacktestParams(...) 的 src / fill_mode 必须是
         live.SRC 与 "next_open"（不是复现口径 bar_60m / close）；
      3. **真实接线**：run() 确实把 params 传给 run_v5x_backtest（防「常量写了没人读」）。
    """
    label = "live-like 回测入口默认口径钉死生产 V5X（lag/regime/src/fill）"
    try:
        import ast as _ast

        from app.strategies.v5x import live as _live
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "无法读取 live V5X 常量 → live-like 口径不可验证（CL-20261117-02）")

    path = Path(__file__).with_name("ab_v5x_backtest.py")
    try:
        src = path.read_text(encoding="utf-8")
        tree = _ast.parse(src)
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"读取/解析 ab_v5x_backtest.py 失败 {type(exc).__name__}: {exc}", (
            "live-like 入口源码不可解析（CL-20261117-02）")

    cli: dict[str, object] = {}
    ctor: dict[str, object] = {}
    params_wired = False

    def _val(node):
        if isinstance(node, _ast.Constant):
            return node.value
        return _ast.get_source_segment(src, node)

    for node in _ast.walk(tree):
        if not isinstance(node, _ast.Call):
            continue
        f = node.func
        if (isinstance(f, _ast.Attribute) and f.attr == "add_argument" and node.args
                and isinstance(node.args[0], _ast.Constant)
                and node.args[0].value in ("--gate-lag", "--regime-mode")):
            for kw in node.keywords:
                if kw.arg == "default":
                    cli[node.args[0].value] = _val(kw.value)
        if isinstance(f, _ast.Name) and f.id == "V5XBacktestParams":
            for kw in node.keywords:
                ctor[kw.arg] = _val(kw.value)
        if isinstance(f, _ast.Name) and f.id == "run_v5x_backtest":
            if any(kw.arg == "params" for kw in node.keywords):
                params_wired = True

    bad: list[str] = []
    obs = [f"live={_live.SRC}/{_live.GATE_LAG}/{_live.REGIME_MODE}"]
    if cli.get("--gate-lag") != _live.GATE_LAG:
        bad.append(f"--gate-lag 默认 {cli.get('--gate-lag')!r} != 实盘 GATE_LAG={_live.GATE_LAG!r}")
    if cli.get("--regime-mode") != _live.REGIME_MODE:
        bad.append(f"--regime-mode 默认 {cli.get('--regime-mode')!r} != 实盘 REGIME_MODE={_live.REGIME_MODE!r}")
    if ctor.get("src") != _live.SRC:
        bad.append(f"回测 src={ctor.get('src')!r} != 实盘 SRC={_live.SRC!r}")
    if ctor.get("fill_mode") != "next_open":
        bad.append(f"回测 fill_mode={ctor.get('fill_mode')!r}，live-like 必须 next_open")
    if not params_wired:
        bad.append("run() 未把 params 传给 run_v5x_backtest（常量写了没人读）")
    obs.append(f"ab-cli={cli} ctor(src={ctor.get('src')!r},fill={ctor.get('fill_mode')!r}) wired={params_wired}")

    return not bad, label, " ".join(obs), (
        "" if not bad else "；".join(bad)
        + "。live-like 回测与实盘口径已分叉，报告数字不可与实盘对比（CL-20261117-02）")


def _c_bt_v5x_endpoint_live(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261117-03：Web 的 V5X live-like 端点口径必须取自 live 常量。

    ``/backtest/v5x/live-like`` 的 ``V5X_LIVE_LIKE_PROFILE`` 一旦有人改成
    复现口径（lag=0/frozen/src=bar_60m）或接受用户覆盖，网页就又变回
    「拿另一套策略的回测数字对比实盘」。本断言直接 import 路由模块，
    逐位比对其 profile 与 live.py 常量，并确认端点确实存在且 registered。
    """
    label = "Web V5X live-like 端点口径取自 live 常量（不可覆盖）"
    try:
        from app.api.routers import backtest as _bt
        from app.strategies.v5x import live as _live
        prof = _bt.V5X_LIVE_LIKE_PROFILE
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "无法读取 Web V5X 回测端点 profile（CL-20261117-03）")

    bad: list[str] = []
    checks = {
        "src": (_live.SRC, prof.get("src")),
        "gate_lag": (_live.GATE_LAG, prof.get("gate_lag")),
        "regime_mode": (_live.REGIME_MODE, prof.get("regime_mode")),
        "fill_mode": ("next_open", prof.get("fill_mode")),
    }
    for k, (want, got) in checks.items():
        if got != want:
            bad.append(f"{k}={got!r} != live {want!r}")
    # 端点函数必须存在且请求模型不含口径覆盖字段
    req_fields = set(getattr(_bt.V5XBacktestRequest, "model_fields", {}) or {})
    forbidden = {"src", "gate_lag", "regime_mode", "fill_mode"}
    leaked = req_fields & forbidden
    if leaked:
        bad.append(f"请求模型暴露口径覆盖字段 {sorted(leaked)}")
    if not hasattr(_bt, "run_v5x_live_like"):
        bad.append("run_v5x_live_like 端点不存在")

    obs = " ".join(f"{k}={g!r}" for k, (_, g) in checks.items()) + f" req_fields={sorted(req_fields)}"
    return not bad, label, obs, (
        "" if not bad else "；".join(bad)
        + "。Web V5X 回测口径与实盘分叉或可被覆盖（CL-20261117-03）")


def _c_fusion_lazy_import(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261117-06：V3.4 fusion 不得是 backtest 路由的模块级加载前置条件。

    ``app/api/routers/backtest.py`` 顶层的 ``from app.backtest.fusion_backtest import ...``
    会让 fusion 模块的任何加载问题连带打挂本文件全部端点（含 V5X 的
    /v5x/profile、/v5x/live-like）。解耦后 fusion import 只允许出现在函数体内。
    本断言用 AST 检查：模块顶层零 fusion_backtest import，且 V5X profile 端点
    函数体不引用 fusion。
    """
    label = "V3.4 fusion 从 backtest 路由解耦（惰性 import，V5X 端点不被拖垮）"
    import ast

    repo = Path(__file__).resolve().parents[2]
    src = (repo / "app" / "api" / "routers" / "backtest.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    bad: list[str] = []

    def _mentions_fusion(node: ast.AST) -> bool:
        for n in ast.walk(node):
            if isinstance(n, ast.ImportFrom) and n.module and "fusion_backtest" in n.module:
                return True
            if isinstance(n, ast.Import):
                if any("fusion_backtest" in a.name for a in n.names):
                    return True
        return False

    # 顶层（模块级）不得有 fusion_backtest import
    top_fusion = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom)) and _mentions_fusion(n)]
    if top_fusion:
        bad.append(f"backtest.py 模块顶层仍有 fusion_backtest import（{len(top_fusion)} 处）")

    # fusion import 必须确实存在于某些函数体内（解耦≠删功能）
    lazy_fns: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _mentions_fusion(node):
            lazy_fns.append(node.name)
    if not lazy_fns:
        bad.append("未找到任何函数内的 fusion_backtest 惰性 import（V3.4 回测功能可能被误删）")

    # V5X profile / live-like 端点函数体不得引用 fusion
    for fn_name in ("v5x_live_like_profile", "run_v5x_live_like"):
        fn = next((n for n in tree.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn_name), None)
        if fn is None:
            bad.append(f"{fn_name} 端点不存在")
        elif _mentions_fusion(fn):
            bad.append(f"{fn_name} 函数体引用了 fusion_backtest")

    # strategies/__init__.py 顶层不得 re-export fusion_signal（避免 import 任意
    # strategies 子模块都强制加载 V3.4 实盘引擎）
    init_src = (repo / "app" / "strategies" / "__init__.py").read_text(encoding="utf-8")
    init_tree = ast.parse(init_src)
    init_top_imports = [n for n in init_tree.body
                        if isinstance(n, (ast.Import, ast.ImportFrom))
                        and ("fusion_signal" in ast.unparse(n))]
    if init_top_imports:
        bad.append(f"strategies/__init__.py 顶层重新加载 fusion_signal（{len(init_top_imports)} 处）")

    obs = f"top_fusion={len(top_fusion)} lazy_fns={lazy_fns} init_top_fusion={len(init_top_imports)}"
    return not bad, label, obs, (
        "" if not bad else "；".join(bad)
        + "。V3.4 fusion 与 V5X 端点重新硬耦合（CL-20261117-06）")


def _c_bt_ba_price_space(c: Ctx) -> tuple[bool, str, str, str]:
    """A2 / CL-20261108-21：后复权维度的「信号空间 / 真实价空间」必须分离。

    为什么这条值一条 block 断言
    --------------------------
    `l2_adj.bar_60m_ba` 的价格是 `ba = raw + adj_offset`，**不是可成交价**：
    实测 JD888 2026-11-06 15:00 `ba.close = -462.0`（offset -3923，真实价 3461）。
    切到该维度后，若组合层直接用 ba 价算成交与 pnl，成本、保证金、涨跌停比例、
    R 单位全部失真，甚至出现负价 —— 而且**不会报错**，只是数字变好看/变难看。

    断言全是「此刻的行为」（合成 K 逐位对拍，零 DB）：
      · `_generate_states` 输出 `close == close_sig − adj_offset`；
      · adj_offset 缺失（NaN）必须 fail loud，不许静默退化成原始价；
      · 换月假跳空：raw 空间 O−C=20（>0.5 ATR）会被拦，adj 空间为 0 不拦；
      · 成交价取**真实价**（121），不得取信号空间价（100）。
    """
    label = "后复权维度价格空间分离（信号=adj / 成交=真实价）"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import numpy as np
        import pandas as pd

        from app.backtest import fusion_backtest as fb
    except Exception as exc:                                 # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测不可导入 → 价格空间断言不可用（CL-20261108-21）")

    n = 60
    k = 50                       # 换月根：真实价 100 → 120，后复权价保持 100
    dts = pd.date_range("2026-01-01", periods=n, freq="h")
    raws = np.array([100.0] * k + [120.0] * (n - k))
    offs = np.array([0.0] * k + [-20.0] * (n - k))
    bas = raws + offs

    # ---------- ① _generate_states 的空间契约 ----------
    try:
        df = pd.DataFrame({"dt": dts, "open": bas, "high": bas, "low": bas,
                           "close": bas, "adj_offset": offs})
        p = fb.FusionBacktestParams()
        st = fb._generate_states(df, p)
        observed.append(f"cols_sig={'close_sig' in st.columns}/"
                        f"{'atr_sig' in st.columns}")
        if "close_sig" not in st.columns or "atr_sig" not in st.columns:
            bad.append("_generate_states 未产出 close_sig/atr_sig（无法区分两个空间）")
        else:
            drift = float(np.max(np.abs(
                st["close"].to_numpy(float)
                - (st["close_sig"].to_numpy(float) - offs))))
            observed.append(f"close_eq_sig_minus_off={drift:.2e}")
            if drift > 1e-9:
                bad.append(f"真实价 != 信号价-偏移（maxdiff {drift:.2e}）")
            if st.attrs.get("price_space") != "adj":
                bad.append(f"attrs.price_space={st.attrs.get('price_space')!r} != 'adj'")
        # 缺偏移必须 fail loud（静默按 0 = 假装后复权）
        df_bad = df.copy()
        df_bad.loc[3, "adj_offset"] = np.nan
        try:
            fb._generate_states(df_bad, p)
            bad.append("adj_offset 缺失未拒绝（会静默退化成原始价）")
        except ValueError:
            observed.append("nan_offset=rejected")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"_generate_states 空间对拍异常 {type(exc).__name__}: {exc}")

    # ---------- ② 跳空判定用 sig 空间 / 成交价用真实价 ----------
    def _states_frame(with_sig: bool) -> pd.DataFrame:
        # 信号必须落在换月**前一根**（i=k-1）：这样成交根 j=k 的开盘价与信号根
        # 收盘价之间才存在那 20 点「合约价差」，才谈得上「真跳空 vs 假跳空」。
        # 若信号落在 i=k，O[k] 与 C[k] 同属新合约，两边都是 0 跳空 → 对照组失效
        # （这正是本断言第一版写成 1 笔的 bug）。
        states = [0] * (k - 1) + [1] * 6 + [0] * (n - k - 5)
        d = {
            "dt": dts,
            "open": raws, "high": raws, "low": raws, "close": raws,
            "state": states,
            "lots": [1 if s == 1 else 0 for s in states],
            "atr": np.full(n, 1.0),
            "cur_stop": np.full(n, np.nan),
        }
        if with_sig:
            d["open_sig"] = bas
            d["close_sig"] = bas
            d["atr_sig"] = np.full(n, 1.0)
        return pd.DataFrame(d)

    try:
        p = fb.FusionBacktestParams(tick_size=1.0)
        tr = fb._simulate_trades(_states_frame(True), p, symbol=None)
        observed.append(f"adj_trades={len(tr)}"
                        + (f" entry={tr[0]['entry_px']}" if tr else ""))
        if len(tr) != 1:
            bad.append(f"后复权口径下换月不应拦信号（实得 {len(tr)} 笔，应 1 笔）")
        else:
            if abs(float(tr[0]["entry_px"]) - 121.0) > 1e-6:
                bad.append(f"成交价未用真实价（实得 {tr[0]['entry_px']}，应 121=120+1tick）")
            if abs(float(tr[0]["exit_px"]) - 119.0) > 1e-6:
                bad.append(f"平仓价未用真实价（实得 {tr[0]['exit_px']}，应 119=120-1tick）")
            if float(tr[0]["pnl"]) >= 0:
                bad.append(f"pnl 应为负（真实价 121→119），实得 {tr[0]['pnl']}")
        # control：不给 sig 列 = 旧行为，换月 20 点假跳空必须被拦
        tr0 = fb._simulate_trades(_states_frame(False), p, symbol=None)
        observed.append(f"raw_control_trades={len(tr0)}")
        if len(tr0) != 0:
            bad.append("raw 空间 20 点假跳空未被拦（0.5 ATR 过滤失效）")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"_simulate_trades 对拍异常 {type(exc).__name__}: {exc}")

    # ---------- ③ AST：防「字段建了没人读」 ----------
    try:
        import inspect
        src_gap = inspect.getsource(fb._simulate_trades_ex)
        for token in ("opens_sig", "closes_sig", "atr_sig"):
            if token not in src_gap:
                bad.append(f"_simulate_trades_ex 未引用 {token}（跳空判定疑似回退到真实价）")
        src_gen = inspect.getsource(fb._generate_states)
        if "adj_offset" not in src_gen:
            bad.append("_generate_states 未读取 adj_offset（价格空间分离被移除）")
        observed.append("ast_tokens=ok")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"AST 检查失败 {type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。后复权维度价格空间混用，回测 pnl/成本/保证金会失真（CL-20261108-21）")


def _c_research_caliber_no_lookahead(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-05：M4 默认无前视、V5X ADD 拒单作废、历史逐腿成本入口在位。"""
    label = "研究口径：M4 冻结权重、V5X ADD 拒单作废、逐腿成本可重建"
    bad: list[str] = []
    observed: list[str] = []
    try:
        import numpy as np
        from app.backtest.engine import BacktestParams, resolve_backtest_weights
        from app.backtest.v5x_backtest import V5XBacktestParams
        from app.backtest.v5x_fill import reprice_orders
        from app.strategies.five_min.engine import run_replay
        from app.strategies.v5x.engine import CostCfg

        if BacktestParams().weight_mode != "config":
            bad.append("M4 默认权重不是 config")
        if resolve_backtest_weights(object(), {"a": 0.3}) != {"a": 0.3}:
            bad.append("M4 config 模式改变了冻结权重")
        if V5XBacktestParams().cost_mode != "legacy_start":
            bad.append("V5X 旧基线默认口径被改变")
        import inspect
        if "cost_resolver" not in inspect.signature(run_replay).parameters:
            bad.append("S2 重放缺少逐腿成本解析入口")
        n = 8
        closes = np.full(n, 100.0)
        opens = closes.copy()
        opens[3] = 120.0
        orders = [dict(type="OPEN", dir=1, lots=1, bar_i=0),
                  dict(type="ADD", dir=1, lots=1, bar_i=2),
                  dict(type="CLOSE", dir=1, lots=2, bar_i=4)]
        trades, stats = reprice_orders(
            orders, opens=opens, closes=closes, raw_closes=closes,
            tds=[0] * n, tss=list(range(n)), atr=[1.0] * n,
            cost=CostCfg({"OPEN": (0.0, 0.0), "CLOSE_TODAY": (0.0, 0.0),
                          "CLOSE_YEST": (0.0, 0.0)}, 0.0, 10.0, 1.0),
            fill_mode="next_open", tick=0.0, gap_lim=0.5)
        if trades or stats["n_add_gap_rejected"] != 1 or stats["n_dropped_episode"] != 1:
            bad.append("V5X ADD 拒单后仍留下幽灵仓位")
        observed.append("m4=config add_reject=drop_episode cost=legs")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"研究口径行为检查异常 {type(exc).__name__}: {exc}")
    try:
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        weights = (root / "app" / "backtest" / "weights.py").read_text(encoding="utf-8")
        if 'get("weight_mode") != "config"' not in weights or "isinstance(bs, str)" not in weights:
            bad.append("权重月更未统一解析并拒绝前视/旧口径 run")
        if 'bs.get("weights_used") != expected' not in weights or "weights_used != config" not in weights:
            bad.append("权重月更未逐行校验实际权重等于 config")
        bt = (root / "app" / "backtest" / "v5x_backtest.py").read_text(encoding="utf-8")
        if "historical_legs" not in bt or "select_real_contract" not in bt:
            bad.append("V5X 历史成本未接真实合约真源")
        cost = (root / "app" / "data" / "cost.py").read_text(encoding="utf-8")
        if "fee_as_of=r[9]" not in cost or "requested_date=d" not in cost:
            bad.append("费率诊断未记录实际生效日与请求日")
        s2cost = (root / "scripts" / "ops" / "ab_s2_cost_rebuild.py").read_text(encoding="utf-8")
        if "fell_back_to_current" not in s2cost or "n_cost_fallback_legs" not in s2cost:
            bad.append("S2 成本重建未统计费率回退腿")
        observed.append("monthly_feedback_guarded=Y")
    except Exception as exc:                                 # noqa: BLE001
        bad.append(f"研究口径源码检查失败 {type(exc).__name__}: {exc}")
    return not bad, label, " ".join(observed), "；".join(bad)


def _c_bt_gap_filter_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """E1-C / CL-20261108-15：0.5 ATR 不利跳空过滤必须真实接线。

    全部是「此刻的行为」，不看历史流水、不靠时间衰减：
      · 默认口径 = next_open + 0.5 ATR；
      · 1.0 ATR 不利跳空 → 整段作废（0 笔）；关掉过滤 → 1 笔且成交价含 1tick；
      · 封锁期内即便跳空恢复也不重试（防退化成语义 A「延后一根」），
        归零解锁后新信号段才重新开仓；
      · 平仓腿不受过滤影响；close 老基线忽略过滤、成交价仍为收盘价；
      · 缺 open 列必须 fail loud；活跃品种 tick_size 必须 >0；
      · AST 确认 _gap_blocks 被真实调用 ≥2 处（防「定义了没人用」）。
    """
    label = "E1-C 跳空不利过滤（0.5 ATR / 语义 B）真实接线"
    try:
        import ast
        import pandas as pd
        from app.backtest import fusion_backtest as fb
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测模块不可导入 → 跳空过滤断言不可用（CL-20261108-15）")

    bad: list[str] = []
    observed: list[str] = []
    bp = fb.FusionBacktestParams()
    observed.append(f"defaults={bp.fill_mode!r}/{bp.max_adverse_gap_atr!r}")
    if bp.fill_mode != "next_open":
        bad.append(f"默认 fill_mode={bp.fill_mode!r} != next_open")
    if abs(float(getattr(bp, "max_adverse_gap_atr", 0.0)) - 0.5) > 1e-9:
        bad.append("默认 max_adverse_gap_atr != 0.5（用户拍板阈值）")

    n = 8

    def frame(states, opens, lots=None, with_open=True):
        d = {
            "dt": pd.date_range("2026-01-01", periods=n, freq="h"),
            "close": [100.0] * n,
            "state": states,
            "lots": lots if lots is not None else [0 if s == 0 else 1 for s in states],
            "atr": [1.0] * n,
        }
        if with_open:
            d["open"] = opens
        return pd.DataFrame(d)

    def run(states, overrides=None, lots=None, with_open=True, **kw):
        o = [100.0] * n
        for k, v in (overrides or {}).items():
            o[k] = v
        p = fb.FusionBacktestParams(tick_size=1.0, **kw)
        return fb._simulate_trades(
            frame(states, o, lots, with_open), p, symbol=None)

    seg = [0, 1, 1, 1, 0, 0, 0, 0]
    try:
        tr = run(seg, {2: 101.0})
        if tr:
            bad.append(f"1.0 ATR 不利跳空未拦截（实得 {len(tr)} 笔）")
        else:
            observed.append("gap_1atr=blocked")
        tr = run(seg, {2: 101.0}, max_adverse_gap_atr=0.0)
        if len(tr) != 1 or abs(tr[0]["entry_px"] - 102.0) > 1e-9:
            bad.append("关掉过滤后应 1 笔 @102（O[2]=101 +1tick）")
        else:
            observed.append("no_filter=1@102")
        tr = run([0, 1, 1, 1, 0, 1, 1, 0], {2: 101.0})
        if len(tr) != 1 or abs(tr[0]["entry_px"] - 101.0) > 1e-9:
            bad.append("整段作废/解锁语义不成立（疑似退化成『延后一根』）")
        else:
            observed.append("unlock_after_new_segment=1@101")
        tr = run(seg, {5: 101.0})
        if len(tr) != 1 or abs(tr[0]["exit_px"] - 100.0) > 1e-9:
            bad.append("平仓腿被误过滤（第 5 条口径要求直接成交）")
        else:
            observed.append("exit_not_filtered=100")
        tr = run(seg, {2: 101.0}, fill_mode="close")
        if (len(tr) != 1 or abs(tr[0]["entry_px"] - 100.0) > 1e-9
                or abs(tr[0]["exit_px"] - 100.0) > 1e-9):
            bad.append("close 老基线被跳空过滤污染（应逐位零回归）")
        else:
            observed.append("close_baseline=100/100")
        tr = run(seg, {3: 101.0, 4: 101.0}, lots=[0, 1, 2, 2, 0, 0, 0, 0])
        if len(tr) != 1 or any(t.get("addon") for t in tr):
            bad.append("加仓被拒后持仓状态异常（应只取消该次加仓）")
        else:
            observed.append("addon_rejected_keeps_pos")
        try:
            run(seg, {2: 101.0}, with_open=False)
            bad.append("next_open 缺 open 列未拒绝（会静默退回收盘价）")
        except ValueError:
            observed.append("missing_open=rejected")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"行为级对拍异常 {type(exc).__name__}: {exc}")

    try:
        row = c.rows(
            "SELECT count(*) FILTER (WHERE is_active), "
            "count(*) FILTER (WHERE is_active AND "
            "(tick_size IS NULL OR tick_size <= 0)) FROM public.dim_variety")[0]
        observed.append(f"active_varieties={row[0]} bad_tick={row[1]}")
        if row[1]:
            bad.append("活跃品种存在 tick_size<=0 → 1tick 滑点会静默消失")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"tick_size 覆盖检查失败：{type(exc).__name__}: {exc}")

    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        defined = any(isinstance(nd, ast.FunctionDef) and nd.name == "_gap_blocks"
                      for nd in ast.walk(tree))
        calls = sum(1 for nd in ast.walk(tree)
                    if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
                    and nd.func.id == "_gap_blocks")
        observed.append(f"gap_defined={defined} gap_calls={calls}")
        if not defined or calls < 2:
            bad.append("_gap_blocks 未定义或未被开仓/加仓两处真实引用")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。E1-C 跳空过滤被回退或改坏，融合回测口径不可信（CL-20261108-15）")


def _c_bt_pool_in_whitelist(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261108-12（用户 19:48 拍板）：回测池严格 38 白名单，其余不放行。

    三层都是「此刻的行为」，不看历史流水：
      · 行为级：白名单 symbol 放行，B888 / CU888 / J888 / 合约码一律拒绝；
      · AST 真实引用：run_fusion_backtest 必须调用 load_tradable_pool +
        _validate_backtest_symbols，且不得再读 settings.main_contracts
        （防「表建了没人读」——qhyc 最隐蔽的失效模式）；
      · 生产口径：有效白名单 30~45 个且不含持仓豁免品种；持仓豁免按
        fusion_position 当前「非白名单且非 FLAT」的持仓动态判定——此类仓
        必须在 v_tradable_scope 内（保住存量持仓的 bar 与止损价）；已清退的
        僵尸仓（CL-20261119-01 的 B/J/LH/NI）不再强制要求（CL-20261119-02）。
    """
    label = "回测品种池严格 38 白名单（持仓豁免只留数据链路）"
    try:
        import ast
        from pathlib import Path
        from app.backtest import fusion_backtest as fb
        from app.data.tradable_scope import load_tradable_pool
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "回测/口径模块不可导入 → 品种池断言不可用（CL-20261108-12）")

    bad: list[str] = []
    observed: list[str] = []
    pool = frozenset({"RB", "FG", "MA"})

    try:
        got = fb._validate_backtest_symbols(["RB888", "FG8888"], pool)
        observed.append(f"accepted={len(got)}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"白名单 symbol 被误拒：{type(exc).__name__}: {exc}")
    for sym in ("B888", "CU888", "J888", "RB2601"):
        try:
            fb._validate_backtest_symbols([sym], pool)
            bad.append(f"非白名单 {sym} 未被拒绝（会静默跑错品种池）")
        except ValueError:
            observed.append(f"rejected={sym}")

    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(nd for nd in tree.body
                  if isinstance(nd, ast.FunctionDef)
                  and nd.name == "run_fusion_backtest")
        called = {nd.func.id for nd in ast.walk(fn)
                  if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)}
        attrs = {nd.attr for nd in ast.walk(fn) if isinstance(nd, ast.Attribute)}
        observed.append(f"wired={'load_tradable_pool' in called}"
                        f"/{'_validate_backtest_symbols' in called}")
        if "load_tradable_pool" not in called or "_validate_backtest_symbols" not in called:
            bad.append("回测入口未真实引用白名单加载/校验函数（表建了没人读）")
        if "main_contracts" in attrs:
            bad.append("回测入口仍读 settings.main_contracts（50+ 含非白名单）")
        # OOS 与旧多品种引擎同样不得绕过：否则 B1 / V5X.3 的 OOS 会跑错池
        root = Path(__file__).resolve().parents[2]
        for rel in ("app/backtest/walkforward.py", "app/backtest/engine.py"):
            t2 = ast.parse((root / rel).read_text(encoding="utf-8"))
            a2 = {nd.attr for nd in ast.walk(t2) if isinstance(nd, ast.Attribute)}
            if "main_contracts" in a2:
                bad.append(f"{rel} 仍读 settings.main_contracts")
        observed.append("other_bt_entries=clean")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    try:
        live = load_tradable_pool(c.session)
        observed.append(f"live_pool={len(live)}")
        if not 30 <= len(live) <= 45:
            bad.append(f"有效白名单 {len(live)} 个，偏离 38 口径")
        leaked = sorted({"B", "CS", "J", "LH", "NI"} & set(live))
        if leaked:
            bad.append(f"封禁/持仓豁免品种混入白名单池：{leaked}")
        # CL-20261119-02：持仓豁免改为动态判定。原硬编码要求 scope 必含
        # B/J/LH/NI 四仓，是防「严格不放行把存量持仓 bar 与止损价停掉」；
        # 但 11-19 已按用户拍板清退这 4 个僵尸仓（CL-20261119-01），且实测
        # fusion_v34_live_enabled=f、execution_position 无其真实持仓。
        # 新语义：scope 必须覆盖「当前所有非白名单非 FLAT 持仓」——
        #   若仍有此类存量仓，一个都不能漏（保护语义不变）；
        #   若已全部清退，则不再强制任何豁免仓存在（本次场景 exempt_required=0）。
        held_rows = c.rows(
            "SELECT symbol FROM fusion_position "
            "WHERE COALESCE(position,'FLAT') <> 'FLAT'")
        held = {r[0] for r in held_rows}
        # 非白名单持仓：品种码（去 888 后缀）不在有效白名单内
        def _v(sym: str) -> str:
            return sym[:-3] if sym.endswith("888") else sym

        codes = {str(r[0]) for r in c.rows(
            "SELECT variety_code FROM l3_ref.tradable_variety "
            "WHERE effective_from <= CURRENT_DATE "
            "AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)")}
        nonwl_held = {s for s in held if _v(s) not in codes}
        scope_syms = {r[0] for r in c.rows(
            "SELECT symbol FROM l3_ref.v_tradable_scope")}
        missing = sorted(nonwl_held - scope_syms)
        observed.append(f"held_nonwl={len(nonwl_held)}/missing={len(missing)}")
        if missing:
            bad.append(
                f"非白名单存量持仓不在 scope（拿不到 bar 与止损价）：{missing}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"生产口径查询失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。回测品种池偏离 38 白名单或持仓豁免被误停，结论不可信（CL-20261108-12）")


def _c_bt_b1_penalty_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-5 / CL-20261108-19：B1 执行惩罚必须真实接线。

    路线图 §3.3 把回测的乐观写成 4 项，本断言覆盖其中 3 项（第 1 项同根收盘
    已由 E1-C 修，见 BT-GAP-FILTER-WIRED）。全部衡量「此刻的行为」：

      · 默认 ``exec_penalty_mode="off"``，且 off 下即使给了 high/low/cur_stop
        也必须与旧基线**逐位一致**（否则每次重跑都在偷偷改历史数字）；
      · 盘中击穿：``cur_stop[i-1]`` 被 bar i 的 low/high 击穿 → **当根**离场，
        并只用 i-1 的止损（用 cur_stop[i] 撞 bar i 是前视）；
      · 一字 K（O==H==L==C **且** 跳空 ≥ limit_move_pct）拒绝开仓但**不拒平仓**；
        低波动 O==H==L==C（无跳空）不得被误判为停板；
      · 资金不足拒开仓；充足则记录该手保证金（margin 字段 > 0）；
      · 缺 high/low/cur_stop 必须 fail loud（否则盘中击穿静默失效）；
      · AST：``_generate_states`` 真的输出 cur_stop、``_simulate_trades_ex``
        真的引用 exec_penalty_mode / _one_price / _margin_per_lot / flat_lock
        —— 专治「字段建了没人读」。

    ⚠ 已知不建模：流动性（回测取数层 ``_BASE_COLS`` 只含 OHLC，无 volume）
    与真实涨跌停板价（库内 high_limit/low_limit 近 30 天 0 行有效值）。
    报告口径不得写成「已建模」。
    """
    label = "B1 执行惩罚真实接线（盘中击穿 / 一字 K / 保证金 / 未收盘 K）"
    try:
        import inspect

        import pandas as pd

        from app.backtest import fusion_backtest as fb
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "融合回测模块不可导入 → B1 断言不可用（CL-20261108-19）")

    bad: list[str] = []
    observed: list[str] = []
    bp = fb.FusionBacktestParams()
    observed.append(f"default={bp.exec_penalty_mode!r}")
    if bp.exec_penalty_mode != "off":
        bad.append(f"默认 exec_penalty_mode={bp.exec_penalty_mode!r}，必须 'off'"
                   "（否则旧基线不可复现）")

    n = 8
    seg = [0, 1, 1, 1, 0, 0, 0, 0]
    nan = float("nan")

    def frame(states, opens=None, highs=None, lows=None, closes=None,
              stops=None, lots=None, with_hl=True):
        c_list = list(closes) if closes is not None else [100.0] * len(states)
        o_list = list(opens) if opens is not None else [100.0] * len(states)
        d = {
            "dt": pd.date_range("2026-01-01", periods=len(states), freq="h"),
            "open": o_list, "close": c_list,
            "state": states,
            "lots": lots if lots is not None else
            [0 if s == 0 else 1 for s in states],
            "atr": [1.0] * len(states),
        }
        if with_hl:
            d["high"] = list(highs) if highs is not None else list(c_list)
            d["low"] = list(lows) if lows is not None else list(c_list)
            d["cur_stop"] = stops if stops is not None else [nan] * len(states)
        return pd.DataFrame(d)

    def run(fr, **kw):
        p = fb.FusionBacktestParams(tick_size=1.0,
                                    max_adverse_gap_atr=0.0, **kw)
        return fb._simulate_trades(fr, p, symbol=None)

    try:
        stops_hit = [nan, 95.0, 95.0, 95.0] + [nan] * (n - 4)
        low_hit = [100.0] * n
        low_hit[2] = 94.0
        # 1) off 模式逐位一致（即便多了 high/low/cur_stop 列）
        a = run(frame(seg, lows=low_hit, stops=stops_hit))
        b = run(frame(seg, with_hl=False))
        ka = [(t["entry_px"], t["exit_px"], t["pnl"], str(t["exit_dt"])) for t in a]
        kb = [(t["entry_px"], t["exit_px"], t["pnl"], str(t["exit_dt"])) for t in b]
        if ka != kb:
            bad.append("off 模式下新增列改变了成交（旧基线不再逐位可复现）")
        else:
            observed.append(f"off_bitwise={len(ka)}")
        # 2) 盘中击穿当根离场，成交价含 1tick
        tr = run(frame(seg, lows=low_hit, stops=stops_hit),
                 exec_penalty_mode="b1")
        if (len(tr) != 1
                or pd.Timestamp(tr[0]["exit_dt"]) != pd.Timestamp("2026-01-01 02:00")
                or abs(tr[0]["exit_px"] - 94.0) > 1e-9):
            bad.append(f"盘中击穿未在当根离场（实得 {len(tr)} 笔 / "
                       f"exit={tr[0]['exit_dt'] if tr else None}）")
        else:
            observed.append("intrabar_exit=bar2@94")
        # 3) 时点纪律：不得用 cur_stop[i]
        stops_lag = [nan, 95.0, 90.0, 90.0] + [nan] * (n - 4)
        low_lag = [100.0] * n
        low_lag[2] = 92.0
        tr = run(frame(seg, lows=low_lag, stops=stops_lag),
                 exec_penalty_mode="b1")
        if not tr or abs(tr[0]["exit_px"] - 94.0) > 1e-9:
            bad.append("盘中击穿用了 cur_stop[i]（前视），应按 cur_stop[i-1]=95")
        else:
            observed.append("stop_lag_ok")
        # 4) 一字 K 拒开仓、但延后一根仍可成交
        o1 = [100.0] * n
        c1 = [100.0] * n
        h1 = [100.5] * n
        l1 = [99.5] * n
        for arr in (o1, c1, h1, l1):
            arr[2] = 104.0
        tr = run(frame(seg, opens=o1, closes=c1, highs=h1, lows=l1),
                 exec_penalty_mode="b1")
        if (len(tr) != 1
                or pd.Timestamp(tr[0]["entry_dt"]) != pd.Timestamp("2026-01-01 03:00")):
            bad.append("一字 K 未拒绝开仓（或未在下一根恢复）")
        else:
            observed.append("one_price_entry_deferred")
        # 5) 低波动 O==H==L==C 不得误判成停板
        tr = run(frame(seg), exec_penalty_mode="b1")
        if len(tr) != 1:
            bad.append("低波动 O==H==L==C 被误判成停板 → 该品种几乎无法开仓")
        else:
            observed.append("low_vol_not_limit")
        # 6) 一字不阻止平仓
        o2 = [100.0] * n
        c2 = [100.0] * n
        h2 = [100.5] * n
        l2 = [99.5] * n
        for arr in (o2, c2, h2, l2):
            arr[5] = 104.0
        tr = run(frame(seg, opens=o2, closes=c2, highs=h2, lows=l2),
                 exec_penalty_mode="b1")
        if not tr or abs(tr[0]["exit_px"] - 103.0) > 1e-9:
            bad.append("一字 K 误阻止平仓（会让持仓无限期推迟出场）")
        else:
            observed.append("exit_not_blocked")
        # 7) 保证金约束
        if run(frame(seg), exec_penalty_mode="b1", margin_rate=0.1,
               initial_capital=5.0):
            bad.append("资金不足时仍开仓（保证金约束未接线）")
        else:
            observed.append("margin_cap_blocks")
        tr = run(frame(seg), exec_penalty_mode="b1", margin_rate=0.1,
                 initial_capital=1000.0)
        if not tr or abs(float(tr[0].get("margin") or 0.0)
                         - 101.0 * 0.1 * 1.03) > 1e-6:
            bad.append("开仓未记录该手保证金（margin 字段缺失或口径错）")
        else:
            observed.append("margin_per_lot_ok")
        # 8) 缺列 fail loud
        try:
            run(frame(seg, with_hl=False), exec_penalty_mode="b1")
            bad.append("b1 缺 high/low/cur_stop 未拒绝（盘中击穿会静默失效）")
        except ValueError:
            observed.append("missing_cols=rejected")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"行为级对拍异常 {type(exc).__name__}: {exc}")

    # 9) AST / 源码引用：字段建了必须有人读
    try:
        src_gen = inspect.getsource(fb._generate_states)
        if "cur_stop" not in src_gen:
            bad.append("_generate_states 未输出 cur_stop（盘中击穿无数据可用）")
        src_sim = inspect.getsource(fb._simulate_trades_ex)
        for token in ("exec_penalty_mode", "_one_price", "_margin_per_lot",
                      "flat_lock"):
            if token not in src_sim:
                bad.append(f"_simulate_trades_ex 未引用 {token}（疑似死代码）")
        if "cur_stop" not in src_sim:
            bad.append("_simulate_trades_ex 未读取 cur_stop")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码引用检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。B1 执行惩罚未真实落地，G4 净利判据不可信（CL-20261108-19）")


def _c_bt_walkforward_same_source(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-3 E2 / CL-20261108-13：walk-forward 的日期范围必须来自唯一 K 线真源。

    行为级，不看历史流水、不靠时间衰减：
      · 调 _data_range(RB888/PF888/FG888, 'bar_60m')，必须与直接查
        l1_mkt.bar_60m 的 min/max bucket 日期**逐位相等**（同源对拍）；
      · 结果必须非空 —— 旧实现恒返回 (None,None)，令 run_walk_forward
        默认调用静默「无数据」，这正是本次修掉的失效；
      · 废弃维度 src='akshare' 必须被 normalize_src 拒绝（防绕过口径）；
      · AST 检查 walkforward 不再 import HourlyBar、确实引用 fusion_kline
        （防 docstring/注释里的字面量造成假阳性）。
    """
    label = "walk-forward 日期范围取自唯一 K 线真源（E2 残留已消除）"
    try:
        import ast
        from app.backtest.walkforward import _data_range
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "walkforward 不可导入 → E2 同源断言不可用（CL-20261108-13）")

    syms = ["RB888", "PF888", "FG888"]
    bad: list[str] = []
    observed: list[str] = []
    try:
        got = _data_range(c.session, syms, "bar_60m")
        ref = c.rows(
            "SELECT min(bucket), max(bucket) FROM l1_mkt.bar_60m "
            "WHERE symbol IN ('RB888','PF888','FG888')"
        )[0]
        expected = (ref[0].date(), ref[1].date())
        observed.append(f"range={got[0]}~{got[1]}")
        if not got or got[0] is None:
            bad.append("_data_range 返回空 → run_walk_forward 默认调用仍静默无数据")
        elif tuple(got) != expected:
            bad.append(f"_data_range={got} != 真源 {expected}（又出现第二条读取路径）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"同源对拍异常：{type(exc).__name__}: {exc}")

    try:
        _data_range(c.session, syms, "akshare")
        bad.append("废弃维度 src=akshare 未被拒绝（normalize_src 被绕过）")
    except ValueError:
        observed.append("akshare=rejected")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"废弃维度校验抛了非 ValueError：{type(exc).__name__}: {exc}")

    try:
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "walkforward.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imports = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        legacy = any((n.module or "") == "app.models"
                     and any(a.name == "HourlyBar" for a in n.names)
                     for n in imports)
        wired = any("fusion_kline" in (n.module or "") for n in imports)
        observed.append(f"legacy_import={legacy} fusion_kline_wired={wired}")
        if legacy:
            bad.append("walkforward 仍 import HourlyBar（残留未清）")
        if not wired:
            bad.append("walkforward 未引用 fusion_kline（同源函数被绕过）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"源码 AST 检查失败：{type(exc).__name__}: {exc}")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。walk-forward 会静默返回无数据或读到废弃链（CL-20261108-13）")


def _c_bt_exec_fork_declared(c: Ctx) -> tuple[bool, str, str, str]:
    """P2-3 E1-A/E1-B / CL-20261108-14：执行分叉声明必须与当前行为一致。

    衡量的都是「此刻的行为」，防声明表沦为过期文档：
      · 声明表 6 条齐全、状态合法、每条有证据 / 处置 / 关联键（防空声明）；
      · 6 个默认值任一被改动都会让实测证据失效，必须逐项核实；
      · 直接对契约层纯函数 fill_price 做多空逐位对拍（close / next_open /
        末尾边界），并与 _simulate_trades 的合成 K 结果比对；
      · AST 确认 _simulate_trades 确实 import 并委托契约层（防「抽了没人用」）；
      · 白名单条目 is_allowed=True，延后条目归因到 CL-20261108-08。
    """
    label = "执行分叉声明契约与当前行为一致（E1-A/E1-B）"
    try:
        import ast
        import pandas as pd
        from app.backtest import fusion_backtest as fb
        from app.contracts import execution as ec
        from app.core.config import get_settings
    except Exception as exc:                              # noqa: BLE001
        return False, label, f"import 失败 {type(exc).__name__}: {exc}", (
            "契约层或回测模块不可导入 → 分叉声明断言不可用（CL-20261108-14）")

    bad: list[str] = []
    observed: list[str] = []

    # ① 声明表自身完整性
    ok, problems = ec.validate_fork_declaration()
    observed.append(f"declaration_ok={ok} forks={len(ec.EXECUTION_FORKS)}")
    bad.extend(problems)

    # ② 默认值：任一变化都会让声明表里的实测证据失效
    bp = fb.FusionBacktestParams()
    try:
        cfg = get_settings().fusion
    except Exception as exc:                              # noqa: BLE001
        cfg = None
        bad.append(f"FusionConfig 不可读：{type(exc).__name__}: {exc}")
    checks = (
        # E1-C / CL-20261108-15：默认成交口径已切 next_open + 0.5 ATR 过滤，
        # 任一漂移都会让 E1 的 6 条分叉实测证据失效。
        ("fill_mode", getattr(bp, "fill_mode", None), "next_open"),
        ("max_adverse_gap_atr", getattr(bp, "max_adverse_gap_atr", None), 0.5),
        ("max_hold_bars", getattr(bp, "max_hold_bars", None), 0),
        ("lookback_bars", getattr(bp, "lookback_bars", None), 0),
        ("max_bars", getattr(bp, "max_bars", None), 800),
        ("max_hold_days", getattr(cfg, "max_hold_days", None) if cfg else None, 365),
        ("entry_gate_profile",
         getattr(cfg, "entry_gate_profile", None) if cfg else None, "off"),
    )
    for name, got, want in checks:
        observed.append(f"{name}={got!r}")
        if got != want:
            bad.append(f"{name}={got!r} != 声明基线 {want!r} → 分叉证据需重新量化")

    # ③ 纯函数行为级对拍（合成 8 根 K，与 BT-FILL-MODE-WIRED 同网格）
    n = 8
    opens = [100.0 + 10.0 * i for i in range(n)]
    closes = [103.0 + 10.0 * i for i in range(n)]
    cases = (
        ("close", 0.0, 1.0, True, 1, (113.0, 1)),
        ("close", 0.0, 1.0, False, 4, (143.0, 4)),
        ("next_open", 2.0, 1.0, True, 1, (122.0, 2)),
        ("next_open", 2.0, 1.0, False, 4, (148.0, 5)),
        ("next_open", 2.0, -1.0, True, 1, (118.0, 2)),
        ("next_open", 2.0, -1.0, False, 4, (152.0, 5)),
        ("next_open", 2.0, 1.0, False, n - 1, (171.0, n - 1)),  # 末尾无 i+1
    )
    try:
        for mode, tick, dirn, is_open, i, want in cases:
            got = ec.fill_price(i, dirn, is_open, closes, opens, n, mode, tick)
            if abs(got[0] - want[0]) > 1e-9 or got[1] != want[1]:
                bad.append(f"fill_price({mode},dirn={dirn},open={is_open},i={i})"
                           f"={got} != {want}")
        observed.append(f"pure_fn_cases={len(cases)}")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"纯函数对拍异常：{type(exc).__name__}: {exc}")

    # ④ 接线：_simulate_trades 的合成 K 结果必须与纯函数一致，且源码确实委托
    try:
        dts = pd.date_range("2026-01-01", periods=n, freq="h")

        def frame(side: int):
            return pd.DataFrame({
                "dt": dts, "open": opens, "close": closes,
                "state": [0, side, side, side, 0, 0, 0, 0],
                "lots": [0, 1, 1, 1, 0, 0, 0, 0],
                "atr": [1.0] * n,
            })

        tr = fb._simulate_trades(
            frame(1),
            fb.FusionBacktestParams(fill_mode="next_open", tick_size=2.0,
                                    max_adverse_gap_atr=0.0),
            symbol=None)
        if len(tr) != 1:
            bad.append(f"接线对拍期望 1 笔，实得 {len(tr)}")
        else:
            t = tr[0]
            if (abs(t["entry_px"] - 122.0) > 1e-9
                    or abs(t["exit_px"] - 148.0) > 1e-9):
                bad.append(f"_simulate_trades 成交价 {t['entry_px']}/{t['exit_px']} "
                           f"!= 契约纯函数 122/148")
            else:
                observed.append("wired=122/148")
        src = (Path(__file__).resolve().parents[2] / "app" / "backtest"
               / "fusion_backtest.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = any(
            isinstance(nd, ast.ImportFrom)
            and (nd.module or "") == "app.contracts.execution"
            for nd in ast.walk(tree))
        called = any(
            isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
            and nd.func.id == "_contract_fill_price"
            for nd in ast.walk(tree))
        observed.append(f"import_contract={imported} delegate={called}")
        if not imported:
            bad.append("fusion_backtest 未从契约层 import（纯函数被绕过）")
        if not called:
            bad.append("_fill_price 未委托契约层纯函数（抽了但没人用）")
    except Exception as exc:                              # noqa: BLE001
        bad.append(f"接线检查异常：{type(exc).__name__}: {exc}")

    # ⑤ 白名单 / 延后条目归因
    for key in ("max_hold", "window", "entry_gates", "ops_risk"):
        if not ec.ExecutionContract.is_allowed(key):
            bad.append(f"白名单条目 {key} 缺理由或状态不对")
    unres = [f.key for f in ec.ExecutionContract.unresolved()]
    observed.append(f"unresolved={unres}")
    if unres != ["stop_loss"]:
        bad.append(f"延后条目应为 [stop_loss]，实得 {unres}（B1 归因丢失）")

    return not bad, label, " ".join(observed), (
        "" if not bad else "；".join(bad)
        + "。执行分叉声明已与当前行为脱节，E1 结论不可信（CL-20261108-14）")


def _c_review_duplicates_controlled(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261205-09：5m 落单、EVX 状态机与研究指标各自单一真源。"""
    sched = _5m_src("app", "scheduler.py")
    engine = _5m_src("app", "strategies", "five_min", "engine.py")
    metrics = _5m_src("app", "research", "trade_metrics.py")
    ab = _5m_src("app", "research", "ab_framework.py")
    fusion = _5m_src("app", "backtest", "fusion_backtest.py")
    v5x = _5m_src("app", "backtest", "v5x_backtest.py")
    checks = {
        "shared_order_helper": "def _submit_five_min_sim_order(" in sched,
        "single_submit_endpoint": __import__("app.jobs.source_tree", fromlist=["get_function_source"]).get_function_source(Path(__file__).resolve().parents[2], "_submit_five_min_sim_order").count("submit_sim_order(req)") == 1,
        "white_uses_helper": '_submit_five_min_sim_order(\n                it, pool_id="5m-sim"' in __import__("app.jobs.source_tree", fromlist=["get_function_source"]).get_function_source(Path(__file__).resolve().parents[2], "_five_min_scan_job"),
        "s2_uses_helper": '_submit_five_min_sim_order(\n                it, pool_id="5m-s2-sim"' in __import__("app.jobs.source_tree", fromlist=["get_function_source"]).get_function_source(Path(__file__).resolve().parents[2], "_five_min_s2_scan_job"),
        "evx_single_state_machine": "update_evx_stop(evx_plan" in engine
                                     and "decide_evx(" in engine
                                     and "bars_held=k - fill_i)" in engine
                                     and "fav = (px - fill_px)" not in engine,
        "metrics_module": all(f"def {name}" in metrics for name in
                              ("profit_factor", "win_rate", "max_drawdown", "max_drawdown_pct")),
        "ab_uses_metrics": "from app.research.trade_metrics import" in ab,
        "fusion_uses_metrics": "from app.research.trade_metrics import" in fusion,
        "v5x_uses_metrics": "from app.research.trade_metrics import" in v5x,
    }
    bad = [k for k, v in checks.items() if not v]
    return not bad, "5m落单/EVX状态机/研究指标单一真源", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("缺失/漂移：" + ",".join(bad) if bad else "")


def _c_s2_manual_backtest_repro(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261206-14：人工组合回测必须在发布分支可复现且成交价口径可切换。

    曾经只有研究分支 b2ce65a 有这三个文件，已部署分支无法重跑小样本验证的依据；
    且回测 next_open 与实盘 signal_close 代理口径未声明就混用。二者都固化为断言。
    """
    repo = _FIVE_MIN_ROOT
    m = repo / "app" / "research" / "s2_manual_portfolio.py"
    cli = repo / "scripts" / "ops" / "ab_s2_manual.py"
    t = repo / "tests" / "test_s2_manual_portfolio.py"
    checks = {
        "module_present": m.exists(),
        "cli_present": cli.exists(),
        "test_present": t.exists(),
    }
    if all(checks.values()):
        src = m.read_text(encoding="utf-8", errors="ignore")
        cs = cli.read_text(encoding="utf-8", errors="ignore")
        checks.update({
            "dual_mode": 'entry_price_mode: str = "next_open"' in src
                         and '"signal_close"' in src and '"next_open"' in src,
            "default_conservative": 'entry_price_mode: str = "next_open"' in src
                                    and 'item.open[fill_idx]' in src
                                    and 'item.close[i] if entry_price_mode == "signal_close"' in src,
            "mode_validated": "entry_price_mode 仅 next_open/signal_close" in src,
            "cli_switch": '"--entry-price-mode"' in cs and "choices=(\"next_open\", \"signal_close\")" in cs,
            "disclosure": "两种口径不可混用" in cs and "真实对账以用户上传成交记录为准" in cs,
        })
    bad = [k for k, v in checks.items() if not v]
    return (not bad, "s2 manual backtest reproducible with declared fill-price mode",
            "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()),
            "缺失/漂移：" + ",".join(bad) if bad else "")


def _c_ml_weight_db_no_override_zero(c: Ctx) -> tuple[bool, str, str, str]:
    """DB 月更不得把 config 明示 <=0 的模型提权（实证 xgb_pool 曾被写成 0.2333）。

    两层断言：
      1) 源码：engine/backtest 走 ``merge_model_weights``（config 否决），月更跳过 veto 模型；
      2) 状态：``public.model_weights`` 不得存在 veto 模型的行（历史脏值）。
    """
    svc = _weights_src("app", "engine", "service.py")
    bte = _weights_src("app", "backtest", "engine.py")
    wts = _weights_src("app", "backtest", "weights.py")
    if not svc or not wts:
        return False, "DB 权重不得提权 config 否决模型", "源码缺失", "service.py 或 weights.py 不存在"

    checks = {
        "merge_fn": "def merge_model_weights(" in svc,
        "svc_uses_merge": "weights = merge_model_weights(weights, db_w)" in svc,
        "bt_uses_merge": "merge_model_weights(weights, db_w)" in bte,
        "veto_fn": "def vetoed_models(" in wts,
        "monthly_skips": "if model in vetoed:" in wts,
        "monthly_purges": "delete(ModelWeight).where(ModelWeight.model.in_" in wts,
    }
    bad = [k for k, v in checks.items() if not v]

    vetoed = sorted(_vetoed_weight_models())
    state = "config 不可读（跳过状态断言）"
    try:
        rows = c.rows(
            "SELECT model, weight FROM public.model_weights WHERE model = ANY(:ms)",
            ms=vetoed,
        )
        if vetoed:
            dirty = [f"{m}={w}" for m, w in rows]
            state = f"veto={vetoed} 表内行={len(rows)}"
            if dirty:
                bad.append("db_rows:" + ",".join(dirty))
        else:
            state = "无 veto 模型"
    except Exception as e:  # noqa: BLE001
        state = f"状态查询失败({type(e).__name__})"

    ok = not bad
    return ok, "DB 权重不得提权 config 否决模型（xgb_pool 保持 0）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()) + " | " + state, \
        ("" if ok else "违规：" + ";".join(bad))


def _c_ml_zero_weight_inert(c: Ctx) -> tuple[bool, str, str, str]:
    """权重 <=0 的模型不得参与任何融合（幅度/波动中位数、participated_models）。

    实证：``active`` 曾只按 ``signaled`` 过滤，权重 0 仅在方向投票里乘 0，
    但 still 以中位数污染 ``ret_point/ret_low/ret_high``（pooled 分类器恒返回 0.0）。
    """
    svc = _weights_src("app", "engine", "service.py")
    if not svc:
        return False, "零权重模型不参与融合", "service.py 缺失", "无法判定"
    checks = {
        "voting_set": "voting = [o for o in active if float(weights.get(o.name, 1.0)) > 0.0]" in svc,
        "median_uses_voting": "points = sorted(o.ret_point for o in voting)" in svc,
        "vol_uses_voting": "vols = [o for o in voting if o.vol_forecast is not None]" in svc,
        "participated_voting": '"participated_models": [o.name for o in voting]' in svc,
        "empty_raises": "无正权重模型可融合" in svc,
        "diag_field": "zero_weight_signaled" in svc,
    }
    bad = [k for k, v in checks.items() if not v]
    ok = not bad
    return ok, "零权重模型不参与融合（幅度/波动/参与名单一致）", \
        "/".join(f"{k}={'Y' if v else 'N'}" for k, v in checks.items()), \
        ("" if ok else "缺失：" + ",".join(bad))


def _c_ml_gate_monitor_params(c: Ctx) -> tuple[bool, str, str, str]:
    """门控漂移监控参数与接线（只告警、不干预交易；CL-20261129-08）。"""
    src = _weights_src("app", "ops", "alerting.py")
    if not src:
        return False, "门控漂移监控已接线且参数合规", "alerting.py 缺失", "无法判定"
    try:
        from app.ops import alerting  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        return False, "门控漂移监控已接线且参数合规", "导入失败", f"{type(e).__name__}: {e}"

    want = {
        "GATE_DRIFT_MODEL": "xgb_pool",
        "GATE_DRIFT_MIN_ACC": 0.50,
        "GATE_DRIFT_MIN_SAMPLES": 200,
        "GATE_DRIFT_MAX_RUNS": 4,
        "GATE_DRIFT_STALE_DAYS": 21,
    }
    got = {}
    bad = []
    for k, v in want.items():
        val = getattr(alerting, k, None)
        got[k] = val
        if val != v:
            bad.append(f"{k}={val}!={v}")
    wired = "_check_gate_model_drift(session, cfg)" in src
    if not wired:
        bad.append("未注册进 check_all")
    ok = not bad
    return ok, "门控漂移监控已接线且参数合规", \
        " ".join(f"{k}={v}" for k, v in got.items()) + f" wired={wired}", \
        ("" if ok else "异常：" + ";".join(bad))


def _c_ml_shadow_logged(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-10：零权重模型的每日预测必须真的落到 ops.model_shadow_pred。

    为什么值得一条 block 守卫：``xgb_pool`` 权重为 0、被排除出 ``voting``，
    它的 p_up 只在内存里出现过一次。若哪天有人"顺手"把 ``_log_shadow_predictions``
    的调用删掉（或忘了传 ``data_as_of``），日频监控会**静默退回周更源**——
    告警仍然能报，但滞后一周，而且没人知道源换了。这正是本项目头号缺陷类型：
    代码看起来在，实际没接线。

    冷启动豁免：表刚建、还没有成交日样本时只观察不阻断（predict 是否在跑由
    ``OPS-TASK-STATUS-SOURCE`` / 心跳守卫负责，不在这里重复判定）。
    但表非空却停更超过 ``GATE_DRIFT_STALE_DAYS`` → 说明接线后断了，必须报。
    """
    label = "零权重模型每日预测已落 ops.model_shadow_pred（日频真 OOS 源）"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]

    # ★ 报告列宽只有 26 字符（主表 r.observed[:26]），关键数字必须排在前面，
    #   否则"样本=57"会被切成"样本=5"，运维读起来像只覆盖了 5 个品种。
    try:
        if not c.scalar("SELECT to_regclass('ops.model_shadow_pred')::text"):
            bad.append("缺 ops.model_shadow_pred（migration 093 未执行）")
            return False, label, "表缺失", "；".join(bad)
        n, latest = c.rows(
            "SELECT count(*)::int, max(as_of_date) FROM ops.model_shadow_pred"
        )[0]
        if int(n or 0) == 0:
            obs.append("样本=0(冷启动)")
        else:
            age = c.scalar(
                "SELECT (current_date - max(as_of_date))::int "
                "FROM ops.model_shadow_pred")
            obs.append(f"样本={int(n)} 最新={latest} 滞{age}d")
            if age is not None and int(age) > 21:
                bad.append(f"影子预测已停更 {age} 天（接线后中断，日频源失效）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"影子表数据检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    try:
        svc = (root / "app" / "engine" / "service.py").read_text(
            encoding="utf-8", errors="ignore")
        if "ops.model_shadow_pred" not in svc:
            bad.append("service.py 未写入 ops.model_shadow_pred（影子源不存在）")
        elif "_log_shadow_predictions" not in svc:
            bad.append("缺 _log_shadow_predictions 函数体")
        elif "data_as_of" not in svc:
            bad.append("未传 data_as_of（会按墙钟日结算，周末/盘后错位）")
        else:
            obs.append("_ensemble 接线")
        if "p_up" not in svc:
            bad.append("影子写入未用原始 p_up（反推会丢精度）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"service.py 检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_ml_gate_drift_daily_source(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261129-10：门控漂移告警必须真读日频源，且保留周更兜底。

    只锁"接线的形状"：日频判定函数存在、周更判定函数存在、调度器真的先日频再
    周更。判据阈值本身由 ``ML-XGB-GATE-MONITOR-PARAMS``（info）覆盖，避免两处
    重复维护同一组常量。
    """
    label = "门控漂移告警真读日频影子源且保留周更兜底"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    try:
        al = (root / "app" / "ops" / "alerting.py").read_text(
            encoding="utf-8", errors="ignore")
        if "ops.model_shadow_pred" not in al:
            bad.append("alerting 未读 ops.model_shadow_pred（仍是纯周更口径）")
        else:
            obs.append("日频源已接线")
        for fn in ("_gate_drift_daily_series", "_judge_gate_drift_daily",
                   "_judge_gate_drift_weekly", "_check_gate_model_drift"):
            if f"def {fn}(" not in al:
                bad.append(f"缺 {fn}")
        if "_judge_gate_drift_daily(model, daily)" not in al:
            bad.append("调度器未调用日频判定")
        if "_judge_gate_drift_weekly(session, cfg)" not in al:
            bad.append("周更兜底未接线（冷启动期会无判定）")
        if "源=日频影子OOS" not in al or "源=周更回测" not in al:
            bad.append("告警文案未标注数据源（两口径会被混读）")
    except Exception as exc:                                    # noqa: BLE001
        bad.append(f"alerting.py 检查失败 {type(exc).__name__}: {str(exc)[:100]}")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_res_ab_gates_enforced(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261130-01：A/B 四关框架真接线，且研究保持手工触发。

    为什么用 AST 而不是 grep 字符串：注释里写 ``evaluate(...)`` 也能骗过文本
    匹配。这里要求适配器**真的 import + 真的调用**框架函数，并要求文档列出
    四关与复核命令；同时禁止把 A/B 脚本注册进调度器（研究脚本挂 cron 会
    静默变成「生产口径」，CL-20261129-12 的 spool 事故就是这么来的）。
    """
    label = "A/B 研究四关框架已接线且保持手工触发"
    bad: list[str] = []
    obs: list[str] = []
    root = Path(__file__).resolve().parents[2]
    fw = root / "app" / "research" / "ab_framework.py"
    required = ("full_pool", "concentration", "parameter_sensitivity", "yearly")
    if not fw.exists():
        bad.append("缺 app/research/ab_framework.py")
    else:
        src = fw.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(src)
            funcs = {n.name for n in ast.walk(tree)
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for fn in ("evaluate", "verify_bundle", "write_bundle", "summarize_trades"):
                if fn not in funcs:
                    bad.append(f"框架缺函数 {fn}")
            assigns = {t.id for n in ast.walk(tree)
                       if isinstance(n, ast.Assign)
                       for t in n.targets if isinstance(t, ast.Name)}
            assigns |= {n.target.id for n in ast.walk(tree)
                        if isinstance(n, ast.AnnAssign)
                        and isinstance(n.target, ast.Name)}
            if "REQUIRED_GATES" not in assigns:
                bad.append("REQUIRED_GATES 未定义（四关可被悄悄少做一关）")
        except SyntaxError as exc:
            bad.append(f"框架语法错误 {exc}")
        missing = [k for k in required if f'"{k}"' not in src]
        if missing:
            bad.append(f"框架缺关卡 token {missing}")
        obs.append(f"四关{len(required)}/4·token在位")

    adapter = root / "scripts" / "ops" / "ab_v5x_stop_struct.py"
    if not adapter.exists():
        bad.append("缺 V5X A/B 适配器脚本")
    else:
        try:
            tree = ast.parse(adapter.read_text(encoding="utf-8", errors="ignore"))
            imports = {a.name for n in ast.walk(tree)
                       if isinstance(n, ast.ImportFrom)
                       and n.module == "app.research.ab_framework"
                       for a in n.names}
            calls = {n.func.id for n in ast.walk(tree)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            for name in ("evaluate", "write_bundle", "VariantRun"):
                if name not in imports:
                    bad.append(f"适配器未 import {name}（只是嘴上说复用）")
            for name in ("evaluate", "write_bundle"):
                if name not in calls:
                    bad.append(f"适配器未调用 {name}")
            obs.append("V5X适配器已接线")
        except SyntaxError as exc:
            bad.append(f"适配器语法错误 {exc}")

    # 协议放 app/research 而不是 docs/：容器只 bind mount app/scripts/tests，
    # 文档放 docs/ 时守卫在容器内看不到（本轮真实踩过）。
    doc = root / "app" / "research" / "AB_PROTOCOL.md"
    if not doc.exists():
        bad.append("缺 app/research/AB_PROTOCOL.md（研究纪律没有落文档）")
    else:
        txt = doc.read_text(encoding="utf-8", errors="ignore")
        miss = [k for k in required if k not in txt]
        if miss:
            bad.append(f"研究协议缺关卡说明 {miss}")
        if "app.research.ab_framework verify" not in txt:
            bad.append("研究协议缺 verify 复核命令")

    from app.jobs.source_tree import ast as _st_ast, iter_job_declarations
    if any("ab_v5x" in _st_ast.dump(c) for c in iter_job_declarations(root)):
        bad.append("A/B 脚本被注册进调度器：研究必须手工触发")

    return (not bad), label, " ".join(obs), ("" if not bad else "；".join(bad))


def _c_s2_manual_tunnel_single(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261214-14：S2 回执只允许一个固定域名入口，遗留 quick tunnel 不得复活。

    实测（2026-12-14）：旧容器 qhyc-manual-tunnel（12-06 创建，unless-stopped）
    仍在公网服务 https://much-paradise-syntax-garbage.trycloudflare.com，
    / 与 /health 均 200（受保护接口 403）。固定域名 qh6688.ccwu.cc 本身正常。
    固定域名之外多一个未纳入守卫的公网入口，重启会自动复活 → 攻击面 + 排障混淆。

    三条判据：① setting.public_base_url 是固定域名且不含 trycloudflare；
    ② 仓库代码不得把 trycloudflare 当默认/兜底地址；③ 外部探测旧 quick URL
    必须不可达或非 200（可达 200 即视为遗留入口复活，block）。
    """
    bad: list[str] = []
    base = None
    try:
        base = c.scalar("SELECT public_base_url FROM manual_trading.setting LIMIT 1")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"读取 public_base_url 失败 {type(exc).__name__}")
    base = (base or "").strip()
    if not base.startswith("https://"):
        bad.append(f"public_base_url 非 https 固定域名：{base!r}")
    if "trycloudflare.com" in base:
        bad.append("public_base_url 指向临时 quick tunnel（重启即失效）")
    try:
        import subprocess as _sp

        src = _sp.run(
            ["grep", "-rlE",
             r"https?://[A-Za-z0-9._-]*trycloudflare\.com",
             "/app/app", "/app/scripts",
             "--exclude-dir=__pycache__", "--exclude-dir=.git"],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip().splitlines()
        # 允许出现在本守卫自身（负向探测串）；注释里提到 trycloudflare 不算违规，
        # 只有真实 URL 字面量才算「还在用临时隧道」。
        # 守卫包内负向探测串（含 trycloudflare 字面量）不是生产引用；
        # 拆分后守卫位于 scripts/ops/guards/，须一并排除避免自匹配。
        offenders = [p for p in src
                     if "guard_invariants.py" not in p and "/scripts/ops/guards/" not in p]
        if offenders:
            bad.append("仓库仍引用 trycloudflare：" + ", ".join(offenders[:4]))
    except Exception as exc:  # noqa: BLE001
        bad.append(f"静态 trycloudflare 扫描失败 {type(exc).__name__}")

    probe = "https://much-paradise-syntax-garbage.trycloudflare.com/health"
    code = None
    try:
        import urllib.request

        req = urllib.request.Request(
            probe, headers={"User-Agent": "Mozilla/5.0 (compatible; qhyc-guard)"})
        with urllib.request.urlopen(req, timeout=6) as resp:  # noqa: S310
            code = int(getattr(resp, "status", 200))
    except Exception as exc:  # noqa: BLE001 —— 不可达即预期（已下线）
        code = type(exc).__name__
    if code == 200:
        bad.append(f"遗留 quick tunnel 仍可达 200（{probe}）——公网入口复活")
    return (not bad), "S2回执仅固定域名入口且遗留quick tunnel不可达", (
        f"base={base[:48]} legacy_probe={code}"), (
        "" if not bad else "；".join(bad))


def _c_s2_dual_track_recon_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-01：S2 三口径对账旁路表/脚本/作业/披露真实接线。

    防「表建了没人读」「口径声明了却没对账」：以**已到 T+1 对账窗口**且已收盘
    有真实订单的 plan 为分母断言旁路覆盖率 100%，并静态钉死脚本不反写 public 交易表。

    CL-20261229-08（分母窗口修正，非放宽覆盖要求）：
    对账作业 ``cron_s2_dual_track_recon`` 为 T+1 语义（crontab 每日 09:40 增量处理
    近 2 天已收盘且未对账计划）。原守卫把「所有 CLOSED 计划」计入分母，导致 09:40
    之后新平仓的单子在次日 09:40 前必然假红（实证 plan id=104 于 2026-12-29 10:56
    平仓即触发 15/16）。现分母要求「该计划平仓满 1 分钟后，已有过一次成功的对账任务
    启动」（对账 SQL 快照必然能读到该已提交 CLOSED 行）：
      * 到期的计划一旦漏对账仍 100% FAIL；
      * ``undisclosed``（口径未披露）对旁路表**所有已入表行**断言（加 ``r.plan_id IS NOT NULL``），
        不受未到期分母缩小影响；同时修复原写法在 LEFT JOIN 下把「未覆盖计划」的 NULL 值误判为
        「未披露」（``NULL IS NOT TRUE`` 恒真）的串扰缺陷：未覆盖归覆盖断言管、入表未披露归披露断言管；
      * 反停摆保护：近 3 天无任何成功 ``cron_s2_dual_track_recon`` 运行记录时直接
        FAIL，杜绝「任务停摆 → 到期分母为 0 → 永远 PASS」的假绿。
    """
    label = "S2 双轨口径对账接线与口径披露（CL-20261226-01）"
    root = Path(__file__).resolve().parents[2]
    src = (root / "scripts/ops/s2_dual_track_recon.py").read_text(encoding="utf-8")
    bad: list[str] = []
    for token in ("live_fill", "signal_close", "next_open", "caliber_disclosed", "ops.s2_dual_track_recon"):
        if token not in src:
            bad.append(f"对账脚本缺少 {token}")
    for forbidden in ("INSERT INTO public.", "UPDATE public.", "DELETE FROM public."):
        if forbidden in src:
            bad.append(f"对账脚本越权写交易表：{forbidden}")
    cols = {r[0] for r in c.rows(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='ops' AND table_name='s2_dual_track_recon'")}
    need = {"live_pnl", "signal_close_pnl", "next_open_pnl", "caliber_disclosed",
            "is_baseline", "max_dev_r", "recon_status"}
    miss = sorted(need - cols)
    if miss:
        bad.append("旁路表缺列 " + ",".join(miss))
    job = c.scalar("SELECT enabled FROM ops.scheduled_task WHERE task_id='cron_s2_dual_track_recon'")
    if not job:
        bad.append("T+1 对账作业 cron_s2_dual_track_recon 未注册")
    recent_ok = c.scalar(
        "SELECT count(*) FROM ops.scheduled_task_run "
        "WHERE task_id='cron_s2_dual_track_recon' AND status='success' "
        "AND started_at >= now() - interval '3 days'") or 0
    if int(recent_ok) == 0:
        bad.append("T+1 对账作业近3天无成功运行（反停摆/防空分母假绿）")
    due_cond = (
        "p.open_order_id IS NOT NULL AND p.close_order_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM ops.scheduled_task_run t "
        "WHERE t.task_id = 'cron_s2_dual_track_recon' AND t.status = 'success' "
        "AND t.started_at >= p.closed_at + interval '1 minute')"
    )
    row = c.rows(f"""
        SELECT count(*) FILTER (WHERE {due_cond}),
               count(*) FILTER (WHERE {due_cond}
                                  AND r.plan_id IS NOT NULL),
               count(*) FILTER (WHERE r.plan_id IS NOT NULL AND r.caliber_disclosed IS NOT TRUE)
        FROM public.five_min_exit_plan p
        LEFT JOIN ops.s2_dual_track_recon r ON r.plan_id = p.id
        WHERE p.status = 'CLOSED'
    """)
    denom, covered, undisclosed = (row[0] if row else (0, 0, 0))
    if denom and covered < denom:
        bad.append(f"已到对账窗口计划对账覆盖 {covered}/{denom}")
    if undisclosed:
        bad.append(f"口径未披露 {undisclosed} 行")
    return (not bad), label, f"covered={covered}/{denom} undisclosed={undisclosed} job={bool(job)}", (
        "" if not bad else "；".join(bad))


def _c_s2_dual_attribution_wired(c: Ctx) -> tuple[bool, str, str, str]:
    """CL-20261226-07：双轨归因 T+1 全覆盖与 MISSING_FILL 语义拆分。

    宽松断言：钉「归因模块/作业真实引用 + 不反写交易主表 + 每条对账记录都有归因」，
    不约束归因码取值集合，允许合法的动态归因扩展。
    """
    label = "S2 双轨归因全覆盖与语义拆分（CL-20261226-07）"
    root = Path(__file__).resolve().parents[2]
    mod = root / "app/ops/s2_dual_attribution.py"
    src = (root / "scripts/ops/s2_dual_track_recon.py").read_text(encoding="utf-8")
    bad: list[str] = []
    if not mod.exists():
        bad.append("缺少 app/ops/s2_dual_attribution.py")
    else:
        mtxt = mod.read_text(encoding="utf-8")
        for forbidden in ("INSERT INTO public.", "UPDATE public.", "DELETE FROM public."):
            if forbidden in mtxt:
                bad.append(f"归因模块越权写交易表：{forbidden}")
    for token in ("from app.ops.s2_dual_attribution import attribute_plans",
                  "attribute_plans(session"):
        if token not in src:
            bad.append(f"对账作业未真实引用 {token}")
    cols = {r[0] for r in c.rows(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='ops' AND table_name='s2_dual_attribution'")}
    miss = sorted({"missing_reason", "attribution_code", "evidence"} - cols)
    if miss:
        bad.append("ops.s2_dual_attribution 缺列 " + ",".join(miss))
    row = c.rows("""
        SELECT count(*),
               count(*) FILTER (WHERE a.plan_id IS NULL),
               count(*) FILTER (WHERE r.recon_status='MISSING_FILL'
                                  AND r.missing_reason IS NOT NULL)
        FROM ops.s2_dual_track_recon r
        LEFT JOIN ops.s2_dual_attribution a ON a.plan_id = r.plan_id
    """)
    total, unattr, split = (row[0] if row else (0, 0, 0))
    if unattr:
        bad.append(f"未归因对账记录 {unattr}/{total}")
    if total and split == 0 and c.scalar(
        "SELECT count(*) FROM ops.s2_dual_track_recon WHERE recon_status='MISSING_FILL'"
    ):
        bad.append("MISSING_FILL 语义未拆分（missing_reason 全空）")
    obs = (f"recon_rows={total} attributed={total - unattr} "
           f"missing_reason_filled={split}")
    return (not bad), label, obs, "; ".join(bad)

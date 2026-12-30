#!/usr/bin/env python
"""qhyc 不变量守卫（Invariant Guard）。

为什么要有这个脚本
==================
2026-11-07 审计反复出现同一类失败模式：**「系统应该是什么样」只存在于人的脑子里**
或一份讨论过但没落地的方案里，于是偏差只能靠人偶然发现。

实测案例（每条都真实发生过）：
  · 白名单 38 vs cloud.yaml 50 vs L1 主连 81 vs 融合信号 41 —— 四套品种口径并存，
    白名单表已落库但下游过滤从未实施，无人察觉；
  · portfolio_equity 建表后写入方从未实现（0 行），组合熔断恒放行；
  · data_selfcheck 双开关打架（switch=t 而 task.enabled=f），日检从未执行；
  · 周度作业 DB 写 `* * 6`（apscheduler 语义=周日），与代码 `day_of_week="sat"` 相反；
  · l0_raw.minute_bar 的 layer='index' 停更 6 个交易日，全套日检零提示。

机制
====
1. 每条**不变量**是一个可执行断言：expected（承诺）vs observed（实测）。
2. 违反时不是一律报红：若 `ops.change_log` 里存在状态为
   proposed/approved/in_progress/deferred 的台账项声明了该 key，
   则降级为 **WAIVED（已知缺口，附台账 ID）**——诚实但不刷屏。
3. 台账项一旦改成 implemented，豁免自动失效，不变量必须真通过。
   → 「欠债可以，但必须挂账；挂账不许假装已还」。
4. 只有 severity=block 且真实 FAIL 才让退出码非零（可接 cron 告警/部署门禁）。

用法
====
    python scripts/ops/guard_invariants.py                # 全部检查，人读表格
    python scripts/ops/guard_invariants.py --json          # 机器读
    python scripts/ops/guard_invariants.py --record        # 结果落库 ops.invariant_check
    python scripts/ops/guard_invariants.py --alert         # FAIL 时推送（带冷却）
    python scripts/ops/guard_invariants.py --only VAR-    # 只跑匹配前缀
    python scripts/ops/guard_invariants.py --no-waiver     # 验收模式：豁免失效

退出码：0 = 无 block 级 FAIL（WAIVED 视为通过但会列出）；1 = 有 block 级 FAIL；2 = 脚本自身异常。
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

# `__file__` 在「把本脚本经 stdin 送进容器做只读校验」时不存在；
# 这种情况下以当前工作目录（容器内 /app）为仓库根，避免 IndexError 直接崩掉。
# CL-20261226-11：域模块位于 scripts/ops/guards/，重映射 __file__ 到原入口
# scripts/ops/guard_invariants.py，使 parents[2] 与 with_name() 语义逐位不变。
__file__ = str(Path(__file__).resolve().parents[1] / "guard_invariants.py")

_REPO_ROOT = (Path(__file__).resolve().parents[2] if "__file__" in globals()
             and "<stdin>" not in str(__file__) else Path.cwd())
sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import text  # noqa: E402


def _sh_day_utc_bounds(target):
    """上海自然日 D 映射为 UTC 半开区间 [D 00:00+08, (D+1) 00:00+08)。

    CL-20261225-14：在 l0_raw.minute_bar 上用
    ``(ts AT TIME ZONE 'Asia/Shanghai')::date = CAST(:target AS date)``
    包裹列会使索引与 TimescaleDB chunk 剪枝失效（实测 112.29 s/次，
    pg_stat_statements 第一）。改为 ``ts >= :lo AND ts < :hi`` 后 0.05 s
    （2080x），2026-12-24 影子对拍 (53,53)/missing=0 逐位一致。
    """
    from datetime import time as _dtime, timezone
    from zoneinfo import ZoneInfo
    d = (target if isinstance(target, date) and not isinstance(target, datetime)
         else date.fromisoformat(str(target)[:10]))
    sh0 = datetime.combine(d, _dtime.min, tzinfo=ZoneInfo("Asia/Shanghai"))
    return sh0.astimezone(timezone.utc), (sh0 + timedelta(days=1)).astimezone(timezone.utc)


from app.core.db import session_scope  # noqa: E402


OPEN_STATUS = ("proposed", "approved", "in_progress", "deferred")


WHITELIST_SQL = """
    SELECT variety_code FROM l3_ref.tradable_variety
    WHERE effective_from <= CURRENT_DATE
      AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)
"""


@dataclass
class Result:
    key: str
    title: str
    severity: str
    ok: bool
    expected: str
    observed: str
    detail: str = ""
    status: str = "PASS"
    waiver_ref: str = ""
    guard_kind: str = "INVARIANT"
    expected_skip: bool = False


def _hkey(v):
    """把 SQL 参数值归一成可哈希形式（缓存键用）。

    断言里大量出现 ``= ANY(:syms)`` 这类 **list** 参数；直接塞进 dict key 会抛
    ``unhashable type: 'list'``。这不是理论问题：``L1-SESSION-GRID`` 因此整整一天
    报的是「查询失败 → 无法判定」，既不红也不绿，等于这条断言不存在。
    """
    if isinstance(v, (list, set, frozenset)):
        return tuple(sorted(_hkey(x) for x in v))
    if isinstance(v, dict):
        return tuple(sorted((k, _hkey(x)) for k, x in v.items()))
    return v


@dataclass
class Ctx:
    session: object
    whitelist: set[str] = field(default_factory=set)
    cfg_products: set[str] = field(default_factory=set)
    _cache: dict = field(default_factory=dict)

    def scalar(self, sql: str, **params):
        # 缓存键必须含参数：按 layer 循环查同一句 SQL 时，只按 SQL 文本做键
        # 会让三个 layer 全部命中第一次的结果（曾导致 index 断更被误判为 PASS）。
        # 参数里常见 ``ANY(:labs)`` 的 **list**，而 list 不可哈希 → 直接放进 key
        # 会抛 ``unhashable type: 'list'``（L1-SESSION-GRID 就这么「查询失败 →
        # 无法判定」了一整天，而不是红也不是绿）。统一归一成 tuple。
        key = (sql, tuple(sorted((k, _hkey(v)) for k, v in params.items())))
        if key not in self._cache:
            self._cache[key] = self.session.execute(text(sql), params).scalar()
        return self._cache[key]

    def rows(self, sql: str, **params):
        return self.session.execute(text(sql), params).fetchall()


COLLECT_ONLY_VARIETIES = frozenset({
    "AG", "AL", "AU", "B", "CS", "CU", "J", "LC", "LH",
    "NI", "PB", "RU", "SC", "SN", "ZN",
})


def _resolve_repo_path(root: Path, s: str) -> Path:
    """把字典里的 target 片段转成仓库内路径。

    字典里的历史写法混了三种前缀：容器内 ``/app/...``、宿主绝对
    ``/Docker/qhyc/...``、以及仓内相对路径。三者都映射到同一个仓根，
    否则守卫在容器里跑会把宿主路径判成"文件不存在"。
    """
    for prefix in ("/Docker/qhyc/", "/app/"):
        if s.startswith(prefix):
            return root / s[len(prefix):]
    p = Path(s)
    return p if p.is_absolute() else root / s


def _fire_weekdays(trigger, n: int = 14) -> set[int]:
    """用真实 next_fire_time 反推触发星期集合（0=周一…6=周日）。

    不看 cron 字符串、不看日志里硬编码的 "sat" 字样 —— 那是
    CL-20261107 周度作业事故和 CL-20261109-21 inventory 停更的共同盲点。
    """
    from datetime import datetime, timedelta  # noqa: PLC0415
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    tz = ZoneInfo("Asia/Shanghai")
    cur = datetime.now(tz).replace(second=0, microsecond=0)
    out: set[int] = set()
    for _ in range(n):
        # now 必须随上次触发推进；若每次传 cur+20 天，20 天窗口内第一次触发
        # 恒落在同一个星期，集合只有 1 个元素 → 断言失去判别力（实测踩过）。
        nxt = trigger.get_next_fire_time(None, cur)
        if nxt is None:
            break
        out.add(nxt.weekday())
        cur = nxt + timedelta(minutes=1)
    return out


EXPECTED_CRON_DOW: dict[str, str] = {
    "inventory_weekly": "mon-fri",
    "pipeline_check": "mon",
    "lstm_weekly_retrain": "sat",
    "transmission_weekly_recalc": "sat",
    "backtest_weekly": "sat",
    # CL-20261129-16：S2 两段固定时点推送（工作日）。注意 DB 必须写 0-4：
    # CronTrigger.from_crontab 的 0=周一…6=周日，1-5 是**周二~周六**，
    # 写成 1-5 会让周一整天不推（2026-11-29 首次落地即踩，由本守卫拦下）。
    "five_min_s2_brief": "mon-fri",
    "five_min_s2_eod": "mon-fri",
    # CL-20261206-07：人工盘前计划与收盘复盘均为工作日；DB必须写0-4。
    "s2_manual_plan": "mon-fri",
    "s2_manual_review": "mon-fri",
    # CL-20261226-36（S3）：原误标 executor='manual' 的 4 个含星期位目录作业对齐后纳管星期意图。
    # DB 写 APScheduler 数字（sun=6、mon-fri=0-4），from_crontab 实算触发星期与代码 day_of_week 一致。
    "rebuild_dict_dryrun": "sun",
    "sync_trading_cost": "sun",
    "v5x_backfill": "mon-fri",
    "v5x_snapshot": "mon-fri",
}


def _load_script_module(name: str, relpath: str):
    """从仓库路径加载脚本模块（守卫运行时 scripts/ 未必在 sys.path）。"""
    import importlib.util  # noqa: PLC0415
    import sys  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    root = Path(__file__).resolve().parents[2]
    for p in (str(root), str(root / "scripts")):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location(name, root / relpath)
    mod = importlib.util.module_from_spec(spec)
    # 动态加载模块需注册进 sys.modules，否则 Python 3.13 的 dataclasses
    # 解析 string annotation 时查不到 cls.__module__，@dataclass 会抛异常。
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


def _is_mpr_delivery_exit(symbol: str, trade_date: date, sl: int,
                          prev_sl: int, future_max: int | None) -> bool:
    """判定逐合约持仓腰斩是否为「临近交割的自然退场」（CL-20261122-04）。

    必须同时满足三条，缺一不可：
      1. 只豁免腰斩（sl < prev_sl），暴涨方向绝不豁免；
      2. 合约代码末 4 位为合法 YYMM，交割月距交易日 <= 1 个自然月
         （LL2612 在 11 月腰斩 → 交割月 12 月，满足；P2705 距 6 个月，不满足）；
      3. 腰斩后不反弹：后续最大持仓 <= 腰斩值 × 1.5，无后续数据视为已退场。

    第 3 条是区分「真实退场」与「采集残缺」的关键：11-06 P2705 坏值
    220849→11955 会在次日弹回 20 万级，而 L2612/M2612 退场后一路递减
    或直接消失，永不反弹。
    """
    if sl >= prev_sl:
        return False
    m = re.search(r"(\d{2})(\d{2})$", symbol)
    if not m:
        return False
    yy, mm = int(m.group(1)), int(m.group(2))
    if not 1 <= mm <= 12:
        return False
    delivery_idx = (2000 + yy) * 12 + mm
    trade_idx = trade_date.year * 12 + trade_date.month
    if delivery_idx > trade_idx + 1:
        return False
    if future_max is not None and float(future_max) > float(sl) * 1.5:
        return False
    return True


PINNED_FUSION_SIGNAL_HASH = (
    "32bbd9eed3596d5c12491898d303deb8e0c726ddd0203ac820e0c186bc5af48a"
)


MIG_PROC_BASELINE: dict[str, dict[str, str]] = {
    "l2_adj.sp_build_l2_back_adjusted(text,text,boolean)": {
        "tradable_scope_array": "053-S3 品种口径（白名单∪持仓豁免）",
        "cum_offset_baseline": "042 四维触发签名 Σcum_offset",
        "nseg_baseline": "042 四维触发签名 段数",
        # 105 / CL-20261208-07：065 的 token `b.bucket >= %L::timestamptz`（只自愈最后一根）
        # 已被替换为「45 天变更集」判据。若有人拿 065/066/081 的旧过程体覆盖回来，
        # 下面两个 token 会一起消失 —— 报「105 增量自愈窗口被回退」。
        "least(%L::timestamptz, now() - interval": "105 增量下界推广到 45 天变更集",
        "[BA-REVISION-HEAL]": "105 修订跟随可观测（修复数留痕）",
    },
    "public.sp_build_l2_roll_segment(text,boolean,text)": {
        "least(t.bucket +": "055 跨休市上界 clamp",
        "SELECT t.next_bucket AS bar_ts": "055 空隙归 next_bucket 分支",
        "fs.n_bars": "055 补 n_bars 列",
        "AND %4$L::boolean": "056 positivity 常数短路",
        "LEFT JOIN full_segs s": "056 区间 JOIN 替代相关子查询",
    },
    "public.sp_build_l1_from_minute(text,timestamptz,timestamptz)": {
        # 2026-11-09 CL-20261109-14 / migrations/067：本过程已**弃用**（调用即 RAISE），
        # 库层不再有第二个 L1 生产者。原来的两个 token（tradable_scope_array /
        # amount=EXCLUDED.amount）随过程体一起作废，改为只认「弃用态标记」——
        # 若有人拿 053/009 的旧过程体覆盖回来，token 消失，本条立刻报「067 被回退」。
        "SESSION_GRID_RETIRED": "067 弃用旧 time_bucket 网格派生",
    },
}


_COMPRESS_TARGETS: tuple[tuple[str, str], ...] = (
    ("l1_mkt", "bar_15m"), ("l1_mkt", "bar_30m"), ("l1_mkt", "bar_60m"),
    ("l2_adj", "bar_15m_ba"), ("l2_adj", "bar_30m_ba"), ("l2_adj", "bar_60m_ba"),
)


def _load_main_contract_infer():
    """加载每日推断脚本的实现，守卫与写入方共用同一段 MAD 口径（避免两处漂）。"""
    import importlib.util  # noqa: PLC0415

    path = Path(__file__).with_name("infer_main_contract.py")
    spec = importlib.util.spec_from_file_location("_qhyc_main_contract_infer", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_L0_SESSION_DAY_SQL = (
    "CASE WHEN extract(hour FROM (run_at AT TIME ZONE 'Asia/Shanghai')) < 3 "
    "THEN ((run_at AT TIME ZONE 'Asia/Shanghai') - interval '1 day')::date "
    "ELSE (run_at AT TIME ZONE 'Asia/Shanghai')::date END"
)


def _l0_session_day(c: Ctx) -> tuple[date | None, str]:
    """返回「最近一个应有 continuous 采集的交易日」及日历诊断。

    CL-20261115-01：两条 L0 断言原用 ``run_at > now() - interval '24 hours'``
    的硬窗 —— 周末/长假必然零轮次，把「今天休市」误判成「采集停摆」。
    本函数改以 ``futures_rule`` 交易日历（含节假日排除）定目标交易日；
    夜盘跨零点由调用方用 :data:`_L0_SESSION_DAY_SQL` 归属到前一交易日。

    ★ 防「守卫骗人」：日历若长期未播种，d 会永远停在旧日期，窗口里的历史
    审计仍存在 → 断言永远 PASS、检测能力归零。故 lag > 10 天返回诊断串，
    由调用方计入 bad（催办补播种），绝不静默退化成永远绿。
    """
    from zoneinfo import ZoneInfo

    now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now_sh.date()
    # CL-20261216-03：_L0_SESSION_DAY_SQL 将 00:00-02:59 的审计行归属前一日历日
    # （夜盘跨零点口径），旧实现凌晨仍取 futures_rule max(trade_date<=today)=当日
    # → 凌晨手跑守卫必然「零审计」假 FAIL（OPS-L0-CROSS-SRC-QUIET / OPS-L0-REPLAY-BOUNDED）。
    # 与 SQL 同口径：凌晨 3 点前锚定前一日。
    anchor = today - timedelta(days=1) if now_sh.hour < 3 else today
    rows = c.rows(
        "SELECT max(trade_date) FROM futures_rule "
        "WHERE trade_date <= :d", d=anchor
    )
    d = rows[0][0] if rows else None
    if d is None:
        return None, "futures_rule 交易日历为空：无法判定应有采集的交易日"
    lag = (today - d).days
    if lag > 10:
        return d, (
            f"交易日历最后播种 {d}，距今 {lag} 天，需补播种"
            f"（否则断言窗口永远停在旧日期，检测能力归零）")
    return d, ""


FIVE_MIN_POOL = (
    "EB888", "SR888", "FG888", "JD888", "MA888",
    "M888", "UR888", "PP888", "A888", "BU888",
)


try:
    _FIVE_MIN_ROOT = Path(__file__).resolve().parents[2]
except (NameError, IndexError):  # 支持通过 stdin 在生产容器内跑单次只读校验
    _FIVE_MIN_ROOT = Path.cwd()


def _5m_switch(c: Ctx, key: str) -> bool:
    try:
        rows = c.rows("SELECT enabled FROM cfg_feature_switch WHERE switch_key = :k", k=key)
        return bool(rows[0][0]) if rows else False
    except Exception:  # noqa: BLE001  表不存在 = 开关未落地 = 按关闭处理
        return False


def _repo_src(*parts: str) -> str:
    """读仓库内源码文本（相对项目根），供「真实引用」类断言使用。

    S1：调度器拆分为 `app/scheduler.py` + `app/jobs/*.py` 后，读 scheduler.py 统一走拼接源。
    """
    if parts == ("app", "scheduler.py"):
        from app.jobs.source_tree import read_scheduler_sources
        return read_scheduler_sources(_REPO_ROOT)
    p = _REPO_ROOT.joinpath(*parts)
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def _5m_fn(src: str, name: str) -> str:
    """从源码文本截取顶层函数体（到下一个顶层 def 为止），供定点接线断言。"""
    i = src.find(f"def {name}(")
    if i < 0:
        return ""
    j = src.find("\ndef ", i + 1)
    return src[i:j if j > 0 else len(src)]


def _5m_calls(src: str, func_name: str, callee: str) -> bool | None:
    """AST 判定：顶层函数 ``func_name`` 内是否有对 ``callee`` 的真实调用（忽略注释）。

    找不到函数返回 None（调用方按失败处理）；无调用返回 False。
    """
    try:
        tree = ast.parse(src)
    except Exception:  # noqa: BLE001
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == func_name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    fn = getattr(sub.func, "id", None) or getattr(sub.func, "attr", None)
                    if fn == callee:
                        return True
            return False
    return None


def _5m_src(*parts: str) -> str:
    if parts == ("app", "scheduler.py"):
        from app.jobs.source_tree import read_scheduler_sources
        return read_scheduler_sources(_FIVE_MIN_ROOT)
    p = _FIVE_MIN_ROOT.joinpath(*parts)
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def _intraday_gap_ok(cont, contract, now, max_gap_min: float = 90.0,
                     cont_age_max_min: float = 30.0) -> tuple[bool, str]:
    """采集活跃度内的 contract/continuous 落后判据（纯函数，供行为对拍）。"""
    if cont is None:
        return False, "continuous 窗口内无数据"
    age_min = (now - cont).total_seconds() / 60.0
    if age_min > cont_age_max_min:
        return True, f"continuous 已停 {age_min:.0f}min，非活跃窗口"
    if contract is None:
        return False, "contract 窗口内无数据"
    gap_min = (cont - contract).total_seconds() / 60.0
    if gap_min > max_gap_min:
        return False, f"contract 落后 continuous {gap_min:.0f}min"
    return True, f"lag={gap_min:.0f}min"


def _weights_src(*parts: str) -> str:
    """读仓库内文件源码（缺失返回空串，由调用方判 FAIL）。"""
    try:
        f = Path(__file__).resolve().parents[2].joinpath(*parts)
        return f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
    except Exception:  # noqa: BLE001
        return ""


def _vetoed_weight_models() -> set[str]:
    """config 中显式 <=0 权重的模型（语义：仅注册、不投票）。"""
    try:
        from app.core.config import get_settings  # noqa: PLC0415

        w = get_settings().yaml.predict.weights or {}
        return {str(k) for k, v in w.items() if v is not None and float(v) <= 0.0}
    except Exception:  # noqa: BLE001
        return set()


def _frontend_bundles_api_key(src: str) -> bool:
    """CL-20261216-18：仅在非注释代码中识别 VITE_API_KEY 的真实读取。

    误报背景：api.jsx 顶部整改说明注释含 ``VITE_API_KEY``，旧守卫的朴素
    子串匹配把「说明注释」当成「打包密钥」，使 block 守卫常驻 FAIL。
    这里先剥离 ``//`` 行注释与 ``/* */`` 块注释，再匹配构建期注入入口：
      import.meta.env.VITE_API_KEY / import.meta.env["VITE_API_KEY"]
      process.env.VITE_API_KEY    / process.env["VITE_API_KEY"]
    纯文案字符串不算打包；Dockerfile 的 ARG/ENV 注入仍由调用方原样拦截。
    """
    import re

    text = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return bool(re.search(
        r"(?:import\.meta\.env|process\.env)\s*"
        r"(?:\.\s*VITE_API_KEY|\[\s*['\"]VITE_API_KEY['\"]\s*\])",
        text,
    ))


def _plf_clean_state(c: Ctx) -> tuple[bool | None, str]:
    """CL-20261224-01：判定 plf 派生数据处于「已清理」「在用」还是「半清半留」。

    返回 (state, detail)：
      True  → 6 张表全空，应切到清理态断言；
      False → 半清半留（异常，必须 fail）；
      None  → 6 张表均有数据，走原口径断言（后续如需恢复须另立 CL）。
    """
    counts = [int(x) for x in c.rows("""
        SELECT (SELECT count(*) FROM l3_ref.plf_mi_map),
               (SELECT count(*) FROM l3_ref.flow_margin_snapshot),
               (SELECT count(*) FROM l3_ref.flow_roll_gap_profile),
               (SELECT count(*) FROM l3_ref.flow_params),
               (SELECT count(*) FROM l3_ref.flow_plf_baseline),
               (SELECT count(*) FROM l3_ref.flow_plf_baseline_pervar)
    """)[0]]
    n_zero = sum(1 for x in counts if x == 0)
    if n_zero == 6:
        return True, "6 表全空"
    if n_zero == 0:
        return None, "6 表均有数据"
    return False, f"半清半留: {counts}"


def _plf_src(c: Ctx, rel: str) -> str:
    return (Path(__file__).resolve().parents[2] / rel).read_text(encoding="utf-8", errors="ignore")


def guard_source() -> str:
    """CL-20261226-11：守卫按域拆模块后的等价源码聚合视图（供静态自读断言）。

    口径：入口 + 公共基础 + 7 个域模块全文拼接，与原单文件逐节点等价；
    守卫内凡「读自身源码做静态防回退」的断言一律走本视图，不读 1286 行薄入口。
    """
    _root = Path(__file__).resolve().parents[2]
    _dir = _root / "scripts/ops/guards"
    parts = [(_root / "scripts/ops/guard_invariants.py").read_text(encoding="utf-8", errors="ignore")]
    for _n in ("common", "scope", "data", "ops", "ops_schedule", "ops_alert", "ops_disk", "research", "plf", "evidence", "misc", "misc_v5x", "misc_5m", "misc_roll", "fund"):
        parts.append((_dir / f"{_n}.py").read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


# CL-20261226-15：静态自读断言的 AST 结构判据（替代 src.count 文本计数）
def ast_call_count(source: str, name: str) -> int:
    """统计源码中真实调用 name(...) 的 AST 节点数（排除注释/字符串/def 名）。"""
    tree = ast.parse(source)
    return sum(1 for n in ast.walk(tree)
               if isinstance(n, ast.Call)
               and ((isinstance(n.func, ast.Name) and n.func.id == name)
                    or (isinstance(n.func, ast.Attribute) and n.func.attr == name)))


def ast_def_count(source: str, name: str) -> int:
    """统计源码中 def name(...) 的真实定义节点数。"""
    tree = ast.parse(source)
    return sum(1 for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == name)


def ast_assign_call_count(source: str, name: str) -> int:
    """统计形如 ``<target> = name(...)`` 的赋值节点数。"""
    tree = ast.parse(source)
    return sum(1 for n in ast.walk(tree)
               if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
               and isinstance(n.value.func, ast.Name) and n.value.func.id == name)


def ast_str_count(source: str, needle: str, *, scope_func: str | None = None) -> int:
    """统计字符串常量字面量中包含 needle 的节点数（排除注释与 docstring）。

    ``scope_func`` 限定到指定函数节点内部，便于对单条守卫函数体做防回退判定。
    """
    tree = ast.parse(source)
    node: ast.AST = tree
    if scope_func:
        node = next((n for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef) and n.name == scope_func), None)
        if node is None:
            return 0
    doc_ids: set[int] = set()
    for n in ast.walk(node):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if (n.body and isinstance(n.body[0], ast.Expr)
                    and isinstance(n.body[0].value, ast.Constant)
                    and isinstance(n.body[0].value.value, str)):
                doc_ids.add(id(n.body[0].value))
    return sum(1 for n in ast.walk(node)
               if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and id(n) not in doc_ids and needle in n.value)


# CL-20261226-17：守卫重复 SQL 常量集中定义（逐字节等价于原字面量）
SQL_COMMON: dict[str, str] = {
    'K01': '\n            SELECT r.run_id, r.finished_at, r.n_total,\n                   (SELECT count(*) FROM ops.invariant_check i\n                    WHERE i.run_id = r.run_id) AS n_rows\n            FROM ops.invariant_run r\n            ORDER BY r.finished_at DESC LIMIT 1\n        ',
    'K02': "\n        SELECT DISTINCT regexp_replace(symbol, '8888?$', '')\n        FROM fusion_position WHERE COALESCE(position, 'FLAT') <> 'FLAT'\n    ",
    'K03': 'SELECT max(snapshot_date) FROM ops.optimization_kpi_snapshot',
    'K04': 'SELECT DISTINCT trade_date FROM futures_rule WHERE trade_date <= CURRENT_DATE ORDER BY trade_date DESC LIMIT 120',
    'K05': 'SELECT enabled, public_base_url FROM manual_trading.setting WHERE id=true',
    'K06': "SELECT updated_at >= now() - interval '30 hours' FROM cfg_calendar_seed_meta WHERE key='seeded_through'",
    'K07': "SELECT now() AT TIME ZONE 'Asia/Shanghai'",
    'K08': "SELECT value FROM cfg_calendar_seed_meta WHERE key='seeded_through'",
    'K09': "SELECT COALESCE(verified_at, updated_at) FROM ops.change_log WHERE change_id = 'CL-20261107-01'",
    'K10': "SELECT pg_get_functiondef('l2_adj.sp_build_l2_back_adjusted(text,text,boolean)'::regprocedure)",
    'K11': "SELECT pg_get_functiondef('public.sp_build_l2_roll_segment(text,boolean,text)'::regprocedure)",
    'K12': "SELECT enabled FROM cfg_feature_switch WHERE switch_key='five_min_pool_position_enabled'",
    'K13': "SELECT count(*) FROM l3_ref.v_tradable_scope WHERE symbol LIKE '%8888'",
    'K14': 'SELECT max(trade_date) FROM futures_rule',
    'K15': 'SELECT max(trade_date) FROM l3_ref.main_contract_map',
    'K16': "SELECT to_regclass('ops.notify_dedup')",
    'K17': "SELECT now() - interval '3 days'",
}

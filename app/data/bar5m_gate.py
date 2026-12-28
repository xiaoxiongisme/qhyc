# -*- coding: utf-8 -*-
"""5M-P0A · bar_5m 逐品种「新鲜度 + 完备性」门（CL-20261121-04）。

为什么必须有这道门
------------------
生产实测 2026-11-21：``CU888`` / ``SC888`` 的 ``bar_5m`` 停在 11-07，而
``minute_bar`` 到 11-21；同时 ``synthesize_bars_incremental`` 的追平校验只比较
**整批符号的聚合 max**——只要有一个品种把 max 顶到最新，其余品种停更两周仍然
PASS。5m 策略若直接 ``barstore.load(..., freq='5m')``，就会拿两周前的 K 线出信号。

本模块提供与 V5X ``_complete_max`` 同口径的判定：

* **完备性**：5m 桶 ``B``（终点标签）已收完 ⟺ ``minute_bar`` 存在 ``ts == B``。
  因此 ``expected = floor_5m(max_minute_ts)``；``bar_max > expected`` 意味着
  读到了**在途半截桶**，同样拒绝（不是为了"更及时"，而是半截桶会生成幽灵信号）。
* **新鲜度**：``now - max_minute_ts <= max_age_min``，防止拿隔夜/停更数据出信号。
* **逐品种**：不设集合级 max，一个品种落后就拦一个。

默认只提供判定函数，不改变任何现有调用方行为（opt-in）。策略扫描器在取数后
显式调用 :func:`require_fresh` / :func:`filter_fresh`；守卫每日独立复查同一口径。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from sqlalchemy import text

from app.core.logging import logger

FIVE_MIN = timedelta(minutes=5)
DEFAULT_MAX_AGE_MIN = 90
_LOOKBACK_DAYS = 3


class BarFreshnessError(RuntimeError):
    """逐品种新鲜度/完备性门未通过（fail-loud，禁止出信号）。"""


@dataclass(frozen=True)
class SymbolFreshness:
    symbol: str
    minute_max: datetime | None
    bar_max: datetime | None
    expected: datetime | None
    lag_minutes: float | None
    age_minutes: float | None
    status: str
    ok: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "minute_max": self.minute_max,
            "bar_max": self.bar_max,
            "expected": self.expected,
            "lag_minutes": self.lag_minutes,
            "age_minutes": self.age_minutes,
            "status": self.status,
            "ok": self.ok,
        }


def _norm_ts(ts: datetime | None, like: datetime | None) -> datetime | None:
    """统一 aware/naive 身份，避免直接比较抛 TypeError（V5X 同款坑）。"""
    if ts is None or like is None:
        return ts
    if like.tzinfo is None and ts.tzinfo is not None:
        return ts.replace(tzinfo=None)
    if like.tzinfo is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=like.tzinfo)
    return ts


def floor_5m(ts: datetime) -> datetime:
    """向下对齐到 5 分钟网格终点标签（分钟数是 5 的倍数）。"""
    minute = (ts.minute // 5) * 5
    return ts.replace(minute=minute, second=0, microsecond=0)


def complete_bucket(max_minute_ts: datetime | None) -> datetime | None:
    """由该品种最新分钟标签推出「最后一根已收完的 5m 桶」。

    ``ts`` 是终点标签：``max(ts)=14:07`` ⇒ 14:05 桶已收完（含 14:05 分钟），
    14:07 所在的 14:10 桶仍在途。故直接向下对齐到 5 分钟即可。
    """
    if max_minute_ts is None:
        return None
    return floor_5m(max_minute_ts)


def bucket_minute_status(session, symbol: str, bucket: datetime) -> str:
    """校验完整 5m 桶内五个分钟终点标签；只检查 max 时间戳会发现不了中间缺根。"""
    expected = {bucket - timedelta(minutes=i) for i in range(5)}
    rows = session.execute(text(
        "SELECT DISTINCT ts FROM public.minute_bar "
        "WHERE symbol=:symbol AND ts > :lo AND ts <= :hi ORDER BY ts"),
        {"symbol": symbol, "lo": bucket - FIVE_MIN, "hi": bucket}).all()
    actual = {_norm_ts(ts, bucket) for (ts,) in rows}
    missing = expected - actual
    extra = actual - expected
    if missing:
        return "MINUTE_SET_MISSING"
    if extra:
        return "MINUTE_SET_UNEXPECTED"
    return "OK"


def evaluate(
    symbols: Iterable[str],
    minute_max: Mapping[str, datetime | None],
    bar_max: Mapping[str, datetime | None],
    now: datetime | None = None,
    max_age_min: int | None = DEFAULT_MAX_AGE_MIN,
) -> list[SymbolFreshness]:
    """逐品种判定，返回每个符号一条 :class:`SymbolFreshness`（顺序同入参）。

    不通过的状态：

    ``NO_MINUTE`` 该品种近窗内无分钟数据（连基准都没有）；
    ``NO_BAR`` 有分钟但 bar_5m 近窗内无该品种（CU/SC 式整段停更）；
    ``LAGGING`` bar_5m 落后于最后一根已收完桶；
    ``IN_PROGRESS`` bar 恰领先已收完桶一个 5m 网格：合成器的在途桶
        （DO UPDATE 刷新，V5X 依赖其及时性），不可出信号但非故障；
    ``AHEAD_UNSAFE`` bar 领先已收完桶 >=2 根或落在非网格位置（真异常）；
    ``STALE`` 分钟数据本身超过 ``max_age_min``（停更/非交易时段）；
    ``OK`` 唯一放行状态。
    仅 ``OK`` 的 ``ok=True``；``IN_PROGRESS`` 与 ``AHEAD_UNSAFE`` 都不出信号，
    但后者（以及 LAGGING/NO_BAR/STALE）才是 fail-loud 的对象。
    """
    results: list[SymbolFreshness] = []
    anchor = now
    for sym in symbols:
        m = _norm_ts(minute_max.get(sym), anchor)
        b = _norm_ts(bar_max.get(sym), anchor)
        exp = complete_bucket(m)
        anchor_for_sym = anchor if anchor is not None else m
        age = None
        if m is not None and anchor_for_sym is not None:
            age = (anchor_for_sym - m).total_seconds() / 60.0
        lag = None
        if exp is not None and b is not None:
            lag = (exp - b).total_seconds() / 60.0

        if m is None:
            status = "NO_MINUTE"
        elif age is not None and max_age_min is not None and age > max_age_min:
            status = "STALE"
        elif b is None:
            status = "NO_BAR"
        elif lag is not None and lag > 0:
            status = "LAGGING"
        elif lag is not None and lag < 0:
            # CL-20261124-02：合成器 DO UPDATE 会写「在途桶」——标签是下一个
            # 5m 终点，但对应分钟尚未收完。实测 09:05-14:35 交易时段 9 次
            # five_min_scan 失败全部是 bar=expected+5min 恰好一根。领先恰一格
            # 属正常在途（不可出信号，但不算故障）；>=2 根才是真异常。
            status = (
                "IN_PROGRESS" if abs(lag + FIVE_MIN.total_seconds() / 60) < 1e-6
                else "AHEAD_UNSAFE")
        else:
            status = "OK"
        results.append(SymbolFreshness(
            symbol=str(sym), minute_max=m, bar_max=b, expected=exp,
            lag_minutes=lag, age_minutes=age, status=status, ok=(status == "OK"),
        ))
    return results


def filter_fresh(
    symbols: Iterable[str],
    minute_max: Mapping[str, datetime | None],
    bar_max: Mapping[str, datetime | None],
    now: datetime | None = None,
    max_age_min: int | None = DEFAULT_MAX_AGE_MIN,
) -> tuple[list[str], list[SymbolFreshness]]:
    """返回 ``(允许交易的品种, 全部判定明细)``。"""
    rows = evaluate(symbols, minute_max, bar_max, now, max_age_min)
    return [r.symbol for r in rows if r.ok], rows


def require_fresh(
    symbols: Iterable[str],
    minute_max: Mapping[str, datetime | None],
    bar_max: Mapping[str, datetime | None],
    now: datetime | None = None,
    max_age_min: int | None = DEFAULT_MAX_AGE_MIN,
) -> list[SymbolFreshness]:
    """任一品种不过门即抛 :class:`BarFreshnessError`（fail-loud）。"""
    rows = evaluate(symbols, minute_max, bar_max, now, max_age_min)
    bad = [r for r in rows if not r.ok]
    if bad:
        detail = ", ".join(
            f"{r.symbol}:{r.status}(bar={r.bar_max},expected={r.expected})" for r in bad)
        raise BarFreshnessError(f"[5M-P0A] bar_5m 逐品种门未通过：{detail}")
    return rows


def require_fresh_safe(
    symbols: Iterable[str],
    minute_max: Mapping[str, datetime | None],
    bar_max: Mapping[str, datetime | None],
    now: datetime | None = None,
    max_age_min: int | None = DEFAULT_MAX_AGE_MIN,
    *,
    session=None,
) -> tuple[list[str], list[SymbolFreshness]]:
    """扫描器专用：逐品种隔离，返回 ``(可出信号品种, 全判定)``。

    CL-20261205-08：任一品种的 STALE/LAGGING/NO_BAR/AHEAD_UNSAFE 只跳过该品种，
    不再抛错拖垮整池；每个被跳过品种都写 warning，保留可观测性。严格
    :func:`require_fresh` 语义不变，数据守卫仍独立报告异常，避免掩盖数据故障。
    """
    rows = evaluate(symbols, minute_max, bar_max, now, max_age_min)
    checked: list[SymbolFreshness] = []
    for row in rows:
        # CL-20261215-10：合成器会写在途桶（IN_PROGRESS，bar 领先已收完桶恰好一格）。
        # 生产扫描（带 session）只要**期望闭合桶**的分钟集合完整，就放行该品种，
        # 由消费方按闭合桶截断 bars 后再算指标/信号（不再整品种被在途桶阻断）。
        # 无 session 的纯离线调用保留旧语义（IN_PROGRESS 不放行，单测钉死）。
        if (row.ok or (row.status == "IN_PROGRESS" and session is not None)) \
                and row.expected is not None:
            if session is not None:
                status = bucket_minute_status(session, row.symbol, row.expected)
            else:
                status = "OK"
            if status != "OK":
                row = replace(row, status=status, ok=False)
            elif row.status == "IN_PROGRESS":
                row = replace(row, status="OK", ok=True)
        checked.append(row)
        if not row.ok:
            logger.warning(
                "[5M-P0A] 品种 {} 新鲜度门未通过：{}(bar={},expected={}) → 仅跳过该品种",
                row.symbol, row.status, row.bar_max, row.expected,
            )
    return [r.symbol for r in checked if r.ok], checked


def load_minute_max(session, symbols: list[str],
                    lookback_days: int = _LOOKBACK_DAYS) -> dict[str, datetime]:
    """逐品种取最新分钟标签（分层）。

    CL-20261216-02：XXXX8888 指数层的分钟不在 ``public.minute_bar``（该视图只含
    ``layer='continuous'``）。旧实现把 scope 里的 8888 一并查公共视图 → 恒
    ``NO_MINUTE``，导致合成器逐品种诊断每天盘中 / 每夜盘每轮误报 ERROR
    （12-15 日盘 75 条 69/76、夜间 27/76 全是 ``XXXX8888:NO_MINUTE``）。
    现在：``*8888`` 查 ``l0_raw.minute_bar WHERE layer='index'``，其余仍查
    ``public.minute_bar``；两路各自取 max(ts) 后合并返回。
    """
    if not symbols:
        return {}
    idx = [s for s in symbols if str(s).endswith("8888")]
    cont = [s for s in symbols if not str(s).endswith("8888")]
    out: dict[str, datetime] = {}
    if cont:
        rows = session.execute(
            text(_MINUTE_SQL), {"syms": cont, "days": lookback_days}).all()
        out.update({str(s): _norm_ts(ts, datetime.now()) for s, ts in rows if ts is not None})
    if idx:
        rows = session.execute(
            text(_INDEX_MINUTE_SQL), {"syms": idx, "days": lookback_days}).all()
        out.update({str(s): _norm_ts(ts, datetime.now()) for s, ts in rows if ts is not None})
    return out


def load_bar5m_max(session, symbols: list[str],
                   lookback_days: int = _LOOKBACK_DAYS) -> dict[str, datetime]:
    """从 ``l1_mkt.bar_5m`` 逐品种取最新桶标签。"""
    if not symbols:
        return {}
    rows = session.execute(
        text(_BAR_SQL), {"syms": list(symbols), "days": lookback_days}).all()
    return {str(s): _norm_ts(ts, datetime.now()) for s, ts in rows if ts is not None}


_MINUTE_SQL = """
SELECT symbol, max(ts) FROM public.minute_bar
WHERE symbol = ANY(:syms) AND ts >= now() - make_interval(days => :days)
GROUP BY symbol
"""
# CL-20261216-02：指数层（XXXX8888）分钟在 l0_raw.minute_bar(layer='index')。
_INDEX_MINUTE_SQL = """
SELECT symbol, max(ts) FROM l0_raw.minute_bar
WHERE layer = 'index' AND symbol = ANY(:syms)
  AND ts >= now() - make_interval(days => :days)
GROUP BY symbol
"""
_BAR_SQL = """
SELECT symbol, max(bucket) FROM l1_mkt.bar_5m
WHERE symbol = ANY(:syms) AND bucket >= now() - make_interval(days => :days)
GROUP BY symbol
"""


def _active_synth_round(session, target_bucket: datetime) -> bool:
    """目标桶对应的 ``minute_and_bars`` 本轮合成是否仍在运行（CL-20261228-02）。

    只认「启动时刻落在目标桶附近（±90s）」的 running 流水：OOM 崩溃遗留的
    ``started_at`` 远早于目标桶的僵尸 running 不算活跃轮次，仍按真故障 fail-loud，
    避免把僵尸流水当活轮次而把等待无限拉长。
    """
    return session.execute(text(
        "SELECT 1 FROM ops.scheduled_task_run "
        "WHERE task_id = 'minute_and_bars' AND status = 'running' "
        "  AND started_at >= :tb - interval '90 seconds' "
        "  AND started_at <= :tb + interval '90 seconds' "
        "LIMIT 1"
    ), {"tb": target_bucket}).first() is not None


def wait_closed_bucket_ready(target_bucket,
                             timeout_sec: float = 75.0,
                             poll_sec: float = 0.5,
                             *, session_close_skip: bool = False,
                             grace_sec: float = 10.0,
                             active_round_timeout_sec: float = 180.0) -> tuple[str, datetime | None]:
    """等待本轮目标闭合桶的合成水位就绪（CL-20261215-10 / CL-20261228-02）。

    扫描作业与 ``minute_and_bars`` 同在 */5 触发；扫描必须先等这一轮合成完成，
    否则只能读到上一桶（LAGGING）或合成器的在途桶。就绪判据全部取自
    ``ops.bar_synth_watermark``（advance_watermark 只在追平校验通过后写）：

      * ``covered_until >= target_bucket`` → ``"ready"``：目标桶的最后一分钟已到达
        并通过合成校验，bar_5m 已含目标闭合桶；
      * 本轮合成已完成（``last_success_at >= target_bucket``）但水位仍 < 目标桶 →
        ``"round_done"``：说明源数据在目标桶上确实缺分钟（如 akshare 13:41-13:46
        类系统缺口），调用方应干净跳过本轮而不是超时告警/重复评估旧桶；
      * 超时 → ``"timeout"``：合成作业未在本轮完成（故障），由调用方 fail-loud。

    ★ CL-20261228-02 窗口错配根治：生产实测 ``minute_and_bars`` 一轮约 76-90s，
      而旧 ``timeout_sec=75`` 使扫描在合成完成前 4-8s 就 fail-loud（12-28
      09:16:15 / 10:06:15 两次水位分别在 +8s / +4s 推进到位）。到达 75s 时先查
      ``_active_synth_round``：若目标桶对应的合成轮次确实仍在运行，则一次性延长
      等到 ``active_round_timeout_sec``（180s）；若合成进程已死/仅剩僵尸 running，
      仍立刻 ``timeout`` 由调用方 fail-loud，绝不弱化真停摆检测。

    以「目标桶边界时刻」而不是调用线程启动时刻作本轮判据：扫描线程可能晚于
    合成完成才被调度启动，用启动时刻会把已经结束的本轮误判成还没开始。
    返回 ``(状态, covered_until)``；时间统一换算为 aware（Asia/Shanghai 比较）。
    """
    import time as _time
    from datetime import timezone
    from zoneinfo import ZoneInfo

    from app.core.db import session_scope
    from sqlalchemy import text

    sh = ZoneInfo("Asia/Shanghai")

    def _aware(dt: datetime | None) -> datetime | None:
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc).astimezone(sh)
        return dt.astimezone(sh)

    tb = _aware(target_bucket)
    if tb is None:
        return "timeout", None
    from app.ingest.trading_window import is_session_close_boundary
    started = _time.monotonic()
    at_close = bool(session_close_skip and is_session_close_boundary(datetime.now(sh)))
    grace_until = started + max(0.0, float(grace_sec))
    deadline = started + max(0.1, float(timeout_sec))
    hard_deadline = started + max(float(timeout_sec), float(active_round_timeout_sec))
    extended = False
    last = None
    while True:
        try:
            with session_scope() as s:
                row = s.execute(text(
                    "SELECT covered_until, last_success_at "
                    "FROM ops.bar_synth_watermark WHERE key = 'l1_bar_synth'"
                )).first()
        except Exception as exc:  # noqa: BLE001 —— 水位表不可用不能静默当就绪
            logger.warning(f"[5M-P0A] 读取合成水位失败：{type(exc).__name__}: {exc}")
            row = None
        if row is not None:
            cov = _aware(row[0])
            last = cov if last is None or (cov is not None and cov > last) else last
            if cov is not None and cov >= tb:
                return "ready", cov
            done = _aware(row[1])
            if done is not None and done >= tb:
                return "round_done", last
            # CL-20261225-15：收盘桶上源分钟不再推进，短宽限后干净快退；
            # 若源确已给出目标桶（上面 cov >= tb 分支），仍正常执行不漏扫。
            # CL-20261226-02 机制#3：结构化错误码分级，边界跳过属 boundary_skip 不可重试
            from app.ops.plf_protocol import classify_error
            _cls = classify_error("SESSION_CLOSE_BOUNDARY")
            assert _cls["category"] == "boundary_skip" and not _cls["retryable"]
            if at_close and _time.monotonic() >= grace_until:
                logger.info(
                    "[5M-P0A] 会话收盘边界 {} 源分钟停留在 {} → 跳过本轮（非采集故障）",
                    tb.strftime("%m-%d %H:%M"), cov)
                return "session_close_boundary", last
        if _time.monotonic() >= deadline:
            if not extended and deadline < hard_deadline:
                try:
                    with session_scope() as s:
                        active = _active_synth_round(s, tb)
                except Exception as exc:  # noqa: BLE001 —— 查不到活跃轮次按旧语义 fail-loud
                    logger.warning(
                        f"[5M-P0A] 活跃合成轮次查询失败：{type(exc).__name__}: {exc}")
                    active = False
                if active:
                    extended = True
                    deadline = hard_deadline
                    logger.info(
                        "[5M-P0A] 目标桶 {} 合成轮次仍在运行，等待窗口 {}s→{}s"
                        "（CL-20261228-02，避免与约80s合成周期错配假失败）",
                        tb.strftime("%m-%d %H:%M"), timeout_sec,
                        active_round_timeout_sec)
                    continue
            return "timeout", last
        _time.sleep(max(0.05, float(poll_sec)))

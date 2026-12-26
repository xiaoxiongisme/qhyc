"""推送格式化与交易时段/交易日历纯函数（纯逻辑，无跨模块副作用）。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import os
import time
from datetime import datetime, time as dt_time, timedelta
from sqlalchemy import text
from app.core.logging import logger
from app.core.db import get_engine
from app.strategies.fusion_signal import POS_MAP
from app.jobs.runtime import (
    _SH_TZ,
)


OFFHOURS_STALE_MINUTES = 300


_CLOSE_LABELS: tuple[tuple[int, int], ...] = (
    (9, 30), (10, 0), (10, 45), (11, 15), (13, 45), (14, 15), (14, 45),
    (15, 0), (15, 30), (21, 0), (22, 0), (23, 0), (0, 0), (1, 0), (2, 0), (2, 30),
)


_HARVEST_LAG_MIN = 45


def _decimals(tick: float) -> int:
    s = repr(float(tick))
    return len(s.split(".")[1]) if "." in s else 0


_DEC_CACHE: dict[str, int | None] = {}


_DEC_WARNED: set[str] = set()


def _tick_decimals(code: str) -> int | None:
    """品种码 → 推送价位展示小数位（读 dim_variety.tick_size）。取不到返回 None。"""
    if not code:
        return None
    if code in _DEC_CACHE:
        return _DEC_CACHE[code]
    nd: int | None = None
    try:
        from app.data.barstore import variety_spec
        tick = variety_spec(code).get("tick_size")
        if tick is not None:
            nd = _decimals(str(tick))
    except Exception as e:  # noqa: BLE001  库不可达/品种未登记 → None（fail-soft）
        if code not in _DEC_WARNED:
            logger.warning("[scheduler] 取 {} 的 tick 失败，推送价位小数位兜底: {}", code, e)
            _DEC_WARNED.add(code)
    _DEC_CACHE[code] = nd
    return nd


def _fmt_num(x, nd: int = 1) -> str:
    if x is None:
        return "-"
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "-"
    return f"{v:,.{nd}f}"


_MULT_CACHE: dict[str, float | None] = {}


_MULT_WARNED: set[str] = set()


def _multiplier(sym: str) -> float | None:
    """合约乘数唯一真源 = dim_variety；缺失返回 None，绝不用 1.0 估算盈亏。"""
    code = str(sym or "").rstrip("0123456789").upper()
    if not code:
        return None
    if code in _MULT_CACHE:
        return _MULT_CACHE[code]
    mult = None
    try:
        from app.data.barstore import variety_spec
        mult = float(variety_spec(code)["multiplier"])
    except Exception as e:  # noqa: BLE001  推送展示失败不阻断交易信号
        if code not in _MULT_WARNED:
            logger.warning("[scheduler] 取 {} 的合约乘数失败，盈亏金额不估算: {}", code, e)
            _MULT_WARNED.add(code)
    _MULT_CACHE[code] = mult
    return mult


def _pnl_yuan(sym: str, side: str, entry, px, lots) -> float | None:
    """按信号价估算毛盈亏（元），未含手续费/滑点，不代表实际成交账户。"""
    if side not in ("LONG", "SHORT") or entry is None or px is None:
        return None
    mult = _multiplier(sym)
    if mult is None:
        return None
    try:
        sign = 1.0 if side == "LONG" else -1.0
        n = int(lots) if lots is not None else 1
        return sign * (float(px) - float(entry)) * mult * n
    except (TypeError, ValueError):
        return None


def _fmt_money(x) -> str:
    return "-" if x is None else f"{float(x):+,.0f}元"


def _px_of(sym: str, val) -> str:
    """按品种最小变动价位给价（真源 dim_variety.tick_size；取不到才自适应兜底）。"""
    if val is None:
        return "-"
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "-"
    nd = _tick_decimals(str(sym or "").rstrip("0123456789").upper())
    if nd is None:
        nd = 2 if abs(v) < 10000 else 1
    return f"{v:,.{nd}f}"


def _side_tag(side: str) -> str:
    # 国内习惯：多=红、空=绿
    return "🔴多" if side == "LONG" else "🟢空"


def _nm(sym: str, names: dict[str, str]) -> str:
    """品种显示名：品种码 + 中文名（如 “FG 玻璃”）。名称缺失时只显示品种码。

    sym 是完整合约码（FG888），展示用去掉尾部数字的品种码（FG）。
    """
    code = str(sym or "").rstrip("0123456789")
    n = (names or {}).get(sym)
    if n and str(n) != code:
        return f"{code} {n}"
    return code or str(sym)


def _norm_hm(s: str) -> str:
    """'9:5' -> '09:05'，统一成两位便于字符串比较。"""
    h, m = s.strip().split(":")
    return f"{int(h):02d}:{int(m):02d}"


def in_push_window(now: datetime, windows: list[str] | None) -> bool:
    """当前本地时间是否落在任一推送窗口内。

    windows 形如 ["08:45-12:00", "13:15-15:30", "20:45-23:30"]；
    空/None 表示不限制（任何时刻都可推）。
    窗口外整个扫描直接跳过——既不在用户睡觉时推送，也能让"隔夜/跨窗口"的状态变化
    在下一个窗口首次扫描时被合并成一条推出去，而不是被静默记录后又无声吞掉。
    """
    if not windows:
        return True
    hm = now.strftime("%H:%M")
    for w in windows:
        try:
            a, b = str(w).split("-")
            a, b = _norm_hm(a), _norm_hm(b)
        except (ValueError, AttributeError):
            continue
        if a <= hm <= b:
            return True
    return False


def _is_at(now: datetime, times: list[str] | None, tol_min: int = 7) -> bool:
    """当前时刻是否命中给定时刻表（用于盘前三档强制推送）。"""
    if not times:
        return False
    for t in times:
        try:
            h, m = _norm_hm(t).split(":")
            anchor = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
        except (ValueError, AttributeError):
            continue
        if abs((now - anchor).total_seconds()) <= tol_min * 60:
            return True
    return False


_CAL_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "runtime",
                         "trade_calendar.json")


def _load_trade_calendar(max_age_days: int = 7) -> set[str]:
    """读取交易日历（'YYYY-MM-DD' 集合）。优先本地缓存，超过 max_age_days 则刷新。

    任何网络/解析失败都退化为空集合 —— 此时只靠「周末判断」兜底，不影响主流程。
    """
    import json

    cached: set[str] = set()
    try:
        if os.path.exists(_CAL_PATH):
            with open(_CAL_PATH, "r", encoding="utf-8") as f:
                blob = json.load(f)
            cached = set(blob.get("dates") or [])
            ts = float(blob.get("ts") or 0)
            if cached and (time.time() - ts) < max_age_days * 86400:
                return cached
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[fusion] 交易日历缓存读取失败: {e}")
    try:
        from app.data import trade_calendar

        dates = {d.isoformat() for d in trade_calendar.futures_trading_days()}
        if dates:
            os.makedirs(os.path.dirname(_CAL_PATH), exist_ok=True)
            with open(_CAL_PATH, "w", encoding="utf-8") as f:
                json.dump({"ts": time.time(), "dates": sorted(dates)}, f)
            logger.info(
                f"[fusion] 期货官方交易日历已刷新（G4 futures_rule）：{len(dates)} 个交易日")
        return dates
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[fusion] 交易日历获取失败（退化为仅周末判断）: {e}")
        return cached


def is_trading_day(now: datetime) -> bool:
    """是否期货交易日（G4 官方源 ``futures_rule``），**带覆盖边界保护**。

    ★ 2026-10-08 修复（生产缺陷：信号推送静默中断）
    ----------------------------------------------------
    原实现是「日历集合成员判断」：``return now.strftime("%Y-%m-%d") in cal``。

    问题在于 ``futures_rule`` **只记交易日**，于是「某日无行」有二义：
    「确定休市（周末/长假）」或「未来尚未播种」。原实现**把两者一律当成休市**，
    且**不报错、不告警**，日志只写「非交易日，跳过」——与真实休市语气完全相同。

    真实事故（2026-10-08）：``futures_rule`` 播种止于 09-30，而 ``seeded_through``
    元数据记到 10-05（10-05 播种时 10-01~10-07 国庆休市无数据）。于是 10-08
    （周三，节后首个交易日）被判「非交易日」，``fusion_scan`` 全天跳过 →
    **信号推送静默中断**，日志无任何告警。而同日 L0/L2/L3 各表都已到 10-08
    （contract_daily / factor_value / main_contract_map / minute_bar 均有当日数据），
    唯一滞后的就是它——典型的单点静默失效。

    现改走 :func:`app.data.trade_calendar.is_futures_trading_day`，它按
    ``seeded_through`` 做**三分判定**（文档见该函数）：
      ① 表内有该日                      → True
      ② 表内无该日 且 <= seeded_through → False（确定休市，无兜底）
      ③ 表内无该日 且 >  seeded_through → **告警** + 退化为「周一~周五」
    故播种滞后时会**告警并按工作日兜底**，而非静默误判为休市。

    降级链（三级，每级都留痕，**绝不静默**）：
        is_futures_trading_day → _load_trade_calendar 集合判断 → 仅周末过滤
    """
    if now.weekday() >= 5:
        return False
    d = now.date()
    # 首选：官方 API（三分判定 + 超边界告警）
    try:
        from app.data import trade_calendar

        return trade_calendar.is_futures_trading_day(d)
    except Exception as e:  # noqa: BLE001 —— 日历模块整体不可用才降级
        logger.warning(f"[fusion] 官方日历不可用（{type(e).__name__}: {e}），降级查缓存日历")
    # 次选：本地缓存日历（仍是集合判断，但至少能容忍官方源临时故障）
    cal = _load_trade_calendar()
    if cal:
        return d.isoformat() in cal
    # 末选：仅按周末过滤
    return True


def _in_trading_session(now: datetime) -> bool:
    """当前是否处于**任一品种的交易时段**内（含夜盘跨日）。

    用途（2026-10-08 新增）：区分两种「数据陈旧」——
      · **自然陈旧**：午休 / 隔夜 / 休市，本就没有新bar，age 变大是**正常**的；
      · **异常陈旧**：交易时段内却拿不到新 bar，说明采集断了。
    两者此前被同一个 ``stale_minutes`` 一刀切，导致：
      · 午休（11:30~13:30）age 可达 120 分钟 > 90 → 推送时段 13:15 开始时
        **所有持仓被过滤光**（用户看到"静默无信号"）；
      · 早盘 08:45 同理（隔夜 age 逾 1000 分钟）。

    数据源：``l3_ref.cfg_trading_session``（317 行，含 ``next_day_flag`` 标记夜盘跨日）。
    查不到/表缺失时**返回 True**（保守：按"在时段内"处理 → 沿用严格阈值，
    即维持既有行为，不因本函数不可用而放宽风控）。
    """
    t = now.timetz()
    try:
        with get_engine().connect() as conn:
            rows = conn.execute(text(
                "SELECT start_time, end_time, next_day_flag "
                "FROM l3_ref.cfg_trading_session WHERE is_active = true"
            )).fetchall()
    except Exception as e:  # noqa: BLE001 —— 日历不可用时保守处理
        logger.warning(f"[fusion] 交易时段表不可用（按在时段内处理）: {e}")
        return True
    if not rows:
        return True
    for st, en, nxt in rows:
        s = st if isinstance(st, dt_time) else dt_time.fromisoformat(str(st)[:5])
        e_ = en if isinstance(en, dt_time) else dt_time.fromisoformat(str(en)[:5])
        # 当日时段：start<=t<=end（覆盖午盘外的正常交易段）
        if s <= t <= e_:
            return True
        # 夜盘跨日：session 记在 D 日且 start>end（如 22:30 -> 02:30）
        #   · t <= end      → today 凌晨段属于 **yesterday** 的夜盘
        #   · t >= start    → today 晚间段属于 **today** 的夜盘
        if nxt and s > e_ and (t <= e_ or t >= s):
            return True
    return False


def _last_close_before(now: datetime) -> datetime | None:
    """返回 ``now`` 之前（含）最近一个**收盘事件**时刻，无则None。

    为什么按"收盘事件"而不是墙钟整点算陈旧度
    ------------------------------------------
    ``hourly_bar`` 的时间戳是**收盘标签**（10:00 / 11:15 / 14:15 / 15:00 / 夜盘
    21:00~02:30），且未收盘的棒会被丢弃（见
    :func:`app.ingest.hourly_collector._valid_hourly_ts` 的未来戳判据）。因此：

      · 午休 11:30~13:30 天然 **~2 小时无新 bar**（要等 14:15 收盘入库）；
      · 隔夜 15:00~次日 21:00 同理（要等夜盘 21:00 收盘）。

    若用固定 90 分钟阈值判"数据陈旧"，推送时段 ``13:15`` 一开始
    （最新 bar 仍是 11:15，age=120）就会把**所有持仓过滤光** → 用户看到
    "静默无信号"且无任何说明。这正是 2026-10-08 要修的缺陷。

    跨日处理：``(0,0)/(1,0)/(2,0)/(2,30)`` 是**前一日夜盘**的收盘（落在今天凌晨），
    直接当作"今天的收盘标签"参与比较即可—— 对 08:45 而言，最后一个收盘事件是
    今天 02:30，容差 = 375 + 45 = 420 → 被 :data:`OFFHOURS_STALE_MINUTES` 截到300。
    """
    t = now.time()
    today = now.date()
    todays = [dt_time(h, m) for h, m in sorted(_CLOSE_LABELS)]
    passed = [x for x in todays if x <= t]
    if passed:
        return datetime.combine(today, passed[-1], tzinfo=_SH_TZ)
    # 今天还没有任何收盘事件（凌晨/早盘前）→ 用昨天最后一个夜盘收盘标签
    # （取 <= 23:59 的最大者，即 (23,0)）
    prev_labels = [x for x in todays if x <= dt_time(23, 59)]
    base = prev_labels[-1] if prev_labels else dt_time(23, 0)
    return datetime.combine(today - timedelta(days=1), base, tzinfo=_SH_TZ)


def _effective_stale_minutes(now: datetime, base: int) -> tuple[int, str]:
    """返回 ``(生效阈值, 原因)``。

    口径（2026-10-08）：阈值 = ``max(base, 距上一个收盘事件的时长 + 采集延迟)``，
    再用 :data:`OFFHOURS_STALE_MINUTES` 封顶。含义：

      · **盘中最新的那个收盘标签刚过** → 容差≈采集延迟，但保底 ``base``，
          故仍是严格判断（age 超 90 分钟依旧抑制）；
      · **刚跨过午休/隔夜的长空档** → 容差自动放宽到 ~2~5 小时，
          正常休市不再被误判为"数据断供"；
      · **容差超过 5 小时仍无数据** → 封顶 300 分钟，依旧抑制并保留告警路径，
          **不会**因放宽而掩盖真正的采集断供。

    实测（RB888，2026-10-08）::

        13:15  最新 bar 11:15(age=120)  旧阈值 90 → 抑制  ← 用户报的"静默无信号"
                                  新阈值 165 → 正常
        14:30  最新 bar 14:15(age=15)   新阈值 90（保底）  → 正常
        08:45  最新 bar 02:30(age=375)  新阈值 300        → 正常
    """
    last = _last_close_before(now)
    if last is None:
        return base, "unknown"
    gap = (now - last).total_seconds() / 60.0
    tol = gap + _HARVEST_LAG_MIN
    if tol <= base:
        return base, "session"
    return int(min(max(base, tol), OFFHOURS_STALE_MINUTES)), "offhours"


def _heartbeat_rows(results: list[dict], names: dict[str, str], now: datetime,
                    stale_minutes: int) -> list[dict]:
    """从评估结果里挑出「非空仓 且 数据新鲜」的品种，算好止损/保本位。

    数据新鲜 = 最新小时 K 距今 <= **生效阈值**，阈值由 :func:`_effective_stale_minutes`
    按「当前是否在交易时段」给出（时段内严格、时段外宽松）——见该函数说明的踩坑记录。
    """
    rows = []
    for r in results:
        if r.get("error") or r.get("state") in (0, None):
            continue
        latest = r.get("latest_dt")
        if latest is None:
            continue
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=_SH_TZ)
        age_min = (now - latest).total_seconds() / 60.0
        if age_min < -10 or age_min > stale_minutes:   # 负 age=未来时间戳棒，同样视为不新鲜
            continue
        sym = r["symbol"]
        side = POS_MAP.get(r["state"], "FLAT")
        entry = r.get("entry_px")
        px = r.get("latest_close")
        pnl = None
        if entry and px:
            pnl = (px - entry) / entry if side == "LONG" else (entry - px) / entry
        rows.append({
            "symbol": sym,
            "name": names.get(sym, sym),
            "label": _nm(sym, names),          # “FG 玻璃”
            "icon": "🔴" if side == "LONG" else "🟢",
            "side": side,
            "entry": entry,
            "px": px,
            "pnl": pnl,
            "pnl_yuan": _pnl_yuan(sym, side, entry, px,
                                  int(r["lots"]) if r.get("lots") is not None else 1),
            "stop": r.get("cur_stop"),
            "be_trigger": r.get("be_trigger"),
            "be_done": bool(r.get("be_done")),
            # ★ 2026-10-08（PR review C1）：原为 ``int(r.get("lots") or 1)``，
            #   而 ``0 or 1 == 1`` —— 熔断清仓（lots=0）会被这里**复活成 1**。
            #   显式区分「None（无值，取默认 1）」与「0（目标清仓）」。
            "lots": int(r["lots"]) if r.get("lots") is not None else 1,
            "atr": r.get("entry_atr"),
            "risk_px": (abs(float(entry) - float(r["init_stop"]))
                        if (entry is not None and r.get("init_stop") is not None)
                        else None),
            "risk_atr": 2.0,
            "age_min": age_min,
            "latest_dt": latest,
        })
    return rows

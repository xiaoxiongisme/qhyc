# -*- coding: utf-8 -*-
"""全合约分钟采集的交易时段门控（2026-11-06 采集效率优化）。

背景
----
``cron_fetch_1min`` 每 15 分钟跑一次，而 ``akshare.futures_zh_minute_sina``
固定返回最近约 1024 根（跨多个交易日），``--data-length`` 参数不生效。
收盘/休市期间每一轮都在重复拉取同一批数据：实测 2026-11-06 15:15 收盘后
至 20:00 共 18 轮，每轮 668 合约 / 68 万行 / 约 6 分钟，**实际新增 0 行**。

本模块提供纯函数 :func:`is_collection_window`，让采集入口在非交易时段直接返回，
省掉整轮 668 次 HTTP 请求。

设计原则
--------
* **覆盖全部日盘/夜盘**，并在收盘后留 20 分钟补尾（最后一根 bar 常在收盘后
  1~15 分钟才出现 / 才完整）。
* **宁可多采、不可漏采**：即使误判跳过，akshare 返回的历史窗口会在下一轮
  自动补齐，不会丢数据；``--force`` 可随时强制全量补采。
* **不依赖交易日历**：实测 ``l3_ref.trade_calendar`` 数据稀疏（只到 2026-10-08）
  且 ``sessions`` 为空，``l3_ref.cfg_holiday`` 是空表，均不足以做门控。
  法定节假日只会「多采几轮」，无正确性风险。
* 时段规则集中在本模块，调整只需改下面 4 个常量。

中国期货时段（Asia/Shanghai）
-----------------------------
* 日盘 09:00-10:15 / 10:30-11:30 / 13:30-15:00（金融期货略有差异）；
* 夜盘 21:00 起，最晚品种（贵金属/原油）到次日 02:30；
* 周五夜盘延续到**周六**凌晨；周日全天休市，周一凌晨无夜盘。
"""
from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

_SH_TZ = ZoneInfo("Asia/Shanghai")

#: 日盘窗口（含 10:15-10:30 小节休市与 11:30-13:30 午休；休市期采集无害）
DAY_START = time(8, 50)
DAY_END = time(15, 20)

#: 夜盘窗口（跨午夜）；20:50 提前 10 分钟，02:40 留 10 分钟补尾
NIGHT_START = time(20, 50)
NIGHT_END = time(2, 40)


def is_collection_window(now: datetime | None = None) -> bool:
    """当前是否处于「可能产出新分钟 bar」的窗口。

    ``now`` 必须是 aware datetime（或省略取当前上海时间）；naive 值按上海时间处理。
    """
    if now is None:
        now = datetime.now(_SH_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_SH_TZ)
    now = now.astimezone(_SH_TZ)
    t = now.time()
    wd = now.weekday()  # 0=Mon ... 6=Sun

    # 周日：全天休市（周一 09:00 才开盘，周日晚无夜盘）
    if wd == 6:
        return False

    # 周六：仅凌晨 00:00-02:40 属于周五夜盘延续
    if wd == 5:
        return time(0, 0) <= t <= NIGHT_END

    # 周一~周五：日盘
    if DAY_START <= t <= DAY_END:
        return True
    # 周一~周五：夜盘上半段（当日 20:50-23:59）
    if t >= NIGHT_START:
        return True
    # 周二~周五凌晨 00:00-02:40：前一日夜盘延续；周一凌晨无夜盘
    if wd != 0 and t <= NIGHT_END:
        return True
    return False


def is_cold_layer_window(now: datetime | None = None) -> bool:
    """冷层维护窗口（CL-20261215-10）：只在休盘时段跑全市场合约抓取/指数扩展等重任务。

    用户拍板的三段（Asia/Shanghai，按墙钟，接受跨周末）：
      * 02:45 <= t < 08:50 —— 夜盘（最晚 02:30）收盘后、日盘开盘前；
      * 12:00 <= t < 13:00 —— 午休中段；
      * 16:00 <= t < 20:00 —— 日盘收盘后、夜盘开盘前。
    起点取 02:45（非 02:30）：02:30 恰为夜盘最后闭合桶时刻，热路径需采集/合成/扫描；
    冷层全市场抓取若同秒启动会争用请求与 CPU，把 75s 水位等待拖超。错开 15 分钟，
    02:30 冷层轮 gated 跳过，02:45 首轮时尾桶已落定。
    不按交易日历过滤：周五夜盘延续到周六 02:30，02:45 后这一轮必须能采到
    周五夜盘尾段数据（否则周末前最后一批合约分钟缺失）。
    """
    if now is None:
        now = datetime.now(_SH_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_SH_TZ)
    n = now.astimezone(_SH_TZ)
    hm = n.hour * 60 + n.minute
    return (165 <= hm < 530) or (720 <= hm < 780) or (960 <= hm < 1200)


def is_bucket_close_boundary(now: datetime | None = None) -> bool:
    """当前墙钟是否恰为一个会话 5m 桶的收盘边界（CL-20261215-10）。

    5m 策略只应在「刚收完一根完整桶」的时点评估：闭市/午休/小节休息/开盘瞬间
    （09:00、13:30、21:00）没有新桶收盘，扫描只会重复评估旧 bar 或读在途数据。
    日盘桶终点：09:05..10:15、10:35..11:30、13:35..15:00；
    夜盘桶终点：21:05..23:55、00:00..02:30（不同品种收盘不同，由逐品种门兜底）。
    分钟数不是 5 的倍数直接 False。
    """
    if now is None:
        now = datetime.now(_SH_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_SH_TZ)
    n = now.astimezone(_SH_TZ)
    if n.minute % 5 != 0:
        return False
    hm = n.hour * 60 + n.minute
    day = (545 <= hm <= 615) or (635 <= hm <= 690) or (815 <= hm <= 900)
    night = (1265 <= hm <= 1439) or (0 <= hm <= 150)
    return bool(day or night)


#: 已知「源分钟在收盘桶处不再推进」的会话收盘边界（Asia/Shanghai, 当日 HH:MM）。
#: 10:15 日盘小节休市 / 11:30 上午收盘（午休）/ 15:00 日盘收盘 / 02:30 夜盘最晚收盘。
#: CL-20261225-15：这些桶上 akshare 分钟源停在上一根，等待 75 s 必然 fail-loud；
#: 只对这些确定边界启用快退，其余时点（如 09:25 / 23:10）仍保留 fail-loud。
SESSION_CLOSE_BOUNDARIES: dict[int, str] = {
    2 * 60 + 30: "夜盘收盘（02:30）",
    10 * 60 + 15: "日盘小节休市（10:15）",
    11 * 60 + 30: "上午收盘/午休（11:30）",
    15 * 60: "日盘收盘（15:00）",
}


def is_session_close_boundary(now: datetime | None = None) -> bool:
    """当前墙钟是否为「源分钟不再推进」的会话收盘 5m 桶终点。

    仅用于闭合桶等待的边界快退，不替代 :func:`is_bucket_close_boundary`。
    """
    if now is None:
        now = datetime.now(_SH_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_SH_TZ)
    n = now.astimezone(_SH_TZ)
    if n.minute % 5 != 0:
        return False
    return (n.hour * 60 + n.minute) in SESSION_CLOSE_BOUNDARIES


def describe(now: datetime | None = None) -> str:
    """给日志用的一句话说明（含时段与星期）。"""
    if now is None:
        now = datetime.now(_SH_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_SH_TZ)
    n = now.astimezone(_SH_TZ)
    return f"{n:%F %T %a} window={is_collection_window(n)}"


def is_hourly_collection_allowed(now: datetime | None = None) -> bool:
    """B5 (2026-11-07): gate for the akshare ``hourly_bar`` direct-pull chain.

    Combines two independent checks:

    1. :func:`is_collection_window` -- session window; this already handles the
       Friday-night carry into Saturday 00:00-02:40 and the Sunday shutdown.
    2. During the **day session only**, the authoritative futures calendar via
       :func:`app.data.trade_calendar.is_futures_trading_day` (G4 source =
       ``futures_rule`` + ``cfg_calendar_seed_meta.seeded_through``).

    Night-session bars are deliberately NOT calendar-gated: a Fri 21:00 or
    Sat 01:00 bar belongs to the *next* trading day, so its calendar date is
    not its trade date.  Gating those by ``date()`` would silently drop all
    night bars (a correctness regression far worse than a ghost bar).

    ``strict=False`` is intentional: dates beyond ``seeded_through`` are
    "unknown", and the calendar module logs a warning then falls back to
    weekday.  ``seed_futures_rule.py`` advances the boundary daily.
    """
    if not is_collection_window(now):
        return False
    n = now or datetime.now(_SH_TZ)
    if n.tzinfo is None:
        n = n.replace(tzinfo=_SH_TZ)
    n = n.astimezone(_SH_TZ)
    if DAY_START <= n.time() <= DAY_END:
        from app.data.trade_calendar import is_futures_trading_day
        return bool(is_futures_trading_day(n.date(), strict=False))
    return True

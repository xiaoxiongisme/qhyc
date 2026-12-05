# -*- coding: utf-8 -*-
"""5m 指标层：EMA21/60 + MACD12/27/9 + Wilder ATR14 + 日线方向门（CL-20261121-04）。

与本地研究基线 `bt_engine.prepare_base` 逐口径对齐，但**不 import 研究目录**：
* EMA 用递推 ``alpha=2/(n+1)``（与 pandas ewm(span=n, adjust=False) 等价）；
* MACD = EMA12 - EMA27，DEA = EMA(MACD,9)，hist = DIF - DEA；
* ATR 用 Wilder 平滑；
* 日线方向只取**严格早于该 5m bar 交易日**的最后一根日线（防前视），
  夜盘 00:00–03:00 归前一交易日。
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

#: CL-20261130-02 · 生产库 bar_5m.bucket 是 timestamptz，但 barstore 经
#: ``pd.read_sql`` 读回会被 pandas 归一成 ``datetime64[ns, UTC]``（实测：
#: DB ``2026-11-27 23:00+08 close=8781`` → barstore ``15:00+00 close=8781``）。
#: 研究脚本用 cursor.fetchall() 拿 +08 的 Python datetime，再 tz_localize(None)
#: 得到**北京墙钟**。两边都叫 dt，但 .dt.hour 差 8 小时——正是生产把
#: 「白盘 9–15」扫成北京 17–23 的根因。统一在本层归一为北京墙钟 naive。
BEIJING_TZ = "Asia/Shanghai"


def beijing_naive(values) -> pd.Series:
    """把 aware UTC 时间戳归一成北京墙钟 naive；naive 输入逐字保留（研究侧口径）。

    生产侧 ``barstore.load`` 返回 aware UTC；研究侧 ``prod_combo_research``
    传入的已是 naive 北京墙钟。此函数必须同时兼容两者，否则一旦用于研究
    入口就会把回测时段整体平移 8 小时。
    """
    s = values if isinstance(values, pd.Series) else pd.Series(values)
    s = pd.to_datetime(s)
    if isinstance(s.dtype, pd.DatetimeTZDtype):
        return s.dt.tz_convert(BEIJING_TZ).dt.tz_localize(None)
    return s


DEFAULT_CFG: dict[str, Any] = {
    "ema_fast": 21, "ema_slow": 60,
    # MACD 12/27/9：两族统一口径。研究侧 prod_combo_research 的
    # attach_indicators 用的就是 12/27，S2_PRESET 亦为 12/27；
    # 早期注释里「S2 用 12/26」是 hist_momentum 方案（CL-20261128-01）的残留，
    # 该方案已由 CL-20261129-02 废弃，CL-20261129-09 更正注释。
    "macd_fast": 12, "macd_slow": 27, "macd_signal": 9,
    "atr_n": 14, "daily_ema_fast": 20, "daily_ema_slow": 60,
    "hist_th": 0.10, "session": (9, 15),
    "risk_r": 500.0, "sl_atr": 3.0, "tp_atr": 4.5,  # CL-20261128-01：TP 2.5R→1.5R
    "families": ("trend_pullback", "macd_cross"),
    # CL-20261129-09 · 全池并发上限（None=不限）。白盘作业不设限，行为逐字不变。
    "max_open": None,
    # CL-20261129-17 · 信号时效门：信号所在 bar 距「ctx 末根」最多几根。
    # 缺了这道门时，sigs[-1] 会把几周前的旧信号当成本轮信号反复下单（靠
    # 订单幂等与 plan.signal_id UNIQUE 兜住才没重复建仓），并把旧信号建成
    # 无人看管的裸仓。2 根 bar = 10 分钟：容得下数据延迟一轮。
    "max_signal_age_bars": 2,
    # opt-in S2 能力：默认关闭，仅 S2_PRESET 打开。
    "atr_rank_min": None,       # >0 时启用 atr_pct_rank 高波动门
    "limit_off_atr": 0.0,       # >0 时限价单挂 close-dir*off*atr（研究 off=0.3）
    "limit_wait": 1,            # 限价成交等待根数（研究 wait=2）
}

# CL-20261129-02 · S2 口径改成「最终策略」：W_TREND(trend_pullback) + next_open
# + EVX(1.75ATR 初损 / 2ATR 吊灯 / 1ATR 保本、无止盈)，跑白名单全 38 品种。
# 研究出处：prod_combo_research.py 216 组原子规则对拍的收益/回撤最优配置
#   W_TREND|NO|EVX：IS +92,617 / OOS +112,399 / 回撤 7,588 / Calmar 5.12。
# 用户 2026-11-29 拍板：取消原 EB 夜盘动能独有口径，S2 以最终策略为唯一口径观察。
# 与默认白盘两族（W_UNION + 固定止盈）的差异仅在：只要 trend_pullback 族 + EVX 离场。
S2_PRESET: dict[str, Any] = {
    "ema_fast": 21, "ema_slow": 60,
    "macd_fast": 12, "macd_slow": 27, "macd_signal": 9,
    "atr_n": 14, "daily_ema_fast": 20, "daily_ema_slow": 60,
    "hist_th": 0.10, "session": (9, 15),
    "risk_r": 500.0,
    "families": ("trend_pullback",),
    # EVX 离场（no fixed TP）；这些字段供 engine/exit_executor 走吊灯+保本分支。
    "sl_atr": 1.75, "tp_atr": None,
    "trail_atr": 2.0, "be_atr": 1.0, "exit_mode": "evx",
    # CL-20261206-03：显式固定回测原有 240 根 TIME，避免依赖 engine 隐式默认。
    "max_bars": 240,
    "limit_off_atr": 0.0, "limit_wait": 1,
    # CL-20261205-05：回测成交口径显式化；生产 SIM 用 MARKET + 同档不利滑点贴近。
    "fill_mode": "next_open", "slip_ticks": 1.0,
    "atr_rank_min": None,
    # CL-20261129-09 · 全池并发上限：同时在场 ≤ 10 笔。
    # 依据（生产库只读回放 2020-01~2026-11）：无上限时峰值并发 9 笔、
    # 峰值保证金 173,421 元；cap=10 历史零扣减（2068/2068 笔、100.0% 净利），
    # cap=8 损失 869 元（99.6%）。故 10 是「不牺牲历史收益的最坏情形硬边界」：
    # 单笔 R=500，10 笔同向全损 = 5,000 元 ≈ 0.83% 权益；38 品种静态保证金
    # 29.7 万的风险敞口被压到实测 17.3 万量级。
    # 前情：唯一既有池闸 five_min_pool_position_enabled 语义是「整池 1 笔」，
    # 与 38 品种并行直接冲突，故长期关闭 ⇒ 此前实际无任何上界。
    "max_open": 10,
    # CL-20261129-17 · 信号时效门（同 DEFAULT_CFG 语义，显式写死便于守卫断言）。
    "max_signal_age_bars": 2,
}

# CL-20261129-02 · S2 品种门：白名单全 38 品种（888 主连）。
# 与原口径（EB 独有）隔离；调用方通过 symbols 注入，守卫钉死此常量。
S2_SYMBOLS: tuple[str, ...] = (
    "A888", "AO888", "AP888", "BR888", "BU888", "C888", "CF888", "EB888",
    "EG888", "FG888", "FU888", "HC888", "I888", "JD888", "JM888", "L888",
    "M888", "MA888", "OI888", "P888", "PF888", "PK888", "PP888", "PX888",
    "RB888", "RM888", "SA888", "SF888", "SH888", "SI888", "SM888", "SP888",
    "SR888", "SS888", "TA888", "UR888", "V888", "Y888",
)


def ema(x: np.ndarray, n: int) -> np.ndarray:
    x = np.asarray(x, dtype=float)
    out = np.full(len(x), np.nan)
    if len(x) == 0:
        return out
    alpha = 2.0 / (n + 1.0)
    seed = x[0]
    out[0] = seed
    for i in range(1, len(x)):
        v = x[i]
        seed = (v * alpha + seed * (1 - alpha)) if np.isfinite(v) else seed
        out[i] = seed
    return out


def wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int = 14) -> np.ndarray:
    high, low, close = (np.asarray(a, dtype=float) for a in (high, low, close))
    m = len(close)
    out = np.full(m, np.nan)
    if m <= n:
        return out
    tr = np.empty(m)
    tr[0] = high[0] - low[0]
    for i in range(1, m):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]),
                    abs(low[i] - close[i - 1]))
    prev = float(np.nanmean(tr[1:n + 1]))
    out[n] = prev
    for i in range(n + 1, m):
        prev = (prev * (n - 1) + tr[i]) / n
        out[i] = prev
    return out


def trading_date(ts: pd.Timestamp) -> pd.Timestamp:
    """夜盘跨零点归前一自然日；白盘（本策略只用 9–15）不变。

    CL-20261130-02：入参可能仍是 aware UTC（直接调本函数时），先按北京
    墙钟解释再判小时，避免用 UTC 小时把北京 09:05–10:55 归到前一交易日。
    """
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert(BEIJING_TZ).tz_localize(None)
    d = t.normalize()
    return d - pd.Timedelta(days=1) if t.hour < 3 else d


def attach_indicators(bars: pd.DataFrame, daily: pd.DataFrame,
                      cfg: dict[str, Any] | None = None) -> pd.DataFrame:
    """返回带指标的副本；调用方的原始 DataFrame 不被修改。"""
    p = dict(DEFAULT_CFG)
    if cfg:
        p.update(cfg)
    d = bars.copy().reset_index(drop=True)
    for col in ("open", "high", "low", "close"):
        d[col] = pd.to_numeric(d[col], errors="coerce").astype(float)
    d = d.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    if d.empty:
        return d
    # CL-20261130-02 · 唯一归一入口：之后 session/daily_dir/Signal.dt/
    # watch_row.bar_ts 全部使用北京墙钟，与研究回测逐口径一致。
    if "dt" in d:
        d["dt"] = beijing_naive(d["dt"])
    c = d["close"].to_numpy(float)
    ef = ema(c, p["ema_fast"])
    es = ema(c, p["ema_slow"])
    dif = ema(c, p["macd_fast"]) - ema(c, p["macd_slow"])
    dea = ema(dif, p["macd_signal"])
    d["ema_f"], d["ema_s"] = ef, es
    d["dif"], d["dea"], d["hist"] = dif, dea, dif - dea
    d["atr"] = wilder_atr(d["high"].to_numpy(), d["low"].to_numpy(), c, p["atr_n"])

    # CL-20261128-01 · S2 opt-in 特征：均 causal（只用当日及更早 bar）。
    # session 用研究口径 hour>=20→night / <12→am / 其余→pm（raw_features.py）；
    # 与 trading_date（夜盘跨零点归前一日）是两套语义，勿混用。
    hours = pd.to_datetime(d["dt"]).dt.hour.to_numpy()
    d["session"] = np.where(hours >= 20, "night",
                            np.where(hours < 12, "am", "pm"))
    # hist_atr_raw = hist/atr（无方向，研究 labeled_features 口径）；
    # hist_up010 = 当根 >0.10 且前根 <=0.10。
    a = d["atr"].to_numpy(float)
    d["hist_atr_raw"] = d["hist"].to_numpy(float) / np.maximum(a, 1e-9)
    # atr_pct_rank = 过去 50 根 atr/close 分位（含当根，w<=cur 的比例），
    # 完全复现 raw_features.build 的 causal 定义。
    atr_pct = a / np.maximum(c, 1e-9)
    rank = np.full(len(d), np.nan)
    for i in range(59, len(d)):
        w = atr_pct[i - 49:i + 1]
        rank[i] = float((w <= atr_pct[i]).mean())
    d["atr_pct_rank"] = rank

    if daily is None or daily.empty:
        d["daily_dir"], d["daily_pos"], d["tdate"] = 0, -1, None
        return d
    dc = pd.to_numeric(daily["close"], errors="coerce").to_numpy(float)
    dcol = "date" if "date" in daily.columns else (
        "trade_date" if "trade_date" in daily.columns else "dt")
    ddates = pd.to_datetime(daily[dcol]).to_numpy(dtype="datetime64[ns]")
    d_f = ema(dc, p["daily_ema_fast"])
    d_s = ema(dc, p["daily_ema_slow"])
    dd = np.zeros(len(dc), dtype=np.int8)
    dd[(dc > d_s) & (d_f > d_s)] = 1
    dd[(dc < d_s) & (d_f < d_s)] = -1
    tdates = np.array([trading_date(pd.Timestamp(t)).to_datetime64() for t in d["dt"]],
                      dtype="datetime64[ns]")
    # side='left' ⇒ 只取严格早于本交易日的日线；当日未收盘不会提前入模。
    pos = np.searchsorted(ddates, tdates, side="left") - 1
    d["daily_dir"] = np.where(pos >= 0, dd[np.clip(pos, 0, None)], 0).astype(np.int8)
    d["daily_pos"] = pos
    d["tdate"] = tdates
    return d

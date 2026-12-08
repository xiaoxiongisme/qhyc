# -*- coding: utf-8 -*-
"""V5X.3 DailyCtx 数据供给 — CL-20261108-22 / C2。

V5X 的 ``SymbolEngine`` 只认 ``DailyCtx``，不自己查库。本模块负责把 qhyc 的
K 线与基本面数据翻译成 ``DailyCtx``，并明确标注每一项的口径来源。

五项上下文
----------
| 字段 | 口径（``gate_lag=0``，即回测口径） | 前视 |
|---|---|---|
| ``hvol`` | **当日**日振幅 > 该品种 250 日 80 分位（阈值 shift(1)，min_periods=60） | **有** |
| ``member_z`` | top20 净持仓（多−空）的**时序 z**，60 期窗，**lag=1 日** | 无 |
| ``blocked`` | **当日**簇等权日对数收益绝对值 > 3σ(250d) | **有** |
| ``sess_last_hours`` | 每个交易日最后一根 bar 的小时集合 | 无 |
| ``regime`` / ``vol_z`` | **当日**日已实现波动（60m 对数收益 std）分位分层 | **有**（frozen 另含全样本分位前视） |

★★ ``gate_lag=1``（t-1 口径）—— **小时级实盘的唯一可复现口径**

三道日频门（hvol / blocked / regime）统一改为只吃 **≤ T-1** 的日线聚合，
全天恒定，任何整点都能算。``gate_lag=0`` 是回测复现口径，**盘中无法复现**。

⚠️ 2026-11-08 实测纠错：旧版本文档写「hvol 用昨日振幅、无前视」是**错的**。
``_hvol_flags`` 里的 ``shift(1)`` 只作用于**分位阈值**，不作用于振幅本身，
判定式为 ``amp_T > q80(amp[..T-1])`` —— 用的仍是**当日**振幅（合成序列实测：
只有末日振幅极大时 flag 即为 True）。三道门在 ``gate_lag=0`` 下**全部**含当日信息。

★ 两个必须知道的坑
------------------
1. **member_z 不是 `factor_value.member_net_z`**：那是 ``groupby(trade_date)``
   的横截面 z（品种间排序），当单品种择时门用会 100% 误杀（CL-20261108-20）。
   而且它的 raw 是 **top5** 净持仓，V5X 的 M5 门要的是 **top20**。本模块直接
   从 ``member_position_rank_summary`` 自算 top20 时序 z，不复用该因子。
   （`member_net_ts_z` 解决的是「z 类型」；top5/top20 是另一层口径差异。）

2. **regime 的 frozen 标定含前视**：V5X 的 ``regime_table.csv`` 用**全样本**
   分位数（q33/q66）与全样本均值/std 计算 vol_z，并且用**当日**已实现波动
   判定当日体制。要点是它只影响「极端高波禁开仓」这条尾部门控，不参与方向，
   但严格来说仍是样本内信息。故本模块提供两种模式：
     · ``"frozen"``（默认）= 复现 V5X.3 冻结口径，**报告必须标注含前视**；
     · ``"strict"`` = expanding 分位 + 前一日 regime，无前视，供稳健性对照。

交易日归属
----------
V5X 的 ``td_assign``：夜盘（``hour >= 18``）归**次一交易日**。qhyc 的 bar bucket
是收盘时刻（夜盘 21:00/23:00/次日凌晨），故本模块用官方 ``futures_rule`` 的
开市日序列做 ``searchsorted``，而不是简单 +1 天（否则周五夜盘会落到周六）。
CL-20261206-04：旧 ``public.trade_calendar`` 已停更，且缺下一交易日时禁止钳到旧日期。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text

from app.core.logging import logger
from app.data.barstore import variety_spec
from app.data.cost import CostNotFoundError, fee_per_lot
from app.strategies.v5x.engine import CLUSTER, CostCfg, DailyCtx

__all__ = ["V5XMarketData", "load_market_data", "build_ctx", "build_cost"]

#: 夜盘起点小时：>= 该小时的 bar 归次一交易日（与 V5X td_assign 一致）。
NIGHT_START_HOUR = 18
#: hvol：日振幅 250 日分位
HVOL_Q = 0.80
HVOL_WIN = 250
HVOL_MIN = 60
#: 簇冲击：|簇等权日收益| > K σ(250d)
CLUSTER_SHOCK_K = 3.0
CLUSTER_SHOCK_WIN = 250
CLUSTER_SHOCK_MIN = 60
#: M5 会员净持仓时序 z
MEMBER_Z_TOPN = 20          # ★ top20，不是 factor_value 的 top5
MEMBER_Z_WIN = 60
#: 与 ``v5x_on_qhyc.py`` 的 ``min_periods=max(20, win//2)`` 对齐（=30），
#: 否则新品种上市初期会多出几期 z，信号与历史消融数字不可比。
MEMBER_Z_MIN = 30


@dataclass
class V5XMarketData:
    """一次装载、多品种复用的市场数据容器。"""

    src: str
    bars: dict[str, pd.DataFrame] = field(default_factory=dict)
    hvol: dict[str, dict[Any, bool]] = field(default_factory=dict)
    blocked: dict[str, set] = field(default_factory=dict)
    member_z: dict[str, tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)
    regime: dict[tuple[str, Any], tuple[int, float]] = field(default_factory=dict)
    sess_last_hours: dict[str, frozenset] = field(default_factory=dict)
    open_days: np.ndarray = field(default_factory=lambda: np.array([], dtype="datetime64[D]"))
    diagnostics: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------- 交易日历
def _seeded_through(session) -> date | None:
    """已播种截止日（``cfg_calendar_seed_meta``，迁移 031）。缺失/异常返回 None。

    语义来自 ``app/data/trade_calendar.py``：``futures_rule`` 只记**交易日**，
    「无行」二义（休市 or 未来未播种），必须靠这个边界区分。
    """
    try:
        v = session.execute(text(
            "SELECT value FROM cfg_calendar_seed_meta WHERE key='seeded_through'"
        )).scalar()
    except Exception:  # noqa: BLE001 —— 迁移 031 未应用时退化
        return None
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _open_day_set(session, start: date, end: date,
                  bar_days: Any = ()) -> tuple[set, list]:
    """开市日集合 + 由 bar 证据补入的日期（升序）。

    ``futures_rule`` 兼任「规则表」与「日历」，而它的当日行由 akshare 逐日发布
    （``seed_futures_rule`` 每日 08:00 播种）。上游一旦延迟/漏发，日历就缺当日，
    夜盘 bar 的 td 归属随即 fail-loud —— 2026-12-07 实证（CL-20261207-03）：

      * ``akshare.futures_rule(date='20261207')`` 抛 ``No tables found``，表止于 12-04；
      * 12-04 夜盘（21:00~次日 01:00）的下一交易日 12-07 不在日历里；
      * ``assign_td`` 抛错 → ``v5x_scan`` 全天 13 次 failed、``v5x_close_scan`` 4 次、
        ``v5x_hourly_brief`` 4 次，而 12-07 明明是交易日（bar 已到 15:00）。

    修补口径（**只用证据、不猜未来**）：
      ① 有 bar 且**非周末**的日期，若超出 ``seeded_through``，视为交易日并入日历
         ——「该日有成交 bar」是数据事实，比规则表的发布节奏更可靠；
      ② ``seeded_through`` 之内的缺行仍按官方语义「确定休市」，不被 bar 证据覆盖；
      ③ 周末一律拒绝入历：周末无期货交易是公理，脏 bar（实测 2026-12-05 周六有
         4 根 AO/SS 跨零点夜盘尾段，bucket 落自然日周六）不得把日历推开一天；
      ④ 仍无法归属的夜盘 bar 继续 fail-loud（不引入「周一~周五」猜测）。
    """
    rows = session.execute(text("""
        SELECT DISTINCT trade_date FROM public.futures_rule
        WHERE trade_date >= :a AND trade_date <= :b
        ORDER BY trade_date
    """), {"a": start - timedelta(days=30), "b": end + timedelta(days=30)}).all()
    if not rows:
        raise ValueError(
            f"[fail-loud] futures_rule 交易日历为空：{start} ~ {end}；"
            "拒绝用旧 trade_calendar 或工作日猜测夜盘归属")
    days = {r[0] for r in rows}
    seeded = _seeded_through(session)
    synth: list = []
    # ⑤ 独立交易日历源（CL-20261208-09）：assign_td 只需要「日期存在性」，不应被
    #    合约规则表的发布节奏绑架（规则源 2026-12-08 直至 21:47 才发布 12-09，
    #    20:45 的最后一个补种窗口仍拿不到）。l3_ref.trade_date_calendar 由
    #    seed_futures_rule 每窗口同步（sina 源，发布时点远早于规则源）。
    #    仅并入 seeded_through 之后的日期：官方已确认区间内 futures_rule 是
    #    唯一权威（节假日判定以它为准），日历源绝不反客为主。
    try:
        cal_rows = session.execute(text("""
            SELECT trade_date FROM l3_ref.trade_date_calendar
            WHERE trade_date >= :a AND trade_date <= :b
        """), {"a": start - timedelta(days=30), "b": end + timedelta(days=30)}).all()
    except Exception:  # noqa: BLE001 —— 迁移 106 未应用时退化为原行为（守卫钉接线）
        cal_rows = []
    for d in {r[0] for r in cal_rows}:
        if d.weekday() >= 5:            # ③ 周末永不入历（防脏源，同 bar 证据）
            continue
        if seeded is not None and d <= seeded:   # ② 官方已确认区间：规则表为准
            continue
        if d not in days:
            days.add(d)
            synth.append(d)
    synth = sorted(set(synth))
    for d in bar_days or ():
        if d.weekday() >= 5:            # ③ 周末永不入历
            continue
        if seeded is not None and d <= seeded:   # ② 已确认区间：官方没说开市就是休市
            continue
        if d not in days:
            days.add(d)
            synth.append(d)
    if synth:
        logger.warning(
            "[v5x] 日历缺日已补齐 {}（futures_rule/seeded_through 止于 {}；"
            "来源=独立交易日历 l3_ref.trade_date_calendar 或 bar 证据；"
            "CL-20261207-03/20261208-09）", [str(x) for x in sorted(synth)], seeded)
    return days, sorted(synth)


def load_open_days(session, start: date, end: date,
                   bar_days: Any = ()) -> np.ndarray:
    """取官方开市日序列；日历不可用时 fail-loud，绝不退回停更的股票日历。

    ``bar_days``：本批实际有 bar 的自然日（``load_market_data`` 已取过 bars 时传入），
    用于在「规则表当日未发布」时以数据证据补齐（见 ``_open_day_set``）。
    """
    days, _ = _open_day_set(session, start, end, bar_days)
    return np.array([np.datetime64(d, "D") for d in sorted(days)])


def assign_td(buckets: pd.Series, open_days: np.ndarray) -> np.ndarray:
    """把 bar 的收盘时刻映射到交易日（夜盘 >=18:00 归下一交易日）。

    夜盘找不到下一官方交易日时 fail-loud；日盘只按自然日归属，不依赖日历。
    """
    ts = pd.to_datetime(buckets)
    d = ts.dt.date.to_numpy()
    h = ts.dt.hour.to_numpy()
    day = np.array([np.datetime64(x, "D") for x in d])
    night = h >= NIGHT_START_HOUR
    if not night.any():
        return day
    if not len(open_days):
        raise ValueError("[fail-loud] 夜盘 bar 需要官方交易日历，但 open_days 为空")
    need = day[night] + np.timedelta64(1, "D")
    idx = np.searchsorted(open_days, need, side="left")
    missing = idx >= len(open_days)
    if missing.any():
        sample = pd.Timestamp(day[night][missing][0]).date()
        raise ValueError(
            f"[fail-loud] 官方交易日历未覆盖 {sample} 的夜盘下一交易日"
            f"（已并入 bar 证据仍无解）；拒绝钳到旧日期（请补 futures_rule）")
    mapped = day.copy()
    mapped[night] = open_days[idx]
    return mapped


# ---------------------------------------------------------------- 取数
_SQL_BA = text("""
SELECT b.symbol, b.bucket, b.open, b.high, b.low, b.close, b.volume,
       COALESCE(r.close, b.close - b.adj_offset) AS raw_c
FROM l2_adj.bar_60m_ba b
LEFT JOIN l1_mkt.bar_60m r ON r.symbol = b.symbol AND r.bucket = b.bucket
WHERE b.symbol = ANY(:syms) AND b.bucket >= :a AND b.bucket < :b
ORDER BY b.symbol, b.bucket
""")

_SQL_RAW = text("""
SELECT symbol, bucket, open, high, low, close, volume, close AS raw_c
FROM l1_mkt.bar_60m
WHERE symbol = ANY(:syms) AND bucket >= :a AND bucket < :b
ORDER BY symbol, bucket
""")


#: 单次 SQL 的品种批大小。生产库 ``/dev/shm`` 只有 64MB（docker 默认），
#: 38 品种 × 12 年一次 JOIN 会把并行 worker 的 shm 段撑爆：
#: ``could not resize shared memory segment ... No space left on device``。
#: 分批 + 关并行是最小代价的解法（实测 2026-11-08）。
_BAR_BATCH = 8


def _load_bars(session, symbols: list[str], start: date, end: date,
               src: str) -> pd.DataFrame:
    sql = _SQL_BA if src in ("bar_60m_ba", "ba", "back_adj") else _SQL_RAW
    cols = ["symbol", "bucket", "open", "high", "low", "close", "volume", "raw_c"]
    try:
        # SET LOCAL 只影响当前事务；并行 worker 的 shm 申请是这次 DiskFull 的真凶
        session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
    except Exception:                                        # noqa: BLE001
        pass                                                 # 只读副本上可能无权
    frames: list[pd.DataFrame] = []
    for i in range(0, len(symbols), _BAR_BATCH):
        chunk = list(symbols[i:i + _BAR_BATCH])
        rows = session.execute(sql, {"syms": chunk, "a": start,
                                     "b": end}).fetchall()
        if rows:
            frames.append(pd.DataFrame(rows, columns=cols))
    if not frames:
        return pd.DataFrame(columns=cols)
    df = pd.concat(frames, ignore_index=True)
    for c in ("open", "high", "low", "close", "volume", "raw_c"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    return df


# ---------------------------------------------------------------- 日线派生
def _daily_frame(bars: pd.DataFrame, open_days: np.ndarray) -> pd.DataFrame:
    """按 (symbol, 交易日) 聚合出日振幅与日已实现波动。

    ★★ 一律先反解回真实价再聚合（2026-11-08 修，CL-20261108-25）：
      ``l2_adj.bar_60m_ba`` 是**等差**后复权（BA = 真实 + offset），偏移累积可达
      上万点，全库有 **23,940 根** ``close <= 0``（FB888 35.2% / CJ888 33.2% /
      RU888 32.5% / LH888 13.8% / JD888 8.5% / RB888 3.1%）。但本函数原来正在
      那个空间做两类**比例**运算，两者都错：
        · ``amp = (hh - ll) / c`` —— ``c < 0`` 时**符号翻转**，hvol 的
          「振幅是否超 80 分位」判据整体反向；
        · ``lret = log(c / c.shift(1))`` —— 加性偏移下 ``log((r+k)/(r'+k))``
          ≠ ``log(r/r')``，收益率是比例概念、**没有平移不变性**，且有负价除零。
      等差后复权的平移不变量只有**差值**（EMA / ATR / 枢轴 / 点数），所以
      信号空间留在 BA，日频派生必须回真实价。``app/data/back_adjust.py``
      docstring 原文即：「回测侧应只用点数、不做除法」。
      实现上 ``high/low`` 与 ``close`` 同量平移，减同一个 ``off`` 即可，无需改 SQL。

    ★ ``td`` 一律落成 ``datetime.date``（不是 Timestamp / datetime64）：
      下游 ``hvol`` / ``blocked`` / ``regime`` 都是「date 作 key 的 dict」，
      类型不一致会让查表恒 miss —— 三道门全部静默失效且不报错。
      2026-11-08 实测踩过：三组不同配置跑出**完全相同**的 8,916 笔 / +249,726。
    """
    off = (bars["close"] - bars["raw_c"]).reset_index(drop=True)
    df = pd.DataFrame({
        "symbol": bars["symbol"].reset_index(drop=True),
        "bucket": bars["bucket"].reset_index(drop=True),
        "high": bars["high"].reset_index(drop=True) - off,
        "low": bars["low"].reset_index(drop=True) - off,
        "close": bars["raw_c"].reset_index(drop=True),
    })
    df["td"] = assign_td(df["bucket"], open_days)
    df["td"] = pd.to_datetime(df["td"]).dt.date
    # 换月根：同品种相邻 bar 的偏移发生变化 → 该根收益含换月跳空，必须剔除
    df["roll"] = (off.groupby(df["symbol"]).diff().abs() > 1e-9).to_numpy(bool)
    g = df.groupby(["symbol", "td"], sort=True)
    out = g.agg(hh=("high", "max"), ll=("low", "min"),
                c=("close", "last")).reset_index()
    out["amp"] = (out["hh"] - out["ll"]) / out["c"].replace(0, np.nan)
    # 日已实现波动 = 当日 60m 对数收益 std（真实价；换月根置 NaN 不污染 sigma）
    lr = np.log(df["close"] / g["close"].shift(1)).where(~df["roll"])
    vol = (df.assign(lr=lr).groupby(["symbol", "td"], sort=True)["lr"]
             .std().reset_index(name="vol"))
    out = out.merge(vol, on=["symbol", "td"], how="left")
    # 日对数收益（簇冲击用）：真实收盘比，整日含换月根则该日置 NaN
    out = out.sort_values(["symbol", "td"])
    day_roll = g["roll"].any().reset_index(name="roll")
    out = out.merge(day_roll, on=["symbol", "td"], how="left")
    out["lret"] = np.log(out["c"] / out.groupby("symbol")["c"].shift(1))
    out.loc[out["roll"].fillna(False).to_numpy(bool), "lret"] = np.nan
    return out.drop(columns=["roll"])


def _hvol_flags(daily: pd.DataFrame, lag: int = 0) -> dict[str, dict[Any, bool]]:
    """日振幅 > 该品种 250 日 80 分位 → 当日禁开仓。

    ``lag=0``（回测口径）：判定用**当日**振幅，阈值取到 T-1（复现 V5X.3，含前视）。
    ``lag=1``（t-1 口径）：判定用 T-1 振幅，阈值取到 T-2，全天恒定、无前视。

    ⚠ 注意 ``shift(1)`` 的位置：旧实现把 shift 只加在阈值上，于是
    ``flag_T = amp_T > q80(..T-1)`` 仍是**当日**判定。这里把 shift 同时作用到
    振幅与累计窗口，两条口径才真正分开。
    """
    out: dict[str, dict[Any, bool]] = {}
    for sym, g in daily.groupby("symbol", sort=False):
        g = g.sort_values("td")
        a = g["amp"].shift(lag)
        q = a.rolling(HVOL_WIN, min_periods=HVOL_MIN).quantile(HVOL_Q).shift(1)
        flag = (a > q).fillna(False)
        out[sym] = dict(zip(g["td"], flag.to_numpy(bool)))
    return out


def _cluster_shock(daily: pd.DataFrame, lag: int = 0) -> dict[str, set]:
    """簇等权日对数收益 |·| > 3σ(250d) → 该簇当日封禁。

    ``lag=0`` 用当日收益判当日（含前视）；``lag=1`` 用 T-1 收益与 T-1 前阈值。
    """
    g = daily.sort_values(["symbol", "td"]).copy()
    # lret 由 _daily_frame 在**真实价**空间算好（换月日已置 NaN）；
    # 这里不再自己取 log —— 那会在 BA 偏移空间做无意义的比例运算。
    if "lret" not in g.columns:
        raise ValueError(
            "_cluster_shock 需要 _daily_frame 产出的 lret 列（真实价、换月日已置 NaN）；"
            "自己用 daily['c'] 取 log 会在 BA 偏移空间做比例运算（CL-20261108-25）")
    g["cl"] = g["symbol"].map(
        lambda x: CLUSTER.get(x[:-3] if x.endswith("888") else x))
    out: dict[str, set] = {}
    for cl, sub in g.dropna(subset=["cl"]).groupby("cl"):
        rr = sub.pivot_table(index="td", columns="symbol", values="lret").mean(axis=1)
        r = rr.shift(lag)
        sd = r.rolling(CLUSTER_SHOCK_WIN, min_periods=CLUSTER_SHOCK_MIN).std()
        flag = (r.abs() > CLUSTER_SHOCK_K * sd).fillna(False)
        out[str(cl)] = set(rr.index[flag.to_numpy(bool)])
    return out


def _regime_table(daily: pd.DataFrame, mode: str,
                  lag: int = 0) -> dict[tuple[str, Any], tuple[int, float]]:
    """波动体制：0=低波 1=中波 2=高波；vol_z 为相对该品种自身的 z。

    mode="frozen"：全样本 33/66 分位 + 全样本 mean/std（复现 V5X.3，**含前视**）；
    mode="strict"：expanding 分位 + expanding mean/std，阈值 shift(1)（无阈值前视）；
    ``lag=1``：在 strict 基础上把**参与比较的 vol 本身**再滞后 1 个交易日，
    即 ``rg_T`` 只由 vol[..T-1] 决定 —— 小时级实盘可用。``frozen`` 不支持 lag。
    """
    if mode not in ("frozen", "strict"):
        raise ValueError(f"未知 regime_mode={mode!r}（只支持 frozen / strict）")
    if lag and mode == "frozen":
        raise ValueError(
            "regime_mode='frozen' 不支持 gate_lag>0：frozen 本身用全样本分位（含前视），"
            "再叠 t-1 只会得到一个既不复现 V5X、也不可实盘的第三种口径")
    out: dict[tuple[str, Any], tuple[int, float]] = {}
    for sym, g in daily.groupby("symbol", sort=False):
        g = g.sort_values("td")
        v = g["vol"].astype(float)
        vv = v if (mode == "frozen" or not lag) else v.shift(lag)
        if mode == "frozen":
            q33 = float(np.nanpercentile(v.dropna(), 33)) if v.notna().sum() >= 30 else np.nan
            q66 = float(np.nanpercentile(v.dropna(), 66)) if v.notna().sum() >= 30 else np.nan
            mu, sd = v.mean(), v.std(ddof=0)
            z = (v - mu) / (sd if sd else np.nan)
        else:
            q33 = v.expanding(min_periods=30).quantile(0.33).shift(1)
            q66 = v.expanding(min_periods=30).quantile(0.66).shift(1)
            mu = v.expanding(min_periods=30).mean().shift(1)
            sd = v.expanding(min_periods=30).std(ddof=0).shift(1)
            z = (vv - mu) / sd.replace(0, np.nan)
        for i, (td, vol) in enumerate(zip(g["td"], vv.to_numpy(float))):
            _q33 = q33.iloc[i] if hasattr(q33, "iloc") else q33
            _q66 = q66.iloc[i] if hasattr(q66, "iloc") else q66
            if not np.isfinite(vol) or not np.isfinite(_q33) or not np.isfinite(_q66):
                rg = 1
            elif vol <= _q33:
                rg = 0
            elif vol >= _q66:
                rg = 2
            else:
                rg = 1
            _z = float(z.iloc[i]) if hasattr(z, "iloc") else float(z)
            out[(sym, td)] = (int(rg), _z if np.isfinite(_z) else 0.0)
    return out


def _sess_last_hours(bars: pd.DataFrame, open_days: np.ndarray) -> dict[str, frozenset]:
    """每个品种「日盘末根 / 夜盘末根」的小时集合（P6 会话末根禁开仓用）。

    ★ 2026-11-09 修正（CL-20261109-10）：旧实现取「每个交易日最后一根 bar 的
      小时」再**跨日取并集**，只要历史上有任意一天该小时是当日最后一根，它就被
      永久视为「会话末根」。而历史数据里有大量残缺日（早年流动性低缺 bar、
      早年时间戳用起始时刻而非结束时刻），于是并集退化成
      ``{9,10,11,13,14,15}``（SF/SM）甚至 ``{9,10,11,13,14,15,23}``（FU）——
      **9:00 / 13:00 是日盘开盘的第一根，却被当成末根禁开仓**。

      实测后果（38 白名单 / 2015-2026 / next_open 口径）：
        · SF888 / SM888 十年**一笔未成交**（并集覆盖整个日盘）；
        · 全池净利 +259,729 → 修正后 +342,152（+82,423，+32%）；
        · 2024 从 −1,016 转 +4,725、2026 从 +7,084 转 +12,228。

      正确语义是「**常态**的会话结束时刻」，不是「历史上出现过的所有末根」：
      按 (交易日, 日盘/夜盘) 分段取末根，再对每个分段取**众数**。得到的
      ``{15}`` / ``{15,23}`` / ``{15,1}``（有色夜盘到 01:00）与产品交易时间
      一一对应，也与冻结版文档里 ``{14} / {14,22}``（起始时刻标记法，差 1 小时）
      同源。

    ⚠ 分段口径：``hour >= 18`` 是「前一自然日晚上、归属下一交易日」的夜盘；
      ``hour <= 3`` 是跨零点后仍属同一交易日的夜盘尾段；其余为日盘。
    """
    df = bars[["symbol", "bucket"]].copy()
    df["td"] = assign_td(df["bucket"], open_days)
    df["td"] = pd.to_datetime(df["td"]).dt.date
    df["hour"] = pd.to_datetime(df["bucket"]).dt.hour
    df["seg"] = np.where((df["hour"] >= 18) | (df["hour"] <= 3), "night", "day")

    last = (df.groupby(["symbol", "td", "seg"], sort=True)["hour"]
              .last().reset_index())
    out: dict[str, frozenset] = {}
    for sym, g in last.groupby("symbol", sort=False):
        hours: set[int] = set()
        for _seg, gg in g.groupby("seg"):
            if len(gg) == 0:
                continue
            # 众数：常态的会话结束时刻。残缺日只会少数派，不会污染结果。
            hours.add(int(gg["hour"].mode().iloc[0]))
        out[sym] = frozenset(hours)
    return out


# ---------------------------------------------------------------- M5 会员 z
def _member_ts_z(session, symbols: list[str], start: date, end: date
                 ) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """top20 净持仓的**时序 z**（严格 lag=1 日，与 V5X M5 门同口径）。

    ⚠ 不复用 ``factor_value.member_net_z``：那是横截面 z 且 raw 用 top5。
    """
    rows = session.execute(text("""
        SELECT symbol, report_date,
               long_open_interest_top20 - short_open_interest_top20 AS net
        FROM l1_mkt.member_position_rank_summary
        WHERE symbol = ANY(:syms) AND report_date >= :a AND report_date <= :b
        ORDER BY symbol, report_date
    """), {"syms": list(symbols),
           "a": start - timedelta(days=400), "b": end}).fetchall()
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["symbol", "report_date", "net"])
    df["net"] = pd.to_numeric(df["net"], errors="coerce").astype(float)
    out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for sym, g in df.groupby("symbol", sort=False):
        g = g.sort_values("report_date")
        if len(g) < MEMBER_Z_WIN + 10:
            continue
        ser = pd.Series(g["net"].to_numpy(float))
        mu = ser.rolling(MEMBER_Z_WIN, min_periods=MEMBER_Z_MIN).mean().shift(1)
        sd = ser.rolling(MEMBER_Z_WIN, min_periods=MEMBER_Z_MIN).std(ddof=0).shift(1)
        z = ((ser - mu) / sd.replace(0, np.nan)).to_numpy(float)
        td = np.array([np.datetime64(x, "D") for x in g["report_date"]])
        out[str(sym)] = (td, z)
    return out


# ---------------------------------------------------------------- 成本
def build_cost(symbol: str, on_date: date, *, contract: str | None = None) -> CostCfg:
    """按 qhyc ``dim_trading_cost`` 的真实费率构造 V5X ``CostCfg``。

    与 ``fusion_backtest`` 同一费率源（交易所 + 券商加收 + 滑点 tick），
    差异只在：V5X 的成本模型把滑点算成 ``slip_price``（价格点数×乘数）而非改写成交价。
    """

    fee_meta: list[Any] = []

    def _side(act: str) -> tuple[float, float, float]:
        tc = fee_per_lot(symbol, act, contract=contract, on_date=on_date)
        fee_meta.append(tc)
        fx = pct = 0.0
        if tc.fee_type == "FIXED":
            fx += tc.exchange_fee_yuan
        elif tc.fee_type == "PCT":
            pct += tc.exchange_fee_yuan / 10000.0
        if tc.broker_markup_type == "FIXED":
            fx += tc.broker_markup_yuan
        elif tc.broker_markup_type == "PCT":
            pct += tc.broker_markup_yuan / 10000.0
        return fx, pct, float(tc.slip_ticks or 0)

    fo, po, st = _side("OPEN")
    fy, py, _ = _side("CLOSE_YEST")
    # CL-20261204-12：CLOSE_TODAY（平今）对多数品种**未在 dim_trading_cost 登记**
    # （实测 166 个动作里仅 81 个有平今费率）。旧代码无条件 `_side("CLOSE_TODAY")`，
    # 无平今费率的品种会抛 CostNotFoundError，导致整个 V5X 回测/实盘在合法品种上崩溃。
    # 正确口径：无平今费率 = 该品种「平今按平昨收费」（交易所不单独收平今），
    # 故 CLOSE_TODAY 回退 CLOSE_YEST 的费率（而非抛错、也非按 0 成本）。
    try:
        ft, pt, _ = _side("CLOSE_TODAY")
    except CostNotFoundError:
        logger.warning(
            f"[v5x.build_cost] {symbol} 无平今(CLOSE_TODAY)费率，回退平昨(CLOSE_YEST)"
            f"（{on_date}）——该品种平今按平昨收费。")
        ft, pt = fy, py
    # CL-20261203-06：tick 必须按 on_date 取（as_of），否则历史回测用当期 tick 算滑点
    # 是前视偏差（大商所 P/Y 2026-04-01 tick 2→1，04-01 前会被低估一半）。费率 _side
    # 已传 on_date，此处 tick/mult 补齐同口径。
    sp = variety_spec(symbol, as_of=on_date)
    tick = float(sp["tick_size"])
    return CostCfg(
        fee_row={"OPEN": (fo, po), "CLOSE_TODAY": (ft, pt), "CLOSE_YEST": (fy, py)},
        slip_price=st * tick,
        mult=float(sp["multiplier"]),
        tick=tick,
        contract=contract,
        fee_as_of=max((x.fee_as_of for x in fee_meta), default=on_date),
        fell_back_to_current=any(x.fell_back_to_current for x in fee_meta),
    )


# ---------------------------------------------------------------- 装载
def load_market_data(session, symbols: list[str], start: date, end: date, *,
                     src: str = "bar_60m_ba",
                     regime_mode: str = "frozen",
                     gate_lag: int = 0) -> V5XMarketData:
    """一次装载 ``symbols`` 在 [start, end) 的全部上下文。

    ``gate_lag=0``：回测复现口径（三道日频门都用**当日**，含前视）。
    ``gate_lag=1``：t-1 口径，三道门只用 ≤ T-1 的日线聚合 —— **小时级实盘专用**。
    """
    if gate_lag not in (0, 1):
        raise ValueError(f"gate_lag 只支持 0 / 1，收到 {gate_lag!r}")
    if gate_lag and regime_mode == "frozen":
        raise ValueError(
            "gate_lag=1 必须配 regime_mode='strict'：frozen 的全样本分位含前视，"
            "两者组合既不复现 V5X、也不可实盘")
    bars = _load_bars(session, symbols, start, end, src)
    # 先取 bars 再定日历：bar 的自然日是「该日确实开市」的硬证据，用于在
    # futures_rule 尚未发布当日时补齐（CL-20261207-03，语义见 _open_day_set）。
    bar_days = (sorted({b.date() for b in pd.to_datetime(bars["bucket"]).dropna()})
                if len(bars) else [])
    day_set, synth = _open_day_set(session, start, end, bar_days)
    open_days = np.array([np.datetime64(d, "D") for d in sorted(day_set)])
    md = V5XMarketData(src=src, open_days=open_days)
    md.diagnostics = {
        "n_bars": int(len(bars)),
        "n_symbols": int(bars["symbol"].nunique()) if len(bars) else 0,
        "calendar_days": int(len(open_days)),
        "calendar_synth_days": [str(x) for x in synth],
        "regime_mode": regime_mode,
        "gate_lag": int(gate_lag),
        "member_z_topn": MEMBER_Z_TOPN,
        "calendar_source": "public.futures_rule",
        # BA 空间健康度：真实价反解依赖 raw_c，缺失会让整行失真；
        # 非正 BA 价是负 log / 符号翻转的来源（CL-20261108-25）
        "n_bad_raw_c": int(bars["raw_c"].isna().sum()),
        "n_ba_nonpos": int((bars["close"] <= 0).sum()),
    }
    if bars.empty:
        return md

    md.bars = {str(s): g.reset_index(drop=True)
               for s, g in bars.groupby("symbol", sort=False)}
    daily = _daily_frame(bars, open_days)
    md.hvol = _hvol_flags(daily, gate_lag)
    md.blocked = _cluster_shock(daily, gate_lag)
    md.regime = _regime_table(daily, regime_mode, gate_lag)
    md.sess_last_hours = _sess_last_hours(bars, open_days)
    md.member_z = _member_ts_z(session, symbols, start, end)
    md.diagnostics["n_member_z_symbols"] = len(md.member_z)
    md.diagnostics["n_blocked_clusters"] = len(md.blocked)
    return md


def build_ctx(md: V5XMarketData, symbol: str, td, *,
              member_z_max_lag_td: int = 1) -> DailyCtx:
    """组装某个交易日的 ``DailyCtx``（只使用 <= T-1 的信息，见模块 docstring）。

    ``td`` 允许传 ``datetime.date`` / ``Timestamp`` / ``datetime64``，内部统一
    归一成 ``datetime.date`` 再查表 —— 供数层的 dict 全部以 date 为 key。
    类型不一致会让三道门（hvol / blocked / regime）恒 miss，而且不报错。
    """
    # ⚠ 判断顺序不能反：``datetime`` 与 ``pd.Timestamp`` 都是 ``date`` 的子类，
    #   先写 ``isinstance(td, date)`` 会把 Timestamp 原样当成 key → 查表 miss。
    if isinstance(td, np.datetime64):
        k = pd.Timestamp(td).date()
    elif isinstance(td, datetime):
        k = td.date()
    elif isinstance(td, date):
        k = td
    else:
        k = pd.Timestamp(td).date()
    if member_z_max_lag_td < 0:
        raise ValueError("member_z_max_lag_td 必须 >= 0")
    z = np.nan
    z_asof = None
    z_ok = False
    avz = md.member_z.get(symbol)
    if avz is not None:
        days, zs = avz
        j = int(np.searchsorted(days, np.datetime64(k, "D"), side="right")) - 1
        if j >= 0:
            z_asof = pd.Timestamp(days[j]).date()
            # 用交易日而不是自然日计龄：周末/长假不会误判报告过期。
            td_idx = int(np.searchsorted(md.open_days, np.datetime64(k, "D"), side="left"))
            if td_idx < 0 or (td_idx < len(md.open_days)
                              and md.open_days[td_idx] != np.datetime64(k, "D")):
                # 非交易日上下文取不晚于 T 的最近交易日作为年龄基准。
                td_idx = int(np.searchsorted(md.open_days, np.datetime64(k, "D"),
                                             side="right")) - 1
            cutoff_idx = td_idx - member_z_max_lag_td
            if len(md.open_days) and td_idx >= 0 and cutoff_idx >= 0:
                cutoff = pd.Timestamp(md.open_days[cutoff_idx]).date()
            elif len(md.open_days):
                # 日历前缘尚无足够历史时只能拒绝，不能凭空证明报告足够新。
                cutoff = None
            else:
                # 仅供无日历的纯单测/旧 fixture；生产 load_market_data 已拒绝空日历。
                cutoff = k - timedelta(days=member_z_max_lag_td + 3)
            fresh = cutoff is not None and cutoff <= z_asof <= k
            candidate = float(zs[j]) if np.isfinite(zs[j]) else np.nan
            if fresh and np.isfinite(candidate):
                z, z_ok = candidate, True
    cl = CLUSTER.get(symbol[:-3] if symbol.endswith("888") else symbol)
    rg, vz = md.regime.get((symbol, k), (None, None))
    return DailyCtx(
        td=k,
        hvol=bool(md.hvol.get(symbol, {}).get(k, False)),
        member_z=z,
        member_z_asof=z_asof,
        member_z_ok=z_ok,
        blocked=bool(cl and k in md.blocked.get(str(cl), set())),
        sess_last_hours=md.sess_last_hours.get(symbol, frozenset()),
        regime=rg,
        vol_z=vz,
        pos_scale=1.0,
    )

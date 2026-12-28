#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""市场温度计开火信号（观察期，只推信号、不接交易）—— CL-20261227-07

定义
----
``mkt_abs5(t)`` = 白名单品种在 60m 桶 t 上「过去 5 根 60m 收益 |r|」的截面均值
                 （= 全市场过去 5 小时平均涨跌幅，小数；1.5% 记作 0.015）。

实证来源（2026-12-27 第八轮「提前抓」假设检验；盘立方 MI 60m，38 品种，443,179 根）：
    mkt_abs5 最高 20% 档 → 未来 5 根（5 小时）内出现 60m L1 流畅段起点的命中率
    31.92%（基准 21.09%，lift 1.51；训练 1.46 / 样本外 1.43）——8 个假设里最稳的一个。
    它是**概率提升**，不是方向、不是交易信号。

阈值（训练期 2017-01-01..2022-12-29、参与品种数 >= MIN_N 的桶；生产库 l1_mkt.bar_60m
      ``<品种>888`` 口径，N_train = 7,491 个桶）
    P80 = 0.014028 → 开火；P90 = 0.017104 → 强开火；< P80 → 熄火。
    分位对照表见 ``_Q101``（0..100 百分位各一点，供 pctile 线性插值）。

推送（用户 2026-12-27 拍板「B+A 都做」）
    ① 每个 60m 桶处理完推一条（样本不足也推，标「未评级」）
    ② 评级状态翻转（熄火↔开火↔强开火）额外一条 🚨
    ③ 每个交易日 15:00 桶处理后一条日结（含观察进度 N/30 交易日）

台账：``ops.mkt_temp_signal``（每个桶一行；供 30 交易日后回测核对）。

边界：**只推信号，不接交易**——不 import 任何 execution / 订单 / 策略模块，
      不写任何交易表，不改任何开关。数据只读 ``l1_mkt.bar_60m`` 与
      ``l3_ref.tradable_variety``。

用法
----
    python scripts/ops/mkt_temp_signal.py --dry-run     # 只算不写库不推送
    python scripts/ops/mkt_temp_signal.py --test-push   # 只发一条通道测试
    python scripts/ops/mkt_temp_signal.py               # 生产：处理未处理桶 + 推送
"""
from __future__ import annotations

import argparse
import math
import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy import text

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

SH = ZoneInfo("Asia/Shanghai")

# ---------------------------------------------------------------- 口径常量（改动须另立 CL）
START_TS = datetime(2026, 12, 28, 0, 0, tzinfo=SH)   # 观察期起点：此前的桶不回补、不推送
MIN_N = 20                                            # 参与品种数下限；低于则视为稀薄桶（未评级）
LOOKBACK = 5                                          # 5 根 60m = 5 小时
READY_DELAY_S = 60                                    # 桶收盘后至少等 60s 再算（让派生链落数）
LATE_ACCEPT_S = 25 * 60                               # 稀薄桶（夜盘后段仅 1~2 品种）等 25 分钟也接受
STALE_S = 6 * 3600                                    # 超过 6 小时的积压桶：只记账、不推送
WINDOW_DAYS = 16                                      # 每次读最近 16 个自然日的 60m 收盘
OBS_TARGET_DAYS = 30                                  # 观察期目标（交易日），用于日结里的进度
TH_FIRE = 0.014028                                    # 训练期 P80
TH_HOT = 0.017104                                     # 训练期 P90

_Q101 = [0.002500, 0.004024, 0.004507, 0.004795, 0.005012, 0.005210, 0.005364, 0.005522,
         0.005662, 0.005791, 0.005896, 0.006019, 0.006143, 0.006245, 0.006344, 0.006458,
         0.006535, 0.006641, 0.006739, 0.006830, 0.006926, 0.007036, 0.007119, 0.007219,
         0.007331, 0.007434, 0.007506, 0.007593, 0.007679, 0.007786, 0.007878, 0.007954,
         0.008042, 0.008132, 0.008216, 0.008323, 0.008406, 0.008514, 0.008598, 0.008702,
         0.008789, 0.008870, 0.008959, 0.009048, 0.009144, 0.009241, 0.009354, 0.009444,
         0.009542, 0.009657, 0.009766, 0.009852, 0.009970, 0.010083, 0.010187, 0.010295,
         0.010418, 0.010544, 0.010659, 0.010767, 0.010870, 0.010984, 0.011113, 0.011260,
         0.011373, 0.011491, 0.011646, 0.011781, 0.011934, 0.012064, 0.012189, 0.012368,
         0.012531, 0.012708, 0.012870, 0.013030, 0.013231, 0.013442, 0.013616, 0.013810,
         0.014028, 0.014252, 0.014477, 0.014757, 0.015016, 0.015309, 0.015543, 0.015847,
         0.016229, 0.016656, 0.017104, 0.017641, 0.018126, 0.018660, 0.019340, 0.020087,
         0.021233, 0.022973, 0.025482, 0.029938, 0.055327]

STATE_CN = {
    "calm": "😴 熄火",
    "fire": "🔥 开火",
    "hot": "🔥🔥 强开火",
    "thin": "⚪ 样本不足（未评级）",
}
RATED = ("calm", "fire", "hot")

WL_SQL = "SELECT variety_code FROM l3_ref.tradable_variety WHERE effective_to IS NULL"

WIN_SQL = """
SELECT b.bucket, b.symbol, b.close::float8 AS close
FROM l1_mkt.bar_60m b
JOIN (SELECT variety_code || '888' AS sym FROM l3_ref.tradable_variety
      WHERE effective_to IS NULL) w ON b.symbol = w.sym
WHERE b.bucket >= (SELECT max(bucket) FROM l1_mkt.bar_60m) - make_interval(days => :days)
"""

LEDGER_SQL = """
SELECT bucket, trade_day, n_sym, mkt_abs5, mkt_breadth, mkt_disp, pctile, state,
       prev_state, flipped, pushed, summary_pushed, obs_day
FROM ops.mkt_temp_signal ORDER BY bucket DESC LIMIT 2000
"""

INS_SQL = text("""
INSERT INTO ops.mkt_temp_signal
    (bucket, trade_day, n_sym, mkt_abs5, mkt_breadth, mkt_disp, pctile, state, prev_state,
     flipped, pushed, push_channel, summary_pushed, obs_day, computed_at)
VALUES
    (:bucket, :trade_day, :n_sym, :mkt_abs5, :mkt_breadth, :mkt_disp, :pctile, :state, :prev_state,
     :flipped, :pushed, :push_channel, :summary_pushed, :obs_day, now())
ON CONFLICT (bucket) DO NOTHING
""")

UPD_SQL = text("""
UPDATE ops.mkt_temp_signal
   SET flipped = :flipped, pushed = :pushed, push_channel = :push_channel,
       summary_pushed = :summary_pushed, pushed_at = now()
 WHERE bucket = :bucket
""")


# ---------------------------------------------------------------- 纯函数（可单测）
def classify(v: float | None) -> str:
    """按训练期分位阈值给出状态。None/NaN → thin。"""
    if v is None or not math.isfinite(v):
        return "thin"
    if v >= TH_HOT:
        return "hot"
    if v >= TH_FIRE:
        return "fire"
    return "calm"


def pctile_of(v: float | None) -> float | None:
    """相对训练期分布的分位（0..100）。越界截断到 [0, 100]。"""
    if v is None or not math.isfinite(v):
        return None
    return round(float(np.interp(v, _Q101, np.arange(101, dtype=float))), 1)


def compute_series(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    """由 (bucket, symbol, close) 长表算每桶 mkt_abs5 / n / breadth / disp，并返回每桶有收盘的品种数。

    口径与阈值标定 SQL 一致：**逐品种**按自身桶序列取 5 根前收盘
    （lag(close,5) OVER (PARTITION BY symbol ORDER BY bucket)）。
    不能用 pivot 全表按行 shift(5)：00:00/01:00 这类只有少数品种的稀疏桶会让对齐行
    落到稀疏桶上，参与品种数塌缩到 2。
    """
    d = df[["bucket", "symbol", "close"]].copy()
    d["close"] = pd.to_numeric(d["close"], errors="coerce")
    d = d.sort_values(["symbol", "bucket"])
    d["c5"] = d.groupby("symbol", sort=False)["close"].shift(LOOKBACK)
    d.loc[~(d["c5"] > 0), "c5"] = float("nan")
    d["ret"] = d["close"] / d["c5"] - 1.0
    d.loc[~np.isfinite(d["ret"]), "ret"] = float("nan")
    cnt = d.groupby("bucket")["close"].count().astype(int)
    r = d[d["ret"].notna()]
    out = pd.DataFrame(index=pd.Index(sorted(cnt.index), name="bucket"))
    out["mkt_abs5"] = r["ret"].abs().groupby(r["bucket"]).mean().reindex(out.index)
    out["n"] = r.groupby("bucket")["ret"].count().reindex(out.index).fillna(0).astype(int)
    out["breadth"] = np.sign(r["ret"]).groupby(r["bucket"]).mean().reindex(out.index)
    out["disp"] = r.groupby("bucket")["ret"].std().reindex(out.index)
    out = out[out["n"] > 0]
    return out, cnt


def hm_of(ts: datetime) -> str:
    return ts.strftime("%H:%M")


def is_day_bucket(ts: datetime) -> bool:
    """日盘桶：10:00 / 11:15 / 14:15 / 15:00（DB 会话网格）。"""
    return hm_of(ts) in ("10:00", "11:15", "14:15", "15:00")


# ---------------------------------------------------------------- 消息渲染（纯函数）
def fmt_bucket_title(b: datetime, state: str, v: float | None) -> str:
    tag = STATE_CN[state].split(" ", 1)[-1]
    if v is None or not math.isfinite(v):
        return f"🌡 温度 {b:%m-%d %H:%M} ｜ {tag}"
    return f"🌡 温度 {b:%m-%d %H:%M} ｜ {STATE_CN[state]} {v * 100:.2f}%"


def fmt_bucket_content(b: datetime, v: float | None, n: int, state: str, q: float | None,
                       streak: int, breadth: float | None, disp: float | None,
                       obs_day: int, exp_n: int | None) -> str:
    """CL-20261228-07：固定三段式（状态 / 建议做 / 不建议做），结论前置、参数备查。

    阈值、状态机与「只推信号、不接交易」边界均不变；仅改渲染层。
    """
    fire_s = f"{TH_FIRE * 100:.2f}%"
    hot_s = f"{TH_HOT * 100:.2f}%"
    v_s = f"{v * 100:.2f}%" if v is not None and math.isfinite(v) else "—"
    q_s = f"{q:.0f}/100" if q is not None else "—"
    n_s = f"参与品种 {n}" + (f"/{exp_n}" if exp_n else "")

    if state == "thin":
        status = (f"参与品种仅 **{n}** 个（< {MIN_N}），**样本不足、不评级**；"
                  "本桶只记账，不进入状态机。")
        do = [f"1. 保持不动，等下一根 60m 推送；观察期继续累计（第 {obs_day}/{OBS_TARGET_DAYS} 个交易日）。"]
        dont = ["1. 不据此判断市场状态、不据此交易、不下调参与品种下限。"]
        params = f"参数备查：mkt_abs5={v_s} ｜ {n_s}"
        if exp_n:
            params += f" ｜ 该时点近 10 个交易日平均有 {exp_n} 个品种有成交（夜盘后段稀疏桶）"
    else:
        if state == "calm":
            status = (f"全市场近 5 小时平均波动 **{v_s}**，低于开火线 {fire_s}，"
                      f"处于 {STATE_CN[state]}（连续第 {streak} 根）；训练期分位 {q_s}，"
                      "属于没有行情、静观其变的状态。")
            do = [
                f"1. 保持不动，按观察期节奏等下一根 60m 推送（第 {obs_day}/{OBS_TARGET_DAYS} 个交易日）。",
                f"2. 只盯一个数：波动强度是否升到 ≥{fire_s}（开火）或 ≥{hot_s}（强开火）。",
                "3. 按台账 ops.mkt_temp_signal 逐桶核对信号与后续行情，攒满 30 个交易日再统一回测核对。",
            ]
            dont = [
                "1. 不据此开仓、加仓、减仓或调整实盘参数——只推信号、不接交易，熄火态也不是交易指令。",
                "2. 不把波动读数或涨跌广度解读成「要涨 / 要跌」——指标只衡量波动幅度，不含方向。",
                f"3. 不临时下调 {fire_s} 开火阈值或改口径——阈值由训练期标定，改动须另立 CL，会污染观察样本。",
                "4. 不因连续熄火判定温度计失效——熄火是三档正常状态之一。",
            ]
        else:
            tag = STATE_CN[state].split(" ", 1)[-1]
            band = "最高 20%" if state == "fire" else "最高 10%"
            status = (f"全市场近 5 小时平均波动 **{v_s}**，达到 {tag} 线（训练期分位 {q_s}，"
                      f"连续第 {streak} 根，{band}档）；历史统计该档未来 5 小时出现 60m 流畅段起点的"
                      "概率约 31.9%（基准 21.1%）——是概率抬升，不是方向也不是买卖指令。")
            do = [
                "1. 按既定研究流程记录本次信号与后续 5 小时行情，不临时改规则。",
                f"2. 继续观察期节奏（第 {obs_day}/{OBS_TARGET_DAYS} 个交易日），按台账累积样本。",
            ]
            dont = [
                "1. 不把「开火」当成买入 / 卖出指令，不据此开仓、加减仓或调整实盘参数。",
                "2. 不因单次开火认定方向；涨跌广度仅描述截面多空，不构成方向依据。",
                f"3. 不下调 {fire_s} / {hot_s} 阈值或改口径——须另立 CL，且会污染观察样本。",
            ]
        params = (f"参数备查：mkt_abs5={v_s} ｜ 训练期分位 {q_s} ｜ 连续第 {streak} 根 ｜ "
                  f"开火≥{fire_s} ｜ 强开火≥{hot_s} ｜ 中位 {0.009766 * 100:.2f}% ｜ {n_s}")
        if breadth is not None and math.isfinite(breadth):
            params += f" ｜ 涨跌广度 {breadth:+.2f}"
        if disp is not None and math.isfinite(disp):
            params += f" ｜ 截面分歧 {disp * 100:.2f}%"
        params += f" ｜ 只推信号、不接交易 ｜ 观察第 {obs_day}/{OBS_TARGET_DAYS} 个交易日"

    return "\n".join([
        f"**【现在是什么状态】** {status}",
        "**【建议做什么】**\n" + "\n".join(do),
        "**【不建议做什么】**\n" + "\n".join(dont),
        params,
    ])


def fmt_flip_title(b: datetime, prev_state: str, state: str) -> str:
    a = STATE_CN[prev_state].split(" ", 1)[-1]
    c = STATE_CN[state].split(" ", 1)[-1]
    return f"🚨 温度翻转 {a}→{c} ｜ {b:%m-%d %H:%M}"


def fmt_flip_content(b: datetime, v: float, q: float, prev_state: str, state: str, streak: int) -> str:
    return "\n".join([
        f"**{b:%m-%d %H:%M} 翻转为 {STATE_CN[state]}**",
        f"mkt_abs5 = {v * 100:.2f}%（训练期分位 {q:.0f}/100），上一评级状态 {STATE_CN[prev_state]} → {STATE_CN[state]}，已连续 {streak} 根",
        "提醒：该信号是「未来 5 小时更可能出 60m 流畅段」的概率提升（最高档命中率 31.9% vs 基准 21.1%），不是方向也不是买卖指令。",
    ])


def fmt_summary_title(trade_day: date, today_rows: list[dict], obs_day: int) -> str:
    rated = [r for r in today_rows if r["state"] in RATED]
    peak = max(rated, key=lambda r: r["mkt_abs5"]) if rated else None
    peak_tag = peak["state"] if peak else "thin"
    return f"🌡 温度日结 {trade_day:%m-%d} ｜ 最高 {STATE_CN[peak_tag].split(' ', 1)[-1]} ｜ 观察第 {obs_day} 日"


def fmt_summary_content(trade_day: date, today_rows: list[dict], obs_day: int) -> str:
    rated = [r for r in today_rows if r["state"] in RATED]
    cnt = {k: sum(1 for r in today_rows if r["state"] == k) for k in ("hot", "fire", "calm", "thin")}
    lines = [f"交易日 **{trade_day:%m-%d}**（观察第 {obs_day}/{OBS_TARGET_DAYS} 个交易日，全程 {len(today_rows)} 根）"]
    if rated:
        peak = max(rated, key=lambda r: r["mkt_abs5"])
        last = rated[-1]
        mean_v = float(np.mean([r["mkt_abs5"] for r in rated]))
        lines.append(f"最高 **{peak['mkt_abs5'] * 100:.2f}%**（{peak['bucket']:%H:%M} {STATE_CN[peak['state']]}）｜"
                     f"收 {last['mkt_abs5'] * 100:.2f}%（{last['bucket']:%H:%M} {STATE_CN[last['state']]}）")
        lines.append(f"评级 {len(rated)} 根均值 {mean_v * 100:.2f}%（分位 {pctile_of(mean_v):.0f}）｜"
                     f"强开火 {cnt['hot']} ｜ 开火 {cnt['fire']} ｜ 熄火 {cnt['calm']} ｜ 未评级 {cnt['thin']}")
        flips = [r for r in today_rows if r.get("flipped")]
        if flips:
            lines.append("当日翻转：" + "；".join(
                f"{r['bucket']:%H:%M} {STATE_CN[r['prev_state']].split(' ', 1)[-1]}→{STATE_CN[r['state']].split(' ', 1)[-1]}"
                for r in flips))
    else:
        lines.append(f"全天 {len(today_rows)} 根均为稀薄桶（未评级）")
    if obs_day >= OBS_TARGET_DAYS:
        lines.append(f"观察期已满 {OBS_TARGET_DAYS} 个交易日 → 可以回测了（台账 ops.mkt_temp_signal）")
    lines.append("—— 只推信号、不接交易")
    return "\n".join(lines)


def fmt_due_title(trade_day: date) -> str:
    return f"🔔 温度计观察满 {OBS_TARGET_DAYS} 个交易日 ｜ 可以回测了"


def fmt_due_content(trade_day: date, obs_day: int, rows: list[dict]) -> str:
    """观察满 30 个交易日的一次性回测提醒正文。rows: 台账行（含 state/mkt_abs5）。"""
    rated = [r for r in rows if r.get("state") in RATED]
    n_fire = sum(1 for r in rated if r["state"] in ("fire", "hot"))
    n_thin = sum(1 for r in rows if r.get("state") == "thin")
    lines = [
        f"观察期自 {START_TS:%Y-%m-%d} 起，到 **{trade_day:%Y-%m-%d}** 已满 **{obs_day}** 个交易日（目标 {OBS_TARGET_DAYS}）。",
        f"台账 `ops.mkt_temp_signal` 共 {len(rows)} 个桶：评级 {len(rated)}（开火+强开火 {n_fire}）｜ 未评级 {n_thin}。",
        "建议回测：开火档 / 分位档 与 60m L1 流畅段起点命中率、种子 A1（99% 分位）信号重叠度；"
        "再把「开火才允许开仓」当过滤条件，看净期望相对无过滤是否提升。",
        "口径仍是只推信号、不接交易；是否实盘由你拍板（后续信号继续推，随时可改）。",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- 交易日归属
def _is_trade_date(session, d: date) -> bool:
    return bool(session.execute(
        text("SELECT EXISTS(SELECT 1 FROM public.futures_rule WHERE trade_date = :d)"), {"d": d}).scalar())


def _next_trade_date(session, d: date) -> date:
    d2 = session.execute(text(
        "SELECT min(trade_date) FROM (SELECT DISTINCT trade_date FROM public.futures_rule "
        "WHERE trade_date > :d) t"), {"d": d}).scalar()
    if d2:
        return d2 if isinstance(d2, date) else date.fromisoformat(str(d2)[:10])
    x = d + timedelta(days=1)
    while x.weekday() >= 5:
        x += timedelta(days=1)
    return x


def trade_day_of(session, ts: datetime) -> date:
    """60m 桶 → 所属交易日（夜盘 21:00~02:30 的桶归属下一交易日；凌晨桶若当日非交易日归下一交易日）。"""
    d = ts.date()
    hm = hm_of(ts)
    if hm >= "20:00":
        return _next_trade_date(session, d)
    if hm < "08:00":
        return d if _is_trade_date(session, d) else _next_trade_date(session, d)
    return d


# ---------------------------------------------------------------- 推送
def _notify(title: str, content: str) -> tuple[bool, str]:
    from app.core.config import get_settings
    from app.notify import send_notify
    from app.notify.pushplus import CAT_SIGNAL
    try:
        fb = get_settings().fallback_webhook or ""
    except Exception:  # noqa: BLE001
        fb = ""
    try:
        # CL-20261228-18：温度计属「观察/状态类」，不是交易触发信号 →
        # priority="normal"：盘中入收盘汇总队列，收盘后随汇总一条送达。
        ok, ch = send_notify(title, content, fallback_webhook=fb, source="mkt_temp",
                             category=CAT_SIGNAL, priority="normal")
        return bool(ok), str(ch)
    except Exception as exc:  # noqa: BLE001 —— 推送失败不得拖垮记账
        print(f"[mkt_temp] notify exception: {type(exc).__name__}: {exc}", flush=True)
        return False, f"exception:{type(exc).__name__}"


# ---------------------------------------------------------------- 主流程
def _expected_n(cnt: pd.Series, ts_list: list[datetime], days: int = 10) -> dict:
    """每个待处理桶的「同类时点历史参与品种数」= 前 days 个交易日同时刻的中位数。"""
    df = pd.DataFrame({"cnt": cnt.values}, index=pd.to_datetime(cnt.index))
    df["hm"] = df.index.strftime("%H:%M")
    df["day"] = df.index.strftime("%Y-%m-%d")
    out = {}
    for b in ts_list:
        hm, day = b.strftime("%H:%M"), b.strftime("%Y-%m-%d")
        sub = df[(df["hm"] == hm) & (df["day"] < day)]
        out[b] = int(round(float(sub["cnt"].median()))) if len(sub) else None
    return out


def _streak_tail(ledger_rows: list[dict], state: str) -> tuple[int, str | None]:
    """从台账最后一行往前数：连续同状态根数（跳过 thin），以及上一个不同的评级状态。"""
    streak = 0
    prev_other = None
    for r in ledger_rows:
        if r["state"] == "thin":
            continue
        if r["state"] == state:
            streak += 1
        else:
            prev_other = r["state"]
            break
    return streak, prev_other


def run(dry_run: bool = False, selftest: bool = False) -> int:
    from sqlalchemy import text as _t
    from app.core.db import session_scope

    now = datetime.now(SH)
    # selftest：用真实路径跑一遍（近 2 天的桶全量、推送改为打印、事务回滚、不留任何行）
    start_ts = (now - timedelta(days=2)) if selftest else START_TS
    stale_s = 10 ** 9 if selftest else STALE_S
    notify = _notify
    if selftest:
        def notify(title, content):  # type: ignore[no-redef]
            print(f"[selftest-push] {title}\n{content}\n-----", flush=True)
            return True, "selftest"

    with session_scope() as s:
        raw = s.execute(_t(WIN_SQL), {"days": WINDOW_DAYS}).fetchall()
        led = s.execute(_t(LEDGER_SQL)).fetchall()
        df = pd.DataFrame([tuple(r) for r in raw], columns=["bucket", "symbol", "close"])
        if df.empty:
            print("[mkt_temp] empty 60m window", flush=True)
            return 0
        out, cnt = compute_series(df)
        if dry_run:
            print("[mkt_temp] dry-run tail:")
            for tb, r in out.tail(8).iterrows():
                print(f"  {tb:%F %H:%M} n={int(r['n']):2d} abs5={r['mkt_abs5']*100:.2f}% "
                      f"q={pctile_of(float(r['mkt_abs5']))} state={classify(float(r['mkt_abs5']))}"
                      f" breadth={r['breadth']:+.2f} disp={r['disp']*100:.2f}%", flush=True)
        ledger = [dict(zip(
            ["bucket", "trade_day", "n_sym", "mkt_abs5", "mkt_breadth", "mkt_disp", "pctile", "state",
             "prev_state", "flipped", "pushed", "summary_pushed", "obs_day"], r)) for r in led]
        last = ledger[0] if ledger else None
        last_bucket = last["bucket"] if last else None

        # 候选桶：晚于台账最后一桶（无台账则从 START_TS 起），且已过 READY_DELAY
        cands = []
        for b in out.index:
            bt = b.to_pydatetime() if hasattr(b, "to_pydatetime") else b
            if bt < start_ts:
                continue
            if last_bucket is not None and bt <= last_bucket:
                continue
            if (now - bt).total_seconds() < READY_DELAY_S:
                continue
            cands.append(bt)
        if not cands:
            print(f"[mkt_temp] {now:%F %T} no new bucket (last={last_bucket})", flush=True)
            return 0

        exp_map = _expected_n(cnt, cands)
        obs_days = sorted({r["trade_day"] for r in ledger if r["trade_day"]})
        # 观察天数以台账全量 DISTINCT 交易日为准（ledger 只取最近 2000 行，不能拿它数天数）
        obs_prev = int(s.execute(_t("SELECT count(DISTINCT trade_day) FROM ops.mkt_temp_signal")).scalar() or 0)
        prev_rated = next((r["state"] for r in ledger if r["state"] in RATED), None)

        print(f"[mkt_temp] {now:%F %T} cands={[b.strftime('%m-%d %H:%M') for b in cands]} "
              f"last={last_bucket} prev_rated={prev_rated}", flush=True)

        for bt in cands:
            v = float(out.loc[bt, "mkt_abs5"]) if bt in out.index else float("nan")
            n = int(out.loc[bt, "n"]) if bt in out.index else 0
            breadth = float(out.loc[bt, "breadth"]) if bt in out.index else float("nan")
            disp = float(out.loc[bt, "disp"]) if bt in out.index else float("nan")
            exp_n = exp_map.get(bt)
            age = (now - bt).total_seconds()
            thin = n < MIN_N
            # 到点即评：参与品种数达到同类时点历史中位数 8 成，就不必再等补数
            # （稀疏桶 00:00/01:00 的 exp_n 只有 2，n=2 即 complete → 立即记「未评级」并推送）
            complete = (exp_n is None) or (n >= int(0.8 * exp_n))
            if (not complete) and age < LATE_ACCEPT_S and bt == cands[-1]:
                print(f"[mkt_temp] wait {bt:%m-%d %H:%M}: n={n} exp={exp_n} age={age:.0f}s", flush=True)
                break
            state = "thin" if thin else classify(v)
            q = pctile_of(v) if state != "thin" else None
            td = trade_day_of(s, bt)
            flipped = False
            prev_state = prev_rated
            if state in RATED:
                streak, other = _streak_tail(ledger, state)
                streak = streak + 1
                flipped = (prev_rated is not None) and (prev_rated != state) and (streak == 1)
                prev_state = other if other else prev_rated
                prev_rated = state
            else:
                streak = 0
            new_day = td not in obs_days
            obs_day = (obs_prev + 1) if new_day else obs_prev
            # 观察期首次跨过 OBS_TARGET_DAYS 个交易日 → 发一次性回测提醒（即使中间有跳过日也只触发一次）
            due_now = bool(new_day and (obs_prev < OBS_TARGET_DAYS <= obs_day))

            row_rec = dict(bucket=bt, trade_day=td, n_sym=n, mkt_abs5=round(v, 6),
                           mkt_breadth=(round(breadth, 4) if math.isfinite(breadth) else None),
                           mkt_disp=(round(disp, 6) if math.isfinite(disp) else None),
                           pctile=q, state=state, prev_state=prev_state, flipped=bool(flipped),
                           pushed=False, push_channel=None, summary_pushed=False, obs_day=obs_day)
            stale = age > stale_s
            print(f"[mkt_temp] {bt:%F %H:%M} n={n} exp={exp_n} v={v:.5f} q={q} state={state} "
                  f"flip={flipped} streak={streak} td={td} obs={obs_day} stale={stale}", flush=True)
            if dry_run:
                print("  [dry] title:", fmt_bucket_title(bt, state, v))
                print("  [dry] content:", fmt_bucket_content(bt, v, n, state, q, streak, breadth, disp, obs_day, exp_n))
                continue

            s.execute(INS_SQL, row_rec)

            pushed, chan, sum_pushed = False, None, False
            if not stale:
                title = fmt_bucket_title(bt, state, v)
                content = fmt_bucket_content(bt, v, n, state, q, streak, breadth, disp, obs_day, exp_n)
                ok, ch = notify(title, content)
                pushed, chan = bool(ok), ch
                if flipped:
                    ok2, ch2 = notify(fmt_flip_title(bt, prev_state, state),
                                       fmt_flip_content(bt, v, q, prev_state, state, streak))
                    pushed = pushed or bool(ok2)
                    chan = ch if ok else ch2
                if bt.strftime("%H:%M") == "15:00":
                    same_day = [dict(bucket=r["bucket"], state=r["state"], mkt_abs5=r["mkt_abs5"],
                                     prev_state=r["prev_state"], flipped=r["flipped"])
                                for r in ledger if r["trade_day"] == td]
                    same_day.append(dict(bucket=bt, state=state, mkt_abs5=v, prev_state=prev_state,
                                         flipped=bool(flipped)))
                    same_day.sort(key=lambda r: r["bucket"])
                    ok3, ch3 = notify(fmt_summary_title(td, same_day, obs_day),
                                       fmt_summary_content(td, same_day, obs_day))
                    sum_pushed = bool(ok3)
                    pushed = pushed or bool(ok3)
                if due_now:
                    ok4, ch4 = notify(fmt_due_title(td), fmt_due_content(td, obs_day, [row_rec] + ledger))
                    pushed = pushed or bool(ok4)
                    if not chan:
                        chan = ch4
                s.execute(UPD_SQL, {"bucket": bt, "flipped": bool(flipped), "pushed": pushed,
                                    "push_channel": chan, "summary_pushed": sum_pushed})
            else:
                s.execute(UPD_SQL, {"bucket": bt, "flipped": False, "pushed": False,
                                    "push_channel": "stale_skip", "summary_pushed": False})
            if not selftest:
                s.commit()

            ledger.insert(0, row_rec)

            if new_day:
                obs_days.append(td)
                obs_prev += 1

        if selftest:
            s.rollback()
            print('[mkt_temp] selftest: 事务已回滚，未写入台账', flush=True)

    return 0


def test_push() -> int:
    title = "🌡 市场温度计信号通道测试（CL-20261227-07）"
    content = "\n".join([
        "这是**市场温度计开火信号**通道测试，不是信号本身。",
        f"正式信号从 {START_TS:%Y-%m-%d} 起：每个 60m 桶一条 + 状态翻转 🚨 + 每日 15:00 日结。",
        "口径：mkt_abs5 = 白名单 38 品种 60m「过去 5 小时涨跌幅绝对值」的截面均值；≥1.40% 开火，≥1.71% 强开火。",
        "只推信号、不接交易。",
    ])
    ok, ch = _notify(title, content)
    print(f"[mkt_temp] test push ok={ok} channel={ch}", flush=True)
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="市场温度计开火信号（观察期）")
    ap.add_argument("--dry-run", action="store_true", help="只算不写库不推送")
    ap.add_argument("--test-push", action="store_true", help="只发一条通道测试")
    ap.add_argument("--selftest", action="store_true",
                    help="真实路径自测：近 2 天桶全量、推送改打印、事务回滚不留行")
    a = ap.parse_args()
    if a.test_push:
        return test_push()
    return run(dry_run=a.dry_run, selftest=a.selftest)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(1)

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 XXXX8888 指数层（``l0_raw.minute_bar`` ``layer='index'``）接进增量链路。

背景（CL-20261107-05 / -11）
---------------------------
8888 指数连原来**只**由 ``scripts/load_local_csv_1min.py`` 在全量 CSV 导入时合成，
源 ``local_csv_synth_8888`` 止于 2026-10-30 15:15。之后增量采集只采 ``*888``（主连），
没有任何环节再产出 8888 ⇒ L1 ``bar_15m`` 里的 8888 停更 ⇒
``sp_build_l2_roll_segment`` 的 ratio 门 ``coalesce(idx_delta,1e9) < 0.40*|cc|``
因 ``idx_delta`` 为 NULL 而**恒不成立** ⇒ 换月段静默不再追加
（实测 ``l2_adj.roll_segment`` 的 ``max(seg_start)`` 卡在 2026-10-30 15:00，
82 个品种全部如此）⇒ 10-30 之后发生的换月没有任何 offset ⇒ 后复权价格在换月处
保留原始跳空。

这是典型的**静默失效**：没有报错、没有告警，只是「换月检测从此不再触发」。

做法
----
复用全量导入脚本里已经调好的同一套算法（``fetch_front`` / ``synth_8888``），
只把数据源从「本地 CSV → stage_dedup」换成「L0 合约层 → stage_dedup」：

  1. 对每个品种建临时 ``stage_dedup``（该品种窗口内的 contract + continuous 行）；
  2. ``fetch_front`` 取「每交易日日末持仓量最大的合约」+ 换月 carry；
  3. ``synth_8888`` 合成 ``front - cumsum(carry)``；它内部会 ``reindex(anchor).ffill()``
     到主连时间轴，**返回后必须再按 ``front.index`` 裁掉 ffill 出来的行** ——
     否则合约层缺数据的日子会被填成常数平线，把换月 ratio 门变成恒真判据
     （实测 2026-11-02 伪造 344 行平线 ⇒ FU 的周末跳空 -146 被判成换月）；
  4. **接缝对齐**：局部窗口算出的 cum 起点是 0，而库里已有的 8888 带着历史累计 cum。
     两者相差一个常数 ``delta``，可用「最后一个已覆盖交易日」上
     ``recon_close - stored_close`` 求得 —— 只要该日 front 选对，这个残差在当日
     **每分钟都相同**；残差不是常数即说明 front 选错（例如当日合约层缺主力），
     此时**拒绝写入**而不是写一条错的指数连。
  5. 只写 ``ts > 已有最大 ts`` 的行（幂等，可反复跑）。

接缝锚点死锁（CL-20261110-01）
------------------------------
2026-11-09 11-09 之后连续 24 轮扩展全部 ``exit 2``，45 个 8888 品种全天只有
1~2 根：盘中 09:07 那轮 contract 层只有 09:00/09:01 两分钟，脚本写出 1 根后，
``seam_day`` 就落在这个残缺日 —— 该日 ``stored`` 只有 1~2 行，接缝重叠恒 <10，
``seam_overlap_too_small`` 让该品种**永久冻结**。更糟的是旧 ``main()`` 把任一
seam 类状态都算成全局失败，日志还谎称「未写入任何数据」，实际 COPY 在循环内
逐品种 autocommit，成功品种早就落库了。

修法见 ``_seam_anchor``：接缝日取「最后一个当日行数 ≥ 30 的完整日」，窗口从
该日前一天开始；增量上界仍用真实最后一根。这样某轮只写 1 根也不会死锁，下一轮
自动从完整日重算接缝补齐。同时：休眠品种（>7 天无新分钟）跳过接缝校验，
只有 ``seam_mismatch``（真价格不一致）才返回 exit 2 并点名品种。

为什么必须这么小心
------------------
8888 唯一的消费方是换月检测的 ratio 门。写错一条指数连，等于让换月 offset 全部错位，
后复权价、回测、实盘信号全部连带失真。所以本脚本对「合约层不完整」的日子
采取**跳过 + 大声记录**，绝不猜：

  * 当日该品种合约数 < 窗口内中位数的 60%  → 跳过该日
  * 当日 front 的日末持仓量 < 窗口内最大值 10% → 跳过该日（主力缺失时的典型特征：
    只剩远月小额持仓，如 RB 在 2026-11-02 只剩 OI=1724 的 RB2706）

已实测的这类日子：2026-11-02（全库 237 个合约，正常 708）、11-03（548）。
它们需要先从源端补齐合约分钟，本脚本不做假。

用法
----
    python scripts/ops/extend_index_8888.py --dry-run          # 只报告，不写库
    python scripts/ops/extend_index_8888.py                    # 全品种增量
    python scripts/ops/extend_index_8888.py --variety RB --variety I

冷层化后的接缝死锁（CL-20261216-08）
-----------------------------------
CL-20261215-10 把本脚本移入冷层（02:45–08:50 / 12:00–13:00 / 16:00–20:00）后，
夜盘 21:00–23:00 要等次日 02:45 窗口才补写。旧 ``_seam_anchor`` 要求「index
该日历日最后一根追平合约层最后一根」，12-15 因 night 未写恒不成立 ⇒ 锚点回退
12-14（实时链混合口径、残差多级台阶）⇒ 16/38 口径内品种永久 seam_mismatch 拒写。
修法：锚点只要求**日盘（09:00–15:00）写全**、残差也只在日盘评估；残差非阶跃且
尾段不稳时，若接缝末端有共同时刻（距 last_ts ≤30 分钟）且锚点日合约层质量门
通过，用最后 15 根残差中位拼接（``seam_splice``），否则仍拒写 exit 2。
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, time as dtime, timedelta
from typing import Sequence

import numpy as np
import pandas as pd

sys.path.insert(0, "/app")
sys.path.insert(0, "./scripts")

from app.ingest.trading_window import is_collection_window  # noqa: E402

logger = logging.getLogger("extend_index_8888")

SRC = "incr_synth_8888"
#: 接缝残差容差（价格单位）。真值应为 0；给浮点留 1e-6。
SEAM_EPS = 1e-6
#: 合约数门：当日合约数低于窗口内中位数的这个比例 → 视为合约层不完整
CONTRACT_RATIO_MIN = 0.6
#: 持仓量门：当日 front 日末 OI 低于窗口内最大值的这个比例 → 视为主力缺失
FRONT_OI_RATIO_MIN = 0.10
#: 接缝锚点所需的最少「当日行数」（CL-20261110-01）。
#: 盘中 09:07 那轮常只写出 1~2 根；若拿这个残缺日当 seam_day，重叠恒 <10
#: ⇒ 每轮 ``seam_overlap_too_small`` ⇒ 该品种永久冻结（实测 11-09 有 45 个
#: 8888 品种全天只有 1~2 根，此后 24 轮扩展全部失败）。锚点必须回溯到完整日。
MIN_SEAM_DAY_ROWS = 30
#: 锚点最多回溯的自然日数（Timescale chunk 剪枝，避免扫全表）
SEAM_LOOKBACK_DAYS = 30
#: 超过这个天数没有新 index 分钟的品种视为「休眠」（FB/WR 停在 2026-10-30）。
#: 它们的历史曲线与当前重算结果本就不同源，接缝必然 mismatch；若让它们
#: 参与全局判据，脚本每 30 分钟返回 exit 2，把「其余 80 个品种已正常写入」
#: 的事实淹没在 ERROR 里（CL-20261110-01）。
DORMANT_DAYS = 7

# ---- CL-20261121-03 防复发参数 ----
#: 锚点日完整性动态判据：行数须 ≥ min(MIN_SEAM_DAY_ROWS, 近 N 完整日中位数×本比例)。
#: 事故复盘：11-13 A 残段日仅 59 行（正常 345），却因 MIN_SEAM_DAY_ROWS=30 被当
#: 完整接缝日，front 已切新合约 → 残差跳变 → seam_mismatch → 拒写 → 7 天后
#: dormant 永久跳过。固定 30 行的绝对门槛无法区分「真休眠的 1~2 行」和
#: 「活跃品种的盘中残段 59 行」，必须按品种自身的中位数动态判定。
DYNAMIC_SEAM_RATIO = 0.6
SEAM_MEDIAN_DAYS = 10
#: seam_mismatch 时向前回溯稳定锚点的最大交易日数（Timescale chunk 剪枝）。
REBUILD_LOOKBACK_DAYS = 5
#: 自动重建的备份表（带 rebuild_run/variety_code/rebuilt_at 额外列）。
REBUILD_BAK_TABLE = "public.bak_8888_auto_rebuild"

#: ``_varieties`` 的取数窗口（自然日）。必须显著大于 :data:`DORMANT_DAYS` 与
#: ``SEAM_LOOKBACK_DAYS``，否则会把「暂时停写但仍在合约层交易」的品种挤出目标集。
#: CL-20261208-04：该窗口只是 **性能护栏**（让 ts 索引与 chunk 剪枝生效），
#: 不再是品种集合的定义来源 —— 口径内品种由 ``l3_ref.tradable_variety`` 兜底并集。
VARIETY_LOOKBACK_DAYS = 45

# ---- CL-20261208-05：阶跃残差的日末定标窗口 ----
#: 日末段长度（分钟）。只在这一段上判「残差是否常数」，因为这一段的合约口径
#: 与未来 bar 一致（都用日末主力）。取 30 分钟足以覆盖 10 个以上 bar。
SEAM_TAIL_MINUTES = 30
#: 日末段最少点数；不足则不认阶跃，仍按 seam_mismatch 拒写。
SEAM_TAIL_MIN_ROWS = 10

# ---- CL-20261216-08：冷层化后的接缝锚点/拼接回退 ----
#: 日盘时段（交易所本地时间，Asia/Shanghai）。CL-20261215-10 把本脚本收进冷层
#: （02:45–08:50 / 12:00–13:00 / 16:00–20:00）后，夜盘 21:00–23:00 只在次日凌晨
#: 冷层窗口才补写 ⇒「日历日最后一根追平合约层」永远差一个夜盘（mx=15:00 vs
#: cmx=23:00）⇒ 锚点被迫回退到前一日，而前一日是实时链逐次写入的混合口径
#: （残差多级台阶/抖动）⇒ 16/38 口径内品种 2026-12-15 起永久 seam_mismatch 拒写。
#: 锚点判据改为「日盘写全」（09:00–15:00 内 index 最后一根追平合约层日盘最后一根），
#: 残差也只在该日盘时段上评估 —— 夜盘属于下一交易日，不应参与本日锚点校验。
SESSION_DAY_START = dtime(9, 0)
SESSION_DAY_END = dtime(15, 0)
#: 拼接回退窗口（分钟）：残差既非单段常数、也无 ≥10 根常数尾段游程时（例如盘中
#: OI 反复交叉导致多级台阶、或实时口径与本还原口径的日盘基准不同），用**最后这
#: 几分钟的残差中位数**做拼接偏移 delta —— 保证新写入的第一根与此前最后一根
#: 连续（ratio 门只看 idx_delta 差值，常数平移会被抵消）。仅在锚点日就是最后
#: 已写日、且锚点日合约层质量门通过时允许（否则仍 seam_mismatch 拒写）。
SPLICE_TAIL_MINUTES = 15


def _connect():
    from load_local_csv_1min import _load_db_creds  # noqa: E402
    import psycopg  # noqa: E402

    return psycopg.connect(**_load_db_creds())


def _varieties(cur) -> list[str]:
    """目标品种集合。

    CL-20261208-04（PG OOM 根治之一）
    ---------------------------------
    旧实现是**无时间窗口**的 ``SELECT DISTINCT regexp_replace(...) FROM
    l0_raw.minute_bar WHERE layer='index' ...``。``minute_bar`` 是 282 个 chunk 的
    hypertable、index 层累计 **6195 万行**（实测 2004-12-22 起），去重必须把
    ``regexp_replace`` 在每一行上算一遍再做 HashAggregate ⇒ 实测 **>120s**
    （2026-12-08 直接跑成 SIGTERM），且 HashAggregate 是 ``work_mem`` 大户：
    64MB 时代它就是撞爆 4GB cgroup 的主要内存节点之一。

    改法两条，语义不变而代价降两档：

    1. 加 ``ts >= now() - VARIETY_LOOKBACK_DAYS`` —— 关键不是「少扫几行」，而是让
       ``minute_bar_ts_idx (ts DESC)`` 生效、Timescale 只保留近期 chunk。
       实测 62M 行 → 60 万行，**>120s → 2.3s**。
    2. ``UNION l3_ref.tradable_variety`` —— 补上「窗口化」引入的循环依赖：若某品种
       因故障停写超过窗口，纯窗口化会让它**永久退出目标集**、再也修不回来
       （这正是 ``_seam_anchor`` 30 天回溯的形态）。口径内品种是权威清单（38 行），
       代价可忽略，且口径内品种永不因停写而失联。
    """
    has_scope = cur.execute(
        "SELECT to_regclass('l3_ref.tradable_variety') IS NOT NULL").fetchone()[0]
    if has_scope:
        cur.execute(r"""
            SELECT DISTINCT regexp_replace(symbol, '8888$', '') AS v
            FROM l0_raw.minute_bar
            WHERE layer = 'index' AND symbol ~ '^[A-Za-z]+8888$'
              AND ts >= now() - make_interval(days => %s)
            UNION
            SELECT variety_code FROM l3_ref.tradable_variety
            WHERE effective_to IS NULL OR effective_to >= current_date
            ORDER BY 1
        """, (VARIETY_LOOKBACK_DAYS,))
    else:
        cur.execute(r"""
            SELECT DISTINCT regexp_replace(symbol, '8888$', '') AS v
            FROM l0_raw.minute_bar
            WHERE layer = 'index' AND symbol ~ '^[A-Za-z]+8888$'
              AND ts >= now() - make_interval(days => %s)
            ORDER BY 1
        """, (VARIETY_LOOKBACK_DAYS,))
    return [r[0] for r in cur.fetchall()]


def _last_index(cur, variety: str):
    cur.execute("""
        SELECT ts, close, exchange, caliber_amt
        FROM l0_raw.minute_bar
        WHERE layer = 'index' AND symbol = %s
        ORDER BY ts DESC LIMIT 1
    """, (variety + "8888",))
    return cur.fetchone()


def _seam_anchor(cur, variety: str):
    """接缝锚点 = 最后一个「完整日」，与增量上界（真实最后一根）分离。

    CL-20261110-01 死锁修复
    ------------------------
    旧实现把 ``seam_day = last_ts.date()``、窗口 ``t0 = last_ts - 1 天``。
    若某轮盘中只写入 1~2 根（09:07 采集刚开，contract 层当日仅有 09:00/09:01），
    下一轮 seam_day 就落在这个残缺日：``stored`` 只有 1~2 行、
    ``out`` 窗口又只从 t0=前一天起（不含更早的完整日），
    于是 ``common < 10`` ⇒ ``seam_overlap_too_small`` ⇒ 该品种**永远**写不进新数据。
    实测 2026-11-09 有 45 个 8888 品种卡在这个状态，全天只有 1~2 根，
    而 11-10 的 dry-run 里 82 个品种有 54 个报 ``seam_overlap_too_small(1/2)``。

    修法：接缝日改取「当日行数 ≥ MIN_SEAM_DAY_ROWS」的最后一个自然日，
    窗口从该日的前一天开始（保证接缝日能被完整重建）；增量上界仍用真实最后一根，
    所以已写入的残段不会被重写、不会撞主键。这样即使某轮只写 1 根，
    下一轮也能自动从完整日重算接缝并补齐，不会死锁。

    返回 ``(seam_day, last_ts, exchange, amt_caliber)``；无完整日返回 None。

    CL-20261121-03：动态完整日判据
    --------------------------------
    固定 ``MIN_SEAM_DAY_ROWS=30`` 挡不住「活跃品种的盘中残段日」（实测 A 在
    2026-11-13 只写 59 行、正常日 345 行，仍 ≥30 被当完整日）。锚点落在残段日
    会让 delta 用错 front 基线 → seam_mismatch → 拒写 → dormant 永久跳过。

    改为：先取该品种近 SEAM_MEDIAN_DAYS 个自然日里「行数达到绝对门槛」的那些日，
    以它们的行数中位数 × DYNAMIC_SEAM_RATIO 作为动态门槛，再取满足动态门槛的
    最后一个日。这样残段日（远低于中位数）自动被排除，锚点回退到真正的完整日。

    绝对门槛 MIN_SEAM_DAY_ROWS 仍保留为下限，防止全品种都残缺时把垃圾日当锚点。
    """
    # 1) 近 N 日的日行数分布（只看达到绝对门槛的日，避免休眠/残段拉低中位数）
    cur.execute("""
        SELECT count(*) AS n
        FROM l0_raw.minute_bar
        WHERE layer = 'index' AND symbol = %s
          AND ts >= now() - make_interval(days => %s)
        GROUP BY ts::date HAVING count(*) >= %s
        ORDER BY 1
    """, (variety + "8888", SEAM_LOOKBACK_DAYS, MIN_SEAM_DAY_ROWS))
    counts = [r[0] for r in cur.fetchall()]
    if not counts:
        return None
    median_rows = float(np.median(counts))
    threshold = max(MIN_SEAM_DAY_ROWS, int(median_rows * DYNAMIC_SEAM_RATIO))

    # 2) 取满足动态门槛的完整日，并**排除「因拒写而残缺的日」**（CL-20261208-02）
    #
    # 自锁根因（2026-12-08 实证，6 个品种 C/PF/SF/SM/CF/PX）：
    #   12-04 夜盘 21:27 主力由 C2701 切 C2703，而该夜盘分钟归属**下一交易日**
    #   （12-07，日末主力=C2703）。库内 8888 是当日 21:16 实时写入的，用的是当时的
    #   主力 C2701 ⇒ 事后重算按日末主力 C2703 ⇒ 接缝残差非常数 ⇒ seam_mismatch
    #   ⇒ 拒写 ⇒ **该日从此停在 21:16（241 行，缺 21:17–23:00）**。
    #   而 241 ≥ 动态阈值 207，下一轮它仍被选为接缝日 ⇒ 永远拒写（死锁）。
    #
    #   判据：真正的完整日，其 index 最后一分钟必须**追平当日合约层最后一分钟**。
    #   拒写造成的残段日天然不满足（21:16 < 23:00）⇒ 自动回退到换月前的干净日
    #   （12-03 与 C2701 残差恒 −798，实测已验证）。
    #
    #   注意：这不改变「残差非常数就拒写」这条底线 —— 只是不在被污染的日上判残差。
    cur.execute("""
        SELECT ts::date AS d, max(ts) AS mx
        FROM l0_raw.minute_bar
        WHERE layer = 'index' AND symbol = %s
          AND ts >= now() - make_interval(days => %s)
        GROUP BY 1 HAVING count(*) >= %s
        ORDER BY 1 DESC LIMIT %s
    """, (variety + "8888", SEAM_LOOKBACK_DAYS, threshold,
          max(1, REBUILD_LOOKBACK_DAYS)))
    cands = cur.fetchall()
    if not cands:
        return None
    last = _last_index(cur, variety)
    if last is None:
        return None
    # CL-20261208-04：日界用「左闭右开 ts 区间」而不是 ``ts::date = d``。
    # ``ts::date`` 把 ts 包进函数 ⇒ Timescale **无法做 chunk 剪枝**，实测单次
    # 1896ms（扫全部 282 个 chunk）；换成裸 ts 区间后 5.4ms（只碰 1~2 个 chunk）。
    # 时区基准取真实 timestamptz 自带的 tzinfo，与 ``GROUP BY ts::date`` 的
    # 会话时区语义保持一致，不引入隐式时区偏移。
    _tz = last[0].tzinfo
    for d, mx in cands:
        # CL-20261216-08：判据从「整日（含夜盘）追平合约层最后一根」改为「日盘写全」。
        # 冷层化（CL-20261215-10）后夜盘只在次日 02:45+ 窗口补写，整日追平条件在
        # 12-15（index 止于 15:00 / 合约层到 23:00）永远不成立 → 锚点回退到 12-14
        # （实时链混合口径、残差多级台阶）→ 16/38 口径内品种永久 seam_mismatch。
        # 夜盘属下一交易日，不应参与本日锚点校验；这里只要求日盘（09:00–15:00）
        # 最后一根追平合约层日盘最后一根。
        _s0 = datetime.combine(d, SESSION_DAY_START, tzinfo=_tz)
        _s1 = datetime.combine(d, SESSION_DAY_END, tzinfo=_tz)
        cur.execute(
            "SELECT max(ts) FROM l0_raw.minute_bar "
            "WHERE layer='contract' AND variety_code=%s AND ts >= %s AND ts < %s",
            (variety, _s0, _s1))
        cmx = cur.fetchone()[0]
        # 合约层该日盘无数据（整日缺失）→ 不能作为接缝锚点
        if cmx is None:
            continue
        cur.execute(
            "SELECT max(ts) FROM l0_raw.minute_bar "
            "WHERE layer='index' AND symbol=%s AND ts >= %s AND ts < %s",
            (variety + "8888", _s0, _s1))
        imx = cur.fetchone()[0]
        if imx is None:
            continue
        # 日盘写全：允许 1 分钟容差（终点标签 vs 起点标签）
        if imx >= cmx - timedelta(minutes=1):
            return d, last[0], last[2], last[3], threshold
    return None


def _daily_quality(cur, syms: Sequence[str], t0: datetime, t1: datetime) -> pd.DataFrame:
    """每（日历日）合约数与 front 日末 OI，用于「合约层是否完整」的判定。"""
    cur.execute("""
        WITH last_oi AS (
            SELECT DISTINCT ON (symbol, ts::date)
                   symbol, ts::date AS d, open_interest AS oi
            FROM l0_raw.minute_bar
            WHERE layer = 'contract' AND symbol = ANY(%s)
              AND ts >= %s AND ts < %s AND open_interest > 0
            ORDER BY symbol, ts::date, ts DESC
        ), dom AS (
            SELECT DISTINCT ON (d) d, symbol AS front, oi
            FROM last_oi ORDER BY d, oi DESC, symbol DESC
        ), cnt AS (
            SELECT ts::date AS d, count(DISTINCT symbol) AS ncontract
            FROM l0_raw.minute_bar
            WHERE layer = 'contract' AND symbol = ANY(%s) AND ts >= %s AND ts < %s
            GROUP BY 1
        )
        SELECT cnt.d, cnt.ncontract, dom.front, dom.oi
        FROM cnt LEFT JOIN dom USING (d) ORDER BY cnt.d
    """, (list(syms), t0, t1, list(syms), t0, t1))
    rows = cur.fetchall()
    return pd.DataFrame(rows, columns=["d", "ncontract", "front", "front_oi"])


def _missing_trading_days(cur, d0, d1, have: set) -> list[str]:
    """窗口内「开市但该品种一行合约分钟都没有」的交易日。

    「坏日」（有行但残缺）由 :func:`_daily_quality` 的两个门拦下；这里补的是另一类：
    **整天一行都没有**，它压根不会出现在 ``q`` 里，因此两个门都拦不住它。
    实测 2026-11-02 的 FU 就是这一类（合约层 0 行，连续层却有 CSV 遗留的 bar），
    ``synth_8888`` 于是把它 ffill 成平线。必须单独点名，否则只是「静默留洞」。

    ⚠ 日历真源（CL-20261107-18，2026-11-08 修正）
    ----------------------------------------------
    原实现查 ``l3_ref.trade_calendar WHERE exchange = %s``。那张表是 R2 **推断**
    日历，唯一取值 ``exchange='INF'``（全市场、不分交易所）且止于 2026-10-08；
    而这里传入的是 L0 指数层的六家真实交易所之一（CFFEX/CZCE/DCE/GFEX/INE/SHFE）
    ⇒ 恒查不到任何行 ⇒ **这道门从上线起就是死代码**。
    全系统其它模块（``trading_window`` / ``data_selfcheck`` / ``akshare_source``）
    早已统一走 ``app/data/trade_calendar.py`` → ``futures_rule`` 的 distinct
    ``trade_date``（akshare futures_rule 播种的官方真源），本脚本是唯一漏网之鱼。
    ``trading_window.py:20`` 甚至已注明「l3_ref.trade_calendar 数据稀疏，不可依赖」。

    改读同一张真源，并用 ``cfg_calendar_seed_meta.seeded_through`` 做覆盖边界判断：
    日历只记交易日，「无行」既可能是休市也可能是尚未播种，绝不静默当成「不缺日」。
    窗口上界超出播种范围时（夜盘跨自然日常导致 d1 落在周六）只判已确认范围，
    并在 stderr 大声记一行，避免假绿。
    """
    cur.execute(
        "SELECT value FROM cfg_calendar_seed_meta WHERE key = 'seeded_through'")
    row = cur.fetchone()
    seeded_through = date.fromisoformat(str(row[0])[:10]) if row and row[0] else None
    if seeded_through is None:
        raise RuntimeError(
            "[calendar] cfg_calendar_seed_meta.seeded_through 缺失，无法判定交易日；"
            "先跑 scripts/seed_futures_rule.py（禁止退回 weekday 猜测）")
    upper = min(d1, seeded_through)
    if upper < d1:
        print(f"[calendar][WARN] 官方日历止于 {seeded_through}，窗口上界 {d1} "
              "超出部分不参与缺日判定（夜盘跨自然日属常见情形）", file=sys.stderr)
    cur.execute(
        "SELECT DISTINCT trade_date FROM futures_rule "
        "WHERE trade_date > %s AND trade_date <= %s ORDER BY 1",
        (d0, upper))
    return [str(r[0]) for r in cur.fetchall() if r[0] not in have]


def extend_one(cur, variety: str, dry_run: bool) -> dict:
    """返回 {'status': ..., 'rows': n, 'skipped_days': [...]}。"""
    # 休眠品种直接跳过：历史曲线（local_csv_synth_8888）与当前重算不同源，
    # 接缝残差必然非 0，但它们既不服务口径内换月检测，也不该让整批作业报 exit 2。
    probe = _last_index(cur, variety)
    if probe is None:
        return {"variety": variety, "status": "no_index_series", "rows": 0}

    # CL-20261121-03：dormant 误判修正。
    # 旧实现只按「index 最后一根距今的天数」判休眠，无法区分：
    #   * 真休眠（FB/WR：合约层也无新数据）——应跳过；
    #   * 假休眠（A/JD/PK 因 seam_mismatch 停写，但合约层仍在更新）——必须继续处理，
    #     否则随天数增长越过 DORMANT_DAYS 后被永久跳过，真因被掩盖且不会自愈。
    # 修法（严格限定范围）：仅当品种同时满足
    #   (a) 在口径内 l3_ref.v_tradable_scope（8888 是换月 ratio 门唯一输入，只有
    #       口径内品种的停写才会污染交易链）；且
    #   (b) 合约层仍有新数据（last contract ts > index 最后一根）；
    # 才覆盖 dormant 进入接缝校验。
    # 口径外的老品种（AL/AU/FB/LH/SN/TL/WR/ZN 等）历史曲线与当前重算本就不同源，
    # 它们的合约层也一直有新数据，若一并放开会把「dormant 跳过」变成一片
    # seam_mismatch 报错（实测 dry-run 新增 4 个 FAIL、exit 2）——必须维持跳过。
    dormant = probe[0] < datetime.now(probe[0].tzinfo) - timedelta(days=DORMANT_DAYS)
    if dormant:
        cur.execute("SELECT 1 FROM l3_ref.v_tradable_scope WHERE symbol = %s",
                    (variety + "8888",))
        in_scope = cur.fetchone() is not None
        if in_scope:
            cur.execute("SELECT max(ts) FROM l0_raw.minute_bar "
                        "WHERE layer='contract' AND variety_code=%s AND ts > %s",
                        (variety, probe[0]))
            cts = cur.fetchone()[0]
        else:
            cts = None
        if not in_scope or cts is None:
            return {"variety": variety, "status": "dormant", "rows": 0}
        # 口径内 + 合约层有新数据 → 活跃品种被误判，继续处理并显式标记
        dormant_overridden = True
    else:
        dormant_overridden = False

    anchor = _seam_anchor(cur, variety)
    if anchor is None:
        return {"variety": variety, "status": "no_seam_anchor", "rows": 0}
    seam_day, last_ts, exchange, amt_caliber, dynamic_threshold = anchor

    # 窗口：从「最后一个完整日的前 1 天」开始，保证接缝日能被完整重建。
    # 注意不能用 last_ts（可能只写了 1 根的盘中残段日）——见 _seam_anchor 文档。
    t0 = datetime.combine(seam_day - timedelta(days=1), datetime.min.time()).replace(
        tzinfo=last_ts.tzinfo)
    cur.execute("SELECT max(ts) FROM l0_raw.minute_bar WHERE layer='contract' AND ts >= %s",
                (t0,))
    t_max = cur.fetchone()[0]
    if t_max is None or t_max <= last_ts:
        return {"variety": variety, "status": "no_new_contract_data", "rows": 0}
    t1 = t_max + timedelta(minutes=1)

    cur.execute("""
        SELECT DISTINCT symbol FROM l0_raw.minute_bar
        WHERE variety_code = %s AND layer IN ('contract', 'continuous')
          AND ts >= %s AND ts < %s
    """, (variety, t0, t1))
    syms = [r[0] for r in cur.fetchall()]
    if not syms:
        return {"variety": variety, "status": "no_contract_symbols", "rows": 0}

    # ---- 1) 先做「合约层是否完整」的日级体检，**坏日必须挡在 stage 之外** ----
    #
    # 为什么要在建 stage 之前判：坏日若只是「产出后丢弃」，它仍会参与
    # fetch_front 的「日末持仓量选主力」。RB 实测 2026-11-02 只剩 OI=1732 的
    # RB2706（全库当日 237 个合约 vs 正常 708）→ 主力被选错 → 合成出
    # 2701→2706→2701 两次伪换月，carry 被灌进 cum，**11-03 之后整条指数被平移**。
    # 不参与选主力，才不会污染后面的日子。
    q = _daily_quality(cur, syms, t0, t1)
    med_ctr = float(q["ncontract"].median()) if len(q) else 0.0
    max_oi = float(q["front_oi"].max()) if len(q) else 0.0
    # CL-20261209-05：日合约数门不得拿「历史中位数」当唯一基准 —— 合约会
    # 正常退市（2026-12-09 SI 活跃 universe 从 10~11 收敛到 4：2704/2707/
    # 2709 于 12-09 10:00 正常置 inactive），历史中位数仍 ~5.5 ⇒ 当日 4 个
    # 合约被误判 contracts=4<4.4 → SI8888 拒写 → 38 口径 coverage FAIL。
    # 有权威活跃 universe 时以它为准：当日合约数 >= 活跃数即视为完整；
    # 无 universe 行/表缺失时自动退回旧中位数判据（不改其它品种行为）。
    try:
        cur.execute("SELECT count(*) FROM l3_ref.contract_universe "
                    "WHERE variety_code=%s AND is_active", (variety,))
        active_n = int(cur.fetchone()[0] or 0)
    except Exception:  # noqa: BLE001 —— 表缺失/迁移未应用时退回旧判据
        active_n = 0
    bad_days: list[str] = []
    bad_objs: set = set()
    #: 锚点日（seam_day）合约层完整性。CL-20261216-08：锚点日**不进** stage 剔除
    #: （否则 out 无锚点日 → seam_overlap_too_small），但它的主力若因合约层残缺
    #: 被选错，delta 会把错价差固化到未来所有 bar；故该标记只用作「拼接回退」
    #: （splice）的闸门 —— 锚点日不干净时只允许严格/阶跃路径，否则仍拒写。
    anchor_day_bad: str | None = None
    for r in q.itertuples():
        d = r.d
        # 锚点日及之前属于「已对齐的历史」，只判锚点之后的新日（CL-20261110-01）。
        # 旧写法以 last_ts.date() 为界，盘中残段日会把 11-07 这类残缺交易日
        # 一并跳过 → 残缺合约数据进 stage → 选错主力、污染 carry 累计。
        why = None
        if (med_ctr and r.ncontract < med_ctr * CONTRACT_RATIO_MIN
                and (not active_n or r.ncontract < active_n)):
            why = f"contracts={r.ncontract}<{med_ctr * CONTRACT_RATIO_MIN:.0f}"
        elif max_oi and (pd.isna(r.front_oi) or float(r.front_oi) < max_oi * FRONT_OI_RATIO_MIN):
            why = f"front_oi={r.front_oi} < {max_oi * FRONT_OI_RATIO_MIN:.0f}"
        if d == seam_day:
            anchor_day_bad = why
            continue
        if d < seam_day:
            continue
        if why:
            bad_days.append(f"{d}({why})")
            bad_objs.add(d)

    # 「整天一行都没有」的交易日：上面两个门都看不见它（它压根不出现在 q 里）。
    # 危害不是「少一天」那么轻——synth_8888 会把那天 ffill 成常数平线，直接污染
    # 换月判据（见 1b）。所以必须像坏日一样点名。
    have_days = {r.d for r in q.itertuples()}
    # 缺日必须同时进 bad_objs：只写进 bad_days 是「点名但不拦」——stage_dedup
    # 仍会把这些日子的 continuous 行喂给 fetch_front 选主力，与上面注释承诺的
    # 「像坏日一样拦下」不符（CL-20261107-18 一并修）。
    for ms in _missing_trading_days(cur, seam_day, t_max.date(), have_days):
        bad_days.append(f"{ms}(no_contract_rows)")
        bad_objs.add(date.fromisoformat(ms))

    # ---- 2) 临时 stage_dedup（与全量导入脚本同名同列，直接复用其算法）----
    cur.execute("DROP TABLE IF EXISTS pg_temp.stage_dedup")
    # ⚠ 不要用 `AND NOT (ts::date = ANY(%s))` 配空列表：`= ANY(ARRAY[NULL])` 得到 NULL，
    #   `NOT NULL` 仍是 NULL → 所有行都被滤掉，stage 直接空表。空列表时必须整段不加条件。
    extra = ""
    params = [syms, t0, t1]
    if bad_objs:
        extra = " AND ts::date <> ALL(%s)"
        params.append(sorted(bad_objs))
    cur.execute("CREATE TEMP TABLE stage_dedup AS "
                "SELECT symbol, ts, open, high, low, close, volume, amount, open_interest, "
                "       variety_code, layer "
                "FROM l0_raw.minute_bar "
                "WHERE symbol = ANY(%s) AND ts >= %s AND ts < %s AND close IS NOT NULL"
                + extra, params)
    cur.execute("CREATE UNIQUE INDEX ON stage_dedup (symbol, ts)")
    cur.execute("ANALYZE stage_dedup")

    from load_local_csv_1min import fetch_front, synth_8888  # noqa: E402

    front, carry = fetch_front(cur)
    if front is None or len(front) == 0:
        cur.execute("DROP TABLE IF EXISTS pg_temp.stage_dedup")
        return {"variety": variety, "status": "no_front", "rows": 0}

    out = synth_8888(cur, exchange, variety, amt_caliber, front=front, carry=carry)
    cur.execute("DROP TABLE IF EXISTS pg_temp.stage_dedup")
    cur.execute("DROP TABLE IF EXISTS pg_temp.stage_daily_front")
    if out is None or len(out) == 0:
        return {"variety": variety, "status": "no_out", "rows": 0}

    out = out.set_index("ts").sort_index()

    # ---- 1b) 禁止 ffill 伪造：只保留 front 合约真实有分钟的时刻 ----
    #
    # ``synth_8888`` 末尾有一句 ``cont.reindex(anchor).ffill()``，anchor 是 **888 主连
    # 时间轴**。全量 CSV 导入时 anchor 与 front 同源，ffill 无害；但增量链路的 anchor
    # 来自 ``layer='continuous'``（CSV 遗留），front 来自 ``layer='contract'``，两者
    # 可以不同步：
    #
    #   * 2026-11-02 合约层整天没有 FU 的任何行 → front 为空 → ffill 把 10-30 的收盘
    #     价铺满 11-02 全天 ⇒ 指数变成一条常数平线（实测 344 行同一价位）；
    #   * 2026-10-31 是周六，合约层无数据，同样被 anchor 拉出 865 行假 bar。
    #
    # 常数平线的后果不是「精度差一点」，而是**把换月检测变成随机判据**：ratio 门是
    # ``coalesce(idx_delta,1e9) < 0.40*|cc|``，平线的 ``idx_delta`` 恒为 0 ⇒ 门恒成立
    # ⇒ 任何跳空（含周末跳空）都被判成换月。实测 FU 在 11-02 09:15 的周末跳空
    # -146（10-30 收盘 5436 → 11-02 开盘 5290）被当成换月写进了
    # ``l2_adj.roll_segment``，并连带把另外 7 个品种各写了一段假 offset。
    #
    # 所以这里按「front 真实有分钟」硬裁剪：**缺就是缺**。宁可有洞（``idx_delta`` 为
    # NULL ⇒ 门关闭 ⇒ 保守地不判换月），也绝不写一条会误导判据的假曲线。
    n_filled = len(out)
    out = out.loc[out.index.intersection(front.index)]
    n_filled -= len(out)
    if len(out) == 0:
        return {"variety": variety, "status": "no_front_rows_in_window", "rows": 0,
                "skipped_days": bad_days}

    # ---- 2) 接缝对齐：用「最后一个日盘写全的交易日」求偏移 delta（CL-20261110-01）----
    # seam_day 由 _seam_anchor 给出，绝不能退化成 last_ts.date()：
    # 那天可能只有 1~2 根，重叠不足 10 会让整个 8888 层永久冻结。
    # CL-20261208-04：``ts::date = seam_day`` → 裸 ts 区间（理由同 _seam_anchor，
    # 实测 1260ms → 1.3ms；本查询每个品种跑一次，82 品种累计约 100s）。
    # CL-20261216-08：stored 取到 last_ts 为止（不再只取锚点日记），这样 (a) 锚点日
    # 日盘残差用于严格/阶跃判定，(b) 若需拼接回退，可直接取**接缝末端**（last_ts
    # 附近）的残差中位数，而不必假设「锚点日==最后已写日」。
    _sd0 = datetime.combine(seam_day, dtime.min, tzinfo=last_ts.tzinfo)
    _sd1 = last_ts + timedelta(minutes=1)
    cur.execute("SELECT ts, close FROM l0_raw.minute_bar "
                "WHERE layer='index' AND symbol=%s AND ts >= %s AND ts < %s",
                (variety + "8888", _sd0, _sd1))
    stored = pd.DataFrame(cur.fetchall(), columns=["ts", "close"])
    # numeric 列经 psycopg 回来是 Decimal，直接与 float 相减会 TypeError
    stored["close"] = stored["close"].astype("float64")
    if stored.empty:
        return {"variety": variety, "status": "seam_day_empty", "rows": 0}
    stored["ts"] = pd.to_datetime(stored["ts"], utc=True)
    stored = stored.set_index("ts")["close"]
    common = out.index.intersection(stored.index)
    if len(common) < 10:
        return {"variety": variety, "status": f"seam_overlap_too_small({len(common)})", "rows": 0}
    resid = (out.loc[common, "close"] - stored.loc[common]).astype("float64")
    # CL-20261216-08：残差判定限定在**锚点日日盘（09:00–15:00）**的共同时刻上。
    # 夜盘（21:00 起）归属下一交易日、主力口径可与日盘不同（夜盘换月），冷层化后
    # 又是次日窗口才补写 —— 拿夜盘参与本日接缝校验，会把「夜盘换月」误读成
    # 「本日选错主力」。日盘收盘（15:00）才是当日日末主力与已存日盘口径一致的时点。
    _cst = resid.index.tz_convert("Asia/Shanghai")
    _sess_mask = ((_cst.date == seam_day)
                  & (_cst.time >= SESSION_DAY_START) & (_cst.time < SESSION_DAY_END))
    resid_sess = resid[_sess_mask] if int(_sess_mask.sum()) >= 10 else resid
    spread = float(resid_sess.max() - resid_sess.min())
    # CL-20261208-05：区分「真错」与「日末主力≠盘中主力」的阶跃残差
    # ------------------------------------------------------------
    # 2026-12-08 实证（口径内 M/OI/SR/SS 四个品种）：全日残差 spread=9/40/12/25
    # 被当成 seam_mismatch 拒写，但真因不是选错主力，而是**日末主力与盘中主力不同**：
    #   * 已存序列由实时链写入，盘中用的是当时的主力（M：M2701）；
    #   * 本脚本重算按「每交易日日末持仓量最大」选主力（M：M2705，OI 仅高 0.6%）；
    #   * 两段各用不同合约 ⇒ 残差在切换时刻**阶跃**，阶跃幅度恰等于两合约价差。
    #   实测：M/M2701 vs M2705 OI 1,385,616 vs 1,394,357（差 0.6%）；
    #        OI 214,376 vs 209,585（2%）；SR 373,330 vs 342,999（8%）；SS 1%（1%）。
    # 这时**只有切换之后那一段的残差**才是把未来 bar 接上已存曲线的正确偏移：
    # 未来 bar 用的正是日末主力，切换后重算与已存的合约口径一致 ⇒ 该段残差=常数。
    # 反之若拿全日中位数（混合了切换前那段「错合约」），新 bar 会整体偏移一个价差。
    #
    # 判据从严：尾部窗口必须**整段常数**且点数足够，否则进入拼接回退或 seam_mismatch 拒写。
    # 这条底线没变——变的是「不再是全日一个数，而是允许锚定在日末状态上」，
    # 与 ``_seam_anchor`` 的「日末追平」是同一原则。
    piecewise = False
    spliced = False
    detail_levels = ""
    if spread > SEAM_EPS:
        tail = resid_sess.tail(SEAM_TAIL_MINUTES)
        t_spread = float(tail.max() - tail.min()) if len(tail) else float("inf")
        # 阶跃幅度与位置（仅供干跑排障，帮助人工确认「是主力切换而非选错」）
        lv = resid_sess.round(6)
        # CL-20261209-04：尾段可能不止一次阶跃（盘中 OI 反复交叉 → 残差多级
        # 台阶，2026-12-09 M/OI/SS 实测 tail_spread=2/3/5）。整段常数要求过严，
        # 会把「日末主力仍在交替」误判为真错。按 N15 取**最后一段常数游程**
        # （未来 bar 接的就是这个口径），底线不变：游程仍需 >= SEAM_TAIL_MIN_ROWS
        # 根且 spread <= SEAM_EPS，否则进入拼接回退或 seam_mismatch 拒写。
        vals = tail.to_numpy(dtype="float64")
        cut = len(vals) - 1
        while cut > 0 and abs(float(vals[cut - 1]) - float(vals[-1])) <= SEAM_EPS:
            cut -= 1
        cal = tail.iloc[cut:]
        c_spread = float(cal.max() - cal.min()) if len(cal) else float("inf")
        detail_levels = (f"levels={sorted(lv.unique().tolist())} "
                         f"tail_n={len(tail)} tail_spread={t_spread:.6f} "
                         f"suffix_n={len(cal)} suffix_spread={c_spread:.6f}")
        if len(cal) < SEAM_TAIL_MIN_ROWS or c_spread > SEAM_EPS:
            # ---- CL-20261216-08：拼接回退 ----------------------------------
            # 既非单段常数、也无 ≥10 根常数尾段游程时（12-15 实证 16/38 口径内
            # 品种：实时链在盘中 OI 反复交叉时逐次重写口径，已存日盘是同一天内
            # 多段合约基准的混合；还原侧按日末 OI 单一主力重算 ⇒ 多级台阶/漂移）。
            # 除非日锚点永远等不到「干净尾段」，再叠上冷层导致的锚点回退 = 永久死锁。
            # 回退规则（三条同时成立才允许，否则仍拒写并 exit 2）：
            #   ① 锚点日合约层质量门通过（anchor_day_bad is None），不会把「选错
            #      主力」的价差当偏移写死；
            #   ② out 覆盖到接缝末端：最后一个共同时刻距 last_ts ≤ 30 分钟
            #      （否则末端残差来自更早的日子，不能代表接缝处的口径）；
            #   ③ 残差至少 5 个共同时刻，取其最后 SPLICE_TAIL_MINUTES 分钟的**中位
            #      数**为 delta（单分钟毛刺不进入偏移）。
            # 连续性由构造保证：新写入首根 = out(下一分钟) - delta，与 last_ts 处
            # 残差一致 ⇒ ratio 门只用 idx_delta 差值，常数平移被抵消。
            _jump = common.max() - last_ts
            splice_ok = (anchor_day_bad is None and len(resid) >= 5
                         and _jump <= timedelta(minutes=30))
            if splice_ok:
                st = resid.tail(SPLICE_TAIL_MINUTES)
                delta = float(st.median())
                spliced = True
                detail_levels += (f" splice_n={len(st)} "
                                  f"splice_spread={float(st.max() - st.min()):.6f}")
                logger.warning(
                    f"[8888] {variety} 接缝残差非阶跃（尾段不稳），按末 {len(st)} "
                    f"分钟中位拼接：delta={delta:.4f} {detail_levels}")
            else:
                if anchor_day_bad is not None:
                    detail_levels += f" anchor_day_bad={anchor_day_bad}"
                detail_levels += f" junction_gap_min={_jump.total_seconds() / 60:.1f}"
                return {"variety": variety, "status": f"seam_mismatch(spread={spread:.6f})",
                        "rows": 0, "seam_day": str(seam_day),
                        "dormant_overridden": dormant_overridden,
                        "seam_detail": detail_levels}
        else:
            delta = float(cal.median())
            piecewise = True
            logger.warning(
                f"[8888] {variety} 接缝残差阶跃（日末主力≠盘中主力），按日末段定标："
                f"full_spread={spread:.4f} tail_delta={delta:.4f} {detail_levels}")
    else:
        delta = float(resid_sess.median())

    # ---- 3) 只取新增行（坏日已在 stage 层剔除，不会出现在 out 里）----
    new = out[out.index > last_ts].copy()
    # CL-20261228-12：写入侧按 **bar 自身时间戳** 过交易时段门，与
    # minute_collector / contract_minute_collector 同一判据，堵住 12-28 00:00
    # 幽灵 bar 从 contract 层传播进 index 层（COPY 前最后一道防线）。
    _keep = [is_collection_window(ts.to_pydatetime()) for ts in new.index]
    n_offhour = len(_keep) - sum(_keep)
    if n_offhour:
        new = new[_keep]
        logger.warning(
            f"[8888] {variety} 丢弃 {n_offhour} 根非交易时段 bar"
            f"（幽灵 bar 写入侧防线，CL-20261228-12）")
    if new.empty:
        return {"variety": variety, "status": "up_to_date", "rows": 0,
                "skipped_days": bad_days}
    new["open"] = new["open"] - delta
    new["high"] = new["high"] - delta
    new["low"] = new["low"] - delta
    new["close"] = new["close"] - delta
    new = new.dropna(subset=["close"])
    if new.empty:
        return {"variety": variety, "status": "all_days_skipped", "rows": 0,
                "skipped_days": bad_days}

    if dry_run:
        return {"variety": variety, "status": "dry-run", "rows": len(new),
                "ffill_dropped": n_filled, "skipped_days": bad_days,
                "range": f"{new.index.min()} .. {new.index.max()}",
                "delta": round(delta, 4), "seam_day": str(seam_day),
                "dormant_overridden": dormant_overridden,
                "dynamic_threshold": dynamic_threshold,
                "seam_piecewise": piecewise, "seam_splice": spliced,
                "seam_detail": detail_levels}

    rows = []
    for ts, r in new.iterrows():
        rows.append((
            variety + "8888", ts.to_pydatetime(),
            float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
            int(r["volume"]) if pd.notna(r["volume"]) else 0,
            float(r["amount"]) if pd.notna(r["amount"]) else None,
            float(r["open_interest"]) if pd.notna(r["open_interest"]) else None,
            None, None, None, None,
            variety + "8888", SRC, ts.to_pydatetime(), "index",
            exchange, variety, "single_side", amt_caliber, None, None,
        ))
    cols = ("symbol,ts,open,high,low,close,volume,amount,open_interest,high_limit,"
            "low_limit,pre_close,settle_price,contract,src,ts_end,layer,exchange,"
            "variety_code,caliber_vol,caliber_amt,amount_raw,raw_type")
    ph = ",".join(["%s"] * 23)
    with cur.copy(f"COPY l0_raw.minute_bar ({cols}) FROM STDIN", ) as cp:
        for r in rows:
            cp.write_row(r)
    return {"variety": variety, "status": "written", "rows": len(rows),
            "ffill_dropped": n_filled, "skipped_days": bad_days,
            "delta": round(delta, 4), "seam_piecewise": piecewise,
            "seam_splice": spliced}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variety", action="append", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")

    conn = _connect()
    conn.autocommit = True
    cur = conn.cursor()
    target = a.variety or _varieties(cur)
    logger.info(f"[8888] 目标 {len(target)} 个品种，干跑={a.dry_run}")

    stat: dict[str, int] = {}
    written = 0
    problems = []
    mismatches: list[tuple[str, str]] = []   # 真·数据不一致，必须报 exit 2
    soft_fail: list[tuple[str, str]] = []    # 锚点/重叠类，逐品种记录但不阻断全局
    for v in target:
        try:
            r = extend_one(cur, v, a.dry_run)
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            logger.exception(f"[8888] {v} 失败：{e}")
            problems.append((v, f"exception:{e}"))
            continue
        st = r["status"]
        stat[st] = stat.get(st, 0) + 1
        if st in ("written", "dry-run"):
            written += r["rows"]
        if r.get("skipped_days"):
            problems.append((v, "skip:" + ",".join(r["skipped_days"])))
        # CL-20261110-01：按品种归因，且区分「真不一致」与「锚点异常」。
        # 旧实现把任一 seam_* 状态都算成全局失败，还谎称「未写入任何数据」——
        # 实际 COPY 在循环内逐品种 autocommit，成功品种早就落库了。
        if st.startswith("seam_mismatch"):
            mismatches.append((v, st))
        elif st.startswith(("seam_overlap_too_small", "seam_day_empty",
                            "no_seam_anchor", "no_index_series")):
            soft_fail.append((v, st))
        if st != "up_to_date":
            logger.info(f"[8888] {v}: {r}")

    logger.info(f"[8888] 汇总 {stat}；新增 {written} 行")
    for v, msg in problems:
        logger.warning(f"[8888] ⚠ {v} {msg}")
    for v, st in soft_fail:
        logger.warning(f"[8888] ⚠ {v} 接缝锚点异常 {st}（本品种未写入，其余品种不受影响）")
    if mismatches:
        logger.error(
            f"[8888] 接缝真不一致 {len(mismatches)} 个品种："
            + ", ".join(f"{v}({st})" for v, st in mismatches[:20])
            + " —— 这些品种本轮未写入，其余品种照常写入；"
              "通常是当日合约层主力选错，需人工核对")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

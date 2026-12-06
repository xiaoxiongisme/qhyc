# -*- coding: utf-8 -*-
"""P0-1 组件④：点位校验（含盘口一致性安全闸）。

校验项（详见 PRD §3.4，已按 2026-10-02 实测数据模型修正）：
  1. 合约可交易：real_contract_metadata 可解析（futures_symbol 不含真实合约时回退连续 888）
  2. tick 对齐：price_tick 缺失则跳过并告警（对齐由 service 层 align_to_tick 完成）
  3. 盘口一致性（核心安全闸）：反解价 vs contract_daily 真实合约日频价偏差
  4. 涨跌停：由昨结算 × 板幅算涨跌停价，超板即阻断（CL-20261203-14 接线）
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.logging import logger
from app.core.symbol_code import to_std
from app.execution.roll_policy import real_contract_metadata

#: 实时盘口容差（默认 0.5%）
PRICE_TOL = float(__import__("os").getenv("PRICE_TOL", "0.005"))
#: 日频参照容差（默认 2%，因 contract_daily 为日线）
DAILY_TOL = float(__import__("os").getenv("DAILY_PRICE_TOL", "0.02"))
#: 硬阻断阈值（默认 5%，明显反解错误才阻断，避免日线噪声误杀）
BLOCK_TOL = float(__import__("os").getenv("PRICE_BLOCK_TOL", "0.05"))


def contract_daily_keys(session: Session, real_symbol: str) -> list[str]:
    """经 ``contract_code_map`` 字典解析 contract_daily 的真实键（单一真源）。

    contract_daily 内原生码形态不统一（CZCE 4 位大写 ``FG2701``、SHFE/DCE 小写 ``rb2510``），
    而 ``contract_code_map.observed_native`` 记录的就是该合约在库内**实际被存成**的形态
    （由 ``app.ingest.contract_code build`` 扫描 contract_daily 自身得到）。
    优先用字典解析；若字典缺失该行，再用 std / 大小写兜底，避免依赖 ``to_native`` 的
    3 位 CZCE 启发式（那只适用于天勤订阅码，不等于 contract_daily 存储键）。
    """
    std = to_std(real_symbol)
    cands: list[str] = [std, real_symbol]
    row = session.execute(
        text("SELECT observed_native FROM contract_code_map WHERE std_symbol=:s"),
        {"s": std},
    ).fetchone()
    if row and row[0]:
        for v in str(row[0]).split(","):
            v = v.strip()
            if v:
                cands.append(v)
    cands += [real_symbol.upper(), real_symbol.lower(), std.upper(), std.lower()]
    seen: set[str] = set()
    out: list[str] = []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def fetch_market_price(session: Session, real_symbol: str, when) -> tuple[Optional[float], Optional[str]]:
    """真实合约价取自 contract_daily（日频）。

    bar_*/hourly_bar 仅存 888 连续序列、无真实合约分钟/小时线，故一致性闸使用日频参照。
    返回 (price, granularity)；取不到返回 (None, None)。

    ⚠️ 2026-10-02 两次修正：
      1) 此前用 ``to_native`` 把 CZCE ``FG2701`` 退化成 3 位 ``FG701``，与 contract_daily
         的 4 位存储不符 → 永远取不到价；
      2) 改用 ``contract_code_map.observed_native``（字典单一真源）解析键，大小写仅兜底。
         更耐久的做法是跑 ``app.ingest.contract_code normalize --apply`` 把 contract_daily.symbol
         物理归一为 4 位标准码，届时此处可直接用 ``to_std(real_symbol)``。
    """
    d = when.date() if isinstance(when, datetime) else when
    try:
        from pandas import Timestamp
        if isinstance(when, Timestamp):
            d = when.date()
    except Exception as exc:
        logger.opt(exception=True).warning(f"[silent-swallow] 异常被静默忽略（此处原本为 pass）: {exc}")
    for form in contract_daily_keys(session, real_symbol):
        # ---- R10：优先**真实合约的分钟/小时级**价源（盘中防错，精度高）----
        # 库内当前 minute_bar/bar_5m/hourly_bar **全为 888 连续**、无真实合约行，
        # 故实际仍回退日频；但代码路径已就绪——真实合约分钟线一旦落地即自动收紧容差，
        # 无需再改校验器（check_consistency 按 granularity 选软阈值）。
        for table, tcol, gran in (("minute_bar", "ts", "minute"),
                                  ("hourly_bar", "trade_datetime", "hourly")):
            # SAVEPOINT 只回滚这次探测查询：调用方可能在同一事务里已有写入，
            # 直接 session.rollback() 会静默丢掉那些变更（CL-20261206-13）。
            try:
                with session.begin_nested():
                    row = session.execute(
                        text(f"SELECT close FROM {table} WHERE symbol=:s AND {tcol} <= :t "
                             f"ORDER BY {tcol} DESC LIMIT 1"),
                        {"s": form, "t": when}).fetchone()
                if row and row[0] is not None:
                    return float(row[0]), gran
            except Exception:  # noqa: BLE001 —— 表/列缺失或无该合约行 → 继续降级
                pass  # SAVEPOINT 已回滚本次探测，调用方事务其余部分不受影响
        # ---- 回退：真实合约日频（低精度参照）----
        row = session.execute(
            text("SELECT close FROM contract_daily WHERE symbol=:s AND trade_date <= :d "
                 "ORDER BY trade_date DESC LIMIT 1"),
            {"s": form, "d": d}).fetchone()
        if row is not None and row[0] is not None:
            return float(row[0]), "daily"
    return None, None


def check_tick(price: float, tick: Optional[float]) -> list[str]:
    warns: list[str] = []
    if tick is None or tick <= 0:
        return ["tick 未知，跳过对齐校验（futures_symbol.price_tick 待填充）"]
    aligned = abs(round(price / tick) * tick - price) <= 1e-6
    if not aligned:
        # 非阻断：下单前券商会拒绝非 tick 整数倍报单，这里仅提示
        warns.append(f"price={price} 非 tick={tick} 整数倍（下单前需取整）")
    return warns


def align_to_tick(price: float, tick: Optional[float],
                  direction: str = "BUY") -> tuple[float, bool]:
    """把价格对齐到 tick 整数倍（CL-20261203-13）。

    方向性取整：限价单应取**对自己更有利**的整数倍，避免比对手盘价更差——
    * BUY（限价买）→ 向下取整（floor），避免多付；
    * SELL（限价卖）→ 向上取整（ceil），避免贱卖。
    未知方向（非 BUY/SELL）→ 就近四舍五入（round half up，交易所只要求整数倍）。

    返回 ``(对齐后价格, 是否发生了取整)``。tick 缺失/非正时不取整、原样返回。
    """
    if tick is None or tick <= 0 or price is None:
        return price, False
    import math
    q = price / tick
    if direction == "BUY":
        aligned = math.floor(q + 1e-9) * tick      # 防浮点 2.999999 → floor 成 2
    elif direction == "SELL":
        aligned = math.ceil(q - 1e-9) * tick
    else:
        aligned = round(q) * tick
    changed = abs(aligned - price) > 1e-6
    return round(aligned, 10), changed


def check_consistency(price: float, market: Optional[float], real_symbol: str,
                      granularity: Optional[str],
                      price_space: str = "raw") -> tuple[list[str], list[str]]:
    """盘口一致性安全闸：偏差 > 硬阈值 → 阻断；> 软阈值 → 告警。

    返回 (warnings, blocking_reasons)。
    ⚠️ 2026-10-02 修正：此前 validate 把本函数返回值一律并入 blocks，
    导致软偏差（应仅告警）被误判为阻断。现改为显式返回 (warns, blocks)。
    ⚠️ 2026-10-04 修正（space-aware）：盘口价源 contract_daily 为 **raw 空间** 日频价。
    当 entry 处于 adj 空间时，反解价已减 cum_offset，与 raw 盘口不可比 → 跳过阻断
    （仅记提示）。生产信号走 raw 空间，故不影响实盘；adj 仅用于研究/回测对照。
    """
    if (price_space or "raw").lower() == "adj":
        return [f"adj 空间跳过盘口一致性校验（盘口价源 contract_daily 为 raw 空间，不可比）"], []
    if market is None:
        return [], [f"取不到 {real_symbol} 盘口价（contract_daily 无数据），跳过一致性校验（建议人工核对）"]
    dev = abs(price - market) / max(market, 1e-9)
    if dev > BLOCK_TOL:
        return [], [f"反解价 {price:.2f} 与盘口 {market:.2f} 偏差 {dev:.2%} "
                    f"> 硬阈值 {BLOCK_TOL:.2%}：可能偏移/换月映射错误"]
    soft = DAILY_TOL if granularity == "daily" else PRICE_TOL
    warns: list[str] = []
    if granularity == "daily":
        # ⚠ 参照精度披露（R10）：日频参照只能给到 ±2% 软阈值，**做不了盘中防错**。
        #   根因：库内 minute_bar/bar_5m/hourly_bar 全为 888 连续，无真实合约行。
        #   这条告警长期存在是**如实反映能力边界**，不是可忽略的噪音——
        #   补齐真实合约分钟线后本告警自动消失（届时 granularity=minute/hourly）。
        warns.append(
            f"一致性闸参照为**日频**收盘价（软容差放宽至 {soft:.2%}）："
            f"库内无真实合约分钟/小时线，盘中防错能力受限（R10 待补数据源）")
    if dev > soft:
        warns.append(
            f"反解价 {price:.2f} 与盘口 {market:.2f} 偏差 {dev:.2%}"
            f"（>容差 {soft:.2%}，建议核对）")
    return warns, []


def check_limit(session: Session, real_symbol: str, price: float,
                when) -> tuple[list[str], list[str]]:
    """涨跌停校验：price 超出 [跌停价, 涨停价] 即**阻断**（CL-20261203-14 真正接线）。

    涨跌停价由「昨结算 × 板幅」算出，数据源：
    * ``contract_daily.settle`` —— 昨结算（板幅基准）；
    * ``futures_rule.price_limit`` —— 当日板幅（百分数或小数，``normalize_rate`` 归一）。

    复用 :func:`app.risk.margin_model.limit_band`（与盘前门同一口径，避免两处算板价
    漂移）。任一数据源缺失 → 返回告警但不阻断（缺昨结算/板幅就判不了超板，不能臆断）。
    """
    warns: list[str] = []
    blocks: list[str] = []

    # 昨结算：contract_daily 最近 ≤ when 的 settle（键用 contract_daily_keys 解析）
    d = when.date() if isinstance(when, datetime) else when
    settle = None
    for form in contract_daily_keys(session, real_symbol):
        row = session.execute(
            text("SELECT settle FROM contract_daily WHERE symbol=:s AND trade_date <= :d "
                 "AND settle IS NOT NULL ORDER BY trade_date DESC LIMIT 1"),
            {"s": form, "d": d}).fetchone()
        if row and row[0] is not None:
            settle = float(row[0])
            break
    if settle is None or settle <= 0:
        warns.append(f"{real_symbol} 缺昨结算，无法算涨跌停价（跳过超板校验）")
        return warns, blocks

    # 当日板幅：futures_rule 按品种码（用 product_of 单一真源）
    from app.core.symbol_code import product_of
    from app.risk.margin_model import RuleRow, limit_band
    prod = product_of(real_symbol)
    if not prod:
        warns.append(f"{real_symbol} 无法解析品种码，跳过涨跌停校验")
        return warns, blocks
    rrow = session.execute(
        text("SELECT price_limit FROM futures_rule WHERE code = :c AND trade_date <= :d "
             "AND price_limit IS NOT NULL ORDER BY trade_date DESC LIMIT 1"),
        {"c": prod, "d": d}).fetchone()
    if rrow is None or rrow[0] is None:
        warns.append(f"{real_symbol} 缺板幅（futures_rule.price_limit），跳过超板校验")
        return warns, blocks
    rule = RuleRow(price_limit=rrow[0])
    band = limit_band(settle, rule)
    if band is None:
        warns.append(f"{real_symbol} 板幅/昨结算异常，无法算涨跌停价")
        return warns, blocks
    down, up = band
    if price < down - 1e-9:
        blocks.append(f"{real_symbol} 反解价 {price:.2f} 低于跌停价 {down:.2f}（超板，拒单）")
    elif price > up + 1e-9:
        blocks.append(f"{real_symbol} 反解价 {price:.2f} 高于涨停价 {up:.2f}（超板，拒单）")
    return warns, blocks


def validate(session: Session, real_symbol: str, price: float,
             when, price_space: str = "raw") -> tuple[list[str], list[str]]:
    """返回 (warnings, blocking_reasons)。

    price_space：信号价空间（"raw" 默认 / "adj"）。仅 raw 空间执行盘口一致性闸，
    adj 空间由 check_consistency 内部跳过（盘口价源为 raw 空间，不可比）。
    """
    warns: list[str] = []
    blocks: list[str] = []

    meta = real_contract_metadata(session, real_symbol)
    if meta["source"] == "missing":
        blocks.append(f"{real_symbol} 无元数据（futures_symbol 与连续 888 回退均缺失）")
    elif meta["source"] == "futures_symbol" and not meta["active"]:
        blocks.append(f"{real_symbol} 已标记 inactive")
    elif meta["source"] == "continuous_fallback":
        warns.append(f"{real_symbol} 元数据回退自连续 888（futures_symbol 未含真实合约）")

    warns += check_tick(price, meta["price_tick"])

    market, gran = fetch_market_price(session, real_symbol, when)
    c_warns, c_blocks = check_consistency(price, market, real_symbol, gran, price_space)
    warns += c_warns
    blocks += c_blocks
    l_warns, l_blocks = check_limit(session, real_symbol, price, when)
    warns += l_warns
    blocks += l_blocks
    return warns, blocks

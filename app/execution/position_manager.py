# -*- coding: utf-8 -*-
"""P0-2 Sprint 1 · 持仓聚合与开平推导（G1/G2）。

G1（开平标志）：**必须**由「目标方向 + 当前持仓」推导，禁止用 direction 单独推断——
    这是 P0-2 三个硬缺口之一。开错方向会直接变成反向开仓（真实资金事故）。

G2（持仓真源）：持仓以本模块聚合结果为准（DDL 030 `execution_position` 四字段），
    不依赖方向字符串猜测。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from app.execution import persistence

VALID_EXCHANGES = ("SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX")


@dataclass(frozen=True)
class Position:
    """某 (real_symbol, channel) 的持仓快照。"""

    net_lots: int = 0        # 净持仓，正=多 负=空
    long_lots: int = 0
    short_lots: int = 0
    today_lots: int = 0      # 今仓（平今/平昨费率与保证金差异必需）

    @property
    def is_flat(self) -> bool:
        return self.net_lots == 0


def load_position(real_symbol: str, *, channel: str = "SIM",
                  account: str | None = None, snapshot_date: date | None = None,
                  session=None) -> Position:
    """读指定交易日持仓；新交易日承接最近快照的净仓，但今仓必须归零。"""
    d = snapshot_date or date.today()
    row = persistence.get_position(
        real_symbol, channel=channel, account=account, snapshot_date=d, session=session)
    carried = False
    if row is None:
        row = persistence.get_latest_position(
            real_symbol, channel=channel, account=account, before_date=d, session=session)
        carried = row is not None
    if row is None:
        return Position()
    return Position(
        net_lots=int(row["net_lots"]),
        long_lots=int(row["long_lots"]),
        short_lots=int(row["short_lots"]),
        today_lots=0 if carried else int(row["today_lots"]),
    )


def derive_action(*, direction: str, pos: Position, exchange: str) -> str:
    """由「目标方向 + 当前持仓」推导开平标志。

    规则：
      * 空仓 / 同向加仓 → ``OPEN``
      * 反向平仓：优先平今 (``CLOSE_TODAY``)，无今仓则平昨 (``CLOSE_YEST``)
      * **CZCE 无平今指令** → 一律 ``CLOSE``（交易所差异在此收敛）
    """
    if direction not in ("BUY", "SELL"):
        raise ValueError(f"[fail-loud] direction 非法 {direction!r}，仅 BUY/SELL")
    if exchange not in VALID_EXCHANGES:
        raise ValueError(
            f"[fail-loud] exchange 未知 {exchange!r}，无法推导开平（不默认按 SHFE 处理）"
        )

    if pos.is_flat:
        return "OPEN"
    same_dir = (direction == "BUY" and pos.net_lots > 0) or (
        direction == "SELL" and pos.net_lots < 0
    )
    if same_dir:
        return "OPEN"

    if exchange == "CZCE":
        return "CLOSE"          # 郑商所无平今指令，差异在此收敛
    return "CLOSE_TODAY" if pos.today_lots > 0 else "CLOSE_YEST"


def apply_fill(*, real_symbol: str, action: str, direction: str, fill_lots: int,
               fill_price: float | None = None,
               channel: str = "SIM", account: str | None = None,
               snapshot_date: date | None = None, session=None) -> Position:
    """成交后滚动持仓（写回 execution_position），返回新快照。

    ``fill_price`` 给出时按**加权平均**维护 avg_open_price（G3 止损的成本价基准；
    缺失则不更新该字段——止损读不到成本价时须 fail-loud，不猜）。
    """
    d = snapshot_date or date.today()
    if direction not in ("BUY", "SELL"):
        raise ValueError(f"[fail-loud] direction 非法 {direction!r}")
    if int(fill_lots) <= 0:
        raise ValueError("[fail-loud] fill_lots 必须为正")
    pos = load_position(real_symbol, channel=channel, account=account,
                        snapshot_date=d, session=session)
    sign = 1 if direction == "BUY" else -1
    net, lng, shrt, today = pos.net_lots, pos.long_lots, pos.short_lots, pos.today_lots
    row = persistence.get_position(
        real_symbol, channel=channel, account=account, snapshot_date=d, session=session)
    if row is None:
        row = persistence.get_latest_position(
            real_symbol, channel=channel, account=account, before_date=d, session=session)
    avg = (row or {}).get("avg_open_price")

    if action in ("CLOSE", "CLOSE_TODAY", "CLOSE_YEST"):
        if net == 0:
            raise ValueError(f"[fail-loud] {real_symbol} 空仓拒绝 CLOSE 成交")
        expected = "SELL" if net > 0 else "BUY"
        if direction != expected:
            raise ValueError(
                f"[fail-loud] {real_symbol} 平仓方向错误：net={net} 应 {expected}，收到 {direction}")
        available = lng if direction == "SELL" else shrt
        if int(fill_lots) > available:
            raise ValueError(
                f"[fail-loud] {real_symbol} 平仓 {fill_lots} 手超过可平 {available} 手")
        if action == "CLOSE_TODAY" and int(fill_lots) > today:
            raise ValueError(
                f"[fail-loud] {real_symbol} 平今 {fill_lots} 手超过今仓 {today} 手")
        if action == "CLOSE_YEST" and int(fill_lots) > available - today:
            raise ValueError(
                f"[fail-loud] {real_symbol} 平昨 {fill_lots} 手超过昨仓 {available - today} 手")

    if action == "OPEN":
        net_before = net
        net = net_before + sign * fill_lots
        if sign > 0:
            lng += fill_lots
        else:
            shrt += fill_lots
        today += fill_lots            # 开仓即今仓（平今/平昨费率与保证金差异必需）
        if fill_price is not None:
            if net_before == 0:
                avg = float(fill_price)          # 原为空仓 → 成本价=本次成交价
            else:
                # 加权平均（与持仓方向一致，net_before 与 sign 同号）
                if avg is None:
                    raise ValueError(
                        f"[fail-loud] {real_symbol} 已有持仓 net={net_before} 但 avg_open_price 缺失，"
                        "无法加权平均——拒绝加仓，避免成本价被猜错污染止损"
                    )
                avg = (float(avg) * abs(net_before) + float(fill_price) * fill_lots) / abs(net)
    elif action in ("CLOSE", "CLOSE_TODAY", "CLOSE_YEST"):
        # CL-20261203-01：平仓净仓变动方向与开仓一致——BUY 恒增净仓、SELL 恒减净仓。
        # 旧代码 `net -= sign*fill_lots` 方向反了：卖平多会让 net 越平越多（平多 +2 变 -2 的反向）。
        net += sign * fill_lots
        if sign > 0:      # 买入平空
            shrt = max(0, shrt - fill_lots)
        else:             # 卖出平多
            lng = max(0, lng - fill_lots)
        if action == "CLOSE_TODAY":
            today = max(0, today - fill_lots)
        elif action == "CLOSE":   # CZCE 不区分今昨，按今仓优先扣（best-effort）
            today = max(0, today - min(today, fill_lots))
        # CLOSE_YEST：不动 today
        if net == 0:
            avg = None      # 平净后成本价失效
    else:
        raise ValueError(f"[fail-loud] 未知 action {action!r}")

    persistence.upsert_position(
        real_symbol=real_symbol, net_lots=net, long_lots=lng, short_lots=shrt,
        today_lots=today, avg_open_price=avg, channel=channel, account=account,
        snapshot_date=d, session=session,
    )
    return Position(net_lots=net, long_lots=lng, short_lots=shrt, today_lots=today)

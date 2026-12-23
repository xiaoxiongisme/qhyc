# -*- coding: utf-8 -*-
"""流畅趋势 + 路径 A/B 叠加：参数与口径快照（CL-20261223-05）。

所有口径显式声明、可序列化、可审计；禁止在下游硬编码另一套默认值。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

MARGIN_SNAPSHOT_DATE = "2026-12-04"
MARGIN_SNAPSHOT_SOURCE = (
    "用户桌面 qhyc_费率和保证金核对_20261205.xlsx「保证金率」sheet（快照 2026-12-04，"
    "多空同值）；AO 在该快照缺失，按系统数据库 12% 兜底。"
)

#: 38 白名单品种保证金率（小数形式，如 0.15 = 15%）。
#: 38 品种均值 14.605% ≈ 14.61%，区间 10%~29%。
#: ⚠️ 不得替换为统一 10% 假设，也不得混用 l3_ref.cfg_symbol_margin 的多空分开均值。
MARGIN_RATE_SNAPSHOT_20261204: dict[str, float] = {
    "A": 0.12, "AO": 0.12, "AP": 0.16, "BR": 0.22, "BU": 0.22,
    "C": 0.10, "CF": 0.13, "EB": 0.16, "EG": 0.16, "FG": 0.16,
    "FU": 0.29, "HC": 0.11, "I": 0.14, "JD": 0.13, "JM": 0.20,
    "L": 0.15, "M": 0.13, "MA": 0.15, "OI": 0.13, "P": 0.14,
    "PF": 0.15, "PK": 0.12, "PP": 0.15, "PX": 0.15, "RB": 0.11,
    "RM": 0.13, "SA": 0.14, "SF": 0.13, "SH": 0.15, "SI": 0.16,
    "SM": 0.13, "SP": 0.11, "SR": 0.11, "SS": 0.11, "TA": 0.15,
    "UR": 0.15, "V": 0.15, "Y": 0.13,
}

#: 路径 B 分档默认阈值：(gap_p90 下界, 空仓窗口 W 交易日)，按降序匹配。
#: 来自 2026-12-23 双数据源实测：高跳空 7 品种 JD/SA/SH/AP/JM/FG/MA ≥5% → ±3 日；
#: 中跳空 1%~5% → ±2 日；低跳空 <1% → ±1 日。
DEFAULT_GAP_TIERS: tuple[tuple[float, int], ...] = ((0.05, 3), (0.01, 2), (0.0, 1))


@dataclass(frozen=True)
class FlowParams:
    """流畅段定义 + 路径 A/B 叠加 + 执行门禁的完整参数快照。"""

    # ---- 数据口径 ----
    #: 'plf' = 以盘立方 MI 为唯一基准（生产影子层 l3_ref.plf_mi_map 对齐）；
    #: 'server' = 服务器 888 会话网格（仅作对照，两者数值不可混算）
    data_source: str = "plf"
    bar_freq: str = "60m"

    # ---- 流畅定义（2026-12-23 锁定基准）----
    reversal_pct: float = 0.005        # 0.5% 反转切段
    return_target: float = 0.15        # 15% 保证金收益门槛（基准；另有 20%/40% 预设）
    use_margin_target: bool = True     # True: 价格幅度门槛 = return_target × margin_rate
    er_min: float = 0.70               # 整段 ER 下限
    rolling_er_min: float = 0.30       # 任意滚动窗口 ER 下限
    rolling_er_window: int = 20        # 滚动窗口长度（小时 bar）
    max_bars: int = 80                 # 最长持续 bar 数（80H）
    max_dd_pct: float = 0.03           # 最大回撤上限（3%）

    # ---- 路径 A / B 叠加 ----
    path_a_enabled: bool = True        # A：当日移仓价差如实计入，纠偏段收益
    path_b_enabled: bool = True        # B：换月窗口内不开新仓（按品种分档）
    gap_tiers: tuple[tuple[float, int], ...] = field(default_factory=lambda: DEFAULT_GAP_TIERS)

    # ---- 资金与风控（当前统一口径）----
    capital: float = 50000.0
    risk_per_trade: float = 1000.0

    # ---- 执行门禁（硬隔离，默认全关）----
    execution_enabled: bool = False
    paper_only: bool = True
    pool_id: str = "flow-research"
    #: 未事前证明前禁止把段级意图转成可下单意图（"段值得抓但事前抓不到"裁决未解除）
    require_pre_entry_proof: bool = True

    def __post_init__(self) -> None:
        if self.data_source not in ("plf", "server"):
            raise ValueError(f"[fail-loud] data_source 仅 plf/server，收到 {self.data_source!r}")
        if not 0 < self.reversal_pct < 1:
            raise ValueError(f"[fail-loud] reversal_pct 越界: {self.reversal_pct}")
        if not 0 < self.return_target < 1:
            raise ValueError(f"[fail-loud] return_target 越界: {self.return_target}")
        if not 0 <= self.er_min <= 1 or not 0 <= self.rolling_er_min <= 1:
            raise ValueError("[fail-loud] ER 门槛必须在 [0,1]")
        if self.rolling_er_window < 2 or self.max_bars < 2 or not 0 < self.max_dd_pct < 1:
            raise ValueError("[fail-loud] 窗口/时长/回撤参数非法")
        if self.execution_enabled and self.paper_only:
            raise ValueError(
                "[fail-loud] execution_enabled=True 与 paper_only=True 冲突："
                "实盘启用必须显式 paper_only=False 并先过事前信号关")
        if self.execution_enabled and self.require_pre_entry_proof:
            raise ValueError(
                "[fail-loud] 事前信号关未证明前禁止实盘启用（require_pre_entry_proof=True）")
        for thr, w in self.gap_tiers:
            if thr < 0 or w < 0:
                raise ValueError(f"[fail-loud] gap_tiers 非法: {(thr, w)}")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


#: 盘立方 MI 基准 15% 门槛（与报告 19,475 段 / 33.41% 同口径）
PRESET_FLOW_15_PLF = FlowParams(data_source="plf", return_target=0.15)
#: 盘立方 MI 基准 20% 门槛（12,608 段 / 24.31%）
PRESET_FLOW_20_PLF = FlowParams(data_source="plf", return_target=0.20)
#: 用户资金统一口径 40% 保证金收益（幅度 = 0.4 × 保证金率）
PRESET_FLOW_40_CAPITAL = FlowParams(data_source="plf", return_target=0.40)
#: 服务器 888 对照口径（仅对照，不混算）
PRESET_FLOW_15_SERVER = FlowParams(data_source="server", return_target=0.15)


def margin_rate_of(product: str, overrides: dict[str, float] | None = None) -> float:
    """取品种保证金率；缺失 fail-loud，禁止统一 10% 静默兜底。"""
    if overrides and product in overrides:
        v = float(overrides[product])
    elif product in MARGIN_RATE_SNAPSHOT_20261204:
        v = float(MARGIN_RATE_SNAPSHOT_20261204[product])
    else:
        raise KeyError(
            f"[fail-loud] {product} 不在用户保证金率快照（{MARGIN_SNAPSHOT_DATE}）中，"
            f"请显式传入 overrides 或补全快照，禁止回退统一 10%")
    if not 0 < v < 1:
        raise ValueError(f"[fail-loud] {product} 保证金率非法: {v}")
    return v

"""Hypertable 最新值聚合的时间下界规范（CL-20261228-06）。

背景（2026-12-28 L1 实证）：
    对 620/282 个 chunk 的 hypertable 执行 ``max(时间列)`` 而不带时间下界，
    TimescaleDB 规划器需遍历全部 chunk，单条查询耗时 1.0-7.9s，并放大后端
    anon-rss；与 5m 扫描并发叠加后触发第 8/9 次 PG cgroup OOM
    （dmesg 11:21:01 / 11:26:18）。带 7 天下界后同一查询降至 8.7ms，
    返回值逐位一致（2026-12-28 10:45:00+08）。

约束：所有「取最新时间戳」的 hypertable 聚合必须带时间下界；
      新鲜度基准类查询用 ``BASELINE_MAX_DAYS`` 以保留长断更判定能力。
"""
from __future__ import annotations

#: 通用最新值窗口（天）：业务只关心近 7 天产出，超过即视为停更/不可用。
RECENT_MAX_DAYS = 7

#: 新鲜度基准类查询窗口（天）：需兼容一年内历史断更的判定。
BASELINE_MAX_DAYS = 365

#: 允许的表 → 时间列白名单（同时作为 SQL 拼接的注入防护）。
MAX_AGG_TABLES: dict[str, str] = {
    "hourly_bar": "trade_datetime",
    "minute_bar": "ts",
    "public.minute_bar": "ts",
    "l0_raw.minute_bar": "ts",
    "l1_mkt.bar_60m": "bucket",
    "l1_mkt.bar_5m": "bucket",
    "l2_adj.bar_60m_ba": "bucket",
}


def recent_max_sql(table: str, col: str, days: int | None = None) -> str:
    """生成带时间下界的 ``max(时间列)`` SQL。

    ``table`` / ``col`` 必须在白名单内，``days`` 为 1..BASELINE_MAX_DAYS 的整数。
    """
    key = str(table).lower()
    if key not in MAX_AGG_TABLES or MAX_AGG_TABLES[key] != str(col).lower():
        raise ValueError(f"unsupported hypertable/time column: {table}.{col}")
    d = int(days if days is not None else RECENT_MAX_DAYS)
    if not (1 <= d <= BASELINE_MAX_DAYS):
        raise ValueError(f"lookback days out of range: {d}")
    return (
        f"SELECT max({col}) FROM {table} "
        f"WHERE {col} >= now() - interval '{d} days'"
    )

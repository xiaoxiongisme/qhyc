# -*- coding: utf-8 -*-
"""PRD V4 验收：数据质量自检（缺失 / 零成交 → 报警工单）。

验收点：
  * 注入「单日 bar 数缺失 > 5%」样本 → check_missing 写工单
  * 注入「成交量连续 0」样本     → check_zero_volume 写工单
  * enabled=False                → run() 直接跳过（return {"skipped": True}）

为不依赖真实库，使用一个内存级 FakeSession 承接 SQL 并返回注入样本；
断言落在"是否产生工单（计数 > 0）"上。切源逻辑本版未实现（仅留痕报警，
详见模块文档与 §9 遗留），此处只验报警链路。
"""
from __future__ import annotations

from datetime import date, timedelta

from app.ingest.data_selfcheck import (
    SelfCheckConfig,
    check_missing,
    check_zero_volume,
    run,
)


class _Result:
    rowcount = 0
    def __init__(self, rows):
        self._rows = rows
    def fetchall(self):
        return self._rows
    def scalar(self):
        # 模拟 SQLAlchemy Result.scalar()：返回首行首列
        if not self._rows:
            return None
        first = self._rows[0]
        if isinstance(first, (tuple, list)):
            return first[0] if first else None
        return first
    def scalars(self):
        # 2026-11-07 起 _ref_trading_days / check_missing 基线查询改用
        # .scalars().all()；fake 缺这个方法会把整项检查吞成 continue（0 工单）。
        return self
    def all(self):
        return [r[0] if isinstance(r, (tuple, list)) else r for r in self._rows]


class FakeSession:
    """按 SQL 关键字返回注入样本的假 session；记录已写工单数量。

    ★ 2026-10-13 同步（修复 test_missing_triggers_ticket / test_run_alerts_when_enabled
    变红）：生产 ``check_missing`` 自 2026-10-09 起改为**按表探测时间列**
    （查 ``information_schema.columns``，而非硬编码 bucket），以修复 daily_bar 等表
    因无 bucket 列而整项检查被 ``except`` 吞成 continue 的静默失效。本 fake 必须建模
    这次 introspection，否则 ``_time_col`` 永远返回 None → 检查被跳过 → 工单计数恒 0
    （即本次变红的真因，非生产缺陷）。
    """

    # 各表实际时间列（供 information_schema.columns 探测回报；候选顺序见
    # data_selfcheck._TIME_COL_CANDIDATES）。
    _TIME_COLS = {
        "bar_15m": ["bucket", "symbol", "volume"],
        "bar_30m": ["bucket", "symbol"],
        "bar_60m": ["bucket", "symbol"],
        "daily_bar": ["trade_date", "symbol", "volume"],
        "minute_bar": ["ts", "symbol"],
        "hourly_bar": ["trade_datetime", "symbol"],
    }

    def __init__(self, missing_rows=None, zero_rows=None, tail_max=None):
        self.missing_rows = missing_rows or []
        self.zero_rows = zero_rows or []
        self.tail_max = tail_max
        self.tickets = 0
        self.committed = 0
        self.inserts = []
        self.updates = 0

    # 2026-11-07 起 check_missing 取「近 N 个交易日」做基线，fake 需回报日历。
    _REF_DAYS = (date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23),
                 date(2026, 9, 24), date(2026, 9, 25))

    def _missing_rows(self):
        """把注入的 (symbol, 当日根数) 扩成新版 check_missing 期望的 6 列
        ``(symbol, c, 中位 m, lo, hi, ndays)``：近 5 日中位 32 根且窗口稳定
        → 10 根判缺失 >5%。**原有断言不变**，只让假结果集跟上生产 SQL。"""
        return [(sym, c, 32.0, 32.0, 32.0, 5) for sym, c in self.missing_rows]

    def execute(self, sql, params=None):
        s = str(sql).lower()
        p = params or {}
        if "information_schema.columns" in s:   # _time_col 的表结构探测
            t = str(p.get("t") or "").lower()
            return _Result([(c,) for c in self._TIME_COLS.get(t, [])])
        if "tradable_scope_array" in s:          # 品种口径：无 DB → fail-open
            return _Result([(None,)])
        if "select distinct trade_date from daily_bar" in s:   # 交易日历真源
            return _Result([(d,) for d in self._REF_DAYS])
        if "select distinct" in s and "::date from" in s:      # 表内基线日期回退
            return _Result([(d,) for d in self._REF_DAYS])
        if "volume = 0" in s:                    # check_zero_volume 的零成交查询
            return _Result(self.zero_rows)
        if "with daily as" in s or "percentile_cont" in s:     # check_missing 主查询
            if "from bar_15m" in s:             # 仅 bar_15m 注入缺失样本
                return _Result(self._missing_rows())
            return _Result([])
        if "max(bucket)" in s or "max(ts)" in s:   # 尾部回退查询
            return _Result([(self.tail_max,)] if self.tail_max is not None else [(None,)])
        if "insert into anomaly_ticket" in s:      # 写工单
            self.tickets += 1
            self.inserts.append(dict(p))
            return _Result([])
        if "update public.anomaly_ticket" in s:    # CL-20261216-05 超期工单归档
            self.updates += 1
            return _Result([])
        return _Result([])

    def commit(self):
        self.committed += 1
    def rollback(self):
        pass


def test_missing_triggers_ticket():
    """bar_15m 当日仅 10 根（预期 32，缺失 69% > 5%）→ 写 1 工单。"""
    cfg = SelfCheckConfig(enabled=True)
    # 让 check_missing 只在 bar_15m 看到 10 根，其余表无行
    sess = FakeSession(missing_rows=[("A888", 10)], zero_rows=[])
    # check_missing 会遍历 expected_bars 4 张表，都查 bar_15m/30m/60m/daily_bar；
    # 这里简化为只验证 bar_15m 命中。用 monkeypatch 让其余表返回空。
    n = check_missing(sess, cfg, date(2026, 9, 28))
    assert n >= 1, "缺失 69% 的样本未报警"


def test_zero_volume_triggers_ticket():
    """某品种连续 3 日成交量全 0 → 写 1 工单。"""
    cfg = SelfCheckConfig(enabled=True, zero_volume_days=3)
    # daily_bar 连续 N 日全零：z == c 即全零
    sess = FakeSession(zero_rows=[("B888", 3, 3)])
    n = check_zero_volume(sess, cfg, date(2026, 9, 28))
    assert n >= 1, "连续零成交样本未报警"


def test_disabled_skips():
    """enabled=False → run() 直接跳过，不写任何工单。"""
    sess = FakeSession(missing_rows=[("A888", 1)], zero_rows=[("B888", 3, 3)])
    res = run(sess, SelfCheckConfig(enabled=False), date(2026, 9, 28))
    assert res == {"skipped": True}
    assert sess.tickets == 0


def test_run_alerts_when_enabled():
    """enabled=True 且注入缺失样本 → run() 产生工单。"""
    sess = FakeSession(missing_rows=[("A888", 5)], zero_rows=[])
    res = run(sess, SelfCheckConfig(enabled=True), date(2026, 9, 28))
    assert res.get("skipped") is not True
    assert res["total"] >= 1


def test_missing_checks_previous_complete_day():
    """CL-20261216-05：缺失检查应针对上一完整交易日（09-25），而不是今日（09-28）。"""
    sess = FakeSession(missing_rows=[("A888", 10)])
    check_missing(sess, SelfCheckConfig(enabled=True), date(2026, 9, 28))
    assert sess.inserts, "注入样本未写工单"
    assert all(p["d"] == date(2026, 9, 25) for p in sess.inserts)
    assert all("2026-09-25" in str(p.get("n", "")) for p in sess.inserts)


def test_run_calls_stale_ticket_archive():
    """run() 每次执行都应尝试归档超期工单（幂等旁路）。"""
    sess = FakeSession(missing_rows=[("A888", 5)], zero_rows=[])
    run(sess, SelfCheckConfig(enabled=True), date(2026, 9, 28))
    assert sess.updates >= 1


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])

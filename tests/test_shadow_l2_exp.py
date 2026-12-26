# -*- coding: utf-8 -*-
"""CL-20261226-21：E 影子通道实验组纯逻辑、隔离性与 streak 规则单测（不连生产库）。"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

import scripts.ops.shadow_l2_recon as s


def test_exp_sql_and_script_have_no_production_writes():
    from pathlib import Path
    src = Path(s.__file__).read_text(encoding="utf-8")
    assert "SET TRANSACTION READ ONLY" in src
    upper = src.upper()
    for bad in ("INSERT INTO L2_ADJ", "UPDATE L2_ADJ", "DELETE FROM L2_ADJ",
                "DROP TABLE L2_ADJ", "CREATE TABLE L2_ADJ", "TRUNCATE L2_ADJ"):
        assert bad not in upper, bad
    for sql in (s.LATERAL_RECON_SQL, s.E2_SET_META_SQL, s.E3_WINDOW_SQL):
        # 禁大表 SELECT DISTINCT 扫描（IS DISTINCT FROM 是合法逐行比较，不得误伤）
        assert not re.search(r"\bSELECT\s+DISTINCT\b", sql, re.IGNORECASE), sql[:80]
        u = sql.upper()
        assert "INSERT" not in u and "UPDATE" not in u and "DELETE" not in u
    assert "shadow_cl18.l2_recon_exp_log" in src


def test_paired_median_ms_counterbalanced_order_and_speedup(monkeypatch):
    clock = [0.0]
    calls: list[str] = []

    def fake_monotonic():
        return clock[0]

    def fn_a():
        calls.append("A")
        clock[0] += 0.020  # A 每次 20ms

    def fn_b():
        calls.append("B")
        clock[0] += 0.010  # B 每次 10ms

    monkeypatch.setattr(s.time, "monotonic", fake_monotonic)
    ma, _, mb, _, wins, np_ = s._paired_median_ms(fn_a, fn_b, pairs=4)
    # 交错顺序严格为 A B / B A / A B / B A（不计预热首两轮）
    assert "".join(calls)[:2] == "AB" and "".join(calls)[2:] == "ABBAABBA"
    assert ma == 20.0 and mb == 10.0 and wins == 4 and np_ == 4


def test_e1_lateral_sql_produces_identical_columns_shape():
    q = s.LATERAL_RECON_SQL.format(src="l1_mkt.bar_5m", dst="l2_adj.bar_5m_ba")
    # off.off 必须只来自单次 LATERAL 子查询，不再含 5 次重复标量子查询
    assert q.count("FROM l2_adj.roll_segment") == 1
    assert q.count("LEFT JOIN LATERAL") == 1
    for col in ("open", "high", "low", "close"):
        assert f"b.{col} + off.off AS {col}" in q


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeSession:
    """按 SQL 特征返回内存样本，支持 compute_streak 全部查询分支。"""

    def __init__(self, ctrl_rows, exp_rows, cal):
        self.ctrl_rows = ctrl_rows
        self.exp_rows = exp_rows
        self.cal = cal

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if "FROM shadow_cl18.l2_recon_log GROUP BY as_of_date" in sql:
            return _FakeResult(self.ctrl_rows)
        if "FROM shadow_cl18.l2_recon_exp_log GROUP BY as_of_date" in sql:
            return _FakeResult(self.exp_rows)
        if "FROM futures_rule" in sql:
            return _FakeResult([(d,) for d in self.cal if d <= params["hi"]])
        raise AssertionError(f"unexpected SQL: {sql}")


def _mk_day(d, c_eq=4, e_eq=12, min_sp=10.0, rp=14.87, dp=62.0):
    c = (d, 4, c_eq, Decimal(str(rp)), Decimal(str(dp)))
    e = (d, 12, e_eq, min_sp)
    return c, e


def test_compute_streak_requires_consecutive_trading_days_and_speedup():
    # 交易日历：12-24(四)、12-25(五)、12-28(一)、12-29(二)
    d23, d24, d25, d28, d29 = (date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 25),
                               date(2026, 12, 28), date(2026, 12, 29))
    cal = [d25, d24, d23]  # SQL 返回 DESC
    cs = [_mk_day(d23)[0], _mk_day(d24)[0], _mk_day(d25)[0]]
    es = [_mk_day(d23)[1], _mk_day(d24)[1], _mk_day(d25)[1]]

    # 1) 连续 3 个交易日全达标，最新样本=周五 12-25；周末不额外清零
    st, _ = s.compute_streak(_FakeSession(cs, es, cal))
    assert st == 3

    # 2) 中间 12-24 漏跑（无样本），12-25 最新样本自身合格但日历不连续 → streak=1 而非 2
    cs_gap = [_mk_day(d23)[0], _mk_day(d25)[0]]
    es_gap = [_mk_day(d23)[1], _mk_day(d25)[1]]
    st_gap, _ = s.compute_streak(_FakeSession(cs_gap, es_gap, cal))
    assert st_gap == 1

    # 3) 实验组某项 speedup<=1 或 diff>0（体现在 e_eq<12）→ 最新日即断，streak=0
    es_slow = [_mk_day(d23)[1], _mk_day(d24)[1], _mk_day(d25, e_eq=11, min_sp=0.8)[1]]
    st_slow, note = s.compute_streak(_FakeSession(cs, es_slow, cal))
    assert st_slow == 0 and "min_speedup=0.8" in note
    # note 应区分最新达标日与中断日：12-24 达标、12-25 断链时 last_ok 必须是 12-24
    es_mid = [_mk_day(d23)[1], _mk_day(d24, e_eq=11)[1], _mk_day(d25)[1]]
    st_mid, note_mid = s.compute_streak(_FakeSession(cs, es_mid, cal))
    assert st_mid == 1 and "latest_ok[2026-12-25" in note_mid and "stopped_at[2026-12-24" in note_mid

    # 4) 水位超首日基线 +1.0pp：最新日破水位 → 0；中间日破水位 → 只保留最新连续段 1
    cs_water_last = [_mk_day(d23)[0], _mk_day(d24)[0], _mk_day(d25, dp=63.01)[0]]
    st_w0, _ = s.compute_streak(_FakeSession(cs_water_last, es, cal))
    assert st_w0 == 0
    cs_water_mid = [_mk_day(d23)[0], _mk_day(d24, dp=63.01)[0], _mk_day(d25)[0]]
    st_w1, _ = s.compute_streak(_FakeSession(cs_water_mid, es, cal))
    assert st_w1 == 1

    # 5) 周一已出样本后正常延续到 4
    cal4 = [d28, d25, d24, d23]
    cs4 = cs + [_mk_day(d28)[0]]
    es4 = es + [_mk_day(d28)[1]]
    st4, _ = s.compute_streak(_FakeSession(cs4, es4, cal4))
    assert st4 == 4

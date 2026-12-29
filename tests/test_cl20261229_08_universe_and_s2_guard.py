# -*- coding: utf-8 -*-
"""CL-20261229-08 · 合约清单品种级 inactive 收敛 + S2 对账守卫 T+1 到期分母回归。

对应两处生产实证：
1. 2026-12-29 05:45 全量刷新漏返回 EB（10 个合约），旧 sync_universe 把整品种
   未出现合约一律置 is_active=false，导致 resolve_hot_contracts 三路均缺、EB
   掉出热采集清单（5M-HOT-CONTRACT-FRESH FAIL）。
2. S2-DUAL-TRACK-RECON-WIRED 把 T+0 刚平仓、尚未到次日 09:40 对账窗口的计划计入
   分母造成假红（plan 104 于 10:56 平仓触发 15/16）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest


UTC = timezone.utc
OLD_TS = datetime(2026, 12, 28, 9, 30, tzinfo=UTC)


class _Result:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def all(self):
        return self._rows

    def scalar_one(self):
        return self._scalar


class _FakeUniverseSession:
    """内存模拟 l3_ref.contract_universe，按 SQL 语义执行（含 seen/delisted 过滤）。"""

    def __init__(self, store):
        self.store = dict(store)
        self.last_update_sql = ""
        self.committed = False

    def commit(self):
        self.committed = True

    def execute(self, clause, params=None):
        sql = str(clause)
        params = params or {}
        if sql.startswith("CREATE ") or "CREATE TABLE" in sql or "CREATE INDEX" in sql:
            return _Result()
        if "INSERT INTO l3_ref.contract_universe" in sql:
            for r in params:
                sym = r["symbol"]
                self.store[sym] = {
                    "symbol": sym,
                    "variety_code": str(r["variety_code"]).upper(),
                    "is_active": True,
                    "captured_at": r["now"],
                }
            return _Result()
        if "UPDATE l3_ref.contract_universe SET is_active=false" in sql:
            self.last_update_sql = sql
            assert "seen_vars" in sql, "inactive 收敛必须限定在本轮返回的品种内"
            now = params["now"]
            seen = set(params["seen_vars"])
            dels = set(params["delisted_vars"])
            for row in self.store.values():
                if row["is_active"] and row["captured_at"] < now and (
                    row["variety_code"] in seen or row["variety_code"] in dels
                ):
                    row["is_active"] = False
            return _Result()
        if "SELECT count(*) FROM l3_ref.contract_universe WHERE is_active" in sql:
            n = sum(1 for r in self.store.values() if r["is_active"])
            return _Result(scalar=n)
        if "SELECT DISTINCT upper(variety_code)" in sql:
            seen = set(params["seen_vars"])
            dels = set(params["delisted_vars"])
            vs = sorted({
                r["variety_code"] for r in self.store.values()
                if r["is_active"] and r["variety_code"] not in seen and r["variety_code"] not in dels
            })
            return _Result(rows=[(v,) for v in vs])
        raise AssertionError(f"未预期的 SQL: {sql[:120]}")


def _seed_store():
    return {
        "EB2702": {"symbol": "EB2702", "variety_code": "EB", "is_active": True, "captured_at": OLD_TS},
        "EB2701": {"symbol": "EB2701", "variety_code": "EB", "is_active": True, "captured_at": OLD_TS},
        "RB2705": {"symbol": "RB2705", "variety_code": "RB", "is_active": True, "captured_at": OLD_TS},
        "RB2605": {"symbol": "RB2605", "variety_code": "RB", "is_active": True, "captured_at": OLD_TS},
        "ZC2605": {"symbol": "ZC2605", "variety_code": "ZC", "is_active": True, "captured_at": OLD_TS},
    }


def test_sync_universe_keeps_missing_variety_and_clears_seen_variety(monkeypatch):
    from app.ingest import contract_universe as uni

    monkeypatch.setattr(uni, "_delisted", lambda s: {"ZC"})
    s = _FakeUniverseSession(_seed_store())
    # 本轮只返回 RB2705（RB 内 RB2605 真消失）和 EB2702（EB 内 EB2701 真消失）；
    # 另构造一个 RB 整品种 0 返回的场景见下一个测试。此处先测「EB 只缺 1 个合约」与「EB 整品种缺」分开：
    rows = [
        {"symbol": "EB2702", "variety_code": "EB", "exchange": "DCE"},
        {"symbol": "RB2705", "variety_code": "RB", "exchange": "SHFE"},
    ]
    # 先验证品种内真下架：EB2701 与 RB2605 同品种有返回但未出现 → 置 False；ZC 退市 → 置 False
    uni.sync_universe(s, rows)
    assert s.store["EB2702"]["is_active"] is True
    assert s.store["EB2701"]["is_active"] is False
    assert s.store["RB2705"]["is_active"] is True
    assert s.store["RB2605"]["is_active"] is False
    assert s.store["ZC2605"]["is_active"] is False
    assert s.committed


def test_sync_universe_does_not_kill_wholly_missing_variety(monkeypatch):
    from app.ingest import contract_universe as uni

    monkeypatch.setattr(uni, "_delisted", lambda s: {"ZC"})
    store = _seed_store()
    store.pop("EB2701")  # EB 本轮只剩 EB2702 在册
    s = _FakeUniverseSession(store)
    # EB 整品种 0 返回（接口超时/空快照），RB 正常返回
    rows = [{"symbol": "RB2705", "variety_code": "RB", "exchange": "SHFE"}]
    n = uni.sync_universe(s, rows)
    assert s.store["EB2702"]["is_active"] is True, "整品种 0 返回时不得灭活 EB 旧 active"
    assert s.store["RB2705"]["is_active"] is True
    assert s.store["RB2605"]["is_active"] is False  # RB 本轮有返回，旧合约照清
    assert s.store["ZC2605"]["is_active"] is False  # 退市品种即使 exclude 也照清
    assert n == 2 and sum(1 for r in s.store.values() if r["is_active"]) == 2


def test_sync_universe_active_count_exact(monkeypatch):
    from app.ingest import contract_universe as uni

    monkeypatch.setattr(uni, "_delisted", lambda s: {"ZC"})
    s = _FakeUniverseSession(_seed_store())
    rows = [{"symbol": "RB2705", "variety_code": "RB", "exchange": "SHFE"}]
    n = uni.sync_universe(s, rows)
    expected = sum(1 for r in s.store.values() if r["is_active"])
    assert n == expected


def test_fetch_universe_tolerates_empty_and_error(monkeypatch):
    import sys
    from app.ingest import contract_universe as uni

    class _Col:
        def __init__(self, vals):
            self._vals = vals

        def tolist(self):
            return list(self._vals)

    class FakeDF:
        def __init__(self, syms):
            self.columns = ["symbol"] if syms is not None else []
            self.empty = not syms
            self._syms = syms or []

        def __getitem__(self, k):
            return _Col(self._syms)

    class FakeIter:
        def __init__(self, items):
            self._items = items

        def __len__(self):
            return len(self._items)

        def iterrows(self):
            for i, r in enumerate(self._items):
                yield i, r

    fake_ak = SimpleNamespace(
        futures_zh_realtime=lambda symbol: (
            (_ for _ in ()).throw(TimeoutError("boom")) if symbol == "炸品种"
            else (FakeDF([]) if symbol == "空品种"
                  else FakeDF(["EB0", "EB2702"]) if symbol == "苯乙烯"
                  else FakeDF(["RB2705"]))
        ),
    )
    fake_ak.futures_symbol_mark = lambda: FakeIter([
        {"symbol": "苯乙烯", "exchange": "DCE"},
        {"symbol": "螺纹钢", "exchange": "SHFE"},
        {"symbol": "空品种", "exchange": "SHFE"},
        {"symbol": "炸品种", "exchange": "SHFE"},
    ])
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)
    rows = uni.fetch_universe()
    syms = {r["symbol"] for r in rows}
    assert syms == {"EB2702", "RB2705"}


# ---------------- S2 对账守卫 ----------------

def _s2_ctx(*, job=True, recent_ok=3, row=(15, 15, 0)):
    class FakeCtx:
        def rows(self, sql):
            if "information_schema.columns" in sql:
                return [(c,) for c in (
                    "live_pnl", "signal_close_pnl", "next_open_pnl", "caliber_disclosed",
                    "is_baseline", "max_dev_r", "recon_status")]
            assert "FROM public.five_min_exit_plan p" in sql
            assert "ops.scheduled_task_run" in sql and "interval '1 minute'" in sql
            # 断言口径未披露那一列 FILTER 没有被到期条件缩范围
            third_filter = sql.split("FILTER")[3]
            assert "started_at" not in third_filter and "EXISTS" not in third_filter
            # 防 LEFT JOIN NULL 误判：口径未披露只针对已入旁路表的行（r.plan_id IS NOT NULL）
            assert "r.plan_id IS NOT NULL AND r.caliber_disclosed IS NOT TRUE" in third_filter
            return [row]

        def scalar(self, sql):
            if "SELECT enabled FROM ops.scheduled_task" in sql:
                return job
            if "FROM ops.scheduled_task_run" in sql and "interval '3 days'" in sql:
                return recent_ok
            raise AssertionError(f"未预期 scalar SQL: {sql}")

    return FakeCtx()


def test_s2_guard_passes_when_due_covered_and_freshly_closed_not_in_denominator():
    from scripts.ops.guards.research import _c_s2_dual_track_recon_wired

    ok, _label, obs, detail = _c_s2_dual_track_recon_wired(_s2_ctx(row=(15, 15, 0)))
    assert ok, detail
    assert "covered=15/15" in obs


def test_s2_guard_still_fails_when_due_plan_missing():
    from scripts.ops.guards.research import _c_s2_dual_track_recon_wired

    ok, _, _, detail = _c_s2_dual_track_recon_wired(_s2_ctx(row=(16, 15, 0)))
    assert not ok
    assert "15/16" in detail


def test_s2_guard_fails_when_job_stalled_even_if_denominator_zero():
    """反停摆/防空分母假绿：任务停摆导致到期分母=0，也必须 FAIL。"""
    from scripts.ops.guards.research import _c_s2_dual_track_recon_wired

    ok, _, _, detail = _c_s2_dual_track_recon_wired(
        _s2_ctx(job=True, recent_ok=0, row=(0, 0, 0)))
    assert not ok
    assert "近3天无成功运行" in detail


def test_s2_guard_undisclosed_scope_not_shrunk():
    from scripts.ops.guards.research import _c_s2_dual_track_recon_wired

    ok, _, _, detail = _c_s2_dual_track_recon_wired(_s2_ctx(row=(0, 0, 1)))
    assert not ok
    assert "口径未披露" in detail

# -*- coding: utf-8 -*-
"""CL-20261229-10 · ROLL-MIN5-NO-FAKE-JUMP 低内存重写回归测试。

覆盖：
1. 旧 SQL INNER JOIN（T 桶存在 + 两表前收存在）与 LATERAL 窗口 [T-3d, T) 边界语义；
2. close IS NULL 的 SQL 三值逻辑（计入 n，不计入 bad/mx/big）；
3. 1e-6 与 50 的严格大于边界、扰动必报违约（防假绿）；
4. 守卫端到端（Fake session）格式与 888 后缀归一、AST 静态防回退及变异拒绝。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from scripts.ops.guards import misc_roll as m


UTC = timezone.utc
T0 = datetime(2026, 6, 10, 9, 0, tzinfo=UTC)


def _d(v) -> Decimal | None:
    return None if v is None else Decimal(str(v))


def _bars(pairs):
    return [(t, _d(v)) for t, v in pairs]


class TestCalcSymbol:
    def test_clean_exact_identity_and_ignores_later_bar(self):
        segs = [(T0, Decimal("-10"), T0 - timedelta(days=3))]
        ba = _bars([(T0 - timedelta(days=1), "100"), (T0, "120"), (T0 + timedelta(minutes=5), "999")])
        raw = _bars([(T0 - timedelta(days=1), "100"), (T0, "110"), (T0 + timedelta(minutes=5), "888")])
        # Δba=20, Δraw=10 → Δba-Δraw=10 = -roll_delta → d=0
        assert m._roll_min5_calc_symbol("RB888", segs, ba, raw) == ("RB888", 1, 0, 0.0, 0)

    def test_uses_latest_bar_before_t_and_excludes_t_itself(self):
        segs = [(T0, Decimal("-10"), T0 - timedelta(days=3))]
        # 只有 T0 与 T0+5m，没有 < T0 的 bar → LATERAL 无行，内连接剔除，分组消失
        only_t = _bars([(T0, "100"), (T0 + timedelta(minutes=5), "105")])
        assert m._roll_min5_calc_symbol("RB888", segs, only_t, only_t) is None
        ba = _bars([(T0 - timedelta(days=2), "50"), (T0 - timedelta(minutes=5), "100"), (T0, "120")])
        raw = _bars([(T0 - timedelta(days=2), "100"), (T0 - timedelta(minutes=5), "100"), (T0, "110")])
        # 必须选 T0-5m（Δba=20, Δraw=10, d=0）；若误选 T0-2d 会得 d=60/big=1，若误选 T0 会 big>0
        assert m._roll_min5_calc_symbol("RB888", segs, ba, raw) == ("RB888", 1, 0, 0.0, 0)

    @pytest.mark.parametrize("win_offset,expected_n", [
        (timedelta(days=3), 1),                    # 恰好 == T-3d：包含（>= wlo）
        (timedelta(days=3, seconds=1), 0),         # 比 T-3d 早 1 秒：剔除（< wlo）
    ])
    def test_predecessor_lower_bound_inclusive(self, win_offset, expected_n):
        segs = [(T0, Decimal("0"), T0 - timedelta(days=3))]
        pt = T0 - win_offset
        ba = _bars([(pt, "100"), (T0, "100")])
        raw = _bars([(pt, "100"), (T0, "100")])
        item = m._roll_min5_calc_symbol("RB888", segs, ba, raw)
        if expected_n == 0:
            assert item is None
        else:
            assert item is not None and item[1] == 1

    @pytest.mark.parametrize("missing_side", ["ba_t", "raw_t", "ba_prev", "raw_prev"])
    def test_inner_join_missing_rows_not_counted_in_n(self, missing_side):
        segs = [(T0, Decimal("0"), T0 - timedelta(days=3))]
        prev = T0 - timedelta(hours=1)
        ba_map = {prev: Decimal("100"), T0: Decimal("100")}
        raw_map = {prev: Decimal("100"), T0: Decimal("100")}
        if missing_side == "ba_t":
            del ba_map[T0]
        elif missing_side == "raw_t":
            del raw_map[T0]
        elif missing_side == "ba_prev":
            del ba_map[prev]
        elif missing_side == "raw_prev":
            del raw_map[prev]
        item = m._roll_min5_calc_symbol("RB888", segs, list(ba_map.items()), list(raw_map.items()))
        assert item is None, "任一 INNER JOIN / LATERAL 缺行都必须整行剔除（n 也不计）"

    def test_null_close_three_valued_logic(self):
        t1, t2, t3 = T0, T0 + timedelta(hours=1), T0 + timedelta(hours=2)
        wlo = T0 - timedelta(days=3)
        segs = [(t1, Decimal("0"), wlo), (t2, Decimal("0"), wlo), (t3, Decimal("0"), wlo)]
        ba = _bars([
            (T0 - timedelta(minutes=5), "100"),
            (t1, "110"),   # d=10, big=True (|Δba|=10? 需 >50 才 big，这里只测 d)
            (t2, None),    # 桶存在 close=NULL → n 计入、d=NULL 不计 bad/mx/big
            (t3, "130"),   # 其前一根是 t2(close=NULL) → d=NULL
        ])
        raw = _bars([
            (T0 - timedelta(minutes=5), "100"),
            (t1, "110"),
            (t2, "120"),
            (t3, "130"),
        ])
        item = m._roll_min5_calc_symbol("RB888", segs, ba, raw)
        assert item == ("RB888", 3, 0, 0.0, 0)

    def test_all_d_null_returns_none_mx(self):
        t1 = T0
        segs = [(t1, Decimal("0"), T0 - timedelta(days=3))]
        ba = _bars([(T0 - timedelta(hours=1), None), (t1, "110")])
        raw = _bars([(T0 - timedelta(hours=1), "100"), (t1, "110")])
        assert m._roll_min5_calc_symbol("RB888", segs, ba, raw) == ("RB888", 1, 0, None, 0)

    def test_strict_thresholds_1e_6_and_50(self):
        wlo = T0 - timedelta(days=3)
        prev = T0 - timedelta(hours=1)
        # d 恰好 == 1e-6 不算 bad；|Δba| 恰好 == 50 不算 big
        ba = _bars([(prev, "1000"), (T0, "1050.000001")])
        raw = _bars([(prev, "1000"), (T0, "1050.0")])
        # Δba=50.000001, Δraw=50 → d=1e-6；|Δba|=50.000001>50 → big=1
        item = m._roll_min5_calc_symbol("RB888", [(T0, Decimal("0"), wlo)], ba, raw)
        assert item[:3] == ("RB888", 1, 0) and item[3] == pytest.approx(1e-6) and item[4] == 1
        # 精确构造 |Δba|=50 且 d=1e-6：Δba=50, Δraw=49.999999 → d=1e-6
        ba2 = _bars([(prev, "1000"), (T0, "1050")])
        raw2 = _bars([(prev, "1000"), (T0, "1049.999999")])
        item2 = m._roll_min5_calc_symbol("RB888", [(T0, Decimal("0"), wlo)], ba2, raw2)
        assert item2[2] == 0 and item2[4] == 0 and item2[3] == pytest.approx(1e-6)

    def test_perturbation_is_detected(self):
        wlo = T0 - timedelta(days=3)
        prev = T0 - timedelta(hours=1)
        ba = _bars([(prev, "100"), (T0, "120")])
        raw = _bars([(prev, "100"), (T0, "110")])
        clean = m._roll_min5_calc_symbol("RB888", [(T0, Decimal("-10"), wlo)], ba, raw)
        dirty = m._roll_min5_calc_symbol("RB888", [(T0, Decimal("-8.5"), wlo)], ba, raw)
        assert clean[2] == 0 and dirty[2] == 1 and dirty[3] == pytest.approx(1.5)


class _FakeResult:
    def __init__(self, rows=None):
        self._rows = rows or []

    def fetchall(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, store):
        self.store = store  # sym -> {"segs": [...], "ba": [...], "raw": [...]}
        self.sql_seen = []

    def execute(self, clause, params=None):
        sql = str(clause)
        params = params or {}
        self.sql_seen.append(sql)
        if sql.startswith("SET LOCAL"):
            return _FakeResult()
        if "FROM l2_adj.roll_segment" in sql:
            out = []
            for sym, d in self.store.items():
                if sym in params["syms"]:
                    for st, rd in d["segs"]:
                        out.append((sym, st, rd, st - timedelta(days=3)))
            out.sort(key=lambda r: (r[0], r[1]))
            return _FakeResult(out)
        if "FROM l2_adj.bar_5m_ba" in sql or "FROM l1_mkt.bar_5m" in sql:
            key = "ba" if "bar_5m_ba" in sql else "raw"
            rows = self.store.get(params["sym"], {}).get(key, [])
            lo, hi = params["lo"], params["hi"]
            return _FakeResult(sorted(
                (t, v) for t, v in rows if lo <= t <= hi
            ))
        raise AssertionError(f"unexpected SQL: {sql}")


class _FakeCtx:
    def __init__(self, whitelist, store):
        self.whitelist = set(whitelist)
        self.session = _FakeSession(store)
        self._cache = {}

    def rows(self, sql, **params):
        return self.session.execute(sql, params).fetchall()


def _make_store(perturb_jd=False):
    prev = T0 - timedelta(minutes=5)
    jd_rd = Decimal("-9.5") if perturb_jd else Decimal("-10")
    return {
        "RB888": {
            "segs": [(T0, Decimal("-10"))],
            "ba": _bars([(prev, "100"), (T0, "120")]),
            "raw": _bars([(prev, "100"), (T0, "110")]),
        },
        "JD888": {
            "segs": [(T0, jd_rd)],
            "ba": _bars([(prev, "100"), (T0, "120")]),
            "raw": _bars([(prev, "100"), (T0, "110")]),
        },
    }


class TestGuardWiring:
    def test_end_to_end_clean_and_888_normalization(self):
        ctx = _FakeCtx({"RB", "JD888"}, _make_store(False))
        ok, label, obs, detail = m._c_roll_min5_no_fake_jump(ctx)
        assert ok is True and detail == ""
        assert label == "5m 换月 delta 精确落在段首（近1年窗口，无假跳空）"
        assert obs == "近1年边界 2 根 / 残差违约 0 根 / 最大 0.000（|Δba|>50 的段首 0 根，均已由 roll_delta 解释）"
        assert any(s.startswith("SET LOCAL max_parallel_workers_per_gather = 0") for s in ctx.session.sql_seen)

    def test_end_to_end_violation_and_worst_list(self):
        ctx = _FakeCtx({"RB", "JD"}, _make_store(True))
        ok, _label, obs, detail = m._c_roll_min5_no_fake_jump(ctx)
        assert ok is False and "JD888=1" in obs and detail != ""
        assert "残差违约 1 根" in obs

    def test_whitelist_empty_short_circuit(self):
        ctx = _FakeCtx(set(), {})
        ok, _l, obs, detail = m._c_roll_min5_no_fake_jump(ctx)
        assert ok is False and obs == "白名单为空" and detail
        assert ctx.session.sql_seen == []


class TestStaticAntiRegression:
    def test_real_source_passes_ast_check(self):
        src = m.guard_source()
        regress, lo_cnt = m._roll_min5_static_regress(src)
        assert regress == [] and lo_cnt >= 2

    @pytest.mark.parametrize("mutated_marker", [
        ("SELECT bucket, close FROM l2_adj.bar_5m_ba",
         "SELECT LATERAL FROM l2_adj.bar_5m_ba"),
        ("bucket >= :lo", "bucket >= :unbounded"),
        ("def _roll_min5_residuals_by_symbol", "def _renamed_fetch_helper"),
    ])
    def test_mutations_are_rejected_before_any_sql(self, monkeypatch, mutated_marker):
        src = m.guard_source()
        old, new = mutated_marker
        assert old in src
        mutated = src.replace(old, new, 1)
        monkeypatch.setattr(m, "guard_source", lambda: mutated)
        ctx = _FakeCtx({"RB"}, _make_store(False))
        ok, _label, obs, _detail = m._c_roll_min5_no_fake_jump(ctx)
        assert ok is False and "静态防回退失败" in obs
        assert ctx.session.sql_seen == [], "静态自检失败时不得向数据库发出任何查询"

    def test_injected_array_and_lateral_sql_strings_rejected(self, monkeypatch):
        base = m.guard_source()
        for needle in ("LATERAL", "ARRAY(SELECT seg_start"):
            # 把字符串字面量内容改掉（非注释/docstring），验证 AST 常量检测确实命中
            mutated = base.replace(
                "SELECT bucket, close FROM l2_adj.bar_5m_ba",
                f"SELECT {needle} FROM l2_adj.bar_5m_ba", 1)
            monkeypatch.setattr(m, "guard_source", lambda mm=mutated: mm)
            ctx = _FakeCtx({"RB"}, _make_store(False))
            ok, _l, obs, detail = m._c_roll_min5_no_fake_jump(ctx)
            assert ok is False and "静态防回退失败" in obs and needle in detail
            assert ctx.session.sql_seen == []

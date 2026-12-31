# -*- coding: utf-8 -*-
"""CL-20261231-05：--full-window 起点日 09:01 截断边界采集侧自动化断言。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text as sa_text

from app.ingest.minute_collector import (
    FIRST_CUM_BOUNDARY_SQL,
    _mask_first_cumulative,
    assert_first_cumulative_start_boundary,
    first_cumulative_audit,
)

SH = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[1]


def _rows(day: str, start_hm: str, n: int = 40, first_vol: int = 100000,
          symbol: str = "AO888", med_vol: int = 100) -> list[dict]:
    base = datetime.strptime(f"{day} {start_hm}", "%Y-%m-%d %H:%M").replace(tzinfo=SH)
    return [{
        "ts": base + timedelta(minutes=i),
        "symbol": symbol,
        "volume": first_vol if i == 0 else med_vol,
        "caliber_vol": "single_side",
    } for i in range(n)]


class _FakeSession:
    def __init__(self, result):
        self.result = result
        self.params = None

    def execute(self, sql, params=None):
        # 真实解析 SQLAlchemy bindparam：防止 ":day::date" 这类未被识别的占位符
        # 在本地假 session 下假绿、到生产 psycopg 才报 SyntaxError。
        compiled = sa_text(str(sql))
        assert set(compiled._bindparams) == set(params or {}), (
            f"SQL 占位符与参数不一致: {set(compiled._bindparams)} vs {set(params or {})}")
        self.params = params
        return self

    def first(self):
        return self.result


def test_boundary_sql_bindparams_compile():
    """SQLAlchemy text() 必须解析出全部 4 个绑定参数，且带显式时间下界。"""
    compiled = sa_text(FIRST_CUM_BOUNDARY_SQL)
    assert set(compiled._bindparams) == {"sym", "day", "lo", "hi"}
    assert "ts >= :lo" in FIRST_CUM_BOUNDARY_SQL
    assert ":day::date" not in FIRST_CUM_BOUNDARY_SQL


def test_audit_detects_window_start_truncating_0901():
    """生产实测 min_ts=10:56/10:58：起点日 09:01 不再静默跳过。"""
    rows = _rows("2026-12-24", "10:56", first_vol=100)
    audit = first_cumulative_audit(rows)
    assert audit["truncated_start_days"] == ["AO888:2026-12-24"]
    assert audit["checked_days"] == 0
    assert audit["masked_days"] == []
    assert _mask_first_cumulative(rows) == 0


def test_night_start_with_0901_cumulative_still_masked():
    """夜盘起点 + 次日 09:01 真累计量：仍须剔除，且不算起点截断。"""
    rows = _rows("2026-12-23", "21:13", n=10, first_vol=24459, med_vol=100)
    rows += _rows("2026-12-24", "09:01", n=60, first_vol=175475, med_vol=8283)
    audit = first_cumulative_audit(rows)
    assert audit["truncated_start_days"] == []
    assert audit["masked_days"] == ["AO888:2026-12-24"]
    assert audit["checked_days"] == 1
    day_0901 = [r for r in rows if r["ts"].astimezone(SH).strftime("%H:%M") == "09:01"
                and r["ts"].astimezone(SH).date().isoformat() == "2026-12-24"][0]
    assert day_0901["volume"] == 0
    assert day_0901["caliber_vol"] == "first_cumulative_excluded"


def test_audit_groups_by_symbol_not_mixed():
    """多品种同批 rows 按 (symbol, day) 独立判据，不混算 med/tot。"""
    rows = _rows("2026-12-28", "09:01", n=40, first_vol=175475, med_vol=8283,
                 symbol="CF888")
    rows += _rows("2026-12-28", "09:01", n=40, first_vol=100000, med_vol=100,
                  symbol="AO888")
    audit = first_cumulative_audit(rows)
    assert set(audit["masked_days"]) == {"CF888:2026-12-28", "AO888:2026-12-28"}


def test_boundary_assert_ok_when_db_covers_clean_0901():
    """截断日 09:01 已在 DB 且非累计量 → 断言通过。"""
    rows = _rows("2026-12-24", "10:56", n=40, first_vol=100, med_vol=100)
    sess = _FakeSession((1, 800, "single_side"))
    out = assert_first_cumulative_start_boundary(sess, rows)
    assert out["ok"] is True
    assert out["covered_days"] == ["AO888:2026-12-24"]
    assert sess.params["sym"] == "AO888" and sess.params["day"] == "2026-12-24"
    assert sess.params["lo"].isoformat().startswith("2026-12-23T23:00:00")
    assert sess.params["hi"].isoformat().startswith("2026-12-25T01:00:00")


def test_boundary_assert_ok_when_db_marked_excluded():
    """截断日 09:01 已由相邻重采剔除 → 断言通过。"""
    rows = _rows("2026-12-24", "10:56", n=40, first_vol=100, med_vol=100)
    out = assert_first_cumulative_start_boundary(
        _FakeSession((1, 0, "first_cumulative_excluded")), rows)
    assert out["ok"] is True
    assert out["covered_days"] == ["AO888:2026-12-24"]


def test_boundary_assert_fails_when_db_missing_0901():
    """反向证伪：截断日 09:01 在 DB 缺失 → fail-loud。"""
    rows = _rows("2026-12-24", "10:56", n=40, first_vol=100, med_vol=100)
    out = assert_first_cumulative_start_boundary(_FakeSession((0, None, None)), rows)
    assert out["ok"] is False
    assert out["missing_start_days"] == ["AO888:2026-12-24"]


def test_boundary_assert_fails_on_leaked_cumulative():
    """反向证伪：截断日 09:01 真累计量污染漏网 → fail-loud。"""
    rows = _rows("2026-12-24", "10:56", n=40, first_vol=100, med_vol=8283)
    out = assert_first_cumulative_start_boundary(
        _FakeSession((1, 175475, "single_side")), rows)
    assert out["ok"] is False
    assert out["leaked_days"] == ["AO888:2026-12-24"]


def test_no_truncation_skips_db_query():
    """无起点截断时不做多余 DB 查询，实时链路零附加成本。"""
    sess = _FakeSession(None)
    rows = _rows("2026-12-24", "09:01", n=40, first_vol=100, med_vol=100)
    out = assert_first_cumulative_start_boundary(sess, rows)
    assert out["ok"] is True
    assert sess.params is None


def test_guard_refuses_empty_boundary_evidence():
    """守卫侧禁空集假等价：须有非空覆盖实证且接线进审计。"""
    src = (ROOT / "scripts/ops/guards/data.py").read_text(encoding="utf-8")
    assert "jsonb_typeof(extra->'first_cum_boundary') = 'object'" in src
    assert "b_cov" in src and "空集假等价" in src
    assert '{"full_window", "realtime"}.issubset(b_modes)' in src
    mc = (ROOT / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    assert mc.count("self._check_first_cum_boundary(") >= 2


def test_realtime_and_full_window_both_call_boundary_check():
    """CL-20261231-06：实时与重采两条路径均调用强断言，不受 if full_window 限制。"""
    import ast
    tree = ast.parse((ROOT / "app/ingest/minute_collector.py").read_text(encoding="utf-8"))
    parent = {}
    for n in ast.walk(tree):
        for ch in ast.iter_child_nodes(n):
            parent[ch] = n
    calls = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)
             and n.func.attr == "_check_first_cum_boundary"]
    assert len(calls) >= 2
    modes = set()
    for c in calls:
        p = parent.get(c)
        assert not (isinstance(p, ast.If) and "full_window" in ast.unparse(p.test)), (
            "截断断言被 if full_window 限制，实时路径仍只 warning")
        kw = [k.value for k in c.keywords if k.arg == "mode"]
        assert kw, "_check_first_cum_boundary 缺显式 mode"
        vals = []
        for v in kw:
            if isinstance(v, ast.Constant):
                vals.append(v.value)
            elif isinstance(v, ast.IfExp) and isinstance(v.body, ast.Constant) \
                    and isinstance(v.orelse, ast.Constant):
                vals.extend((v.body.value, v.orelse.value))
        assert vals, "_check_first_cum_boundary mode 非静态字面量"
        modes.update(vals)
    assert modes == {"full_window", "realtime"}

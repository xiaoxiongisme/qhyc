# -*- coding: utf-8 -*-
"""CL-20261226-22：东财备用源、DCE 三层兜底与持仓/仓单覆盖守卫单测（纯离线 mock）。

锁死三类根因不复发：
1. 东财转换口径与官方「名次横向拼接 + 剥（代客）+ 封禁过滤 + chg None→0」完全一致；
2. 三道硬门（日期纯净 / 跨日敏感 / 规模）任一不过拒写，只补缺失合约且 ON CONFLICT DO NOTHING；
3. 守卫对「交易日 0 行」「summary 与因子同源缩水」「仓单整所 0 行」必须判 FAIL，
   不得再出现 2026-12-25 式假 PASS；采集脚本浏览器缺失时必须非零退出。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy.dialects.postgresql import dialect as pg_dialect

from app.ingest import dce_eastmoney as EM
from app.ingest import rank_position as RP
from scripts.ops.guards import ops as G


# ----------------------------------------------------------------- 工具构造
def _mk_em_raw(n_var: int = 16, contracts_per_var: int = 4, ds: dt.date | str = "2026-12-25",
               seed: int = 0) -> list[dict]:
    """构造符合东财字段语义的原始行：每合约每个榜位一行（带 LP/SP/VRANK 各自独立的行）。"""
    dss = ds.isoformat() if isinstance(ds, dt.date) else str(ds)
    safe_letters = "ACDEFGHIJKLMNOPRSTUVWXYZ"  # 纯字母且避开封禁品种 B
    prefixes = [safe_letters[i] for i in range(n_var)]
    out: list[dict] = []
    for vi, pfx in enumerate(prefixes):
        for ci in range(contracts_per_var):
            sym = f"{pfx}{2701 + ci}"
            base = (vi * 1000 + ci * 100 + seed) * 10 + 1000
            for rk in range(1, 21):
                for kind, rk_col, val_col, chg_col, off in (
                    ("L", "LP_RANK", "LONG_POSITION", "LP_CHANGE", 0),
                    ("S", "SP_RANK", "SHORT_POSITION", "SP_CHANGE", 50000),
                    ("V", "VOLUME_RANK", "VOLUME", "VOLUME_CHANGE", 90000),
                ):
                    out.append({
                        "SECURITY_CODE": sym,
                        "TRADE_MARKET_CODE": "069001007",
                        "TRADE_DATE": dss,
                        "MEMBER_NAME_ABBR": f"会员{pfx}_{rk}{kind}（代客）",
                        "LP_RANK": 9999, "SP_RANK": 9999, "VOLUME_RANK": 9999,
                        rk_col: rk,
                        val_col: base + off + rk * 11,
                        chg_col: None if rk == 3 else rk * (-1 if off == 50000 else 1),
                    })
    return out


# ----------------------------------------------------------------- 转换口径
def test_transform_em_rank_alignment_clean_and_block_filter():
    """同一名次的多/空/成交量可属于不同会员；member 取多榜第 r 名；剥（代客）；B/CS 被封。"""
    raw = [
        # rank1：多=国泰君安(100, chg=None)，空=永安(200, chg=5)，量=中信(300)
        {"SECURITY_CODE": "M2705", "TRADE_DATE": "2026-12-25", "MEMBER_NAME_ABBR": "国泰君安（代客）",
         "LP_RANK": 1, "LONG_POSITION": 100, "LP_CHANGE": None},
        {"SECURITY_CODE": "M2705", "TRADE_DATE": "2026-12-25", "MEMBER_NAME_ABBR": "永安期货",
         "SP_RANK": 1, "SHORT_POSITION": 200, "SP_CHANGE": 5},
        {"SECURITY_CODE": "M2705", "TRADE_DATE": "2026-12-25", "MEMBER_NAME_ABBR": "中信期货",
         "VOLUME_RANK": 1, "VOLUME": 300, "VOLUME_CHANGE": 2},
        # rank2：多=永安(50, chg=-3)，空=国泰君安(80)，量=永安(60)
        {"SECURITY_CODE": "M2705", "TRADE_DATE": "2026-12-25", "MEMBER_NAME_ABBR": "永安期货",
         "LP_RANK": 2, "LONG_POSITION": 50, "LP_CHANGE": -3,
         "VOLUME_RANK": 2, "VOLUME": 60},
        {"SECURITY_CODE": "M2705", "TRADE_DATE": "2026-12-25", "MEMBER_NAME_ABBR": "国泰君安",
         "SP_RANK": 2, "SHORT_POSITION": 80, "SP_CHANGE": None},
        # 封禁品种 B / CS 与串日期数据
        {"SECURITY_CODE": "B2702", "TRADE_DATE": "2026-12-25", "MEMBER_NAME_ABBR": "甲",
         "LP_RANK": 1, "LONG_POSITION": 999},
        {"SECURITY_CODE": "M2705", "TRADE_DATE": "2026-12-24", "MEMBER_NAME_ABBR": "脏数据",
         "LP_RANK": 1, "LONG_POSITION": 888},
    ]
    rows, foreign = EM.transform_em_rows(raw, dt.date(2026, 12, 25))
    assert foreign == 1
    assert all(r["symbol"] == "M2705" for r in rows)
    by_m = {r["member"]: r for r in rows}
    assert set(by_m) == {"国泰君安", "永安期货"}  # 按名次对齐而非会员合并三榜
    assert by_m["国泰君安"]["rank"] == 1
    assert (by_m["国泰君安"]["long_pos"], by_m["国泰君安"]["short_pos"],
            by_m["国泰君安"]["vol_pos"]) == (100, 200, 300)
    assert by_m["国泰君安"]["long_chg"] == 0  # None → 0 规整
    assert by_m["永安期货"]["rank"] == 2
    assert (by_m["永安期货"]["long_pos"], by_m["永安期货"]["short_pos"],
            by_m["永安期货"]["vol_pos"]) == (50, 80, 60)


# ----------------------------------------------------------------- 三道硬门与防重
class _FakeRes:
    def __init__(self, rowcount: int = 0):
        self.rowcount = rowcount


class _FakeConn:
    def __init__(self):
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt):
        self.statements.append(stmt)
        return _FakeRes(500)


class _FakeEngine:
    def __init__(self):
        self.conn = _FakeConn()

    def begin(self):
        return self.conn


def _patch_em_deps(monkeypatch, *, expected=16, prev_d=dt.date(2026, 12, 24), have=None):
    from app.ingest import dce_sina
    monkeypatch.setattr(dce_sina, "expected_varieties", lambda: expected)
    monkeypatch.setattr(dce_sina, "prev_trade_date", lambda d: prev_d)
    monkeypatch.setattr(EM, "existing_symbols", lambda d: set(have or set()))
    monkeypatch.setattr(EM, "_day_cov",
                        lambda d: {"rows": 1800, "contracts": 90, "varieties": 16})


def test_em_gate0a_foreign_date_rejects_and_has_after(monkeypatch):
    raw = _mk_em_raw(ds="2026-12-24")
    for r in raw[:10]:
        r["TRADE_DATE"] = "2026-12-25"  # 混 10 行目标日 + 大量 12-24 串日
    _patch_em_deps(monkeypatch)
    monkeypatch.setattr(EM, "fetch_em_raw", lambda d, **kw: raw)
    eng = _FakeEngine()
    monkeypatch.setattr(EM, "get_engine", lambda: eng)
    res = EM.backfill_missing_em(dt.date(2026, 12, 25), apply=True)
    assert res["ok"] is False and "门0a" in res["reason"]
    assert isinstance(res["after"], dict) and "varieties" in res["after"]
    assert eng.conn.statements == []


def test_em_gate0b_identical_to_prev_day_rejects(monkeypatch):
    raw = _mk_em_raw(ds="2026-12-25")

    def fake_fetch(d, **kw):
        return _mk_em_raw(ds=d, seed=0)  # 忽略日期参数，永远返回同一快照

    _patch_em_deps(monkeypatch)
    monkeypatch.setattr(EM, "fetch_em_raw", fake_fetch)
    eng = _FakeEngine()
    monkeypatch.setattr(EM, "get_engine", lambda: eng)
    res = EM.backfill_missing_em(dt.date(2026, 12, 25), apply=True)
    assert res["ok"] is False and "门0b" in res["reason"] and "after" in res
    assert eng.conn.statements == []


def test_em_gate1_small_payload_rejects(monkeypatch):
    raw = _mk_em_raw(n_var=3, contracts_per_var=2)  # 只有 3 品种/6 合约，远不足规模
    _patch_em_deps(monkeypatch)
    monkeypatch.setattr(EM, "fetch_em_raw", lambda d, **kw: raw)
    eng = _FakeEngine()
    monkeypatch.setattr(EM, "get_engine", lambda: eng)
    res = EM.backfill_missing_em(dt.date(2026, 12, 25), apply=True)
    assert res["ok"] is False and "门1" in res["reason"]
    assert eng.conn.statements == []


def test_em_writes_only_missing_contracts_and_conflict_do_nothing(monkeypatch):
    raw = _mk_em_raw()  # 16 品种 × 4 合约 = 64 合约 × 20 = 1280 行
    # 前一日快照加 seed 使其不同
    monkeypatch.setattr(EM, "fetch_em_raw",
                        lambda d, **kw: raw if d == dt.date(2026, 12, 25)
                        else _mk_em_raw(ds=d, seed=7))
    existing = set(sorted({r["SECURITY_CODE"] for r in raw})[:5])  # 5 个已有合约不得碰
    _patch_em_deps(monkeypatch, have=existing)
    eng = _FakeEngine()
    monkeypatch.setattr(EM, "get_engine", lambda: eng)

    dry = EM.backfill_missing_em(dt.date(2026, 12, 25), apply=False)
    assert dry["ok"] is True and dry["rows_to_write"] == (64 - 5) * 20
    assert eng.conn.statements == []  # dry-run 零写入

    got = EM.backfill_missing_em(dt.date(2026, 12, 25), apply=True)
    assert got["ok"] is True and got["rows_to_write"] == (64 - 5) * 20
    assert len(eng.conn.statements) >= 1
    for stmt in eng.conn.statements:
        sql = str(stmt.compile(dialect=pg_dialect()))
        assert "DO NOTHING" in sql.upper() and "DO UPDATE" not in sql.upper()


# ----------------------------------------------------------------- _run_dce 三级顺序与容错
def test_run_dce_official_complete_skips_all_fallbacks(monkeypatch):
    from app.ingest import dce_sina
    monkeypatch.setattr(RP, "_run_dce_scrapling", lambda d: 1800)
    monkeypatch.setattr(dce_sina, "day_coverage",
                        lambda d: {"rows": 1800, "contracts": 90, "varieties": 16})
    monkeypatch.setattr(dce_sina, "expected_varieties", lambda: 16)
    monkeypatch.setattr(dce_sina, "backfill_missing",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应调新浪")))
    out = RP._run_dce(dt.date(2026, 12, 25))
    assert out["varieties_after"] == 16 and "skipped" in str(out["sina_backfill"])


def test_run_dce_em_fills_then_sina_not_called(monkeypatch):
    from app.ingest import dce_eastmoney, dce_sina
    covs = iter([{"rows": 0, "contracts": 0, "varieties": 0},
                 {"rows": 1800, "contracts": 90, "varieties": 16}])
    monkeypatch.setattr(RP, "_run_dce_scrapling", lambda d: "失败: 测试模拟")
    monkeypatch.setattr(dce_sina, "day_coverage", lambda d: next(covs))
    monkeypatch.setattr(dce_sina, "expected_varieties", lambda: 16)
    monkeypatch.setattr(dce_eastmoney, "backfill_missing_em",
                        lambda d, apply=True: {"ok": True, "written": 1800, "reason": "OK", "gates": {}})
    monkeypatch.setattr(dce_sina, "backfill_missing",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("东财已补齐不应再调新浪")))
    out = RP._run_dce(dt.date(2026, 12, 25))
    assert out["varieties_after"] == 16
    assert "东财备用源已补齐" in str(out["sina_backfill"])


def test_run_dce_sina_missing_after_key_never_masks_reason(monkeypatch):
    """复刻 12-25 事故：新浪门 0 早退返回无 after 键的字典，绝不能抛 KeyError 掩盖真因。"""
    from app.ingest import dce_eastmoney, dce_sina
    monkeypatch.setattr(RP, "_run_dce_scrapling", lambda d: "失败: 模拟")
    monkeypatch.setattr(dce_sina, "day_coverage",
                        lambda d: {"rows": 0, "contracts": 0, "varieties": 0})
    monkeypatch.setattr(dce_sina, "expected_varieties", lambda: 16)
    monkeypatch.setattr(dce_eastmoney, "backfill_missing_em",
                        lambda d, apply=True: {"ok": False, "written": 0,
                                               "reason": "门1 覆盖规模未过", "gates": {}})
    monkeypatch.setattr(dce_sina, "backfill_missing",
                        lambda *a, **k: {"ok": False, "reason": "门0 未过：12-25 DCE 频道为空"})  # 故意无 after
    out = RP._run_dce(dt.date(2026, 12, 25))
    assert "KeyError" not in str(out.get("sina_backfill"))
    assert "门0 未过" in str(out.get("sina_reason"))


# ----------------------------------------------------------------- 守卫对假 PASS 场景判 FAIL
class _FakeCtx:
    def __init__(self, rows):
        self._rows = rows

    def rows(self, sql, **kw):
        assert "futures_rule" in sql  # 三条守卫 SQL 都必须以交易日历为锚
        return self._rows


D1, D2 = dt.date(2026, 12, 25), dt.date(2026, 12, 24)


def test_guard_mpr_dce_zero_row_day_fails():
    ok, exp, obs, det = G._c_mpr_dce_coverage(_FakeCtx([(D1, 0, 16), (D2, 16, 16)]))
    assert ok is False and "仅 0 品种" in det and "2026-12-25" in det
    ok2, _, _, _ = G._c_mpr_dce_coverage(_FakeCtx([(D1, 16, 16), (D2, 16, 16)]))
    assert ok2 is True
    ok3, _, _, _ = G._c_mpr_dce_coverage(_FakeCtx([]))  # 空集也不许假 PASS
    assert ok3 is False


def test_guard_factor_mpr_same_source_shrink_fails():
    # 12-25 分子分母同源缩水到 40/40，相对 56 的基线必须 FAIL
    bad_rows = [(D1, 40, 5, 40, 56), (D2, 56, 5, 56, 56)]
    ok, exp, obs, det = G._c_factor_mpr_coverage(_FakeCtx(bad_rows))
    assert ok is False and "56" in det
    # summary 整日缺席（0）也必须 FAIL
    ok0, _, _, _ = G._c_factor_mpr_coverage(_FakeCtx([(D1, 0, 0, 0, 56)]))
    assert ok0 is False
    # 全恢复后 PASS
    ok2, _, _, _ = G._c_factor_mpr_coverage(_FakeCtx([(D1, 56, 5, 56, 56), (D2, 56, 5, 56, 56)]))
    assert ok2 is True


def test_guard_warehouse_receipt_outage_caught_and_normal_fluct_ok():
    # 12-25 DCE/GFEX 双 0 行 → FAIL；CZCE/SHFE 正常不掩盖
    bad_rows = [
        (D1, "DCE", 0, 17.0), (D1, "GFEX", 0, 5.0), (D1, "CZCE", 24, 24.0), (D1, "SHFE", 21, 21.0),
        (D2, "DCE", 16, 17.0), (D2, "GFEX", 5, 5.0), (D2, "CZCE", 24, 24.0), (D2, "SHFE", 21, 21.0),
    ]
    ok, exp, obs, det = G._c_warehouse_receipt_coverage(_FakeCtx(bad_rows))
    assert ok is False and "DCE" in det and "GFEX" in det
    # 正常日波动（DCE 13 品种 vs 中位 17.5，占 74% ≥ 50%）不误报
    good_rows = [
        (D1, "DCE", 13, 17.5), (D1, "GFEX", 5, 5.0), (D1, "CZCE", 24, 24.0), (D1, "SHFE", 21, 21.0),
    ]
    ok2, _, _, _ = G._c_warehouse_receipt_coverage(_FakeCtx(good_rows))
    assert ok2 is True


# ----------------------------------------------------------------- 仓单脚本浏览器缺失 fail-loud
def _load_wr_module():
    p = Path(__file__).resolve().parents[1] / "scripts" / "collect_warehouse_receipt.py"
    spec = importlib.util.spec_from_file_location("wr_cl22_test", str(p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_warehouse_script_missing_browser_exits_nonzero(monkeypatch):
    mod = _load_wr_module()
    monkeypatch.setattr(mod, "browser_available", lambda: False)
    monkeypatch.setattr("sys.argv", ["collect_warehouse_receipt.py", "--date", "2026-12-25",
                                    "--exchange", "DCE"])
    monkeypatch.delenv("WR_BROWSER", raising=False)
    assert mod.main() == 2  # 非零退出，不再被调度记 success

    # 操作者显式设置 WR_BROWSER=0 时不强制报错
    monkeypatch.setenv("WR_BROWSER", "0")
    assert mod.main() == 0


def test_sina_backfill_early_return_includes_after_key(monkeypatch):
    """真实 dce_sina.backfill_missing 门 0 失败早退时也返回 after 键（根治源头）。"""
    from app.ingest import dce_sina
    monkeypatch.setattr(dce_sina, "existing_rows", lambda d: {"M2705": [{"x": 1}] * 20})
    monkeypatch.setattr(dce_sina, "candidate_contracts", lambda d, w: ["M2705"])
    monkeypatch.setattr(dce_sina, "prev_trade_date", lambda d: dt.date(2026, 12, 24))
    monkeypatch.setattr(dce_sina, "day_coverage",
                        lambda d: {"rows": 0, "contracts": 0, "varieties": 0})
    monkeypatch.setattr(dce_sina, "verify_date_sensitive",
                        lambda *a, **k: (False, "模拟门0失败：接口返回空"))
    res = dce_sina.backfill_missing(dt.date(2026, 12, 25), apply=False)
    assert res["ok"] is False and "门0" in res["reason"]
    assert isinstance(res.get("after"), dict) and "varieties" in res["after"]


def test_summary_aggregate_day_exchange_where_before_group_by(monkeypatch):
    """CL-20261226-22：--exchange 参数不得拼到 GROUP BY 之后（修前真实抛 DatatypeMismatch）。"""
    import sys
    for k, v in (("POSTGRES_PASSWORD", "unit_test_pw"), ("POSTGRES_USER", "unit_test"),
                 ("POSTGRES_DB", "unit_test"), ("POSTGRES_HOST", "127.0.0.1")):
        monkeypatch.setenv(k, v)
    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    monkeypatch.syspath_prepend(scripts_dir)
    sys.modules.pop("collect_member_rank_summary", None)
    import collect_member_rank_summary as CMS

    captured = {}

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params

        def fetchall(self):
            return []

    class _Conn:
        def cursor(self):
            return _Cur()

        def close(self):
            pass

    monkeypatch.setattr(CMS.psycopg2, "connect", lambda **kw: _Conn())
    CMS.aggregate_day(dt.date(2026, 12, 25), "DCE")
    sql, params = captured["sql"], captured["params"]
    assert "WHERE trade_date = %s AND exchange=%s" in " ".join(sql.split())
    assert "GROUP BY" in sql
    assert sql.index("exchange=%s") < sql.index("GROUP BY")
    assert params == [dt.date(2026, 12, 25), "DCE"]

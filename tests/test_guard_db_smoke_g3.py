"""G-3 --db-smoke 纯逻辑单测（不启动 docker、不连库，直接进 G-1 staging 门禁）。"""
from __future__ import annotations

import pytest

from scripts.ops.guard_db_smoke import (
    MIN_SQL_SMOKE_TARGETS,
    MIN_TOP_CASES,
    SMOKE_CASES,
    SmokeCase,
    evaluate_top_case,
    summarize_report,
    validate_case_registry,
)
from scripts.ops.guard_invariants import INVARIANTS
from scripts.ops.guard_meta import GUARD_META


def _block_inv_keys() -> set[str]:
    return {
        k for k, _, sev, _ in INVARIANTS
        if sev == "block" and GUARD_META[k].guard_kind == "INVARIANT"
    }


def test_smoke_cases_count_unique_and_block_invariant():
    assert len(SMOKE_CASES) >= MIN_TOP_CASES == 60
    keys = [c.key for c in SMOKE_CASES]
    assert len(set(keys)) == len(keys), "Top60 用例 key 不得重复"
    allowed = _block_inv_keys()
    assert len(allowed) >= MIN_SQL_SMOKE_TARGETS
    assert validate_case_registry(SMOKE_CASES, allowed) == []


def test_smoke_cases_sql_forbidden_ops_absent():
    forbidden = ("TRUNCATE", "pg_stat_reset", "DROP INDEX", "pg_terminate_backend")
    for c in SMOKE_CASES:
        for st in list(c.clean) + list(c.dirty) + list(c.empty):
            up = st.upper()
            for word in forbidden:
                assert word not in up, f"{c.key} 含危险 SQL {word}: {st[:80]}"


def test_validate_case_registry_rejects_dup_unknown_and_short():
    base = [c.key for c in SMOKE_CASES]
    assert validate_case_registry([SMOKE_CASES[0], SMOKE_CASES[0]], set(base))  # 重复
    assert validate_case_registry(SMOKE_CASES[:5], set(base))  # 数量不足
    bad = SmokeCase(key="OPS-EXIT-SCAN-FAIL", clean=[], dirty=[], empty=[], expect_empty_false=False)
    if bad.key in base:
        bad = SmokeCase(key="VAR-WHITELIST-NONEMPTY-NO-SUCH", clean=[], dirty=[], empty=[], expect_empty_false=False)
        assert validate_case_registry([bad] * 60, set(base))
    else:
        assert validate_case_registry([bad], set(base))


@pytest.mark.parametrize("clean,dirty,empty,exp_ef,expected", [
    (True, False, False, True, True),
    (True, False, True, False, True),
    (False, False, False, True, False),   # 干净集不绿（可能是恒红守卫）
    (None, False, False, True, False),    # clean SQL 异常绝不算过
    (True, True, False, True, False),     # 脏数据不变红 = 失明守卫
    (True, None, False, True, False),     # 脏数据阶段抛异常绝不算变红
    (True, False, True, True, False),     # 声明 fail-closed 但空分母仍绿
    (True, False, False, False, False),   # 未声明 fail-closed（全称否定型）但空分母红
])
def test_evaluate_top_case_truth_table(clean, dirty, empty, exp_ef, expected):
    c = SmokeCase(key="X", clean=[], dirty=[], empty=[], expect_empty_false=exp_ef)
    r = evaluate_top_case(c, clean, dirty, empty)
    assert r["all_pass"] is expected


def _good_summary_kwargs():
    case_results = [{"key": f"K{i}", "all_pass": True} for i in range(60)]
    return dict(
        fixture_tables_nonempty={"l3_ref.tradable_variety": 38, "public.futures_rule": 50,
                                 "public.daily_bar": 11},
        fixture_insert_ok=152,
        setup_errors=[],
        sql_smoke_base={"total": 170, "ok": 170, "exc": 0},
        sql_smoke_empty={"total": 170, "ok": 170, "exc": 0},
        case_results=case_results,
        hypertables=13,
        expected_hypertables=13,
        expected_sql_targets=170,
    )


def test_summarize_report_all_gates():
    ok = summarize_report(**_good_summary_kwargs())
    assert ok["ok"] is True and ok["reasons"] == []

    mutations = [
        lambda d: d["fixture_tables_nonempty"].update({"public.futures_rule": 0}),  # 分母空
        lambda d: d.update(setup_errors=["BASE_SQL_FAIL ..."]),                    # 基座 SQL 静默失败
        lambda d: d.update(fixture_insert_ok=5),                                   # 自动 fixture 建表过少
        lambda d: d["sql_smoke_base"].update(exc=1, ok=169),                       # 非空 SQL 报错
        lambda d: d["sql_smoke_empty"].update(total=10, ok=10),                    # 全空目标缩水
        lambda d: d["case_results"][3].update(all_pass=False),                     # 任一 Top 用例失败
        lambda d: d["case_results"].pop(),                                         # 用例数 <60
        lambda d: d.update(hypertables=0),                                         # hypertable 未建成
    ]
    for idx, mut in enumerate(mutations):
        kw = _good_summary_kwargs()
        mut(kw)
        res = summarize_report(**kw)
        assert res["ok"] is False, f"mutation {idx} 未被拦截"
        assert res["reasons"], f"mutation {idx} 缺少失败原因"


def test_invariants_registration_untouched():
    # G-3 不新增/删除守卫 key；CL-20261228-01/06/07/11 新增 OPS-PG-MEM-CALIBER / OPS-TSDB-AGG-BOUND / MKT-TEMP-3SECTION / DATA-L0-FIRST-BAR-CUMULATIVE → 286 条注册契约
    assert len(INVARIANTS) == 286


@pytest.mark.parametrize("ok,expected_rc", [(True, 0), (False, 1)])
def test_guard_invariants_db_smoke_cli_delegation(monkeypatch, ok, expected_rc):
    import sys
    import scripts.ops.guard_db_smoke as gds
    import scripts.ops.guard_invariants as gi

    monkeypatch.setattr(gds, "run_host_smoke", lambda **kw: {"ok": ok, "summary": {"stub": True}})
    monkeypatch.setattr(sys, "argv", ["guard_invariants.py", "--db-smoke"])
    assert gi.main() == expected_rc

def test_extract_smoke_json_arg_variants():
    from scripts.ops.guard_invariants import _extract_smoke_json_arg
    assert _extract_smoke_json_arg(["--db-smoke", "--db-smoke-json", "/tmp/a.json"]) == "/tmp/a.json"
    assert _extract_smoke_json_arg(["--db-smoke", "--db-smoke-json=/tmp/b.json"]) == "/tmp/b.json"
    assert _extract_smoke_json_arg(["--db-smoke"]) == ""

"""第 5 批影子账本（ledger_*_shadow 导入与 brake_scalar 实验组评估）纯逻辑测试。"""
import ast
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.risk.portfolio_brake import BrakeConfig
from scripts.ops.import_ledger_shadow import (
    parse_equity_csv,
    parse_position_csv,
    replace_position_snapshots,
    upsert_equity_rows,
)
from scripts.ops.ledger_shadow_eval import compute_shadow_report

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 26)


# ---------------- CSV 解析与严格校验 ----------------

def test_equity_csv_chinese_headers_bom_commas_aliases():
    txt = (
        "\ufeff资金账号,交易日期,动态权益(元),可用资金,保证金占用,备注\n"
        "创元5,2026/12/25,\"512,345.67\",300000,212345.67,a\n"
        "创元5,2026-12-26,520000.00,310000,210000.00,b\n"
        "合计,,,,,\n"
    )
    res = parse_equity_csv(txt, default_channel="BROKER", source="broker_csv:test.csv", today=TODAY)
    assert len(res["rows"]) == 2 and res["summary_rows_skipped"] == 1
    r0 = res["rows"][0]
    assert r0["account"] == "创元5" and float(r0["equity"]) == 512345.67
    assert r0["trade_date"] == date(2026, 12, 25) and r0["channel"] == "BROKER"


@pytest.mark.parametrize("bad_row", [
    "创元5,2026-12-26,0",                  # equity=0
    "创元5,2026-12-26,-100",               # 负权益
    "创元5,2026-12-26,NaN",                # NaN
    "创元5,2027-01-05,100000",             # 未来日期
    " ,2026-12-26,100000",                 # 空账户
])
def test_equity_csv_rejects_bad_values(bad_row):
    txt = "account,trade_date,equity\n" + bad_row + "\n"
    with pytest.raises(ValueError):
        parse_equity_csv(txt, today=TODAY)


def test_equity_csv_rejects_conflicting_same_day_and_empty():
    with pytest.raises(ValueError, match="冲突"):
        parse_equity_csv("account,trade_date,equity\nA,2026-12-25,100\nA,2026-12-25,101\n", today=TODAY)
    with pytest.raises(ValueError):
        parse_equity_csv("account,trade_date,equity\n", today=TODAY)


def test_position_csv_direction_mapping_and_duplicate_guard():
    txt = (
        "account,trade_date,symbol,lots,direction,avg_price\n"
        "创元5,20261225,rb2505,3,多,3500\n"
        "创元5,20261225,CU2601,2,SHORT,70000\n"
    )
    res = parse_position_csv(txt, today=TODAY)
    rows = res["rows"]
    assert [r["direction"] for r in rows] == ["LONG", "SHORT"]
    assert rows[0]["symbol"] == "RB2505" and rows[0]["lots"] == 3

    for bad_dir in ("买", "卖", "hold"):
        with pytest.raises(ValueError, match="方向"):
            parse_position_csv(f"account,trade_date,symbol,lots,direction\nA,2026-12-25,RB2505,1,{bad_dir}\n",
                               today=TODAY)
    with pytest.raises(ValueError, match="主键重复"):
        parse_position_csv(txt + "创元5,2026-12-25,RB2505,1,多\n", today=TODAY)
    with pytest.raises(ValueError, match="拒绝.*误清|空快照"):
        parse_position_csv("account,trade_date,symbol,lots,direction\n", today=TODAY)


# ---------------- brake_scalar 实验组与对照组逻辑 ----------------

def _curve_with_dd(n, dd):
    # n 天曲线：前 n-5 天平稳在 1000000，随后跌到指定回撤
    base = [1_000_000.0] * max(0, n - 5)
    last_val = 1_000_000.0 * (1 - dd)
    tail = [base[-1] if base else 1_000_000.0] * 4 + [last_val]
    full = base + tail
    d0 = date(2026, 11, 1)
    return [(d0 + timedelta(days=i), v) for i, v in enumerate(full)]


def test_experiment_group_actually_triggers_brake_unlike_disabled_prod_config():
    eq = _curve_with_dd(20, 0.16)  # 16% 回撤 -> 实验组应 0.5
    rep = compute_shadow_report(eq, base_cfg=BrakeConfig(enabled=False, dd_warn=0.15, dd_stop=0.25))
    # 实验组强制 enabled=True，即使生产配置 enabled=False 也测出候选规则真实触发 0.5
    assert rep["shadow_scalar_now"] == 0.5
    assert rep["sample_ready"] is True
    assert rep["state"] == "SAMPLE_MET_AWAITING_USER_DECISION"
    assert rep["activation"] == "NOT_ACTIVATED_SHADOW_ONLY"
    # 复现组（旧 enabled=False 口径）恒为 1.0，证明实验组不是复现空转
    prod_cfg = BrakeConfig(enabled=False, dd_warn=0.15, dd_stop=0.25)
    assert BrakeConfig and rep["shadow_scalar_dist"]["0.5"] >= 1
    from app.risk.portfolio_brake import brake_scalar
    assert brake_scalar([e for _, e in eq], prod_cfg) == 1.0

    eq_stop = _curve_with_dd(20, 0.26)
    rep_stop = compute_shadow_report(eq_stop)
    assert rep_stop["shadow_scalar_now"] == 0.0 and rep_stop["shadow_scalar_dist"]["0.0"] >= 1


def test_sample_gate_19_vs_20_and_overlap_insufficient_flag():
    eq19 = _curve_with_dd(19, 0.10)[:19]
    rep19 = compute_shadow_report(eq19, base_cfg=BrakeConfig(dd_warn=0.15, dd_stop=0.25))
    assert rep19["n_rows"] == 19 and rep19["state"] == "COLLECTING" and rep19["sample_ready"] is False

    eq20 = _curve_with_dd(20, 0.10)
    rep_no_overlap = compute_shadow_report(eq20, [(date(2026, 1, 1), 1.0)])
    assert rep_no_overlap["legacy_ref"]["overlap_days"] == 0
    assert rep_no_overlap["legacy_ref"]["overlap_insufficient"] is True

    empty_rep = compute_shadow_report([])
    assert empty_rep["state"] == "NO_DATA" and empty_rep["sample_ready"] is False


def test_position_dates_without_equity_flagged():
    eq20 = _curve_with_dd(20, 0.0)
    rep = compute_shadow_report(eq20, position_summary={
        "latest_date": "2026-12-30", "open_rows": 2, "total_lots": 5,
        "dates": [date(2026, 12, 30)],
    })
    assert rep["position_snapshot"]["n_position_dates_without_equity"] == 1
    assert rep["position_snapshot"]["position_dates_without_equity"] == ["2026-12-30"]


# ---------------- DB 写入函数只写影子表的 AST/字面量检查 ----------------

def test_scripts_only_write_shadow_tables_and_never_touch_switches(monkeypatch):
    import re as _re
    import scripts.ops.import_ledger_shadow as imp

    captured = []
    real_text = imp.text

    def _spy_text(sql):
        captured.append(sql)
        return real_text(sql)

    monkeypatch.setattr(imp, "text", _spy_text)

    class _NoopConn:
        def execute(self, *a, **k):
            return None

    c = _NoopConn()
    upsert_equity_rows(c, [{"account": "A", "channel": "BROKER", "trade_date": TODAY,
                            "equity": 100, "available": None, "margin_used": None,
                            "source": "t", "note": None}])
    replace_position_snapshots(c, [{"account": "A", "channel": "BROKER", "trade_date": TODAY,
                                    "symbol": "RB2505", "direction": "LONG", "lots": 1,
                                    "avg_price": None, "source": "t"}])
    assert len(captured) == 3
    forbidden = _re.compile(
        r"\b(account_equity|portfolio_equity|execution_position|cfg_feature_switch|execution_enabled)\b", _re.I)
    for s in captured:
        assert not forbidden.search(s), f"影子导入器出现禁止写入目标: {s[:100]}"
        assert ("ledger_account_equity_shadow" in s.lower() or "ledger_position_shadow" in s.lower())

    ev_tree = ast.parse((ROOT / "scripts/ops/ledger_shadow_eval.py").read_text(encoding="utf-8"))
    for n in ast.walk(ev_tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            assert not _re.search(
                r"\binsert\s+into\b|\bdelete\s+from\b|\btruncate\b|\bupdate\s+\S+\s+set\b",
                n.value, _re.I), n.value[:100]


def test_db_functions_rollback_safety_via_fake_conn():
    calls = []

    class _FakeConn:
        def execute(self, sql, params):
            calls.append((str(sql), params))

    fc = _FakeConn()
    r = [{"account": "A", "channel": "BROKER", "trade_date": TODAY, "equity": 100000,
          "available": None, "margin_used": None, "source": "test", "note": None}]
    assert upsert_equity_rows(fc, r) == 1
    pos = [
        {"account": "A", "channel": "BROKER", "trade_date": TODAY, "symbol": "RB2505",
         "direction": "LONG", "lots": 2, "avg_price": None, "source": "test"},
        {"account": "A", "channel": "BROKER", "trade_date": TODAY, "symbol": "RB2505",
         "direction": "SHORT", "lots": 1, "avg_price": None, "source": "test"},
    ]
    # 同日同合约多空双向持仓不撞 PK（symbol+direction 均在主键内）
    st = replace_position_snapshots(fc, pos)
    assert st == {"dates_replaced": 1, "rows_written": 2}
    assert "DELETE FROM public.ledger_position_shadow" in calls[1][0]

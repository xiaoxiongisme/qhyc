# -*- coding: utf-8 -*-
"""CL-20261228-06/07：hypertable 聚合时间下界 + 市场温度三段式推送单测（不连 DB）。"""
from __future__ import annotations

import ast
import importlib.util
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SH = ZoneInfo("Asia/Shanghai")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


W = _load(ROOT / "app/data/tsdb_window.py", "tsdb_window_under_test")
M = _load(ROOT / "scripts/ops/mkt_temp_signal.py", "mkt_temp_signal_under_test")


# ---------------------------------------------------------------- CL-20261228-06
def test_recent_max_sql_has_bound_and_whitelist():
    sql = W.recent_max_sql("hourly_bar", "trade_datetime")
    assert sql.startswith("SELECT max(trade_datetime) FROM hourly_bar ")
    assert ">= now() - interval '7 days'" in sql
    assert W.recent_max_sql("l2_adj.bar_60m_ba", "bucket", 30).endswith("interval '30 days'")
    assert "interval '365 days'" in W.recent_max_sql("l1_mkt.bar_60m", "bucket", W.BASELINE_MAX_DAYS)
    for bad in (("evil", "ts"), ("hourly_bar", "ts"), ("hourly_bar", "trade_datetime", 0),
                ("hourly_bar", "trade_datetime", 9999)):
        try:
            W.recent_max_sql(*bad)
        except ValueError:
            continue
        raise AssertionError(f"非法参数未被拒绝: {bad}")


def test_no_unbounded_hypertable_max_agg_in_app():
    """AST 扫描 app/**/*.py 的字符串字面量：max(时间列) from hypertable 必须带下界。"""
    pat = re.compile(
        r"max\(\s*[a-z_]+\s*\)\s+from\s+[a-z0-9_.]*"
        r"(hourly_bar|minute_bar|bar_5m|bar_15m|bar_30m|bar_60m|bar_5m_ba|bar_60m_ba)\b", re.I)
    bound = re.compile(r"(>=|>)\s*(now\(\)\s*-|:[a-z_]+|make_interval)", re.I)
    hits = 0
    bad: list[str] = []
    for py in sorted((ROOT / "app").rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8-sig", errors="ignore"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and pat.search(node.value):
                hits += 1
                if not bound.search(node.value):
                    bad.append(f"{py.relative_to(ROOT)}:{node.lineno}")
    assert hits > 0, "扫描分母为空（假等价防护）"
    assert not bad, f"存在无下界 max 聚合: {bad}"


def test_tsdb_window_really_imported_by_hot_paths():
    for rel in ("app/jobs/notify_push.py", "app/ingest/synthesizer.py",
                "app/api/routers/backtest.py", "app/ingest/data_selfcheck.py"):
        assert "tsdb_window" in (ROOT / rel).read_text(encoding="utf-8"), f"{rel} 未引用 tsdb_window"


# ---------------------------------------------------------------- CL-20261228-07
def test_three_section_covers_all_states():
    b = datetime(2026, 12, 28, 11, 15, tzinfo=SH)
    samples = [
        ("calm", 0.0096, 38, 48.0, 2, -0.13, 0.0133),
        ("fire", 0.0150, 33, 86.0, 3, 0.50, 0.0100),
        ("hot", 0.0180, 38, 94.0, 1, 0.20, 0.0200),
    ]
    for state, v, n, q, streak, br, disp in samples:
        c = M.fmt_bucket_content(b, v, n, state, q, streak, br, disp, 1, 38)
        assert "【现在是什么状态】" in c
        assert "【建议做什么】" in c
        assert "【不建议做什么】" in c
        assert "参数备查" in c
        assert "只推信号、不接交易" in c
        assert "不据此开仓" in c
        assert "连续第" in c and "训练期分位" in c
    c_thin = M.fmt_bucket_content(b, 0.02, 2, "thin", None, 0, None, None, 1, 31)
    assert "样本不足" in c_thin and "不评级" in c_thin
    assert "【现在是什么状态】" in c_thin and "【建议做什么】" in c_thin and "【不建议做什么】" in c_thin


def test_three_section_keeps_thresholds_and_existing_contract():
    assert abs(M.TH_FIRE - 0.014028) < 1e-9
    assert abs(M.TH_HOT - 0.017104) < 1e-9
    b = datetime(2026, 12, 28, 15, 0, tzinfo=SH)
    c = M.fmt_bucket_content(b, 0.015, 33, "fire", 86.0, 3, 0.5, 0.01, 1, 33)
    assert "1.50%" in c and "连续第 3 根" in c and "86" in c

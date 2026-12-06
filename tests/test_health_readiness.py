"""CL-20261206-10：/health 数据就绪率口径回归。

锁定：ready_ratio 分子分母必须同为配置目标品种集，恢复 [0,1] 语义；
目标品种断更时不能被库内非目标 888 品种架空门控。
"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.api.routers import health as health_mod


class _Spec:
    def __init__(self, symbol: str):
        self.symbol = symbol


class _FakeConn:
    """只实现 _readiness 用到的 execute().one() 与上下文管理。"""

    def __init__(self, rows: dict[str, date]):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt, params=None):
        targets = (params or {}).get("targets", [])
        matched = [d for s, d in self._rows.items() if s in targets]
        self.last_targets = list(targets)
        return SimpleNamespace(one=lambda: (len(matched), max(matched) if matched else None))


class _FakeEngine:
    def __init__(self, rows):
        self._rows = rows

    def connect(self):
        return _FakeConn(self._rows)


def _settings(targets, ready_ratio=0.9, max_lag_days=5):
    return SimpleNamespace(
        main_contracts=[_Spec(x) for x in targets],
        yaml=SimpleNamespace(readiness=SimpleNamespace(
            ready_ratio=ready_ratio, max_lag_days=max_lag_days)),
    )


@pytest.fixture
def env():
    today = date.today() - timedelta(days=2)
    # 三个目标品种有数据；库内另有 5 个历史遗留 8888 符号（旧口径会误计）。
    rows = {
        "RB888": today, "CU888": today, "FG888": today,
        "NI8888": today, "AU8888": today, "EB8888": today,
        "P8888": today, "SC8888": today,
    }
    return rows, today


def test_ratio_bounded_and_targets_only(env):
    rows, today = env
    cfg = _settings(["RB888", "CU888", "FG888"])
    with patch.object(health_mod, "get_settings", return_value=cfg), \
         patch.object(health_mod, "get_engine", return_value=_FakeEngine(rows)):
        rd = health_mod._readiness()
    assert rd["target_symbols"] == 3
    assert rd["ready_symbols"] == 3
    assert rd["ready_ratio"] == 1.0
    assert rd["ready"] is True
    assert rd["latest_data_date"] == today.isoformat()


def test_non_target_symbols_cannot_keep_gate_open(env):
    """目标品种全断更，库内仍有大量 8888 —— 旧口径 ratio=5/3>1 会误开，新口径必须为 0。"""
    rows, today = env
    cfg = _settings(["RB888", "MISSING888", "ALSO_MISSING888"])
    with patch.object(health_mod, "get_settings", return_value=cfg), \
         patch.object(health_mod, "get_engine", return_value=_FakeEngine(rows)):
        rd = health_mod._readiness()
    assert rd["ready_symbols"] == 1
    assert rd["ready_ratio"] == pytest.approx(1 / 3, abs=1e-4)
    assert rd["ready"] is False


def test_lag_days_from_target_latest_not_db_global(env):
    """目标最新数据陈旧但库内非目标新鲜 —— lag 必须按目标算，门控须关闭。"""
    rows, today = env
    stale = today - timedelta(days=10)
    rows["RB888"] = stale
    cfg = _settings(["RB888"], max_lag_days=5)
    with patch.object(health_mod, "get_settings", return_value=cfg), \
         patch.object(health_mod, "get_engine", return_value=_FakeEngine(rows)):
        rd = health_mod._readiness()
    assert rd["lag_days"] == (date.today() - stale).days
    assert rd["ready"] is False
    assert rd["latest_data_date"] == stale.isoformat()


def test_empty_targets_fail_closed():
    cfg = _settings([])
    with patch.object(health_mod, "get_settings", return_value=cfg), \
         patch.object(health_mod, "get_engine", return_value=_FakeEngine({"NI8888": date.today()})):
        rd = health_mod._readiness()
    assert rd["ready_ratio"] == 0.0
    assert rd["ready"] is False

# -*- coding: utf-8 -*-
"""M4 历史回测默认冻结权重，当前 DB 权重仅显式前视模式（CL-20261206-05）。"""
from app.api.routers.backtest import BacktestRequest
from app.backtest.engine import BacktestParams, resolve_backtest_weights


def test_default_params_and_api_use_config_weights():
    assert BacktestParams().weight_mode == "config"
    assert BacktestRequest().weight_mode == "config"
    assert BacktestRequest(weight_mode="lookahead_current_db").weight_mode == "lookahead_current_db"


def test_default_config_mode_never_reads_db(monkeypatch):
    from app.backtest import weights

    def _forbidden(_session):
        raise AssertionError("config 模式不得读取当前 model_weights")

    monkeypatch.setattr(weights, "get_model_weights", _forbidden)
    assert resolve_backtest_weights(object(), {"a": 0.3}) == {"a": 0.3}


def test_explicit_lookahead_mode_reads_db_and_keeps_veto(monkeypatch):
    from app.backtest import weights

    monkeypatch.setattr(weights, "get_model_weights",
                        lambda _session: {"a": 0.9, "b": 0.8})
    got = resolve_backtest_weights(object(), {"a": 0.0},
                                   "lookahead_current_db")
    assert got == {"a": 0.0, "b": 0.8}


def test_unknown_weight_mode_is_rejected():
    import pytest
    with pytest.raises(ValueError, match="weight_mode"):
        resolve_backtest_weights(object(), {}, "typo")


def _fake_weight_session(rows):
    class Result:
        def __init__(self, value): self.value = value
        def scalar(self): return self.value
        def scalars(self): return self
        def all(self): return self.value
    class Session:
        def __init__(self): self.calls = 0
        def execute(self, _stmt):
            self.calls += 1
            return Result(len({r.symbol for r in rows}) if self.calls == 1 else rows)
        def commit(self): pass
        def rollback(self): pass
    return Session()


def _weight_row(symbol, by_state, sample_n=100):
    from types import SimpleNamespace
    return SimpleNamespace(symbol=symbol, model="rf", by_state=by_state,
                           sample_n=sample_n, dir_acc=0.6)


def test_weight_monthly_accepts_json_string_config_caliber(monkeypatch):
    import json
    from types import SimpleNamespace
    from app.backtest import weights
    monkeypatch.setattr(weights, "get_settings", lambda: SimpleNamespace(yaml=SimpleNamespace(
        backtest=SimpleNamespace(min_symbols_in_run=1),
        predict=SimpleNamespace(weights={"rf": 1.0}))))
    row = _weight_row("RB888", json.dumps({
        "weight_mode": "config", "weights_used": {"rf": 1.0}}), sample_n=1)
    got = weights.update_model_weights(_fake_weight_session([row]), run_id="json-config")
    assert got.get("updated") == 0 and "rejected" not in got


def test_weight_monthly_rejects_weights_used_drift_before_writes(monkeypatch):
    from types import SimpleNamespace
    from app.backtest import weights
    monkeypatch.setattr(weights, "get_settings", lambda: SimpleNamespace(yaml=SimpleNamespace(
        backtest=SimpleNamespace(min_symbols_in_run=1),
        predict=SimpleNamespace(weights={"rf": 1.0}))))
    row = _weight_row("RB888", {"weight_mode": "config", "weights_used": {"rf": 2.0}})
    session = _fake_weight_session([row])
    got = weights.update_model_weights(session, run_id="drifted")
    assert got["updated"] == 0 and "weights_used" in got["rejected"]


def test_weight_monthly_checks_every_row_not_unordered_first(monkeypatch):
    from types import SimpleNamespace
    from app.backtest import weights
    monkeypatch.setattr(weights, "get_settings", lambda: SimpleNamespace(yaml=SimpleNamespace(
        backtest=SimpleNamespace(min_symbols_in_run=1),
        predict=SimpleNamespace(weights={"rf": 1.0}))))
    rows = [
        _weight_row("RB888", {"weight_mode": "config", "weights_used": {"rf": 1.0}}),
        _weight_row("M888", {"weight_mode": "config", "weights_used": {"rf": 2.0}}),
    ]
    got = weights.update_model_weights(_fake_weight_session(rows), run_id="later-row-drift")
    assert got["updated"] == 0 and "weights_used" in got["rejected"]


def test_weight_monthly_rejects_legacy_or_mixed_caliber_before_writes(monkeypatch):
    from types import SimpleNamespace
    from app.backtest import weights
    monkeypatch.setattr(weights, "get_settings", lambda: SimpleNamespace(yaml=SimpleNamespace(
        backtest=SimpleNamespace(min_symbols_in_run=1), predict=SimpleNamespace(weights={}))))
    rows = [_weight_row("RB888", {"weight_mode": "config", "weights_used": {}}),
            _weight_row("M888", {"recent60_dir_acc": 0.6})]
    got = weights.update_model_weights(_fake_weight_session(rows), run_id="mixed")
    assert got["updated"] == 0 and "weight_mode" in got["rejected"]

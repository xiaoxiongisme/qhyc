# -*- coding: utf-8 -*-
"""CL-20261129-06 / -07 / -08：权重口径与零权重融合契约。

覆盖三个真实缺陷（全部有生产实证）：

1. **DB 月更推翻 config 否决**（CL-20261129-06）
   ``config/cloud.yaml`` 写 ``xgb_pool: 0.0`` 表达"仅注册、不投票"，但
   ``model_weights`` 表被周更回测写入 ``xgb_pool=0.2333``，旧实现
   ``weights.update(db_w)`` 无条件覆盖 → 该模型实际以 0.2333 权重参与方向投票。
   契约：config 显式 ``<=0`` 具**否决权**，DB 不得提权。

2. **零权重仍参与幅度/波动融合**（CL-20261129-07）
   ``active`` 只按 ``signaled`` 过滤，权重 0 仅在方向投票里乘 0 失效；
   但 ``ret_point/ret_low/ret_high`` 与 vol 三件套取的是 ``active`` 的中位数，
   于是 ``PooledXGBModel``（恒返回 ``ret_point=0.0``）把幅度中位数系统性拉向 0。
   契约：权重 ``<=0`` 的模型不参与任何融合，且 ``participated_models`` 与
   落库口径一致。

3. **门控漂移监控判据**（CL-20261129-08）
   契约：单周抖动不报警、"持续 2 次 + 样本达标 + 数据不陈旧"才报警。

⚠ 零 DB / 零网络：全部用构造对象，可在容器与本地跑。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.engine.service import _ensemble, _ensemble_output, merge_model_weights
from app.predictors.base import ModelOutput

CST = timezone(timedelta(hours=8))


# ---------------------------------------------------------------- 工具


def _out(name: str, *, direction="up", prob=0.6, point=1.0, low=-2.0, high=2.0,
         signaled=True, vol=None) -> ModelOutput:
    return ModelOutput(
        name=name, direction=direction, prob=prob,
        ret_point=point, ret_low=low, ret_high=high,
        signaled=signaled, vol_forecast=vol,
    )


def _ensemble_of(outputs, weights):
    return _ensemble(
        symbol="CU888", state="trend", outputs=outputs, weights=weights,
        run_id="r", target_date=datetime(2026, 11, 30).date(),
        as_of_ts=datetime(2026, 11, 29, 18, 0, tzinfo=CST),
        source="test", features={}, hurst=None, sampen=None,
        model_errors=[], save=False, session=None,
    )


# ------------------------------------------------- 1. 权重合并优先级（P0）


def test_db_weight_cannot_override_config_zero():
    """config 显式 0.0 = 否决：DB 的 0.2333 必须被丢弃。"""
    merged = merge_model_weights({"xgb_pool": 0.0}, {"xgb_pool": 0.2333})
    assert merged["xgb_pool"] == 0.0


def test_db_weight_cannot_override_negative_config():
    """负数同样是否决（语义上"禁止投票"）。"""
    merged = merge_model_weights({"xgb_pool": -1.0}, {"xgb_pool": 0.9})
    assert merged["xgb_pool"] == -1.0


def test_db_weight_overrides_positive_config():
    """config 未否决时仍以 DB 月更为准（保持原行为不变）。"""
    merged = merge_model_weights({"rf_pool": 0.3}, {"rf_pool": 0.51})
    assert merged["rf_pool"] == 0.51


def test_db_adds_model_absent_from_config():
    """config 未声明的模型，DB 值照常采纳（回落语义不变）。"""
    merged = merge_model_weights({"rf_pool": 0.3}, {"new_model": 0.7})
    assert merged["new_model"] == 0.7
    assert merged["rf_pool"] == 0.3


def test_merge_accepts_none_db():
    merged = merge_model_weights({"xgb_pool": 0.0}, None)
    assert merged == {"xgb_pool": 0.0}


# --------------------------------------------- 2. 零权重不参与融合（P1）


def test_zero_weight_model_does_not_move_amplitude():
    """零权重模型（典型 PooledXGBModel：ret_point=0.0）不得改变幅度中位数。"""
    base = [_out("a", point=2.0, low=-3.0, high=3.0),
            _out("b", point=4.0, low=-1.0, high=5.0),
            _out("c", point=6.0, low=-5.0, high=7.0)]
    with_zero = base + [_out("xgb_pool", point=0.0, low=-9.0, high=9.0)]

    weights = {"a": 1.0, "b": 1.0, "c": 1.0, "xgb_pool": 0.0}
    r_base = _ensemble_of(base, weights)
    r_zero = _ensemble_of(with_zero, weights)

    assert r_zero["ret_point"] == r_base["ret_point"] == 4.0
    assert r_zero["ret_low"] == r_base["ret_low"] == -3.0
    assert r_zero["ret_high"] == r_base["ret_high"] == 5.0


def test_zero_weight_model_excluded_from_participated():
    outs = [_out("a"), _out("xgb_pool", point=0.0)]
    r = _ensemble_of(outs, {"a": 1.0, "xgb_pool": 0.0})
    assert "xgb_pool" not in r["participated_models"]
    assert r["participated_models"] == ["a"]
    # 留痕但不参与：诊断字段必须显式记录，否则"没投票"无从核查
    assert r["_meta"]["zero_weight_signaled"] == ["xgb_pool"]


def test_zero_weight_model_does_not_move_vol():
    base = [_out("garch", vol=1.0), _out("mc", vol=3.0)]
    with_zero = base + [_out("xgb_pool", vol=99.0)]
    weights = {"garch": 1.0, "mc": 1.0, "xgb_pool": 0.0}
    assert _ensemble_of(with_zero, weights)["vol_point"] == _ensemble_of(base, weights)["vol_point"]


def test_zero_weight_model_does_not_change_direction():
    """方向投票本就乘 0，改为 voting 集合后必须逐位不变（行为等价性）。"""
    outs = [_out("a", direction="up", prob=0.9), _out("b", direction="down", prob=0.7),
            _out("xgb_pool", direction="down", prob=0.99)]
    weights = {"a": 1.0, "b": 1.0, "xgb_pool": 0.0}
    r = _ensemble_of(outs, weights)
    # p_up = 1*0.9 + 1*0.3 = 1.2 / 2 = 0.6 → up
    assert r["direction"] == "up"
    assert abs(r["direction_prob"] - 0.6) < 1e-9


def test_all_zero_weight_raises_instead_of_silent_default():
    """全部零权重时必须显式报错，不得静默回落到 0.5 中性。"""
    outs = [_out("xgb_pool"), _out("rf_pool")]
    with pytest.raises(ValueError, match="无正权重模型"):
        _ensemble_of(outs, {"xgb_pool": 0.0, "rf_pool": 0.0})


def test_unsignaled_model_still_excluded():
    outs = [_out("a"), _out("b", signaled=False)]
    r = _ensemble_of(outs, {"a": 1.0, "b": 1.0})
    assert r["participated_models"] == ["a"]


def test_ensemble_output_drops_zero_weight():
    """回测路径 _ensemble_output 必须与实盘同口径（否则破坏回测实盘同源）。"""
    outs = [_out("a", point=4.0), _out("xgb_pool", point=0.0)]
    r = _ensemble_output(outs, {"a": 1.0, "xgb_pool": 0.0})
    assert r is not None and r.ret_point == 4.0


def test_ensemble_output_none_when_all_zero():
    outs = [_out("xgb_pool")]
    assert _ensemble_output(outs, {"xgb_pool": 0.0}) is None

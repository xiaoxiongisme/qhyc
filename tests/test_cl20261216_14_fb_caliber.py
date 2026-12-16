# -*- coding: utf-8 -*-
"""CL-20261216-14：主连兜底判据改为配置口径（未纳采品种才允许兜底）。

旧判据 n_fb>5 是 11-12 按当时 3 个兜底品种定的硬编码；EC 于 12-15 进 map
使兜底 5→6 触发误报，而 6 个兜底品种全在 cloud.yaml 有意剔除清单内。
新判据：兜底品种必须全部 ∉ cfg_products；任一配置内品种走兜底才是真故障。
"""
from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def _guard_src() -> str:
    return (_REPO / "scripts" / "ops" / "guard_invariants.py").read_text(encoding="utf-8")


def _fn_src() -> str:
    g = _guard_src()
    return g.split("def _c_main_contract_follow", 1)[1].split("\ndef ", 1)[0]


def test_no_hardcoded_fallback_threshold():
    fn = _fn_src()
    assert "n_fb > 5" not in fn, "硬编码兜底阈值必须移除"
    assert "兜底品种" not in fn or "大面积缺失" not in fn, "旧误报文案必须移除"


def test_fallback_caliber_is_config_intersection():
    fn = _fn_src()
    # 兜底品种集合 ∩ 配置品种集合，非空即判故障
    assert 'it["method"] == "fallback_underlying"' in fn
    assert "c.cfg_products" in fn
    assert "cfg_fb" in fn
    assert "if cfg_fb:" in fn
    assert "应采集品种走兜底" in fn


def test_guard_preserves_behavioral_crosschecks():
    fn = _fn_src()
    # 口径放宽不能丢掉真正的行为级对拍断言
    assert "inferred_symbol" in fn and "mapped_symbol" in fn  # 兜底采用 underlying
    assert "missing" in fn and "mismatch" in fn               # 字典缺行/跟随不符
    assert "len(recomputed) < 30" in fn                        # 数据到齐底线

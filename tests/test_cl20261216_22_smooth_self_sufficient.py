# -*- coding: utf-8 -*-
"""CL-20261216-22：平滑主连延伸数据自给（不依赖用户 contracts.json）。

用户无 contracts.json（CL-20261216-20 实证 85 品种 100% 空转）。新口径：
候选合约 known_codes 优先从库内 main_contract_map → contract_code_map →
用户文件 三档回退，85 个平滑品种 100% 有源。
"""
from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SMOOTH = _REPO / "app" / "ingest" / "smooth_extender.py"


def _fn() -> str:
    src = _SMOOTH.read_text(encoding="utf-8")
    return src.split("def extend_smooth_series", 1)[1].split("\ndef ", 1)[0]


def test_known_codes_db_first():
    # 只看 known_codes 构建段（从声明到 _candidate_contracts 调用），
    # 排除模块说明注释里的关键词干扰。
    fn = _fn()
    seg = fn.split("known_codes: list[str] = []", 1)[1].split(
        "candidates = _candidate_contracts", 1)[0]
    i_main = seg.find("MainContractMap.underlying")
    i_ccm = seg.find("l3_ref.contract_code_map")
    i_user = seg.find("contracts.json")
    assert 0 <= i_main < i_ccm < i_user, (
        "候选源必须按 main_contract_map → contract_code_map → contracts.json 排序"
    )


def test_no_hard_dependency_on_user_file():
    fn = _fn()
    # 用户文件只在最末档 try 里出现，且不再作为唯一来源直接 return
    assert "if not known_codes:" in fn
    assert "_candidate_contracts(product, known_codes, last_underlying)" in fn


def test_sina_symbol_directly_usable():
    fn = _fn()
    assert "SELECT sina_symbol FROM l3_ref.contract_code_map" in fn


def test_anchor_fallback_for_missing_mainmap():
    fn = _fn()
    assert "_yymm_key(last_underlying) is None and known_codes" in fn
    assert "max(known_codes, key=lambda c: _yymm_key(c) or 0)" in fn


def test_sqlalchemy_text_imported():
    src = _SMOOTH.read_text(encoding="utf-8")
    assert "from sqlalchemy import select, text" in src

# -*- coding: utf-8 -*-
"""CL-20261227-06：S2 上报价止损价格单位 + 开仓费按上报价重算防回归单测。

覆盖：
  1. 纯函数 reported_stop_px 与影子实验组逐位对拍，显式排除「空集假等价」；
  2. 新 AST 守卫对照（旧源码 P0 / 平仓价查开仓费率）必 FAIL，现行源码必 PASS；
  3. trade_date 三种类型统一为 date；
  4. 新 block 守卫已注册且元数据一致。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.strategies.five_min.manual import _coerce_trade_date, reported_stop_px
from scripts.ops.guards.research import _ast_fee_open_times_lots, check_manual_reported_stop_fee_source
from scripts.ops.guard_invariants import INVARIANTS
from scripts.ops.guard_meta import GUARD_META
from scripts.ops.s2_manual_shadow_verify import evaluate_case

REPO = Path(__file__).resolve().parents[1]
KEY = "S2-MANUAL-REPORTED-STOP-FEE"

GOOD_STOP_FN = """
def reported_stop_px(sig, reported_px):
    side = int(sig["side"])
    stop_dist_price = abs(float(sig["entry_px"]) - float(sig["stop_px"]))
    return float(reported_px) - side * stop_dist_price
"""

GOOD_RECORD_FN = """
def record_execution(session, *, signal_id, price, fee=None):
    sig = {"side": 1, "entry_px": 4000.0, "stop_px": 3996.5, "r_unit": 35.0}
    stop_reported = reported_stop_px(sig, price)
    open_px = float(price)
    fee_open_reported = _fee(session, sig["real_symbol"], "OPEN", open_px, _coerce_trade_date(sig["trade_date"]))
    total_fee = float(fee or 0) + fee_open_reported
    return stop_reported, total_fee
"""


def test_reported_stop_px_uses_price_distance_and_differs_from_legacy():
    # 真实结构：r_unit=35 元/手、mult=10 → 价格初损距离 3.5
    long_sig = {"side": 1, "entry_px": 4000.0, "stop_px": 3996.5, "r_unit": 35.0}
    got_long = reported_stop_px(long_sig, 4002.0)
    assert abs(got_long - 3998.5) < 1e-9
    assert abs(got_long - (4002.0 - 35.0)) > 30.0  # 旧口径 3967.0，必须可区分

    short_sig = {"side": -1, "entry_px": 4000.0, "stop_px": 4003.5, "r_unit": 35.0}
    got_short = reported_stop_px(short_sig, 3998.0)
    assert abs(got_short - 4001.5) < 1e-9
    assert abs(got_short - (3998.0 + 35.0)) > 30.0


def test_reported_stop_px_matches_shadow_experiment_non_empty():
    """与 CL-20261227-05 影子实验组逐位对拍，且对照组必须非零差异（防假等价）。"""
    n = 0
    for side in (1, -1):
        for entry, r_unit, mult in ((4000.0, 35.0, 10.0), (2650.0, 265.004, 10.0), (12000.0, 88.0, 5.0)):
            stop_signal = entry - side * (r_unit / mult)
            for reported in (entry, entry + side * 0.005 * entry, entry - side * 0.005 * entry):
                sig = {"symbol": "RB888", "side": side, "entry_px": entry, "stop_px": stop_signal,
                       "r_unit": r_unit, "fee_open": 3.0, "lots": 1}
                exp = evaluate_case(sig=sig, case_kind="PROBE", reported_px=reported,
                                    group_name="EXPERIMENT", fee_open_reported_per_lot=3.0)
                ctl = evaluate_case(sig=sig, case_kind="PROBE", reported_px=reported,
                                    group_name="CONTROL", fee_open_reported_per_lot=3.0)
                got = reported_stop_px(sig, reported)
                assert abs(got - exp["stop_px_reported"]) < 1e-9
                assert abs(got - ctl["stop_px_reported"]) > 1e-6  # 分母非空且对照/实验可区分
                n += 1
    assert n == 18


def test_ast_contract_falsifies_legacy_p0_and_close_price_fee():
    src = (REPO / "app" / "strategies" / "five_min" / "manual.py").read_text(encoding="utf-8")
    ok, _, obs, _ = check_manual_reported_stop_fee_source(src, runtime_probe_fn=reported_stop_px)
    assert ok is True and "runtime_probe=Y" in obs, obs

    # 对照组 1：旧 P0 口径（r_unit 当价格偏移 + 信号价 fee_open）
    legacy = GOOD_STOP_FN + """
def record_execution(session, *, signal_id, price, fee=None):
    r_unit = float(sig["r_unit"])
    stop = price - int(sig["side"]) * float(sig["r_unit"])
    total_fee = float(fee or 0) + float(sig["fee_open"]) * lots
    return stop, total_fee
"""
    ok_bad, _, obs_bad, detail_bad = check_manual_reported_stop_fee_source(
        legacy, runtime_probe_fn=reported_stop_px)
    assert ok_bad is False
    assert "stop_fn_called=N" in obs_bad
    assert "no_r_unit_price_sub=N" in obs_bad
    assert "fee_recomputed_by_open_px=N" in obs_bad
    assert "r_unit_price_sub" in detail_bad

    # 对照组 2：误把平仓价 price 当开仓价查费率
    wrong_fee = GOOD_STOP_FN + GOOD_RECORD_FN.replace(
        'open_px = float(price)', 'open_px = float(close_price); _fee(session, "RB2701", "OPEN", price, day)')
    ok_fee, _, obs_fee, _ = check_manual_reported_stop_fee_source(
        wrong_fee, runtime_probe_fn=reported_stop_px)
    assert ok_fee is False and "fee_recomputed_by_open_px=N" in obs_fee


def test_ast_contract_accepts_clean_minimal_source():
    ok, _, obs, _ = check_manual_reported_stop_fee_source(
        GOOD_STOP_FN + GOOD_RECORD_FN, runtime_probe_fn=reported_stop_px)
    assert ok is True, obs


def test_coerce_trade_date_types_consistent():
    d = date(2026, 12, 25)
    assert _coerce_trade_date(d) == d
    assert _coerce_trade_date(datetime(2026, 12, 25, 1, 2, tzinfo=timezone(timedelta(hours=8)))) == d
    assert _coerce_trade_date("2026-12-25") == d


def test_reply_safe_fee_ast_upgrade_falsifies_legacy():
    """S2-MANUAL-REPLY-SAFE 的 close_fee_times_lots 升级为 AST 判据后须更严而非放宽。"""
    src = (REPO / "app" / "strategies" / "five_min" / "manual.py").read_text(encoding="utf-8")
    assert _ast_fee_open_times_lots(src) is True
    # 旧口径：乘信号价 fee_open，不按上报价重算 → 必 FAIL
    legacy = "def record_execution(session, price, lots, fee):\n    total_fee = float(fee or 0) + float(sig['fee_open']) * lots\n"
    assert _ast_fee_open_times_lots(legacy) is False
    # 误用平仓价 price 查 OPEN 费率 → 必 FAIL
    wrong_px = ("def record_execution(session, price, lots, fee):\n"
                "    fee_open_reported = _fee(session, 'RB2701', 'OPEN', price, day)\n"
                "    total_fee = float(fee or 0) + fee_open_reported * lots\n")
    assert _ast_fee_open_times_lots(wrong_px) is False
    # 按真实开仓价重算且乘手数 → PASS
    good = ("def record_execution(session, price, lots, fee):\n"
            "    fee_open_reported = _fee(session, 'RB2701', 'OPEN', open_px, day)\n"
            "    total_fee = float(fee or 0) + fee_open_reported * lots\n")
    assert _ast_fee_open_times_lots(good) is True


def test_guard_registered_block_and_meta():
    item = next((x for x in INVARIANTS if x[0] == KEY), None)
    assert item is not None and item[2] == "block"
    assert item[3] is not None
    assert KEY in GUARD_META

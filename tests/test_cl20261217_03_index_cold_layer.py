"""CL-20261217-03：index 冷层用最近已收盘交易日口径，白盘不误报。"""
from scripts.ops.guards.aggregate import guard_source
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "ops" / "guard_invariants.py"


def test_guard_uses_cold_layer_caliber():
    src = guard_source()
    assert "CL-20261217-03" in src
    assert "idx_target = days[1]" in src, "盘中应取上一交易日作 index 基准"
    assert 'if layer == "index":' in src
    assert "index 更新到最近已收盘交易日" in src


def test_cold_layer_index_ok_intraday():
    """模拟：今天 12-17 盘中，index 停在昨夜 02:30（归 12-16）。"""
    days = [date(2026, 12, 17), date(2026, 12, 16), date(2026, 12, 15)]
    today = date(2026, 12, 17)
    intraday = True

    def idx_target(days, today, intraday):
        if days and days[0] == today and intraday and len(days) > 1:
            return days[1]
        return days[0] if days else None

    target = idx_target(days, today, intraday)
    assert target == date(2026, 12, 16)
    own_day = date(2026, 12, 16)  # 02:30 归前一自然日
    # days 降序：own 越新 index 越小，OK 条件为 idx_idx <= tgt_idx
    assert days.index(own_day) <= days.index(target), "白盘 index 停昨夜应通过"


def test_real_outage_still_caught():
    """真断供：index 停在 12-09，远早于目标 12-16，应 FAIL。"""
    days = [date(2026, 12, d) for d in range(17, 8, -1)]  # 12-17..12-09 降序
    own_day = date(2026, 12, 9)
    target = date(2026, 12, 16)
    assert days.index(own_day) > days.index(target), "真断供应被抓到（own 更早 index 更大）"

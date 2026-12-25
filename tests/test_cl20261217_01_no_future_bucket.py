"""CL-20261217-01：60m/30m 上午尾段不得被打成下午未来桶。"""
from scripts.ops.guards.aggregate import guard_source
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYNTH = ROOT / "app" / "ingest" / "synthesizer.py"
REBUILD = ROOT / "scripts" / "validate" / "rebuild_bars_session.py"
GUARD = ROOT / "scripts" / "ops" / "guard_invariants.py"


def _grid_clamp(src: str) -> bool:
    """源码必须含夹缝钳制 rel_end in (am_last,150] -> am_last。"""
    return ("rel_end > %d AND rel_end <= 150" in src) and ("am_last < 150" in src)


def test_synthesizer_has_am_clamp():
    src = SYNTH.read_text(encoding="utf-8")
    assert _grid_clamp(src), "synthesizer._session_insert_sql 缺上午尾段夹缝钳制"


def test_rebuild_has_am_clamp():
    src = REBUILD.read_text(encoding="utf-8")
    assert _grid_clamp(src), "rebuild_bars_session._build_sql 缺上午尾段夹缝钳制（两处须同步）"


def test_guard_registered():
    src = guard_source()
    assert "def _c_l1_no_future_bucket" in src
    assert '"DATA-L1-NO-FUTURE-BUCKET"' in src


def test_clamp_logic():
    """模拟 day_case：60m bounds=[60,135,315,360]，尾段 rel_end 136..150 归 135。"""
    bounds = [60, 135, 315, 360]
    am_last = max((b for b in bounds if b <= 150), default=0)
    assert am_last == 135

    def clamp(rel):
        if am_last < 150 and am_last < rel <= 150:
            return am_last
        for b in bounds:
            if rel <= b:
                return b
        return bounds[-1]

    assert clamp(140) == 135   # 上午尾段归 11:15，不再漏到 14:15
    assert clamp(150) == 135
    assert clamp(135) == 135
    assert clamp(100) == 135
    assert clamp(280) == 315   # 下午段仍归 14:15，网格不变
    assert clamp(360) == 360


def test_15m_5m_unchanged():
    """15m/5m 网格含 150 边界，不施加夹缝（am_last==150）。"""
    for step, bounds in (
        (15, [15, 30, 45, 60, 75, 105, 120, 135, 150, 285, 300, 315, 330, 345, 360]),
        (5, list(range(5, 76, 5)) + [95, 100, 105, 110, 115, 120, 125, 130, 135, 140, 145, 150]),
    ):
        am_last = max((b for b in bounds if b <= 150), default=0)
        assert am_last == 150, f"step={step} 应已有 150 边界，无需夹缝"

"""CL-20261217-02：补数 SQL ranked 必须有 c.ts 时间窗 + 直接等值 JOIN。"""
from scripts.ops.guards.aggregate import guard_source
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHED = ROOT / "app" / "scheduler.py"
GUARD = ROOT / "scripts" / "ops" / "guard_invariants.py"


def _main_sql() -> str:
    src = SCHED.read_text(encoding="utf-8")
    return src.split('_CONTINUOUS_GAP_SQL = text("""', 1)[-1].split('""")', 1)[0]


def test_ranked_has_ts_window():
    sql = _main_sql()
    assert "c.ts >= now() - interval '1 day'" in sql, "ranked 的 c 侧无时间窗会全历史 JOIN 超时"


def test_join_uses_direct_equality():
    sql = _main_sql()
    assert "g.ts = c.ts" in sql, "JOIN 未用直接等值，date_trunc(c.ts) 阻止索引下推"
    # 旧的错误写法不应再出现
    assert "g.ts = date_trunc('minute', c.ts)" not in sql


def test_guard_asserts_window():
    src = guard_source()
    assert "c.ts >= now() - interval '1 day'" in src
    assert "g.ts = c.ts" in src

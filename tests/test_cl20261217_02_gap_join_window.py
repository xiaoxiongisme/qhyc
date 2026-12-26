"""CL-20261217-02：补数 SQL ranked 必须有 c.ts 时间窗 + 直接等值 JOIN。"""
from scripts.ops.guards.aggregate import guard_source
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHED = ROOT / "app" / "scheduler.py"
GUARD = ROOT / "scripts" / "ops" / "guard_invariants.py"


def _main_sql() -> str:
    """取运行时 SQL 对象文本，避免源码 text(f\"\"\") 前缀/换行变化导致切分假红。"""
    import app.scheduler as sch
    return sch._CONTINUOUS_GAP_SQL.text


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

"""G-4 脚本收编守卫与迁移断言测试（CL-20261226-42 候选）。"""
from pathlib import Path

from scripts.ops.guards.ops_schedule import _c_ops_schedule_source_aligned


class _Ctx:
    def __init__(self, g4_rows):
        self.g4_rows = g4_rows

    def rows(self, sql: str):
        if "WITH latest AS" in sql:
            return []
        if "FROM ops.scheduled_task WHERE task_id IN" in sql:
            return self.g4_rows
        return []

    def scalar(self, sql: str):
        if "pg_get_constraintdef" in sql:
            return "CHECK (status = ANY (ARRAY['success'::text, 'skipped'::text]))"
        if "convalidated" in sql:
            return "t"
        if "count(DISTINCT task_id)" in sql:
            return 6
        return None


def _ok_rows():
    return [
        ("cron_ops_monitor", "crontab", "scripts/ops/ops_monitor.py", "*/10 * * * *"),
        ("cron_ops_monitor_daily", "crontab", "scripts/ops/ops_monitor.py --daily", "0 8 * * *"),
        ("cron_ops_cleanup", "crontab", "scripts/ops/ops_cleanup.sh", "20 3 * * *"),
        ("cron_weekly_pgdump", "crontab", "scripts/ops/weekly_pgdump.sh", "30 4 * * 0"),
        ("cron_backup_health_daily", "crontab", "scripts/ops/weekly_pgdump.sh --report-only", "15 8 * * *"),
        ("cron_manual_tunnel_url_sync", "crontab", "scripts/ops/manual_tunnel_url_sync.sh", "* * * * *"),
        ("cron_dr_restore_drill", "crontab", "scripts/ops/dr_restore_drill.sh", "10 5 * * 0"),
    ]


def test_g4_source_aligned_accepts_all_consolidated_incl_dr():
    ok, _, obs, err = _c_ops_schedule_source_aligned(_Ctx(_ok_rows()))
    assert ok, err


def test_g4_source_aligned_rejects_external_opt_and_modified_dr():
    rows = _ok_rows()
    rows[0] = ("cron_ops_monitor", "crontab", "/usr/bin/python3 /opt/qhyc-ops/ops_monitor.py", "*/10 * * * *")
    ok, _, _, err = _c_ops_schedule_source_aligned(_Ctx(rows))
    assert not ok and "cron_ops_monitor" in err

    # CL-20261226-204 后：DR 回退外部路径或改动 schedule 一律拒绝（迁移 139 历史文件本身不改）
    rows2 = _ok_rows()
    rows2[-1] = ("cron_dr_restore_drill", "crontab", "/home/ubuntu/qhyc_work/scripts/dr_restore_drill.sh", "10 5 * * 0")
    ok2, _, _, err2 = _c_ops_schedule_source_aligned(_Ctx(rows2))
    assert not ok2 and "DR" in err2

    rows3 = _ok_rows()
    rows3[-1] = ("cron_dr_restore_drill", "crontab", "scripts/ops/dr_restore_drill.sh", "0 4 * * 0")
    ok3, _, _, err3 = _c_ops_schedule_source_aligned(_Ctx(rows3))
    assert not ok3 and "DR" in err3


def test_migration_139_pins_dr_exclusion():
    root = Path(__file__).resolve().parents[1]
    sql = (root / "migrations" / "139_g4_script_consolidation.sql").read_text(encoding="utf-8")
    assert "DR dictionary target must stay untouched tonight" in sql
    # 迁移只允许在只读断言中引用 cron_dr_restore_drill，不允许 UPDATE/INSERT 它
    for stmt in sql.split(";"):
        if "UPDATE" in stmt or "INSERT INTO" in stmt:
            assert "dr_restore_drill" not in stmt

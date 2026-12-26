# -*- coding: utf-8 -*-
"""CL-20261226-204：DR 演练根因修复与仓内/task_runner 收编回归测试（纯 stdlib）。"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SCRIPT = (_REPO / "scripts" / "ops" / "dr_restore_drill.sh").as_posix()


def _bash(cmd: str) -> subprocess.CompletedProcess:
    bash = shutil.which("bash") or "/bin/bash"
    return subprocess.run([bash, "-c", cmd], capture_output=True, text=True, timeout=30)


def _load_guard(rel: str, extra_common=None):
    pkg_root = "_fake_guards_dr_pkg"
    for name in (pkg_root, f"{pkg_root}.common"):
        sys.modules.pop(name, None)
    pkg = types.ModuleType(pkg_root)
    pkg.__path__ = [str(_REPO / "scripts" / "ops" / "guards")]
    common = types.ModuleType(f"{pkg_root}.common")

    def _5m_src(*parts):
        return (_REPO.joinpath(*parts)).read_text(encoding="utf-8")

    def _load_script_module(name, relpath):
        spec = importlib.util.spec_from_file_location(name, _REPO / relpath)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        return mod

    names = [
        "Ctx", "_REPO_ROOT", "_COMPRESS_TARGETS", "_L0_SESSION_DAY_SQL", "_sh_day_utc_bounds",
        "_hkey", "_resolve_repo_path", "_fire_weekdays", "_load_script_module", "_is_mpr_delivery_exit",
        "_load_main_contract_infer", "_l0_session_day", "_5m_switch", "_repo_src", "_5m_fn",
        "_5m_calls", "_5m_src", "_intraday_gap_ok", "_weights_src", "_vetoed_weight_models",
        "_frontend_bundles_api_key", "_plf_clean_state", "_plf_src", "_FIVE_MIN_ROOT",
    ]
    common.__all__ = names  # type: ignore[attr-defined]
    for n in names:
        setattr(common, n, None)
    common.Ctx = type("Ctx", (), {})
    common._5m_src = _5m_src
    common._load_script_module = _load_script_module
    common._REPO_ROOT = _REPO

    def _resolve_repo_path(root, s):
        for prefix in ("/Docker/qhyc/", "/app/"):
            if s.startswith(prefix):
                return root / s[len(prefix):]
        p = Path(s)
        return p if p.is_absolute() else root / s

    common._resolve_repo_path = _resolve_repo_path
    if extra_common:
        for k, v in extra_common.items():
            setattr(common, k, v)
    sys.modules[pkg_root] = pkg
    sys.modules[f"{pkg_root}.common"] = common

    mod_path = _REPO / "scripts" / "ops" / "guards" / rel
    spec = importlib.util.spec_from_file_location(f"{pkg_root}.{Path(rel).stem}", mod_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestDrShellPureFunctions(unittest.TestCase):
    def test_script_lf_and_source_has_no_side_effect(self):
        raw = (_REPO / "scripts" / "ops" / "dr_restore_drill.sh").read_bytes()
        self.assertNotIn(b"\r\n", raw)
        r = _bash(f"source '{_SCRIPT}' && declare -F check_space compute_status >/dev/null && echo SOURCED_OK")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SOURCED_OK", r.stdout)

    def test_check_space_both_filesystems_independently(self):
        s = f"source '{_SCRIPT}'"
        # 全通过
        r = _bash(f"{s}; out=$(check_space 20000000000 90000000000 120000000000); rc=$?; echo rc=$rc out=$out")
        self.assertIn("rc=0", r.stdout)
        # 根盘足够但 PGDATA 不足（N1 拓扑盲区反向用例：旧脚本只测 / 会漏过）
        r2 = _bash(f"{s}; out=$(check_space 20000000000 90000000000 25000000000); rc=$?; echo rc=$rc msg=$out")
        self.assertIn("rc=2", r2.stdout)
        self.assertIn("PG数据盘", r2.stdout)
        # 根盘（容器临时盘）不足但 PGDATA 充足
        r3 = _bash(f"{s}; out=$(check_space 20000000000 5000000000 120000000000); rc=$?; echo rc=$rc msg=$out")
        self.assertIn("rc=2", r3.stdout)
        self.assertIn("容器临时盘", r3.stdout)
        # 非数字读数拒绝放行
        r4 = _bash(f"{s}; check_space '' 900 900 >/dev/null; echo rc=$?")
        self.assertIn("rc=1", r4.stdout)

    def test_compute_status_catches_partial_ht_and_post_restore_failure(self):
        s = f"source '{_SCRIPT}'"
        # 全正常
        r1 = _bash(f"{s}; compute_status 0 1 1 0 0 13 13 1.0000 0.99")
        self.assertEqual(r1.stdout.strip(), "ok")
        # min_cov 低于 0.99（小表丢 20% 但加总 0.996 的旧漏洞：compute_status 收的是 MIN_COV）
        r2 = _bash(f"{s}; compute_status 0 1 1 0 0 13 13 0.8000 0.99")
        self.assertEqual(r2.stdout.strip(), "degraded")
        # ht_dst=5 只有 13 个中 5 个超表（旧逻辑 ht_dst>0 放行）
        r3 = _bash(f"{s}; compute_status 0 1 1 0 0 13 5 1.0000 0.99")
        self.assertEqual(r3.stdout.strip(), "fail")
        # post_restore 返回失败（旧逻辑丢弃返回码）
        r4 = _bash(f"{s}; compute_status 0 1 0 0 0 13 13 1.0000 0.99")
        self.assertEqual(r4.stdout.strip(), "fail")
        # COUNT 查询报错（旧逻辑把空字符串当 0 行）
        r5 = _bash(f"{s}; compute_status 0 1 1 0 1 13 13 1.0000 0.99")
        self.assertEqual(r5.stdout.strip(), "fail")

    def test_main_wires_min_cov_and_psql_binding(self):
        src = (_REPO / "scripts" / "ops" / "dr_restore_drill.sh").read_text(encoding="utf-8")
        self.assertIn('compute_status "$DUMP_RC" "$PRE_OK" "$POST_OK" "$RESTORE_RC" "$QUERY_ERR" "$HT_SRC" "$HT_DST" "$MIN_COV"', src)
        self.assertIn(":'det'", src)
        self.assertIn("ON_ERROR_STOP=1", src)
        self.assertNotIn("VALUES ('${KEY_TABLES}'", src)


class TestDrGuardsAndConsolidationContract(unittest.TestCase):
    def test_dr_guard_rejects_fake_ok_with_missing_hypertables(self):
        mod = _load_guard("ops_disk.py")
        now = datetime.now(timezone.utc)

        class FakeCtx:
            def __init__(self, row):
                self.row = row

            def rows(self, sql):
                return [self.row]

        good = (now, 100, 100, 1.0, 13, 13, "ok", "ok")
        ok, *_ = mod._c_dr_restore_drill(FakeCtx(good))
        self.assertTrue(ok)
        # 伪造 status=ok 但只恢复 9 个 hypertable：新守卫必须拒收
        bad_ht = (now, 100, 100, 1.0, 13, 9, "ok", "manual ok")
        ok2, *rest = mod._c_dr_restore_drill(FakeCtx(bad_ht))
        self.assertFalse(ok2)

    def test_schedule_guard_enforces_dr_repo_target_and_schedule(self):
        def build_rows(dr_target):
            base = {
                "cron_ops_monitor": ("crontab", "scripts/ops/ops_monitor.py", "*/10 * * * *"),
                "cron_ops_monitor_daily": ("crontab", "scripts/ops/ops_monitor.py --daily", "0 8 * * *"),
                "cron_ops_cleanup": ("crontab", "scripts/ops/ops_cleanup.sh", "20 3 * * *"),
                "cron_weekly_pgdump": ("crontab", "scripts/ops/weekly_pgdump.sh", "30 4 * * 0"),
                "cron_backup_health_daily": ("crontab", "scripts/ops/weekly_pgdump.sh --report-only", "15 8 * * *"),
                "cron_manual_tunnel_url_sync": ("crontab", "scripts/ops/manual_tunnel_url_sync.sh", "* * * * *"),
                "cron_dr_restore_drill": ("crontab", dr_target, "10 5 * * 0"),
            }
            return [(k, v[0], v[1], v[2]) for k, v in base.items()]

        mod = _load_guard("ops_schedule.py")

        def run_case(dr_target):
            class FakeCtx:
                def rows(self, sql):
                    if "pg_constraint" in sql:
                        return []
                    if "ops.scheduled_task d JOIN latest" in sql:
                        return []
                    return build_rows(dr_target)

                def scalar(self, sql):
                    if "pg_get_constraintdef" in sql:
                        return "CHECK (status IN ('success','failed','skipped'))"
                    if "convalidated" in sql:
                        return "True"
                    return 0

            return mod._c_ops_schedule_source_aligned(FakeCtx())

        ok_new, _, _, detail_new = run_case("scripts/ops/dr_restore_drill.sh")
        self.assertTrue(ok_new, f"expected PASS for consolidated DR row, got {detail_new}")
        ok_old, _, _, detail_old = run_case("/home/ubuntu/qhyc_work/scripts/dr_restore_drill.sh")
        self.assertFalse(ok_old, "external DR target must fail guard after consolidation")

    def test_migration_143_matches_guard_target(self):
        m = (_REPO / "migrations" / "143_dr_restore_consolidation.sql").read_text(encoding="utf-8")
        self.assertIn("SET target = 'scripts/ops/dr_restore_drill.sh'", m)
        self.assertIn("schedule = '10 5 * * 0'", m)
        self.assertNotIn("ALTER", m.upper())

    def test_smoke_noisy_del_cleans_auto_minute_bar_baseline(self):
        # 根因回归：smoke 基座自动给每表插 ts=now() 行并先 commit，NOISY_DEL 随后才清理；
        # 若 minute_bar 不在 NOISY_DEL，周日/夜间运行 smoke 时基座行本身即 offhours 污染全部用例。
        from scripts.ops.guard_db_smoke_cases import NOISY_DEL
        self.assertIn("l0_raw.minute_bar", NOISY_DEL)


_MOCK_DOCKER_BASH = r'''
docker() {
    local all="$*"
    shift || true
    while [[ "${1:-}" == "-i" || "${1:-}" == "-t" ]]; do shift; done
    shift || true
    local sub="${1:-}"
    case "$sub" in
        df)
            local dpath="${@: -1}"
            if [[ "$dpath" == *postgresql* ]]; then
                echo "Filesystem 1B-blocks Used Available Use% Mounted on"
                echo "/dev/vdb 200000000000 10000000000 ${MOCK_FREE_PG:-120000000000} 10% /var/lib/postgresql/data"
            else
                echo "Filesystem 1B-blocks Used Available Use% Mounted on"
                echo "overlay 200000000000 10000000000 ${MOCK_FREE_TMP:-90000000000} 10% /"
            fi
            return 0
            ;;
        nice)
            if [[ "$all" == *pg_dump* ]]; then
                if [ "${MOCK_DUMP_RC:-0}" != "0" ]; then echo "mock_dump_error" >&2; return "${MOCK_DUMP_RC}"; fi
                return 0
            elif [[ "$all" == *pg_restore* ]]; then
                if [ "${MOCK_RESTORE_RC:-0}" != "0" ]; then
                    echo "ERROR: mock_restore_error_line from pg_restore" >&2
                    return "${MOCK_RESTORE_RC}"
                fi
                return 0
            fi
            return 0
            ;;
        stat)
            echo "8115830778"
            return 0
            ;;
        dropdb)
            echo "dropdb $all" >> "$MOCK_CALLS_LOG"
            return 0
            ;;
        rm)
            echo "rm $all" >> "$MOCK_CALLS_LOG"
            return 0
            ;;
        createdb)
            echo "createdb $all" >> "$MOCK_CALLS_LOG"
            return 0
            ;;
        psql)
            if [[ "$all" == *timescaledb_pre_restore* || "$all" == *timescaledb_post_restore* ]]; then
                echo "t"; return 0
            elif [[ "$all" == *"pg_database_size(current_database())"* ]]; then
                echo "20000000000"; return 0
            elif [[ "$all" == *hypertables* ]]; then
                if [[ "$all" == *"-d dr_drill_"* ]]; then echo "${MOCK_HT_DST:-13}"; else echo "${MOCK_HT_SRC:-13}"; fi
                return 0
            elif [[ "$all" == *"count(*) FROM"* ]]; then
                if [[ "$all" == *"-d dr_drill_"* ]]; then echo "${MOCK_DST_COUNT:-1000000}"; else echo "${MOCK_SRC_COUNT:-1000000}"; fi
                return 0
            else
                printf '%s\n' "$all" >> "$MOCK_INSERT_VARS"
                local a has_c=0
                for a in "$@"; do [ "$a" = "-c" ] && has_c=1; done
                if [ "$has_c" -eq 0 ]; then
                    cat >> "$MOCK_INSERT_SQL"
                    printf '\n' >> "$MOCK_INSERT_SQL"
                fi
                return "${MOCK_INSERT_RC:-0}"
            fi
            ;;
    esac
    return 0
}
'''


class TestDrFullMainMocked(unittest.TestCase):
    def _run_mock_main(self, env_overrides=None):
        import os
        with tempfile.TemporaryDirectory(prefix="dr_mock_test_") as td:
            env = dict(os.environ)
            env["MOCK_CALLS_LOG"] = os.path.join(td, "calls.log")
            env["MOCK_INSERT_VARS"] = os.path.join(td, "insert_vars.log")
            env["MOCK_INSERT_SQL"] = os.path.join(td, "insert_sql.log")
            if env_overrides:
                env.update(env_overrides)
            cmd = f"source '{_SCRIPT}'\n{_MOCK_DOCKER_BASH}\nmain\nrc=$?\necho MAIN_RC=$rc\n"
            bash = shutil.which("bash") or "/bin/bash"
            p = subprocess.run([bash, "-c", cmd], capture_output=True, text=True, env=env, timeout=30)

            def _rd(path):
                return Path(path).read_text(encoding="utf-8") if Path(path).exists() else ""

            mrc = None
            for line in p.stdout.splitlines():
                if line.startswith("MAIN_RC="):
                    mrc = int(line.split("=", 1)[1].strip())
            return {
                "rc": p.returncode,
                "main_rc": mrc,
                "stdout": p.stdout,
                "stderr": p.stderr,
                "calls": _rd(env["MOCK_CALLS_LOG"]),
                "vars": _rd(env["MOCK_INSERT_VARS"]),
                "sql": _rd(env["MOCK_INSERT_SQL"]),
            }

    def test_full_main_happy_path_cleans_up_and_inserts_via_stdin(self):
        r = self._run_mock_main()
        self.assertEqual(r["main_rc"], 0, f"stdout={r['stdout']} stderr={r['stderr']}")
        self.assertNotIn("unbound variable", r["stderr"])
        self.assertIn("dropdb", r["calls"])
        self.assertIn("rm -f", r["calls"])
        # INSERT 必须走 stdin 文本（含 :'det' 占位），变量经 -v 传入且 st=ok
        self.assertIn(":'det'", r["sql"])
        self.assertIn("st=ok", r["vars"])
        self.assertIn(":'tgt'", r["sql"])
        # psql stdin 模式按分号切分语句，缺少结尾 ; 会把下一条语句拼进 INSERT
        self.assertTrue(r["sql"].rstrip().endswith(";"), f"stdin SQL must end with ;: {r['sql']!r}")

    def test_full_main_restore_failure_writes_fail_with_stderr_and_cleans(self):
        r = self._run_mock_main({"MOCK_RESTORE_RC": "1"})
        self.assertEqual(r["main_rc"], 2, f"stdout={r['stdout']} stderr={r['stderr']}")
        self.assertNotIn("unbound variable", r["stderr"])
        self.assertIn("dropdb", r["calls"])
        self.assertIn("st=fail", r["vars"])
        self.assertIn("mock_restore_error_line", r["vars"])
        self.assertIn(":'det'", r["sql"])
        # pg_restore 失败后仍走完 post_restore/逐表核对，由 compute_status 判 fail 并经 -v st 绑定写入
        self.assertIn(":'st'", r["sql"])

    def test_full_main_pg_space_shortage_aborts_and_cleans(self):
        r = self._run_mock_main({"MOCK_FREE_PG": "1000000"})
        self.assertEqual(r["main_rc"], 2, f"stdout={r['stdout']} stderr={r['stderr']}")
        self.assertNotIn("unbound variable", r["stderr"])
        self.assertIn("dropdb", r["calls"])
        self.assertIn("PG数据盘", r["vars"])
        self.assertIn("'fail'", r["sql"])
        self.assertTrue(r["sql"].rstrip().endswith(";"), f"stdin fail SQL must end with ;: {r['sql']!r}")
        # 空间不足不得进入 pg_dump
        self.assertNotIn("dump 完成", r["stdout"])


if __name__ == "__main__":
    unittest.main()

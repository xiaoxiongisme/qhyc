# -*- coding: utf-8 -*-
"""DB-1 第3步候选甲回收脚本（reclaim_compressed_shells）单元测试。

仅用标准库 unittest + sys.modules stub，可在无 pytest/sqlalchemy 的本地直接运行：
    python -m unittest tests.test_db1_shell_reclaim -v
"""
from __future__ import annotations

import ast
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 无 sqlalchemy 环境下 stub text() 为恒等函数（FakeConn 直接检查 SQL 字符串）
if "sqlalchemy" not in sys.modules:
    try:
        import sqlalchemy  # noqa: F401
    except ImportError:
        _sa = types.ModuleType("sqlalchemy")
        class _FakeTextClause:
            def __init__(self, s): self._s = s
            def __str__(self): return self._s
        _sa.text = lambda s: _FakeTextClause(s)
        sys.modules["sqlalchemy"] = _sa

from scripts.ops import reclaim_compressed_shells as m  # noqa: E402


class FakeExc(Exception):
    def __init__(self, msg, sqlstate=None):
        super().__init__(msg)
        self.sqlstate = sqlstate


class FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def scalar(self):
        r = self.fetchone()
        if r is None:
            return None
        return r[0] if isinstance(r, (tuple, list)) else next(iter(r.values()))


class FakeConn:
    """脚本化响应的假 AUTOCOMMIT 连接；记录全部执行 SQL 以便顺序断言。"""

    def __init__(self, *, only_rows_seq=(0, 0), parent_rows_seq=(100, 100), is_comp=True,
                 is_comp_after=True, compress_exc=None, vacuum_exc=None, idle_tx_n=0,
                 lock_setting="3s", stmt_setting="5min", plan="Seq Scan on _hyper_1_chunk"):
        self.calls: list[tuple[str, dict]] = []
        self.raw_calls: list[str] = []
        self.only_rows_seq = list(only_rows_seq)
        self.parent_rows_seq = list(parent_rows_seq)
        self.is_comp = is_comp
        self.is_comp_after = is_comp_after
        self.compress_exc = compress_exc
        self.vacuum_exc = vacuum_exc
        self.idle_tx_n = idle_tx_n
        self.lock_setting = lock_setting
        self.stmt_setting = stmt_setting
        self.plan = plan
        self._vacuum_done = False
        self._compress_seen = False

    def exec_driver_sql(self, sql):
        self.raw_calls.append(sql)
        return FakeResult([])

    def close(self):
        pass

    def execute(self, sql, params=None):
        params = params or {}
        sql = str(sql)
        self.calls.append((sql, params))
        s = " ".join(sql.split())
        if "current_setting('lock_timeout')" in s:
            return FakeResult([(self.lock_setting, self.stmt_setting)])
        if s == "SELECT 1":
            return FakeResult([(1,)])
        if s.startswith("SELECT count(*) FROM pg_stat_activity"):
            return FakeResult([(self.idle_tx_n,)])
        if "SELECT is_compressed FROM timescaledb_information.chunks" in s:
            return FakeResult([(self.is_comp_after if self._compress_seen else self.is_comp,)])
        if s.startswith("EXPLAIN (COSTS OFF) SELECT count(*) FROM ONLY"):
            return FakeResult([(self.plan,), ("Index",)])
        if "SELECT compress_chunk(" in s:
            self._compress_seen = True
            if self.compress_exc is not None:
                raise self.compress_exc
            return FakeResult([(None,)])
        if s.startswith("SELECT count(*) FROM ONLY"):
            val = self.only_rows_seq.pop(0) if self.only_rows_seq else 0
            return FakeResult([(val,)])
        if s.startswith("VACUUM (FULL, ANALYZE)"):
            if self.vacuum_exc is not None:
                raise self.vacuum_exc
            self._vacuum_done = True
            return FakeResult([])
        if s.startswith("SELECT count(*) FROM"):
            val = self.parent_rows_seq.pop(0) if self.parent_rows_seq else 100
            return FakeResult([(val,)])
        if s.startswith("SELECT pg_relation_size("):
            return FakeResult([(0 if self._vacuum_done else 4096,)])
        if s.startswith("SELECT pg_indexes_size("):
            return FakeResult([(24576 if self._vacuum_done else 35741952,)])
        raise AssertionError(f"FakeConn 未预期的 SQL: {sql}")


def _cand(**kw):
    base = dict(hypertable_schema="l0_raw", hypertable_name="minute_bar",
                chunk_schema="_timescaledb_internal", chunk_name="_hyper_73_7866_chunk",
                range_start="2026-08-05T08:00:00+08", range_end="2026-09-04T08:00:00+08",
                time_col="ts", time_is_date=False, heap_bytes=985964544, idx_bytes=352419840, n_indexes=3)
    base.update(kw)
    return base


class ReclaimShellUnitTests(unittest.TestCase):
    def test_ident_validation_and_quoting(self):
        self.assertEqual(m.validate_ident("_hyper_73_7866_chunk"), "_hyper_73_7866_chunk")
        for bad in ('a"; DROP TABLE x;--', "a-b", "", "1abc", "a.b"):
            with self.assertRaises(ValueError):
                m.validate_ident(bad)
        self.assertEqual(m.qtable("_timescaledb_internal", "_hyper_1_chunk"),
                         '"_timescaledb_internal"."_hyper_1_chunk"')

    def test_parse_pg_timeout_ms(self):
        self.assertEqual(m.parse_pg_timeout_ms("3s"), 3000)
        self.assertEqual(m.parse_pg_timeout_ms("3000ms"), 3000)
        self.assertEqual(m.parse_pg_timeout_ms("5min"), 300000)
        self.assertEqual(m.parse_pg_timeout_ms("0"), 0)
        with self.assertRaises(ValueError):
            m.parse_pg_timeout_ms("abc")

    def test_sql_contract_only_and_no_recompress_false(self):
        ex = m.sql_explain_raw_only("_timescaledb_internal", "_hyper_1_chunk")
        cnt = m.sql_raw_only_count("_timescaledb_internal", "_hyper_1_chunk")
        self.assertIn("FROM ONLY", ex)
        self.assertIn("FROM ONLY", cnt)
        # AST 提取真实执行的 SQL 字面量（不被 docstring 里的排坑说明干扰）
        tree = ast.parse(Path(m.__file__).read_text(encoding="utf-8"))
        executed_sqls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "run_sql":
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    executed_sqls.append(node.args[1].value)
                elif len(node.args) >= 2 and isinstance(node.args[1], ast.JoinedStr):
                    parts = [v.value for v in node.args[1].values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
                    executed_sqls.append("".join(parts))
        joined = "\n".join(executed_sqls)
        self.assertNotIn("if_not_compressed => false", joined)
        self.assertNotIn("recompress => true", joined)
        self.assertTrue(any(s.startswith("VACUUM (FULL, ANALYZE)") and " ONLY " not in s for s in executed_sqls))
        raw_src = Path(m.__file__).read_text(encoding="utf-8")
        self.assertNotIn("SET LOCAL lock_timeout", raw_src)
        self.assertIn("SET SESSION lock_timeout", raw_src)

    def test_happy_path_order_and_reclaim_bytes(self):
        conn = FakeConn()
        rec = m.process_chunk(conn, _cand())
        self.assertEqual(rec["outcome"], "OK_RECLAIMED")
        self.assertTrue(rec["parent_rows_unchanged"])
        self.assertTrue(rec["is_compressed_after"])
        expected_reclaim = (985964544 + 352419840) - (0 + 24576)
        self.assertEqual(rec["reclaimed_bytes"], expected_reclaim)
        sqls = [s for s, _ in conn.calls]
        i_comp = next(i for i, s in enumerate(sqls) if "compress_chunk(" in s)
        i_vac = next(i for i, s in enumerate(sqls) if s.startswith("VACUUM"))
        i_only0 = next(i for i, s in enumerate(sqls) if s.startswith("SELECT count(*) FROM ONLY"))
        self.assertLess(i_comp, i_only0)
        self.assertLess(i_only0, i_vac)
        # VACUUM 之后必须再核验 is_compressed 与父表切片行数
        tail = sqls[i_vac:]
        self.assertTrue(any("is_compressed" in s for s in tail))

    def test_date_column_uses_pure_date_bounds_not_timestamptz(self):
        # 回归 CL-20261226-103 假阳性：date 列必须用 date 边界与 YYYY-MM-DD 参数
        sql_d = m.sql_parent_slice_count("l0_raw", "daily_bar", "trade_date", True)
        self.assertIn("CAST(:r0 AS date)", sql_d)
        self.assertIn("CAST(:r1 AS date)", sql_d)
        self.assertNotIn("timestamptz", sql_d)
        sql_ts = m.sql_parent_slice_count("l0_raw", "minute_bar", "ts", False)
        self.assertIn("CAST(:r0 AS timestamptz)", sql_ts)

        conn = FakeConn(parent_rows_seq=(59380, 59380))
        c = _cand(
            hypertable_schema="l0_raw", hypertable_name="daily_bar",
            chunk_name="_hyper_1_51_chunk", time_col="trade_date", time_is_date=True,
            range_start="2025-06-11 08:00:00+08:00", range_end="2025-09-09 08:00:00+08:00")
        rec = m.process_chunk(conn, c)
        self.assertEqual(rec["outcome"], "OK_RECLAIMED")
        slice_calls = [(sql, prm) for sql, prm in conn.calls if "FROM \"l0_raw\".\"daily_bar\"" in sql]
        assert len(slice_calls) == 2, slice_calls
        for sql, prm in slice_calls:
            self.assertIn("CAST(:r0 AS date)", sql)
            self.assertEqual(prm["r0"], "2025-06-11")
            self.assertEqual(prm["r1"], "2025-09-09")

    def test_plan_with_decompresschunk_fails_closed(self):
        conn = FakeConn(plan="Custom Scan (DecompressChunk) -> Seq Scan")
        with self.assertRaises(m.DataIntegrityError):
            m.process_chunk(conn, _cand())
        self.assertFalse(any("compress_chunk(" in s for s, _ in conn.calls))

    def test_not_compressed_skips_without_write(self):
        conn = FakeConn(is_comp=False)
        rec = m.process_chunk(conn, _cand())
        self.assertEqual(rec["outcome"], "SKIPPED_NOT_COMPRESSED")
        self.assertFalse(any("compress_chunk(" in s for s, _ in conn.calls))

    def test_residual_heap_skips_vacuum(self):
        conn = FakeConn(only_rows_seq=(12, 0))
        rec = m.process_chunk(conn, _cand())
        self.assertEqual(rec["outcome"], "SKIPPED_RESIDUAL_HEAP")
        self.assertFalse(any(s.startswith("VACUUM") for s, _ in conn.calls))

    def test_compress_lock_timeout_skips_and_healthchecks(self):
        conn = FakeConn(compress_exc=FakeExc("canceling statement due to lock timeout", "55P03"))
        rec = m.process_chunk(conn, _cand())
        self.assertEqual(rec["outcome"], "SKIPPED_COMPRESS_TIMEOUT")
        self.assertFalse(any(s.startswith("VACUUM") for s, _ in conn.calls))
        self.assertTrue(any(s == "SELECT 1" for s, _ in conn.calls))

    def test_vacuum_timeout_partial_safe(self):
        conn = FakeConn(vacuum_exc=FakeExc("canceling statement due to statement timeout", "57014"))
        rec = m.process_chunk(conn, _cand())
        self.assertEqual(rec["outcome"], "PARTIAL_COMPRESS_OK_VACUUM_TIMEOUT")

    def test_non_timeout_error_propagates(self):
        conn = FakeConn(compress_exc=RuntimeError("permission denied"))
        with self.assertRaises(RuntimeError):
            m.process_chunk(conn, _cand())

    def test_parent_rows_mismatch_hard_aborts(self):
        conn = FakeConn(parent_rows_seq=(100, 99))
        with self.assertRaises(m.DataIntegrityError):
            m.process_chunk(conn, _cand())

    def test_decompressed_after_hard_aborts(self):
        conn = FakeConn(is_comp=True, is_comp_after=False)
        with self.assertRaises(m.DataIntegrityError):
            m.process_chunk(conn, _cand())

    def test_open_autocommit_verifies_settings_not_set_local(self):
        fake_conn = FakeConn(lock_setting="0")  # 模拟 SET 未生效

        class _Eng:
            def connect(self):
                return self

            def execution_options(self, **kw):
                assert kw.get("isolation_level") == "AUTOCOMMIT"
                return fake_conn

        fake_app_db = types.ModuleType("app.core.db")
        fake_app_db.get_engine = lambda: _Eng()
        with mock.patch.dict(sys.modules, {"app.core.db": fake_app_db}):
            with self.assertRaises(m.ReclaimError):
                m.open_autocommit_conn(lock_timeout="3s", statement_timeout="300s")
        # 正常值可通过，且确实发出 SET SESSION
        ok_conn = FakeConn(lock_setting="3s", stmt_setting="5min")
        fake_app_db.get_engine = lambda: type("E", (), {
            "connect": lambda self: self,
            "execution_options": lambda self, **kw: ok_conn,
        })()
        with mock.patch.dict(sys.modules, {"app.core.db": fake_app_db}):
            c = m.open_autocommit_conn(lock_timeout="3s", statement_timeout="300s", readonly=True)
        self.assertIs(c, ok_conn)
        self.assertIn("SET SESSION lock_timeout = '3s'", ok_conn.raw_calls)
        self.assertIn("SET SESSION default_transaction_read_only = on", ok_conn.raw_calls)

    def test_select_candidates_guard_and_bad_name_rejected(self):
        conn = FakeConn()
        # 覆盖 FakeConn.execute 返回候选
        with mock.patch.object(m, "run_sql", return_value=FakeResult([])) as rsql:
            m.select_candidates(conn, limit=10, min_age_hours=24, slack_bytes=32768,
                                ht="l0_raw.minute_bar", chunk_names=None, order="bytes_asc")
            sql, params = rsql.call_args[0][1], rsql.call_args[0][2]
        self.assertIn("ch.is_compressed", sql)
        self.assertIn("range_end < now() - make_interval", sql)
        self.assertIn("idx_bytes > n_indexes * 8192", sql)
        self.assertEqual(params["limit"] if "limit" in params else params["lim"], 10)
        with self.assertRaises(ValueError):
            m.select_candidates(conn, limit=1, min_age_hours=24, slack_bytes=0,
                                ht=None, chunk_names=['x; DROP TABLE y'], order="bytes_asc")

    def test_main_dry_run_creates_no_cl_and_readonly(self):
        c = FakeConn()
        with mock.patch.object(m, "open_autocommit_conn", return_value=c) as oc, \
             mock.patch.object(m, "select_candidates", return_value=[_cand()]), \
             mock.patch.object(m, "create_batch_cl") as cc:
            rc = m.main(["--limit", "10"])
        self.assertEqual(rc, 0)
        self.assertTrue(oc.call_args.kwargs.get("readonly"))
        cc.assert_not_called()
        self.assertFalse(any("compress_chunk(" in s for s, _ in c.calls))

    def test_main_apply_success_verifies_and_gate_aborts_keep_open(self):
        c = FakeConn()
        with mock.patch.object(m, "open_autocommit_conn", return_value=c), \
             mock.patch.object(m, "select_candidates", return_value=[_cand()]), \
             mock.patch.object(m, "create_batch_cl", return_value="CL-20261226-77"), \
             mock.patch.object(m, "finish_batch_cl") as fin:
            rc = m.main(["--apply", "--commit-sha", "a" * 40, "--inter-chunk-sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertEqual(fin.call_args.kwargs["verified"], True)

        # 父表行数漂移 → 硬中止 exit=2 且 CL 绝不 verified
        c_bad = FakeConn(parent_rows_seq=(10, 9))
        with mock.patch.object(m, "open_autocommit_conn", return_value=c_bad), \
             mock.patch.object(m, "select_candidates", return_value=[_cand()]), \
             mock.patch.object(m, "create_batch_cl", return_value="CL-20261226-78"), \
             mock.patch.object(m, "finish_batch_cl") as fin2:
            rc2 = m.main(["--apply", "--commit-sha", "a" * 40, "--inter-chunk-sleep", "0"])
        self.assertEqual(rc2, 2)
        self.assertFalse(fin2.call_args.kwargs["verified"])

        # 批次前 idle in transaction 闸门 → 不建 CL，直接 exit=3
        with mock.patch.object(m, "open_autocommit_conn", return_value=FakeConn(idle_tx_n=2)), \
             mock.patch.object(m, "create_batch_cl") as cc3:
            rc3 = m.main(["--apply", "--commit-sha", "a" * 40])
        self.assertEqual(rc3, 3)
        cc3.assert_not_called()


if __name__ == "__main__":
    unittest.main()

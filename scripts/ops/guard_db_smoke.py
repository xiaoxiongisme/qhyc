#!/usr/bin/env python3
"""G-3 真库冒烟（--db-smoke）：临时 TimescaleDB 容器 + 最小非空 fixture 三态证伪测试。

目标（方案 G-3）：
1. 在一次性 ``timescale/timescaledb:2.17.1-pg16`` 临时容器里验证 block ``INVARIANT`` 的
   SQL 方言/列名可执行性（170 个 ``guard_kind='INVARIANT'`` 的 block 守卫，非空与全空
   两套 fixture 下均要求 0 SQL 异常）；
2. Top 60 个 block ``INVARIANT`` 数据级用例全部跑「干净 fixture 必 PASS → 叠加脏数据
   必 FAIL → 清空目标分母按声明断言 fail-closed 或全称否定语义」三态，60/60 才放行；
3. 全程只读生产库（仅 ``pg_dump --schema-only`` 与查 hypertable 元数据），绝不写生产表、
   绝不调用 ``pg_stat_reset``、绝不 ``DROP INDEX``。临时容器退出即销毁（trap/finally 兜底）。

用法：
- 宿主直接执行（推荐，stdlib 编排，宿主无需 sqlalchemy）::

    python3 scripts/ops/guard_db_smoke.py --json-out /tmp/db_smoke.json

- 或通过 ``guard_invariants.py --db-smoke [--db-smoke-json PATH]`` 调用。
- 返回码：全部通过返回 0，任一断言不达标返回 1，环境/容器不可用返回 2。

已知历史债务说明（如实记录，不在 G-3 扩范围修历史迁移）：
仓库 ``migrations/*.sql`` 缺少 ``factor_registry``、``dim_variety`` 等早期 ORM ``create_all``
基础表的基线 DDL，空库顺序执行迁移会产生 50+ 报错。因此本工具采用生产精简
``pg_dump --schema-only --no-owner --no-privileges --no-tablespaces``（排除全部
``_timescaledb%`` 内部 schema 表）作为 DDL 基线，再按生产 ``timescaledb_information``
逐表重建 hypertable，保证被测 SQL 面对的是与生产真实同构的表/约束/索引/列定义。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from scripts.ops.guard_db_smoke_cases import (  # noqa: E402
    BASE_SQL,
    NOISY_DEL,
    SMOKE_CASES_RAW,
    TABLE_OV,
    WL_CODES,
)

SMOKE_IMAGE = "timescale/timescaledb:2.17.1-pg16"
MIN_TOP_CASES = 60
MIN_SQL_SMOKE_TARGETS = 170
MIN_FIXTURE_INSERTED_TABLES = 120
# 核心基座表非空行数下限（确保分母非空、不是「空集假绿」）
CORE_MIN_ROWS = {
    "l3_ref.tradable_variety": 38,
    "public.futures_rule": 40,
    "public.daily_bar": 5,
}


@dataclass(frozen=True)
class SmokeCase:
    key: str
    clean: list
    dirty: list
    empty: list
    expect_empty_false: bool
    note: str = ""
    wl: object = None
    dirty_wl: object = None
    empty_wl: object = None

    @classmethod
    def from_dict(cls, d: dict) -> "SmokeCase":
        return cls(
            key=d["key"],
            clean=list(d.get("clean") or []),
            dirty=list(d.get("dirty") or []),
            empty=list(d.get("empty") or []),
            expect_empty_false=bool(d.get("expect_empty_false", False)),
            note=d.get("note", ""),
            wl=d.get("wl"),
            dirty_wl=d.get("dirty_wl"),
            empty_wl=d.get("empty_wl"),
        )


SMOKE_CASES = [SmokeCase.from_dict(d) for d in SMOKE_CASES_RAW]


def validate_case_registry(cases: list, allowed_keys: set) -> list[str]:
    """纯逻辑校验：用例 key 必须唯一且属于 block INVARIANT（guard_kind=INVARIANT），数量 >=60。"""
    errs: list[str] = []
    if len(cases) < MIN_TOP_CASES:
        errs.append(f"用例数 {len(cases)} < 最低要求 {MIN_TOP_CASES}")
    seen: set[str] = set()
    for c in cases:
        if isinstance(c, dict):
            key = c["key"]
        else:
            key = c.key
        if key in seen:
            errs.append(f"重复用例 key：{key}")
        seen.add(key)
        if key not in allowed_keys:
            errs.append(f"{key} 不是 block 级 guard_kind=INVARIANT 守卫")
    return errs


def evaluate_top_case(case, clean_ok, dirty_ok, empty_ok) -> dict:
    """纯逻辑三态判定（True/False/None 三值：None 代表 SQL 异常，绝不算通过）。"""
    exp_ef = case.expect_empty_false if isinstance(case, SmokeCase) else bool(case["expect_empty_false"])
    p_clean = clean_ok is True
    p_dirty = dirty_ok is False
    p_empty = (empty_ok is False) if exp_ef else (empty_ok is True)
    return {
        "pass_clean": p_clean,
        "pass_dirty": p_dirty,
        "pass_empty": p_empty,
        "all_pass": p_clean and p_dirty and p_empty,
    }


def summarize_report(
    *,
    fixture_tables_nonempty: dict,
    fixture_insert_ok: int,
    setup_errors: list,
    sql_smoke_base: dict,
    sql_smoke_empty: dict,
    case_results: list,
    hypertables: int,
    expected_hypertables: int,
    expected_sql_targets: int,
) -> dict:
    """纯逻辑汇总：任何一层不达标 ``ok`` 即 False（禁止抽样放行或移动球门）。"""
    reasons: list[str] = []
    bad_core = {
        t: fixture_tables_nonempty.get(t)
        for t, mn in CORE_MIN_ROWS.items()
        if not isinstance(fixture_tables_nonempty.get(t), int) or fixture_tables_nonempty.get(t, 0) < mn
    }
    fixture_ok = (
        not bad_core
        and not setup_errors
        and fixture_insert_ok >= MIN_FIXTURE_INSERTED_TABLES
    )
    if bad_core:
        reasons.append(f"核心基座表非空行数不达标：{bad_core}")
    if setup_errors:
        reasons.append(f"基座 fixture SQL 存在失败语句 {len(setup_errors)} 条：{setup_errors[:3]}")
    if fixture_insert_ok < MIN_FIXTURE_INSERTED_TABLES:
        reasons.append(f"自动非空 fixture 成功建表数 {fixture_insert_ok} < {MIN_FIXTURE_INSERTED_TABLES}")

    def _sql_layer_ok(d: dict) -> bool:
        return (
            d.get("total") == expected_sql_targets
            and int(d.get("total") or 0) >= MIN_SQL_SMOKE_TARGETS
            and d.get("ok") == d.get("total")
            and d.get("exc") == 0
        )

    sql_base_ok = _sql_layer_ok(sql_smoke_base)
    sql_empty_ok = _sql_layer_ok(sql_smoke_empty)
    if not sql_base_ok:
        reasons.append(
            f"非空 fixture SQL 冒烟未全过：{sql_smoke_base.get('ok')}/{sql_smoke_base.get('total')}，"
            f"异常 {sql_smoke_base.get('exc')}"
        )
    if not sql_empty_ok:
        reasons.append(
            f"全空 fixture SQL 冒烟未全过：{sql_smoke_empty.get('ok')}/{sql_smoke_empty.get('total')}，"
            f"异常 {sql_smoke_empty.get('exc')}"
        )

    top_total = len(case_results)
    top_passed = sum(1 for r in case_results if r.get("all_pass"))
    top_failed_keys = [r.get("key") for r in case_results if not r.get("all_pass")]
    top_ok = top_total >= MIN_TOP_CASES and top_passed == top_total
    if not top_ok:
        reasons.append(f"Top 数据级用例未全过：{top_passed}/{top_total}，失败={top_failed_keys[:10]}")

    ht_ok = expected_hypertables > 0 and hypertables == expected_hypertables
    if not ht_ok:
        reasons.append(f"hypertable 引导不一致：smoke={hypertables}，expected={expected_hypertables}")

    return {
        "ok": bool(fixture_ok and sql_base_ok and sql_empty_ok and top_ok and ht_ok),
        "fixture_ok": fixture_ok,
        "sql_base_ok": sql_base_ok,
        "sql_empty_ok": sql_empty_ok,
        "top_ok": top_ok,
        "hypertables_ok": ht_ok,
        "top_passed": top_passed,
        "top_total": top_total,
        "top_failed_keys": top_failed_keys,
        "sql_targets": expected_sql_targets,
        "hypertables": hypertables,
        "expected_hypertables": expected_hypertables,
        "fixture_insert_ok": fixture_insert_ok,
        "reasons": reasons,
    }


# =========================================================================
# 以下 driver 部分仅在临时 runner 容器内执行（延迟 import sqlalchemy 与应用代码）
# =========================================================================

def _run_driver(cname: str, out_path: str, expected_hypertables: int) -> int:
    import sqlalchemy as sa
    from sqlalchemy import text

    from scripts.ops.guard_invariants import INVARIANTS, Ctx
    from scripts.ops.guard_meta import GUARD_META
    from app.core.db import rebind_engine, session_scope

    t0 = time.time()
    smoke_url = f"postgresql+psycopg://postgres:smoke_pw@{cname}:5432/smoke"
    eng = sa.create_engine(
        smoke_url,
        future=True,
        connect_args={"options": "-c TimeZone=Asia/Shanghai"},
    )
    # 官方原子重绑定：确保守卫内部任何全局 session_scope()/get_engine() 也指向临时 smoke 库，
    # 绝不连生产库；并用 current_database() 硬断言验证。
    rebind_engine(smoke_url)
    with session_scope() as gs:
        global_db = str(gs.execute(text("SELECT current_database()")).scalar())
    if global_db != "smoke":
        raise RuntimeError(f"全局 session 引擎未指向 smoke 库（实际 {global_db}），中止冒烟防误触生产")
    fn_map = {k: fn for k, _, _, fn in INVARIANTS}
    block_inv_keys = [
        k for k, _, s, _ in INVARIANTS
        if s == "block" and GUARD_META[k].guard_kind == "INVARIANT"
    ]
    registry_errs = validate_case_registry(SMOKE_CASES, set(block_inv_keys))

    conn = eng.connect()
    with eng.connect() as c:
        tables = c.execute(text("""
            SELECT table_schema, table_name FROM information_schema.tables
            WHERE table_type='BASE TABLE' AND table_schema NOT IN ('pg_catalog','information_schema')
              AND table_schema NOT LIKE '_timescaledb%' AND table_name <> 'schema_migrations'
            ORDER BY 1, 2
        """)).fetchall()
        allow_rows = c.execute(text("""
            SELECT n.nspname, t.relname, a.attname, pg_get_constraintdef(con.oid)
            FROM pg_constraint con
            JOIN pg_class t ON t.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(con.conkey)
            WHERE con.contype = 'c' AND array_length(con.conkey, 1) = 1
        """)).fetchall()

    allowed: dict = {}
    for sch, tbl, col, cdef in allow_rows:
        m = re.search(r"ARRAY\[(.*?)\]", cdef)
        vals = re.findall(r"'([^']*)'::", m.group(1)) if m else []
        if not vals:
            m2 = re.search(r"=\s*'([^']*)'", cdef)
            vals = [m2.group(1)] if m2 else []
        if vals:
            allowed[(sch, tbl, col)] = vals

    def build_insert(c, sch, tbl):
        base_ov = TABLE_OV.get(f"{sch}.{tbl}", {})
        cs = c.execute(text("""
            SELECT column_name, data_type, udt_name, is_generated, is_nullable
            FROM information_schema.columns
            WHERE table_schema=:s AND table_name=:t ORDER BY ordinal_position
        """), {"s": sch, "t": tbl}).fetchall()
        names, vals = [], []
        for colname, dtype, udt, is_gen, is_null in cs:
            if is_gen == "ALWAYS":
                continue
            cn = colname.lower()
            if colname in base_ov:
                v = base_ov[colname]
            elif (sch, tbl, colname) in allowed:
                cand = allowed[(sch, tbl, colname)][0]
                v = "'" + cand.replace("'", "''") + "'"
            elif dtype == "ARRAY":
                v = "'{}'"
            elif udt == "bool":
                v = "true"
            elif udt in ("int2", "int4", "int8"):
                v = "1"
            elif udt in ("float4", "float8", "numeric"):
                v = "100.0" if cn in ("price", "open", "high", "low", "close", "settle") else "1"
            elif udt == "time":
                v = "'09:00:00'"
            elif udt == "date":
                v = "CURRENT_DATE"
            elif "timestamp" in dtype.lower():
                v = "now()"
            elif udt == "jsonb":
                v = "'{}'::jsonb"
            elif udt == "json":
                v = "'{}'::json"
            elif udt == "uuid":
                v = "'00000000-0000-0000-0000-000000009999'"
            else:
                if cn == "symbol":
                    v = "'RB888'"
                elif cn in ("variety", "variety_code", "product"):
                    v = "'RB'"
                elif cn == "executor":
                    v = "'crontab'"
                elif cn == "schedule":
                    v = "'0 * * * *'"
                elif cn == "status":
                    v = "'success'"
                elif cn == "key":
                    v = "'l1_bar_synth'"
                elif is_null == "NO":
                    v = "'x'"
                else:
                    v = "NULL"
            names.append(f'"{colname}"')
            vals.append(v)
        return (f'INSERT INTO "{sch}"."{tbl}" ({", ".join(names)}) '
                f'VALUES ({", ".join(vals)}) ON CONFLICT DO NOTHING')

    conn.exec_driver_sql("SET session_replication_role = replica")
    ins_ok = 0
    for sch, tbl in tables:
        sp = conn.begin_nested()
        try:
            conn.exec_driver_sql(build_insert(conn, sch, tbl))
            sp.commit()
            ins_ok += 1
        except Exception:
            sp.rollback()
    conn.exec_driver_sql("SET session_replication_role = DEFAULT")
    conn.commit()

    setup_errors: list = []

    def exec_sql_strict(cn, sqls):
        for st in sqls:
            sp = cn.begin_nested()
            try:
                cn.execute(text(st))
                sp.commit()
            except Exception as e:
                sp.rollback()
                raise RuntimeError(f"SQL_FAIL [{st[:70]}] -> {str(e).splitlines()[0][:120]}") from e

    def exec_sql_tolerant(cn, sqls, collect_errors: bool):
        for st in sqls:
            sp = cn.begin_nested()
            try:
                cn.execute(text(st))
                sp.commit()
            except Exception as e:
                sp.rollback()
                if collect_errors:
                    setup_errors.append(f"{st[:60]} -> {str(e).splitlines()[0][:100]}")

    exec_sql_tolerant(conn, [f"DELETE FROM {t}" for t in NOISY_DEL], collect_errors=False)
    conn.commit()
    exec_sql_tolerant(conn, BASE_SQL, collect_errors=True)
    conn.commit()

    # CL-20270101-03：宿主阶段已拷贝生产法定节假日表；BASE_SQL 按工作日派生
    # futures_rule 时该表尚为空，跨年若恰逢法定节假日（2027-01-01 元旦）会派生为交易日。
    # 必须在 driver 内（BASE_SQL 之后、守卫执行之前）以权威节假日表为准清除冲突行。
    for _sql in (
        "DELETE FROM public.futures_rule WHERE trade_date IN "
        "(SELECT holiday_date FROM l3_ref.calendar_holiday)",
        "DELETE FROM l3_ref.trade_date_calendar WHERE trade_date IN "
        "(SELECT holiday_date FROM l3_ref.calendar_holiday)",
        "DELETE FROM l3_ref.trade_date_calendar WHERE source = 'x'",
        "DELETE FROM l3_ref.calendar_holiday WHERE holiday_date = CURRENT_DATE AND source = 'x'",
    ):
        conn.exec_driver_sql(_sql)
    conn.commit()

    fixture_tables_nonempty = {}
    for t, _mn in CORE_MIN_ROWS.items():
        fixture_tables_nonempty[t] = int(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar() or 0)

    def run_guard(key, c, wl=None):
        w = list(wl) if wl is not None else list(WL_CODES)
        ctx = Ctx(session=c)
        ctx.whitelist = set(w)
        ctx.cfg_products = set(w)
        sp = c.begin_nested()
        try:
            r = fn_map[key](ctx)
            return bool(r[0]), str(r[2])[:100], str(r[3])[:120]
        except Exception as e:
            return None, f"EXC {type(e).__name__}: {str(e)[:100]}", ""
        finally:
            try:
                if sp.is_active:
                    sp.rollback()
            except Exception:
                pass

    # 1) 全部 block INVARIANT（非空基座 fixture）SQL 方言/列名可执行性检查：每守卫独立新连接
    sql_base_errors = []
    sql_base_ok_n = 0
    for k in block_inv_keys:
        c2 = eng.connect()
        try:
            sp = c2.begin_nested()
            try:
                fn_map[k](Ctx(session=c2))
                sql_base_ok_n += 1
            except Exception as e:
                sql_base_errors.append([k, type(e).__name__, str(e).splitlines()[0][:160]])
            finally:
                try:
                    if sp.is_active:
                        sp.rollback()
                except Exception:
                    pass
        except Exception as e:
            sql_base_errors.append([k, "OUTER_" + type(e).__name__, str(e).splitlines()[0][:160]])
        finally:
            c2.close()
    sql_smoke_base = {"total": len(block_inv_keys), "ok": sql_base_ok_n,
                      "exc": len(sql_base_errors), "errors": sql_base_errors}

    # 2) Top 60 数据级三态用例
    case_results = []
    for c in SMOKE_CASES:
        wl_c = c.wl
        wl_d = c.dirty_wl if c.dirty_wl is not None else wl_c
        wl_e = c.empty_wl if c.empty_wl is not None else wl_c
        rec = {"key": c.key, "note": c.note, "expect_empty_false": c.expect_empty_false}
        try:
            conn.rollback()
            conn.begin()
            try:
                exec_sql_strict(conn, c.clean)
                c_ok, c_obs, c_det = run_guard(c.key, conn, wl_c)
                exec_sql_strict(conn, c.dirty)
                d_ok, d_obs, d_det = run_guard(c.key, conn, wl_d)
            finally:
                conn.rollback()
            conn.rollback()
            conn.begin()
            try:
                exec_sql_strict(conn, c.clean + c.empty)
                e_ok, e_obs, e_det = run_guard(c.key, conn, wl_e)
            finally:
                conn.rollback()
            rec.update(clean_ok=c_ok, dirty_ok=d_ok, empty_ok=e_ok,
                       clean_obs=c_obs, clean_det=c_det,
                       dirty_obs=d_obs, dirty_det=d_det, empty_obs=e_obs)
            rec.update(evaluate_top_case(c, c_ok, d_ok, e_ok))
        except Exception as e:
            conn.rollback()
            rec.update(all_pass=False, clean_ok=None, dirty_ok=None, empty_ok=None,
                       error=str(e)[:240])
        case_results.append(rec)

    # 3) 全部 block INVARIANT 在全表清空 fixture 下 SQL 可执行性检查
    all_t = [f'"{r[0]}"."{r[1]}"' for r in tables]
    conn.rollback()
    conn.begin()
    conn.exec_driver_sql("SET session_replication_role = replica")
    for t in all_t:
        sp = conn.begin_nested()
        try:
            conn.execute(text(f"DELETE FROM {t}"))
            sp.commit()
        except Exception:
            sp.rollback()
    conn.exec_driver_sql("SET session_replication_role = DEFAULT")

    sql_empty_errors = []
    sql_empty_ok_n = 0
    for k in block_inv_keys:
        sp = conn.begin_nested()
        try:
            fn_map[k](Ctx(session=conn))
            sql_empty_ok_n += 1
        except Exception as e:
            sql_empty_errors.append([k, type(e).__name__, str(e).splitlines()[0][:160]])
        finally:
            try:
                if sp.is_active:
                    sp.rollback()
            except Exception:
                pass
    conn.rollback()
    sql_smoke_empty = {"total": len(block_inv_keys), "ok": sql_empty_ok_n,
                       "exc": len(sql_empty_errors), "errors": sql_empty_errors}

    ht_now = int(conn.execute(text("SELECT count(*) FROM timescaledb_information.hypertables")).scalar() or 0)
    summary = summarize_report(
        fixture_tables_nonempty=fixture_tables_nonempty,
        fixture_insert_ok=ins_ok,
        setup_errors=setup_errors,
        sql_smoke_base=sql_smoke_base,
        sql_smoke_empty=sql_smoke_empty,
        case_results=case_results,
        hypertables=ht_now,
        expected_hypertables=expected_hypertables,
        expected_sql_targets=len(block_inv_keys),
    )
    if registry_errs:
        summary["ok"] = False
        summary["reasons"].extend(registry_errs)
    summary["duration_s"] = round(time.time() - t0, 3)

    report = {
        "summary": summary,
        "block_invariant_keys_count": len(block_inv_keys),
        "fixture_tables_inserted": ins_ok,
        "fixture_tables_total": len(tables),
        "fixture_tables_nonempty": fixture_tables_nonempty,
        "setup_errors": setup_errors,
        "sql_smoke_base": sql_smoke_base,
        "sql_smoke_empty": sql_smoke_empty,
        "cases": case_results,
        "driver_generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"DB_SMOKE_DRIVER ok={summary['ok']} top60={summary['top_passed']}/{summary['top_total']} "
          f"sql_base={sql_smoke_base['ok']}/{sql_smoke_base['total']}(exc={sql_smoke_base['exc']}) "
          f"sql_empty={sql_smoke_empty['ok']}/{sql_smoke_empty['total']}(exc={sql_smoke_empty['exc']}) "
          f"ht={ht_now}/{expected_hypertables} dur={summary['duration_s']}s", flush=True)
    return 0 if summary["ok"] else 1


# =========================================================================
# 宿主侧编排（仅用标准库 subprocess 调 docker，可在无 sqlalchemy 的宿主直接运行）
# =========================================================================

def _docker(args: list[str], *, check: bool = True, input_text: str | None = None,
            stdin_file=None, timeout: int = 120) -> subprocess.CompletedProcess:
    p = subprocess.run(
        ["docker", *args], input=input_text, stdin=stdin_file,
        capture_output=True, text=True, timeout=timeout,
    )
    if check and p.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:4])} 失败 rc={p.returncode}: {(p.stderr or p.stdout)[-400:]}")
    return p


def _psql_prod(sql: str) -> list[str]:
    p = _docker([
        "exec", "-i", "qhyc-timescaledb", "psql", "-U", "futures", "-d", "futures",
        "-t", "-A", "-v", "ON_ERROR_STOP=1",
    ], input_text=sql, timeout=60)
    return [ln for ln in p.stdout.splitlines() if ln.strip()]


def run_host_smoke(
    *,
    repo_root: str | None = None,
    json_out: str | None = None,
    keep_container: bool = False,
    timeout_s: int = 360,
    network: str = "qhyc",
) -> dict:
    root = os.path.abspath(repo_root or _ROOT)
    if not shutil.which("docker"):
        raise RuntimeError(
            "--db-smoke 宿主编排需要 docker CLI（请在宿主执行 python3 scripts/ops/guard_db_smoke.py；"
            "容器内 qhyc-api 无 docker.sock）"
        )
    started = datetime.now().isoformat(timespec="seconds")
    t0 = time.time()
    cname = f"qhyc-db-smoke-{uuid.uuid4().hex[:8]}"
    out_dir = tempfile.mkdtemp(prefix="qhyc_g3_out_")
    os.chmod(out_dir, 0o777)
    for p in (os.path.join(root, "scripts"), os.path.join(root, "app")):
        if not os.path.isdir(p):
            raise RuntimeError(f"被测代码目录不存在：{p}")

    summary: dict
    report: dict = {}
    logs_tail = ""
    try:
        _docker(["rm", "-f", cname], check=False)
        _docker([
            "run", "-d", "--name", cname, "--network", network,
            "-e", "POSTGRES_USER=postgres", "-e", "POSTGRES_PASSWORD=smoke_pw",
            "-e", "POSTGRES_DB=smoke", SMOKE_IMAGE,
        ], timeout=60)

        ready = False
        for _ in range(120):
            lp = _docker(["logs", cname], check=False)
            # postgres 首阶段日志写 stdout、重启后阶段写 stderr，必须合并统计
            lg = (lp.stdout or "") + "\n" + (lp.stderr or "")
            n_ready = lg.count("database system is ready to accept connections")
            pg_ok = _docker(["exec", cname, "pg_isready", "-U", "postgres", "-d", "smoke"],
                            check=False, timeout=10).returncode == 0
            if n_ready >= 2 and pg_ok:
                ready = True
                break
            time.sleep(1)
        if not ready:
            raise RuntimeError(f"临时 TimescaleDB 容器 {cname} 120s 内未就绪")
        time.sleep(3)

        _docker(["exec", cname, "psql", "-U", "postgres", "-d", "smoke", "-q",
                 "-c", "CREATE EXTENSION IF NOT EXISTS timescaledb"], timeout=60)

        isch = _psql_prod(
            "SELECT DISTINCT schemaname FROM pg_tables WHERE schemaname LIKE '_timescaledb%'"
        )
        dump_args = ["exec", "qhyc-timescaledb", "pg_dump", "-U", "futures", "-d", "futures",
                     "--schema-only", "--no-owner", "--no-privileges", "--no-tablespaces"]
        for s in isch:
            dump_args += ["-T", f"{s}.*"]
        with tempfile.NamedTemporaryFile(suffix=".sql", delete=False) as tf:
            dump_path = tf.name
            pd = subprocess.run(["docker", *dump_args], stdout=tf, stderr=subprocess.PIPE, timeout=120)
        try:
            if pd.returncode != 0 or os.path.getsize(dump_path) < 10000:
                raise RuntimeError(
                    f"生产只读 schema dump 失败/过小 rc={pd.returncode} size={os.path.getsize(dump_path)}"
                )
            with open(dump_path, "rb") as f:
                pr = subprocess.run(
                    ["docker", "exec", "-i", cname, "psql", "-U", "postgres", "-d", "smoke",
                     "-v", "ON_ERROR_STOP=1", "-q"],
                    stdin=f, capture_output=True, timeout=120,
                )
            if pr.returncode != 0:
                raise RuntimeError(f"schema 恢复到临时库失败：{pr.stderr.decode(errors='ignore')[-500:]}")
        finally:
            os.unlink(dump_path)

        ht_rows = _psql_prod(
            "SELECT h.hypertable_schema || '|' || h.hypertable_name || '|' || d.column_name "
            "FROM timescaledb_information.hypertables h "
            "JOIN timescaledb_information.dimensions d "
            "ON d.hypertable_schema=h.hypertable_schema AND d.hypertable_name=h.hypertable_name "
            "WHERE d.dimension_type='Time' ORDER BY 1"
        )
        ht_sqls = []
        for row in ht_rows:
            sch, tbl, col = row.split("|", 2)
            ht_sqls.append(
                f"DROP TRIGGER IF EXISTS ts_insert_blocker ON {sch}.{tbl}; "
                f"SELECT create_hypertable('{sch}.{tbl}'::regclass, '{col}'::name, "
                f"if_not_exists => true, migrate_data => false);"
            )
        if ht_sqls:
            _docker(
                ["exec", "-i", cname, "psql", "-U", "postgres", "-d", "smoke", "-v", "ON_ERROR_STOP=0", "-q"],
                input_text="\n".join(ht_sqls), timeout=120,
            )

        # 只读拷贝生产「官方日历参考维表」（法定节假日 18 行 + 交易日历 ~3159 行）到临时库。
        # 部分守卫（如 CALENDAR-COVERAGE-HORIZON）内部用全局 session_scope() 真跑 2027 节假日锚点，
        # 必须在临时库内提供真实官方日历参考数据，且全部读写都限定在临时库。
        hol_rows = _psql_prod(
            "SELECT holiday_date::text || '|' || replace(name, '|', ' ') || '|' || replace(source, '|', ' ') "
            "FROM l3_ref.calendar_holiday ORDER BY holiday_date"
        )
        cal_rows = _psql_prod(
            "SELECT trade_date::text || '|' || replace(source, '|', ' ') "
            "FROM l3_ref.trade_date_calendar ORDER BY trade_date"
        )
        # CL-20270101-03：通用 BASE_SQL 用 generate_series(CURRENT_DATE±N) 按工作日
        # 派生 futures_rule，且通用 fixture 对 date 列填 CURRENT_DATE；执行 BASE_SQL 时
        # holiday 表尚未拷贝，跨年当天若恰逢法定节假日（2027-01-01 元旦）会被派生为交易日。
        # 生产 holiday 拷贝完成后，以权威法定节假日为准清除冲突的派生/占位行。
        ref_sqls: list[str] = []
        if hol_rows:
            vals = []
            for ln in hol_rows:
                d, nm, src = ln.split("|", 2)
                vals.append(f"('{d}', '{nm.replace(chr(39), '')}', '{src.replace(chr(39), '')}')")
            ref_sqls.append(
                "INSERT INTO l3_ref.calendar_holiday (holiday_date, name, source) VALUES "
                + ",".join(vals) + " ON CONFLICT (holiday_date) DO NOTHING;"
            )
            ref_sqls.extend([
                "DELETE FROM public.futures_rule WHERE trade_date IN "
                "(SELECT holiday_date FROM l3_ref.calendar_holiday);",
                "DELETE FROM l3_ref.trade_date_calendar WHERE trade_date IN "
                "(SELECT holiday_date FROM l3_ref.calendar_holiday);",
                "DELETE FROM l3_ref.calendar_holiday WHERE holiday_date = CURRENT_DATE "
                "AND source = 'x';",
                "DELETE FROM l3_ref.trade_date_calendar WHERE source = 'x';",
            ])
        if cal_rows:
            vals = []
            for ln in cal_rows:
                d, src = ln.split("|", 1)
                vals.append(f"('{d}', '{src.replace(chr(39), '')}')")
            for i in range(0, len(vals), 500):
                ref_sqls.append(
                    "INSERT INTO l3_ref.trade_date_calendar (trade_date, source) VALUES "
                    + ",".join(vals[i:i + 500]) + " ON CONFLICT DO NOTHING;"
                )
        if ref_sqls:
            _docker(
                ["exec", "-i", cname, "psql", "-U", "postgres", "-d", "smoke", "-v", "ON_ERROR_STOP=1", "-q"],
                input_text="\n".join(ref_sqls), timeout=60,
            )

        image = _docker(["inspect", "-f", "{{.Config.Image}}", "qhyc-api"]).stdout.strip() or "qhyc:latest"
        # 读取生产 API 容器的运行档位（如 APP_ENV=cloud，决定加载 cloud.yaml 权重与配置）
        env_lines = _docker(["inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", "qhyc-api"]).stdout
        app_env = "cloud"
        tz_val = "Asia/Shanghai"
        for ln in env_lines.splitlines():
            if ln.startswith("APP_ENV="):
                app_env = ln.split("=", 1)[1]
            elif ln.startswith("TZ="):
                tz_val = ln.split("=", 1)[1]
        run_args = [
            "run", "--rm", "--network", network,
            "-v", f"{os.path.join(root, 'scripts')}:/app/scripts:ro",
            "-v", f"{os.path.join(root, 'app')}:/app/app:ro",
        ]
        tests_dir = os.path.join(root, "tests")
        if os.path.isdir(tests_dir):
            run_args += ["-v", f"{tests_dir}:/app/tests:ro"]
        cloud_cfg = os.path.join(root, "config", "cloud.yaml")
        if not os.path.isfile(cloud_cfg):
            cloud_cfg = "/Docker/qhyc/config/cloud.yaml"
        if os.path.isfile(cloud_cfg):
            run_args += ["-v", f"{cloud_cfg}:/app/config/cloud.yaml:ro"]
        run_args += [
            "-v", f"{out_dir}:/smoke_out:rw",
            "-e", f"APP_ENV={app_env}", "-e", f"TZ={tz_val}", "-e", "ROLE=api",
            "-e", f"POSTGRES_HOST={cname}", "-e", "POSTGRES_PORT=5432",
            "-e", "POSTGRES_USER=postgres", "-e", "POSTGRES_PASSWORD=smoke_pw",
            "-e", "POSTGRES_DB=smoke", "-e", "APP_DB_PASSWORD=smoke_pw",
            "-e", "PYTHONPATH=/app", "-w", "/app", image,
            "python", "-u", "scripts/ops/guard_db_smoke.py", "--driver",
            "--cname", cname, "--out", "/smoke_out/result.json",
            "--expected-hypertables", str(len(ht_rows)),
        ]
        drv = subprocess.run(["docker", *run_args], capture_output=True, text=True, timeout=timeout_s)
        logs_tail = (drv.stdout or "")[-2000:] + "\n" + (drv.stderr or "")[-2000:]
        out_file = os.path.join(out_dir, "result.json")
        if not os.path.isfile(out_file):
            summary = {
                "ok": False, "error": "driver 未产出 result.json",
                "driver_rc": drv.returncode, "driver_output_tail": logs_tail,
            }
        else:
            with open(out_file, encoding="utf-8") as f:
                report = json.load(f)
            summary = dict(report.get("summary") or {})
            summary["driver_rc"] = drv.returncode
            if drv.returncode != 0 and summary.get("ok"):
                summary["ok"] = False
                summary.setdefault("reasons", []).append(f"driver 退出码 {drv.returncode} 非零")
    except subprocess.TimeoutExpired as e:
        summary = {"ok": False, "error": f"超时：{e}"}
    except Exception as e:
        summary = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        if not keep_container:
            _docker(["rm", "-f", cname], check=False, timeout=30)
        shutil.rmtree(out_dir, ignore_errors=True)

    final = {
        "started_at": started,
        "duration_s": round(time.time() - t0, 3),
        "repo_root": root,
        "container": cname,
        "ok": bool(summary.get("ok")),
        "summary": summary,
    }
    if report:
        final["driver_report"] = report
    if "driver_output_tail" in summary:
        final["driver_output_tail"] = summary["driver_output_tail"]
    if json_out:
        with open(json_out, "w", encoding="utf-8") as f:
            json.dump(final, f, ensure_ascii=False, indent=2)
    return final


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G-3 真库 --db-smoke（临时 TimescaleDB 三态证伪）")
    ap.add_argument("--driver", action="store_true", help="内部参数：在临时 runner 容器内执行")
    ap.add_argument("--cname", default="", help="内部参数：临时 TimescaleDB 容器名")
    ap.add_argument("--out", default="", help="driver 输出 JSON 路径")
    ap.add_argument("--expected-hypertables", type=int, default=0)
    ap.add_argument("--json-out", default="", help="宿主模式：汇总 JSON 落盘路径")
    ap.add_argument("--keep-container", action="store_true", help="调试保留临时库容器（默认必销毁）")
    ap.add_argument("--timeout", type=int, default=360, help="driver 执行超时秒数")
    args = ap.parse_args(argv)

    if args.driver:
        return _run_driver(args.cname, args.out, args.expected_hypertables)

    res = run_host_smoke(
        json_out=args.json_out or None,
        keep_container=args.keep_container,
        timeout_s=args.timeout,
    )
    s = res["summary"]
    print("=" * 84)
    print(f"G-3 --db-smoke：{'PASS' if res['ok'] else 'FAIL'} "
          f"(总耗时 {res['duration_s']}s，临时容器已{'保留' if args.keep_container else '销毁'})")
    if "top_passed" in s:
        print(f"  Top 数据级用例：{s.get('top_passed')}/{s.get('top_total')} 通过（要求 60/60 且全过）")
        print(f"  SQL 可执行性冒烟（block INVARIANT 目标 {s.get('sql_targets')} 条）："
              f"非空 exc={res.get('driver_report', {}).get('sql_smoke_base', {}).get('exc')}，"
              f"全空 exc={res.get('driver_report', {}).get('sql_smoke_empty', {}).get('exc')}")
        print(f"  fixture 建表成功 {s.get('fixture_insert_ok')} 张，hypertable {s.get('hypertables')}/{s.get('expected_hypertables')}")
        for r in s.get("reasons") or []:
            print(f"  未过原因：{r}")
    else:
        print(f"  失败详情：{s}")
    print("=" * 84)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-2 WIRING 守卫「pytest 新用例 vs 旧守卫函数」双跑一致性记录器。

每日 09:25 由 task_runner 触发（容器内运行，含 pytest 与 app 依赖）：
1. 用 pytest 插件在真实 pytest 运行中收集 ``tests/test_wiring_guards_dualrun.py``
   每个参数化用例的 call 阶段结果（得到 ``pytest_ok``）；
2. 同轮在独立 session 里直接调用对应守卫函数 ``fn(ctx)``（得到 ``guard_ok``）；
3. 两者一致（``pytest_ok == guard_ok``）写 ``ops.wiring_dualrun_log``；
   连续/累计满 7 个自然日 ``match`` 且全绿后，才允许后续 CL 申请把对应 WIRING
   守卫从每日 ``INVARIANTS`` 下线（下线前绝不撤旧守卫）。
"""
from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.core.db import session_scope  # noqa: E402
from scripts.ops.guard_meta import GUARD_META  # noqa: E402
from scripts.ops.guard_invariants import INVARIANTS, WHITELIST_SQL, Ctx  # noqa: E402

WIRING_KEYS = sorted(k for k, m in GUARD_META.items() if m.guard_kind == "WIRING" and m.dual_run_pytest)


def run_pytest_side() -> dict[str, bool]:
    import pytest

    outcomes: dict[str, bool] = {}

    class _Collector:
        def pytest_collection_modifyitems(self, items):
            self.key_by_nodeid = {
                it.nodeid: str(it.callspec.params["key"])
                for it in items if hasattr(it, "callspec") and "key" in it.callspec.params
            }

        def pytest_runtest_logreport(self, report):
            if report.when != "call":
                return
            key = getattr(self, "key_by_nodeid", {}).get(report.nodeid)
            if key is None:
                m = re.search(r"\[([^\]]+)\]$", report.nodeid)
                key = m.group(1) if m else None
            if key:
                outcomes[key] = (outcomes.get(key, True) and report.passed)

    plug = _Collector()
    rc = pytest.main(
        [str(ROOT / "tests" / "test_wiring_guards_dualrun.py"), "-q", "-p", "no:cacheprovider", "--tb=line"],
        plugins=[plug],
    )
    # 若某用例在 collection/fixture 阶段失败而没有 call report，视为 pytest_ok=False
    for k in WIRING_KEYS:
        outcomes.setdefault(k, False)
    if rc not in (0, 1):
        print(f"[wiring-dualrun] pytest 异常退出码 {rc}，本轮全部标 pytest_ok=False")
        return {k: False for k in WIRING_KEYS}
    return outcomes


def run_guard_side() -> dict[str, bool]:
    import re as _re
    from app.core.config import get_settings
    out: dict[str, bool] = {}
    fn_map = {key: fn for key, _, _, fn in INVARIANTS}
    with session_scope() as s:
        ctx = Ctx(session=s)
        ctx.whitelist = {r[0] for r in ctx.rows(WHITELIST_SQL)}
        try:
            ctx.cfg_products = { _re.sub(r"888$", "", m.symbol) for m in get_settings().main_contracts }
        except Exception:  # noqa: BLE001
            ctx.cfg_products = set()
        for k in WIRING_KEYS:
            try:
                r = fn_map[k](ctx)
                out[k] = bool(r[0])
            except Exception:  # noqa: BLE001
                s.rollback()
                out[k] = False
    return out


def main() -> int:
    pytest_ok_map = run_pytest_side()
    guard_ok_map = run_guard_side()
    tz = ZoneInfo("Asia/Shanghai")
    today = datetime.now(tz).date()
    n_match = 0
    with session_scope() as s:
        for k in WIRING_KEYS:
            pok, gok = pytest_ok_map[k], guard_ok_map[k]
            match = (pok == gok)
            n_match += 1 if match else 0
            s.execute(text("""
                INSERT INTO ops.wiring_dualrun_log
                    (check_date, guard_key, pytest_ok, guard_ok, match, source)
                VALUES (:d, :k, :p, :g, :m, 'pytest_dualrun')
                ON CONFLICT (check_date, guard_key) DO UPDATE SET
                    pytest_ok = EXCLUDED.pytest_ok,
                    guard_ok = EXCLUDED.guard_ok,
                    match = EXCLUDED.match,
                    created_at = now()
            """), {"d": today, "k": k, "p": pok, "g": gok, "m": match})
        # 只统计「该日全部 WIRING key 都齐全且 100% match 且双绿」的自然日
        good_days = int(s.execute(text("""
            SELECT count(*) FROM (
                SELECT check_date
                FROM ops.wiring_dualrun_log
                GROUP BY check_date
                HAVING count(*) = :n
                   AND bool_and(match) AND bool_and(pytest_ok) AND bool_and(guard_ok)
            ) t
        """), {"n": len(WIRING_KEYS)}).scalar() or 0)
        s.commit()
    print(f"[wiring-dualrun] date={today} n={len(WIRING_KEYS)} match={n_match} "
          f"pytest_pass={sum(pytest_ok_map.values())} guard_pass={sum(guard_ok_map.values())} "
          f"full_consistent_days={good_days}/7")
    return 0 if n_match == len(WIRING_KEYS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

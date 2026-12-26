# -*- coding: utf-8 -*-
"""G-2：WIRING 守卫的 pytest 双跑入口。

在 G-1 staging 门禁与每日全量 pytest 中强制跑通，并与旧每日守卫并行观察
满 7 个自然日（ops.wiring_dualrun_log）后才允许从 INVARIANTS 每日跑批下线。
"""
import re

import pytest

from app.core.config import get_settings
from app.core.db import session_scope
from scripts.ops.guard_meta import GUARD_META
from scripts.ops.guard_invariants import INVARIANTS, WHITELIST_SQL, Ctx

WIRING_KEYS = sorted(k for k, m in GUARD_META.items() if m.guard_kind == "WIRING" and m.dual_run_pytest)
_FN_MAP = {key: fn for key, _, _, fn in INVARIANTS}


@pytest.fixture(scope="module")
def _wiring_ctx():
    with session_scope() as s:
        ctx = Ctx(session=s)
        ctx.whitelist = {r[0] for r in ctx.rows(WHITELIST_SQL)}
        try:
            ctx.cfg_products = {re.sub(r"888$", "", m.symbol) for m in get_settings().main_contracts}
        except Exception:  # noqa: BLE001
            ctx.cfg_products = set()
        yield ctx, s


@pytest.mark.parametrize("key", WIRING_KEYS)
def test_wiring_guard_dualrun(key, _wiring_ctx):
    ctx, session = _wiring_ctx
    try:
        ok, exp, obs, detail = _FN_MAP[key](ctx)
    except Exception:
        session.rollback()
        raise
    assert ok, f"WIRING {key} pytest 双跑失败: observed={obs} detail={detail}"

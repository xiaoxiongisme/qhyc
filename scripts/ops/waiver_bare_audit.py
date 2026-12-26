#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""CL-20261226-30：未完成台账豁免守卫的每日裸跑审计（先观察期）。

做什么
------
对 `ops.change_log` 中状态未完成且声明了 `invariant_keys` 的台账，把它们声明的
去重守卫 key 在**不加载任何豁免**、**只读事务**下逐一真跑，回答：
「这条豁免今天是在遮一个真 FAIL（still_failing），还是守卫已经自己好了、
豁免只是空挂（would_pass），还是裸跑本身异常无法判定（error）？」

边界（铁律）
------------
* **不写** `ops.invariant_check`（不污染正式守卫历史与 09:20 告警链）；
* **不推送**任何告警、**不改** `ops.change_log` 状态与 `invariant_keys`；
* 全部检查在 `READ ONLY` 事务内执行（单 key 异常用 SAVEPOINT 隔离，不拖垮整批）；
* 仅整个脚本自身初始化/落盘崩溃才非 0 退出（防坑 #9：作业失败必须让
  `task_runner` 记为失败，不能假 success）；单守卫 FAIL/异常是审计结果，正常落盘退 0。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import text  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.db import session_scope  # noqa: E402
from scripts.ops.guard_invariants import Ctx, INVARIANTS, WHITELIST_SQL  # noqa: E402

DEFAULT_OUT = "/app/runtime/waiver_bare_audit.json"


def summarize_bare_results(by_cl: list[dict]) -> dict:
    """把按 CL 组织的裸跑明细汇总成去重 key 集合（纯函数，便于单测）。

    同一 key 被多条 CL 声明时：若所有明细均一致则取该结论；若出现不一致
    （理论上同一轮内不应发生），保守归入 `error_keys` 而非 `would_pass_keys`。
    """
    agg: dict[str, list[str]] = {}
    for item in by_cl:
        for k in item.get("checks", []):
            status = k.get("bare_status", "error")
            agg.setdefault(k["key"], []).append(status)

    would_pass, still_failing, stale, errors = [], [], [], {}
    for key in sorted(agg):
        statuses = agg[key]
        if all(s == "would_pass" for s in statuses):
            would_pass.append(key)
        elif all(s == "still_failing" for s in statuses):
            still_failing.append(key)
        elif all(s == "stale_key" for s in statuses):
            stale.append(key)
        else:
            errors[key] = sorted(set(statuses))
    return {
        "would_pass_keys": would_pass,
        "still_failing_keys": still_failing,
        "stale_keys": stale,
        "error_keys": errors,
        "would_pass_count": len(would_pass),
        "still_failing_count": len(still_failing),
        "stale_count": len(stale),
        "error_count": len(errors),
    }


def run_bare_audit(session, fn_map: dict | None = None) -> dict:
    """在给定 Session（建议外层已 READ ONLY）上执行裸跑审计。"""
    import re  # noqa: PLC0415

    fn_map = fn_map if fn_map is not None else {
        k: fn for k, _, _, fn in INVARIANTS
    }
    cl_rows = session.execute(text("""
        SELECT change_id, status, coalesce(invariant_keys, '')
        FROM ops.change_log
        WHERE status IN ('proposed', 'approved', 'in_progress', 'deferred')
          AND coalesce(invariant_keys, '') <> ''
        ORDER BY change_id
    """)).fetchall()

    ctx = Ctx(session=session)
    ctx.whitelist = {r[0] for r in ctx.rows(WHITELIST_SQL)}
    try:
        ctx.cfg_products = {
            re.sub(r"888$", "", m.symbol)
            for m in get_settings().main_contracts
        }
    except Exception:  # noqa: BLE001
        ctx.cfg_products = set()

    by_cl: list[dict] = []
    cache: dict[str, dict] = {}
    for cid, status, keys_str in cl_rows:
        keys = [k.strip() for k in str(keys_str).split(",") if k.strip()]
        checks = []
        for key in keys:
            if key not in cache:
                fn = fn_map.get(key)
                t0 = time.perf_counter()
                if fn is None:
                    cache[key] = {
                        "key": key, "bare_status": "stale_key",
                        "note": "key 不在当前 INVARIANTS 中（幽灵 invariant_key，豁免不匹配任何守卫）",
                        "elapsed_ms": 0,
                    }
                else:
                    try:
                        with session.begin_nested():  # SAVEPOINT 隔离单守卫异常
                            ok, _label, obs, det = fn(ctx)
                        cache[key] = {
                            "key": key,
                            "bare_status": "would_pass" if ok else "still_failing",
                            "observed": str(obs)[:200],
                            "detail": str(det or "")[:200],
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
                    except Exception as exc:  # noqa: BLE001
                        cache[key] = {
                            "key": key, "bare_status": "error",
                            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
            checks.append(cache[key])
        by_cl.append({"change_id": cid, "status": status, "checks": checks})

    summary = summarize_bare_results(by_cl)
    unique_keys = sorted({k["key"] for item in by_cl for k in item["checks"]})
    return {
        "mode": "observe_only",
        "open_cl_with_keys": len(by_cl),
        "distinct_keys": len(unique_keys),
        **summary,
        "by_cl": by_cl,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=os.getenv("WAIVER_BARE_AUDIT_OUT", DEFAULT_OUT))
    args = ap.parse_args()

    t0 = time.perf_counter()
    with session_scope() as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        s.execute(text("SET LOCAL lock_timeout = '5s'"))
        s.execute(text("SET LOCAL statement_timeout = '90s'"))
        payload = run_bare_audit(s)
    payload["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    payload["duration_sec"] = round(time.perf_counter() - t0, 2)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out)

    print(f"[waiver_bare_audit] cl={payload['open_cl_with_keys']} "
          f"keys={payload['distinct_keys']} "
          f"would_pass={payload['would_pass_count']} "
          f"still_failing={payload['still_failing_count']} "
          f"stale={payload['stale_count']} "
          f"error={payload['error_count']} dur={payload['duration_sec']}s -> {out}")
    for key in payload["would_pass_keys"]:
        print(f"  IDLE_WAIVER(would_pass): {key}")
    for key in payload["still_failing_keys"]:
        print(f"  ACTIVE_WAIVER(still_failing): {key}")
    for key in payload["stale_keys"]:
        print(f"  STALE_KEY(not_in_registry): {key}")
    for key, err in payload["error_keys"].items():
        print(f"  ERROR_AUDIT: {key} {err}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

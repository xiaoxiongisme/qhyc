# -*- coding: utf-8 -*-
"""G-2 MILESTONE 守卫生命周期与自动归档机制。

设计约束（与 G-1/生产发布兼容）：
- 运行期绝不改写 git 跟踪源码（避免生产工作树变脏阻断 publish.py）；
- 当 MILESTONE 守卫绑定的 CL 已关闭（status=implemented/rejected 或 verified_at 非空）
  或到达 ``expires_after`` 日期时，runner 从「活跃执行列表」剔除它（``INVARIANTS`` 常量本身
  不变，因此 OPS-GUARD-MODULAR-WIRED 与 OPS-GUARD-SPLIT-AST-COMPLETE 的注册/函数一一对应
  关系不受影响），并在 ``--record`` 跑批时写入 ``ops.milestone_guard_archive`` 台账表；
- ``MILESTONE_ARCHIVE`` 保存经代码提交正式退役下线的里程碑登记项（git 可追溯），
  其对应 ``_c_*`` 函数在退役提交中一并移出域模块或改名去 ``_c_`` 前缀，保证 AST 函数数对齐。
"""
from __future__ import annotations

from datetime import date, datetime

# 已通过代码提交正式从每日活跃池退役的里程碑元数据登记（只留痕，不参与跑批）。
MILESTONE_ARCHIVE: dict[str, dict] = {
    "S2-FLAT-START": {
        "cl_id": "CL-20261214-03",
        "retired_by": "CL-20261226-27",
        "note": "批2 已正式退役并移除 _c_s2_flat_start 注册；本模块承接后续 MILESTONE 自动归档机制",
    },
}


def is_milestone_active(meta, closed_cl_ids: set[str], now: date | datetime) -> tuple[bool, str]:
    """返回 ``(是否仍应活跃跑批, 判定原因)``。"""
    today = now.date() if isinstance(now, datetime) else now
    if meta.cl_id and meta.cl_id in closed_cl_ids:
        return False, f"CL {meta.cl_id} 已关闭/验收"
    if meta.expires_after and today >= date.fromisoformat(str(meta.expires_after)[:10]):
        return False, f"已到期 expires_after={meta.expires_after}"
    return True, "active"


def partition_active_invariants(invariants, meta_map: dict, closed_cl_ids: set[str],
                                now: date | datetime):
    """把 ``INVARIANTS`` 四元组拆成 ``(active_list, archived_records)``。

    archived_records 元素：``(guard_key, cl_id, expires_after_iso_or_None, reason)``。
    非 MILESTONE 一律留在 active_list。
    """
    active, archived = [], []
    for item in invariants:
        key = item[0]
        meta = meta_map[key]
        if meta.guard_kind != "MILESTONE":
            active.append(item)
            continue
        keep, why = is_milestone_active(meta, closed_cl_ids, now)
        if keep:
            active.append(item)
        else:
            archived.append((key, meta.cl_id, meta.expires_after, why))
    return active, archived

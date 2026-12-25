# -*- coding: utf-8 -*-
"""盘立方智策 10 类可迁移机制 → qhyc 工程协议原语（CL-20261226-02）。

合法来源（L2）
--------------
``C:/Users/Seven/.workbuddy/skills/plf-cli-agent__skillhub/SKILL.md`` 与
``references/`` 中公开描述的机制、错误码语义与纪律。**不包含**盘立方安装目录
的任何源码：Skill「文件访问边界」明确禁止读取安装目录的 ``formula/``、
``include/``、编辑器/FormulaEngine 源码、历史 ``.fml`` 或配置文件，亦禁止对
安装目录做全文搜索/递归枚举。因此本模块只迁移「机制与协议」，不复制代码。

10 类机制与本模块符号的对应
---------------------------
1. 双端能力协商门禁         : :func:`require_capabilities`, :func:`capability_envelope`
2. 原子配额与受理口径       : :func:`acquire_quota`
3. 错误码分级与不可重试边界 : :data:`ERROR_CATALOG`, :func:`classify_error`
4. 写操作回执与结果未知对账 : :func:`begin_operation`, :func:`reconcile_operation`
5. 清理失败显式标记         : :func:`cleanup_report`
6. 单组参数/默认参数不回写  : :func:`assert_default_params_immutable`
7. 实际 K 线取数不强制日历  : :func:`actual_bars_only`
8. 标的唯一解析绝不猜测     : :func:`unique_resolve`
9. 禁止用规避动作掩盖故障   : :data:`PROHIBITED_WORKAROUNDS`, :func:`assert_no_workaround`
10. 资金曲线口径纪律        : :func:`equity_curve_caliber`

本模块只提供纯协议原语与旁路表读写，不触实盘交易、不下单、不改策略参数。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import text

CAPABILITY_SCHEMA_VERSION = "1.0"

# ---------------------------------------------------------------------------
# 3 / 9. 结构化错误码分级
# ---------------------------------------------------------------------------
#: 四类语义与盘立方 Skill 一致：
#:   retryable      = 可重试（等待/退避）
#:   boundary_skip  = 可预期时段边界，干净跳过而非 fail-loud
#:   manual         = 需人工介入（数据/协议完整性故障）
#:   never_retry    = 禁止重试/规避（权限、参数、协议非法）
ERROR_CATALOG: dict[str, tuple[str, bool]] = {
    "PERMISSION_DENIED": ("never_retry", False),
    "FORMULA_PARAMETER_INVALID": ("never_retry", False),
    "SERVER_IDENTITY_FAILED": ("never_retry", False),
    "INVALID_IPC_RESPONSE": ("manual", False),
    "DATA_RATE_LIMIT_EXCEEDED": ("retryable", True),
    "DATA_DAILY_LIMIT_EXCEEDED": ("retryable", False),
    "NO_HISTORY_DATA": ("retryable", False),
    "CONTRACT_NOT_FOUND": ("manual", False),
    "CONTRACT_AMBIGUOUS": ("manual", False),
    "CAPABILITY_NOT_READY": ("never_retry", False),
    "DEFAULT_PARAMS_MUTATED": ("never_retry", False),
    "SESSION_CLOSE_BOUNDARY": ("boundary_skip", False),
    "UNKNOWN": ("manual", False),
}

PROHIBITED_WORKAROUNDS: tuple[str, ...] = (
    "调参规避", "换合约规避", "减成交规避", "改口径规避", "重启规避", "关闭守卫规避",
)


class ProtocolError(RuntimeError):
    """带结构化错误码与可重试判据的协议异常。"""

    def __init__(self, code: str, message: str, *, category: str | None = None):
        cat, retryable = ERROR_CATALOG.get(code, ("manual", False))
        self.code = code
        self.category = category or cat
        self.retryable = retryable
        super().__init__(f"[{code}] {message}")

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "category": self.category,
                "retryable": self.retryable, "message": str(self)}


def classify_error(text_or_code: str) -> dict[str, Any]:
    """把自由文本错误或结构化错误码归类为四类之一。

    用于 ``ops.scheduled_task_run`` 失败分类：时段边界跳过不再刷屏，
    权限/参数/协议故障禁止自动重试或用其它动作绕过。
    """
    s = str(text_or_code or "")
    m = re.search(r"\b([A-Z][A-Z0-9_]{4,})\b", s)
    code = m.group(1) if m and m.group(1) in ERROR_CATALOG else None
    if "SESSION_CLOSE_BOUNDARY" in s or "会话收盘边界" in s:
        code = "SESSION_CLOSE_BOUNDARY"
    elif "PERMISSION_DENIED" in s or "没有盘立方智策权限" in s:
        code = "PERMISSION_DENIED"
    elif "INVALID_IPC_RESPONSE" in s:
        code = "INVALID_IPC_RESPONSE"
    elif "DATA_RATE_LIMIT_EXCEEDED" in s or "请求过于频繁" in s:
        code = "DATA_RATE_LIMIT_EXCEEDED"
    elif "DATA_DAILY_LIMIT_EXCEEDED" in s or "今日取数次数已达" in s:
        code = "DATA_DAILY_LIMIT_EXCEEDED"
    elif "SERVER_IDENTITY_FAILED" in s:
        code = "SERVER_IDENTITY_FAILED"
    elif "FORMULA_PARAMETER_INVALID" in s:
        code = "FORMULA_PARAMETER_INVALID"
    elif "NO_HISTORY_DATA" in s:
        code = "NO_HISTORY_DATA"
    code = code or "UNKNOWN"
    cat, retryable = ERROR_CATALOG[code]
    return {"code": code, "category": cat, "retryable": retryable}


def assert_no_workaround(protocol_code: str, action: str) -> None:
    """协议/数据完整性故障禁止以调参、换合约、重启等动作掩盖（机制 #9）。"""
    cls = classify_error(protocol_code)
    if cls["code"] in ("INVALID_IPC_RESPONSE", "SERVER_IDENTITY_FAILED", "PERMISSION_DENIED"):
        if any(w in str(action) for w in PROHIBITED_WORKAROUNDS):
            raise ProtocolError(
                cls["code"],
                f"禁止以「{action}」规避 {cls['code']}；须定位根因并保留 operation_id 对账")


# ---------------------------------------------------------------------------
# 1. 双端能力协商门禁 + 回测结果证据信封
# ---------------------------------------------------------------------------
def get_git_sha() -> str:
    """取当前部署 SHA；禁止返回 "unknown" 冒充版本凭证（AB_PROTOCOL.md）。

    候选顺序：QHYC_GIT_SHA → .git/HEAD → 发布同步的容器可读部署标记
    /app/runtime/deployed.sha（宿主 /home/ubuntu/qhyc_work/share/runtime/）
    → 宿主 .deployed_sha。均不可用时返回 "unavailable"，能力门禁据此拒绝。
    """
    env = os.environ.get("QHYC_GIT_SHA")
    if env and env.strip().lower() not in ("unknown", "unavailable"):
        return env.strip()[:12]
    git_dir = Path("/Docker/qhyc/.git")
    if not git_dir.is_dir():
        git_dir = Path(__file__).resolve().parents[2] / ".git"
    if git_dir.is_dir():
        try:
            head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
            if head.startswith("ref: "):
                ref = head[5:].strip()
                return (git_dir / ref).read_text(encoding="utf-8").strip()[:12]
            return head[:12]
        except OSError:
            pass
    for cand in ("/app/runtime/deployed.sha",
                 "/Docker/qhyc/.deployed_sha",
                 str(Path(__file__).resolve().parents[2] / ".deployed_sha")):
        try:
            first = Path(cand).read_text(encoding="utf-8").split()[0].strip()
            if first:
                return first[:12]
        except (OSError, IndexError):
            continue
    return "unavailable"


def require_capabilities(checks: Mapping[str, bool], context: str) -> None:
    """能力不足立即停止，不用旧经验或默认值替代（机制 #1）。"""
    missing = sorted(k for k, v in checks.items() if not v)
    if missing:
        raise ProtocolError(
            "CAPABILITY_NOT_READY",
            f"{context} 能力门禁未通过：{', '.join(missing)}")


def capability_envelope(result: Mapping[str, Any] | None = None, *,
                        profile: Mapping[str, Any] | None = None,
                        data_asof: str | None = None,
                        strategy: str | None = None) -> dict[str, Any]:
    """给回测响应附 `git_sha + data_asof + profile` 硬证据（机制 #1）。"""
    out = dict(result or {})
    sha = get_git_sha()
    out.update({
        "capability_schema": CAPABILITY_SCHEMA_VERSION,
        "git_sha": sha,
        "capability_ready": sha != "unavailable",
        "data_asof": data_asof,
        "profile": profile,
    })
    if strategy:
        out["strategy"] = strategy
    return out


# ---------------------------------------------------------------------------
# 2. 原子配额与受理口径
# ---------------------------------------------------------------------------
def acquire_quota(session, namespace: str, quota_key: str, *,
                  daily_limit: int, min_interval_ms: int = 0,
                  operation_id: str | None = None,
                  charge: bool = True) -> dict[str, Any]:
    """DB 原子计次 + 最小受理间隔 + 幂等 operation_id（机制 #2/#4）。

    ``charge=False`` 用于参数错误/权限拒绝/重复 request_id：**不计次、不更新
    间隔**，与盘立方额度语义一致；本地估算不得宣称成功。
    """
    today = datetime.now(timezone.utc).date()
    op = operation_id or f"q:{uuid.uuid4().hex[:16]}"
    if not charge:
        return {"allowed": True, "count_changed": False, "operation_id": op,
                "reason": "non_chargeable", "day": str(today)}
    row = session.execute(text("""
        INSERT INTO ops.plf_protocol_quota (namespace, quota_key, day, used,
                                           last_accepted_at, operation_id)
        VALUES (:ns, :k, :d, 1, now(), :op)
        ON CONFLICT (namespace, quota_key, day) DO UPDATE
            SET used = ops.plf_protocol_quota.used + 1,
                last_accepted_at = now(),
                operation_id = EXCLUDED.operation_id,
                updated_at = now()
        RETURNING used, last_accepted_at
    """), {"ns": namespace, "k": quota_key, "d": today, "op": op}).first()
    used = int(row[0])
    allowed = used <= int(daily_limit)
    if min_interval_ms > 0 and row[1] is not None:
        # 仅当同日已有前次受理时检查间隔；刚插入的这一行就是本次，需二次核对
        prev = session.execute(text("""
            SELECT count(*) FROM ops.plf_protocol_quota
            WHERE namespace=:ns AND quota_key=:k AND day=:d
              AND last_accepted_at > now() - (:ms * interval '1 millisecond')
              AND operation_id <> :op
        """), {"ns": namespace, "k": quota_key, "d": today,
               "ms": min_interval_ms, "op": op}).scalar()
        if prev:
            allowed = False
    return {"allowed": allowed, "count_changed": True, "operation_id": op,
            "used": used, "daily_limit": int(daily_limit),
            "reason": "ok" if allowed else "quota_exceeded", "day": str(today)}


# ---------------------------------------------------------------------------
# 4. 写操作回执与结果未知对账
# ---------------------------------------------------------------------------
def begin_operation(session, kind: str, payload: Mapping[str, Any] | None = None) -> str:
    """写操作发起前先落 operation_id；超时/响应丢失时先对账，禁止盲重。"""
    op = f"q:{uuid.uuid4().hex[:16]}"
    session.execute(text("""
        INSERT INTO ops.plf_protocol_operation (operation_id, kind, payload, state)
        VALUES (:op, :kind, CAST(:payload AS jsonb), 'UNKNOWN')
    """), {"op": op, "kind": kind, "payload": json.dumps(payload or {}, ensure_ascii=False)})
    return op


def reconcile_operation(session, operation_id: str) -> dict[str, Any]:
    row = session.execute(text("""
        SELECT operation_id, kind, state, receipt, created_at, updated_at
        FROM ops.plf_protocol_operation WHERE operation_id = :op
    """), {"op": operation_id}).first()
    if not row:
        return {"operation_id": operation_id, "state": "NOT_FOUND", "exists": False}
    return {"operation_id": row[0], "kind": row[1], "state": row[2],
            "receipt": row[3], "created_at": str(row[4]), "updated_at": str(row[5]),
            "exists": True}


def finish_operation(session, operation_id: str, state: str,
                     receipt: Mapping[str, Any] | None = None) -> bool:
    assert state in ("UNKNOWN", "ACCEPTED", "SUCCEEDED", "FAILED", "CANCELED")
    cur = session.execute(text("""
        UPDATE ops.plf_protocol_operation
        SET state=:state, receipt=CAST(:receipt AS jsonb), updated_at=now()
        WHERE operation_id=:op
    """), {"op": operation_id, "state": state,
           "receipt": json.dumps(receipt or {}, ensure_ascii=False)})
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# 5. 清理失败显式标记
# ---------------------------------------------------------------------------
def cleanup_report(result: Mapping[str, Any], *, cleanup_ok: bool | None,
                   cleanup_error: str | None = None,
                   retry_once_done: bool = False) -> dict[str, Any]:
    """报告成功 ≠ 任务已清理：显式返回 cleanup_ok，失败不重跑同一参数。"""
    out = dict(result)
    out["cleanup_ok"] = bool(cleanup_ok)
    out["cleanup_error"] = cleanup_error
    out["cleanup_retry_once_done"] = bool(retry_once_done)
    if not cleanup_ok:
        out["cleanup_warning"] = "报告已生成但任务清理失败；不得用相同参数重跑掩盖残留"
    return out


# ---------------------------------------------------------------------------
# 6. 单组参数 / 默认参数不得因回测结果回写
# ---------------------------------------------------------------------------
#: 基线哈希由 2026-12-26 生产 S2_PRESET / V5X_LIVE_LIKE_PROFILE 冻结；
#: 变更必须走 CL 并同步更新本表（与 RES-AB-GATES-ENFORCED 同源）。
DEFAULT_PARAM_BASELINE: dict[str, str] = {
    "S2_PRESET": "322376f86b6cd6c0f2fd6f73b23568f879b8808e0c1fb7606d1d97db6617e873",
    "V5X_LIVE_LIKE_PROFILE": "24ea78b104d3edf692f85df842ac51de9991a04e7955d92cdd54514a16a204ca",
}


def _stable_digest(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def default_params_digest() -> dict[str, str]:
    from app.strategies.five_min.indicators import S2_PRESET
    from app.api.routers.backtest import V5X_LIVE_LIKE_PROFILE
    return {"S2_PRESET": _stable_digest(S2_PRESET),
            "V5X_LIVE_LIKE_PROFILE": _stable_digest(V5X_LIVE_LIKE_PROFILE)}


def assert_default_params_immutable() -> dict[str, str]:
    """回测结果不得回写源码默认参数；哈希漂移即阻断（机制 #6）。"""
    got = default_params_digest()
    bad = [k for k, v in DEFAULT_PARAM_BASELINE.items() if got.get(k) != v]
    if bad:
        raise ProtocolError(
            "DEFAULT_PARAMS_MUTATED",
            f"源码默认参数相对冻结基线漂移：{', '.join(bad)}；须走 CL 并显式更新基线")
    return got


# ---------------------------------------------------------------------------
# 7. 实际 K 线取数，不强制交易日历
# ---------------------------------------------------------------------------
def actual_bars_only(bars: Sequence[Any], *, min_bars: int = 1,
                     context: str = "bars") -> list[Any]:
    """以实际闭合 bar 为准；日历只用于调度窗口，不用于结果根数强制校验。

    空窗口返回结构化 NO_HISTORY_DATA，不伪造 bar（机制 #7）。
    """
    out = list(bars or [])
    if len(out) < max(1, int(min_bars)):
        raise ProtocolError("NO_HISTORY_DATA", f"{context} 实际 K 线不足 {min_bars} 根")
    return out


# ---------------------------------------------------------------------------
# 8. 标的目录唯一解析，绝不猜测
# ---------------------------------------------------------------------------
def unique_resolve(query: str, candidates: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """唯一命中才可用；歧义或缺失返回结构化错误，禁止猜月份/交易所（机制 #8）。"""
    hits = [dict(c) for c in (candidates or []) if str(c.get("key", "")).strip()]
    if len(hits) == 0:
        raise ProtocolError("CONTRACT_NOT_FOUND", f"标的目录未找到：{query}")
    if len(hits) > 1:
        raise ProtocolError("CONTRACT_AMBIGUOUS",
                            f"标的「{query}」存在 {len(hits)} 个候选，须显式指定")
    return hits[0]


# ---------------------------------------------------------------------------
# 10. 资金曲线口径纪律
# ---------------------------------------------------------------------------
EQUITY_CURVE_CALIBER = ("static_equity", "dynamic_equity")


def equity_curve_caliber(static_equity: Sequence[Any],
                         dynamic_equity: Sequence[Any]) -> dict[str, Any]:
    """已实现与浮动权益分列，禁止混写成同一条曲线（机制 #10）。"""
    return {
        "primary": "static_equity",
        "static_equity": list(static_equity or []),
        "dynamic_equity": list(dynamic_equity or []),
        "x_axis": "record_order",
        "caliber_disclosed": True,
        "note": "static_equity 为已实现资金变化；dynamic_equity 含持仓浮盈与保证金占用，不得混写",
    }

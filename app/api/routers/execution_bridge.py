# -*- coding: utf-8 -*-
"""P0-2 · 执行桥接 REST —— 供**无限易 PythonGO 侧 QhycBridge** 取单与回报。

背景
----
期货公司（广发）的合规要求：程序化须走**已报备的桌面交易软件**（本方案选用无限易，
免费且无服务费）。因此 qhyc **不再自己连 CTP 柜台**，改为：

    qhyc 策略/反解层/持仓管理/止损（全部保留，一行不改）
        ↓  execution_order 表，status=NEW
    【本模块】对外暴露 pending / claim / report 三个接口
        ↓
    无限易 PythonGO「QhycBridge」轮询取单 → 调用无限易下单 API → 回报写回

三个接口
--------
* ``GET  /execution/bridge/pending``  列出待执行订单（只读，**不认领**）
* ``POST /execution/bridge/claim``    **原子认领**：``UPDATE ... WHERE status='NEW' RETURNING``
* ``POST /execution/bridge/report``   成交/状态回报回写

为什么必须先 claim 再下单
--------------------------
若无限易侧只 GET pending 就下单，两次轮询会拿到同一笔 → **重复下单**。
claim 用单条 SQL 的条件更新保证**只有一个认领者**（rows affected = 1 才算成功），
这是防重复成交的最后一道闸。

为什么不在无限易侧直接改 status
-------------------------------
状态机与幂等规则集中在 qhyc（``persistence.update_status`` 有非法迁移校验），
保持单一事实来源；本模块只是薄薄一层 REST 入口。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

# 注意：鉴权依赖由 app/api/__init__.py 注册时统一注入（这里是 from app.api import _auth
# 会形成循环导入），本文件内不重复声明。
from app.core.db import session_scope

router = APIRouter()

#: 认领后的目标状态（与 execution_runtime.submit_order 一致）
_CLAIMED_STATUS = "SENT"


def _require_enabled() -> None:
    """CL-20261201-07：桥接写入口（claim/report）补实盘门禁。

    此前 claim/report 不校验 EXECUTION_ENABLED，实盘关闭时仍可认领订单、
    伪造成交触发持仓回写。现与 submit_order 一致：EXECUTION_ENABLED != 1 → 503。
    pending（只读）不门禁，实盘关闭时仍需能查看到待执行订单状态。
    """
    from app.core.config import get_settings

    if not get_settings().execution.enabled:
        raise HTTPException(
            503,
            "EXECUTION_ENABLED != 1，实盘通道关闭中，拒绝认领/回报订单。"
            "（仿真验证请显式设置 EXECUTION_BROKER=sim 并开启 EXECUTION_ENABLED）",
        )


class ClaimReq(BaseModel):
    order_id: int = Field(..., gt=0, description="qhyc 订单内部 id（execution_order.id）")
    client_token: Optional[str] = Field(
        None, description="认领方标识，便于事后追溯是谁把这单拿走了")


class ReportReq(BaseModel):
    order_id: int = Field(..., gt=0)
    status: str = Field(..., description="SENT / PARTIAL / FILLED / REJECTED / CANCELED")
    broker_order_id: Optional[str] = None
    filled_lots: int = 0
    avg_price: float = 0.0
    fee: Optional[float] = Field(None, ge=0, description="经纪商实际手续费（元），未提供则保持 unknown")
    fee_source: Literal["actual", "estimated", "unknown"] = Field(
        "unknown", description="actual/estimated/unknown；提供 fee 时默认 actual")
    error: Optional[str] = None


def _report_fee_source(req: ReportReq) -> str:
    """桥报提供费用金额即视为实际费用；显式来源优先，非法值 fail-loud。"""
    source = str(req.fee_source or "unknown").lower()
    if source not in ("actual", "estimated", "unknown"):
        raise ValueError(f"[fail-loud] 非法 fee_source={req.fee_source!r}")
    if req.fee is not None and source == "unknown":
        return "actual"
    return source


# ------------------------------------------------------------------ pending
@router.get("/bridge/pending", tags=["execution-bridge"])
def bridge_pending(limit: int = 20) -> dict:
    """列出待执行订单（status=NEW）。**只读，不认领**。"""
    limit = max(1, min(int(limit), 200))
    with session_scope() as s:
        rows = s.execute(
            text(
                """
                SELECT id, real_symbol, exchange,
                       direction, action, price, lots,
                       multiplier, notional, channel, account
                  FROM execution_order
                 WHERE status = 'NEW'
                 ORDER BY id
                 LIMIT :limit
                """
            ),
            {"limit": limit},
        ).mappings().all()
    return {
        "count": len(rows),
        "orders": [
            {
                "id": int(r["id"]),
                "real_symbol": r["real_symbol"],
                "exchange": r["exchange"],
                "direction": r["direction"],
                "action": r["action"],
                "price": _f(r["price"]),
                "lots": int(r["lots"] or 0),
                "multiplier": _f(r["multiplier"]),
                "notional": _f(r["notional"]),
                "tick": 0.0,   # execution_order 无 tick 列；如需请从 dim_variety 关联
                "channel": r["channel"],
                "account": r["account"],
            }
            for r in rows
        ],
    }


# ------------------------------------------------------------------ claim
@router.post("/bridge/claim", tags=["execution-bridge"])
def bridge_claim(req: ClaimReq) -> dict:
    """原子认领一笔 NEW 订单。

    返回 ``claimed=True`` 的调用方**才允许下单**；
    ``claimed=False`` 表示这单已被别人（另一个网关实例 / 另一台终端）抢走或被 abiotic
    改变状态 → **必须放弃**，否则就是重复下单。

    ⚠ 2026-10-28 修复（缺陷 T）：原先只校验 ``status = 'NEW'``，不校验
    ``retry_count``。而 ``execution_runtime.submit_order`` 的「已提交未确认」闸正是
    靠 ``retry_count`` 递增实现的（persistence.mark_submit_attempt，复用 DDL 030 已有列）。
    于是：订单提交后超时、状态仍停在 NEW 时，无限易侧可以**再次 claim 并重复下单**。
    现加上 ``COALESCE(retry_count, 0) = 0``，与提交侧的闸门对齐。
    """
    _require_enabled()
    with session_scope() as s:
        row = s.execute(
            text(
                """
                UPDATE execution_order
                   SET status = :dst,
                       updated_at = now()
                 WHERE id = :id
                   AND status = 'NEW'
                   AND COALESCE(retry_count, 0) = 0
                RETURNING id, real_symbol, exchange, direction, action,
                          price, lots, multiplier
                """
            ),
            {"id": req.order_id, "dst": _CLAIMED_STATUS},
        ).mappings().first()

        if row is None:
            # 抢不到：查一下当前状态与提交次数，给调用方一个可诊断的理由
            cur = s.execute(
                text("SELECT status, COALESCE(retry_count, 0) "
                     "FROM execution_order WHERE id = :id"),
                {"id": req.order_id},
            ).first()
            if cur is None:
                raise HTTPException(status_code=404, detail=f"订单不存在：{req.order_id}")
            status, retries = cur[0], int(cur[1] or 0)
            if status == "NEW" and retries > 0:
                # 已提交过但仍停在 NEW：提交后未确认/超时，绝不能再认领下单。
                reason = (f"订单已提交 {retries} 次但状态仍为 NEW（提交后未确认或超时），"
                          f"拒绝再次认领以免重复下单；请先 reconcile 确认真实状态")
            else:
                reason = f"订单当前状态 {status}，不是 NEW（已被认领或已终结）"
            return {
                "claimed": False,
                "order_id": req.order_id,
                "status": status,
                "retry_count": retries,
                "reason": reason,
            }

        rec = dict(row)
    return {
        "claimed": True,
        "order_id": int(rec["id"]),
        "order": {
            "id": int(rec["id"]),
            "real_symbol": rec["real_symbol"],
            "exchange": rec["exchange"],
            "direction": rec["direction"],
            "action": rec["action"],
            "price": _f(rec["price"]),
            "lots": int(rec["lots"] or 0),
            "multiplier": _f(rec["multiplier"]),
        },
    }


# ------------------------------------------------------------------ report
@router.post("/bridge/report", tags=["execution-bridge"])
def bridge_report(req: ReportReq) -> dict:
    """无限易侧回报成交/拒单/撤单结果。

    状态迁移仍走 ``persistence.update_status`` 的校验（非法迁移会被拦住并 400），
    成交明细写 ``execution_fill``。

    ★ 持仓回写：2026-11-08 订正（CL-20261108-26）
    ------------------------------------------------
    旧注释写「持仓由 ``upsert_position`` 维护」——**代码从未做过这件事**。
    真实情况是：本接口只落 ``execution_fill``，``execution_position`` 一直没人写，
    于是「桥报成交 / 台账不动」静默漂移了很久。

    现在持仓回写统一收口到 :mod:`app.execution.position_sync`，开关
    ``position_sync_enabled`` **默认 false**（用户拍板暂时不做）。因此：
      * 开关关闭（当前）：成交照常记账，响应里 ``position_sync.applied=false``
        并给出原因 —— **是可观测的「未同步」，不是假装成功**；
      * 开关开启（后期）：成交后滚动 ``execution_position``。
    """
    _require_enabled()
    # 延迟导入：避免在中途依赖循环（persistence 用 app.core.db）
    from app.execution import persistence

    order = persistence.get_order(req.order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单不存在：{req.order_id}")

    status = (req.status or "").upper()
    # DRYRUN 只留痕，不改状态（无限易侧演练时用）
    if status == "DRYRUN":
        return {"ok": True, "order_id": req.order_id, "action": "logged_only",
                "note": "dryRun 回报，未改动订单状态"}

    try:
        persistence.update_status(
            req.order_id,
            status,
            broker_order_id=req.broker_order_id,
            error=req.error,
        )
    except persistence.ExecutionStateError as e:
        # 非法迁移：多半是晚到的旧回报，按幂等处理而非报错（避免刷屏 500）
        return {"ok": False, "order_id": req.order_id, "action": "skipped",
                "reason": f"状态迁移被拒（幂等）：{e}"}

    fill_warning = None
    sync_result: dict[str, Any] = {"applied": False, "reason": "no_fill"}
    if status in ("PARTIAL", "FILLED") and req.filled_lots > 0:
        # save_fill 要求显式 broker_fill_id（UNIQUE(order_id, broker_fill_id) 做幂等）；
        # 无限易侧若未提供成交号，用 broker_order_id + 手数+均价合成，保证重复推送不重复记账。
        fid = req.broker_order_id or "unknown"
        broker_fill_id = "{0}#{1}@{2}".format(fid, req.filled_lots, req.avg_price)
        from datetime import datetime, timezone

        try:
            persistence.save_fill(
                order_id=req.order_id,
                broker_fill_id=broker_fill_id,
                fill_ts=datetime.now(timezone.utc),
                fill_price=Decimal(str(req.avg_price)),
                fill_lots=req.filled_lots,
                fee=Decimal(str(req.fee)) if req.fee is not None else None,
                fee_source=_report_fee_source(req),
            )
        except Exception as e:
            fill_warning = "成交明细未落 execution_fill：{0!r}".format(e)
            return {"ok": False, "order_id": req.order_id, "action": "status_only",
                    "warning": fill_warning,
                    "position_sync": {"applied": False, "reason": "fill_not_saved"}}

        # 成交已可靠落库之后才允许动持仓 —— 顺序不能反：持仓是成交的派生，
        # 成交都没记上就改持仓，等于凭一个没落地的回报改了台账。
        from app.execution import position_sync

        sync_result = position_sync.sync_from_fill(
            real_symbol=str(order.get("real_symbol") or ""),
            action=str(order.get("action") or ""),
            direction=str(order.get("direction") or ""),
            fill_lots=int(req.filled_lots),
            fill_price=float(req.avg_price) if req.avg_price else None,
            channel=str(order.get("channel") or "SIM"),
            account=order.get("account"),
        ).as_dict()

    return {"ok": True, "order_id": req.order_id, "action": "updated", "status": status,
            "fill_warning": fill_warning, "position_sync": sync_result}


# ------------------------------------------------------------------ health
@router.get("/bridge/health", tags=["execution-bridge"])
def bridge_health() -> dict:
    from app.execution.position_sync import status as position_sync_status

    with session_scope() as s:
        pending = s.execute(
            text("SELECT count(*) FROM execution_order WHERE status = 'NEW'")
        ).scalar() or 0
        open_rows = s.execute(
            text("SELECT count(*) FROM execution_order WHERE status IN ('SENT','PARTIAL')")
        ).scalar() or 0
    return {
        "channel": "INFINITRADER",
        "healthy": True,
        "pending": int(pending),
        "in_flight": int(open_rows),
        "position_sync": position_sync_status(),
        "note": "qhyc 侧桥接就绪；下一环是无限易 PythonGO 侧 QhycBridge 轮询",
    }


def _f(v: Any) -> Optional[float]:
    """Decimal/None → float，便于 JSON 序列化。"""
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

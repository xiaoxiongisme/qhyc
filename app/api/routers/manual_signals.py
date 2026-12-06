# -*- coding: utf-8 -*-
"""CL-20261206-07：人工信号设置、固定口令、记录上传与公开一次性回执页。"""
from __future__ import annotations

import base64
import binascii
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.core.db import session_scope
from app.core.security import verify_api_key
from app.strategies.five_min import manual

router = APIRouter()
public_router = APIRouter()
_auth = [Depends(verify_api_key)]


class SettingIn(BaseModel):
    enabled: bool | None = None
    public_base_url: str | None = None
    capital: float | None = Field(None, gt=0)
    risk_budget: float | None = Field(None, gt=0)
    margin_cap: float | None = Field(None, gt=0)
    margin_rate: float | None = Field(None, gt=0, le=1)
    slip_ticks: float | None = Field(None, ge=0)


class RecordIn(BaseModel):
    signal_id: int
    request_id: str = Field(min_length=1, max_length=128)
    kind: str
    occurred_at: datetime
    lots: int = Field(gt=0)
    price: float = Field(gt=0)
    source: str
    fee: float | None = Field(None, ge=0, description="本次成交总费用（元），非每手；未提供则按未知处理")
    attachment_path: str | None = None
    note: str | None = Field(None, max_length=1000)


class CommandIn(BaseModel):
    action: str
    signal_id: int | None = None
    reply: str | None = None
    token: str | None = None


def _error(exc: Exception, status: int = 400) -> HTTPException:
    return HTTPException(status_code=status, detail=str(exc)[:300])


@router.get("/manual/setting", dependencies=_auth)
def get_setting() -> dict[str, Any]:
    with session_scope() as s:
        return manual.get_setting(s)


@router.patch("/manual/setting", dependencies=_auth)
def patch_setting(body: SettingIn) -> dict[str, Any]:
    try:
        with session_scope() as s:
            return manual.update_setting(s, **body.model_dump(exclude_none=True))
    except Exception as exc:
        raise _error(exc) from exc


@router.get("/manual/signals", dependencies=_auth)
def list_signals(day: str | None = None, limit: int = 100) -> dict[str, Any]:
    if not 1 <= limit <= 500:
        raise HTTPException(400, "limit必须位于1..500")
    where, params = "", {"limit": limit}
    if day:
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(400, "day格式应为YYYY-MM-DD") from exc
        where, params["day"] = " WHERE trade_date=:day", day
    with session_scope() as s:
        rows = [dict(r) for r in s.execute(text(
            "SELECT id,signal_key,trade_date,symbol,real_symbol,side,lots,entry_px,stop_px,"
            "status,reply,bar_ts,expires_at,reply_at,push_attempts,last_error,created_at "
            "FROM manual_trading.signal" + where + " ORDER BY id DESC LIMIT :limit"),
            params).mappings()]
        positions = [dict(r) for r in s.execute(text(
            "SELECT * FROM manual_trading.position ORDER BY id DESC LIMIT 100")).mappings()]
    return {"signals": rows, "positions": positions}


@router.post("/manual/commands", dependencies=_auth)
def command(body: CommandIn) -> dict[str, Any]:
    """WorkBuddy/自动化固定口令入口；移动端优先使用消息中的一次性回执链接。"""
    try:
        with session_scope() as s:
            if body.action == "reply":
                if not body.token or not body.reply:
                    raise ValueError("reply需要token与reply")
                return {"status": manual.reply(s, body.token, body.reply)}
            if body.action == "status":
                return manual.get_setting(s)
            if body.action == "expire":
                return {"expired": manual.expire_stale(s)}
            raise ValueError("action仅支持reply/status/expire")
    except Exception as exc:
        raise _error(exc) from exc


@router.post("/manual/records", dependencies=_auth)
def create_record(body: RecordIn) -> dict[str, Any]:
    try:
        with session_scope() as s:
            return manual.record_execution(s, **body.model_dump())
    except Exception as exc:
        raise _error(exc) from exc


class UploadIn(BaseModel):
    signal_id: int
    request_id: str = Field(min_length=1, max_length=128)
    kind: str
    occurred_at: datetime
    lots: int = Field(gt=0)
    price: float = Field(gt=0)
    fee: float | None = Field(None, ge=0, description="本次成交总费用（元），非每手；未提供则按未知处理")
    source: str = "screenshot"
    note: str | None = Field(None, max_length=1000)
    filename: str = Field(min_length=1, max_length=200)
    data_base64: str = Field(min_length=4, max_length=7_000_000)


@router.post("/manual/records/upload", dependencies=_auth)
def upload_record(body: UploadIn) -> dict[str, Any]:
    """截图/CSV以base64 JSON上传；不执行内容，原文件名不进入存储路径。"""
    ext = Path(body.filename).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".csv"}:
        raise HTTPException(400, "仅支持PNG/JPG/WebP/CSV")
    try:
        raw = base64.b64decode(body.data_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(400, "base64内容非法") from exc
    if not raw or len(raw) > 5 * 1024 * 1024:
        raise HTTPException(400, "文件不能为空且不得超过5MB")
    root = Path("/app/runtime/manual_records")
    if not root.parent.is_dir():
        root = Path("runtime/manual_records")
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{uuid.uuid4().hex}{ext}"
    target.write_bytes(raw)
    try:
        with session_scope() as s:
            result = manual.record_execution(
                s, signal_id=body.signal_id, request_id=body.request_id, kind=body.kind,
                occurred_at=body.occurred_at, lots=body.lots, price=body.price, fee=body.fee,
                source=body.source, attachment_path=str(target), note=body.note)
        # 幂等命中时 record_execution 返回既有记录，本次刚写的文件无人引用 → 清理孤儿。
        # 删除失败只告警，不影响已成功落库的业务结果（CL-20261206-13）。
        recorded_path = result.get("attachment_path")
        if recorded_path and str(recorded_path) != str(target):
            try:
                target.unlink(missing_ok=True)
            except OSError as exc:  # noqa: BLE001
                logger.warning(f"[manual] 孤儿附件清理失败 {target}: {exc}")
        return result
    except Exception:
        target.unlink(missing_ok=True)
        raise


def _reply_lookup(session, token: str):
    try:
        return manual.lookup_reply(session, token), None
    except Exception as exc:
        return None, str(exc)


@public_router.get("/manual/reply/{token}", response_class=HTMLResponse)
def reply_page(token: str):
    with session_scope() as s:
        try:
            body, _ = manual.reply_page(s, token)
            return HTMLResponse(body, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        except Exception as exc:
            return HTMLResponse(manual.reply_html(title="回执不可用", message=str(exc)),
                                status_code=410, headers={"Cache-Control": "no-store"})


@public_router.post("/manual/reply/{token}", response_class=HTMLResponse)
async def reply_submit(token: str, request: Request):
    # 表单只依赖高熵一次性token；不读Cookie，不提供任何GET写入副作用。
    try:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        choice = form.get("reply", "")
        with session_scope() as s:
            manual.reply(s, token, choice)
        msg = {"PLACED": "已记录：已挂单。未确认成交前继续占用信号额度。",
               "FILLED": "已记录：已成交。先按参考限价代理持仓，请上传成交记录修正。",
               "SKIPPED": "已记录：不执行，信号额度已释放。",
               "NOT_SEEN": "已记录：未看到，信号额度已释放。"}[choice]
        return HTMLResponse(manual.reply_html(title="回执已记录", message=msg),
                            headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return HTMLResponse(manual.reply_html(title="回执未记录", message=str(exc)),
                            status_code=400, headers={"Cache-Control": "no-store"})


@public_router.get("/manual/reply/{token}/status")
def reply_status(token: str):
    with session_scope() as s:
        row, err = _reply_lookup(s, token)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=410)
    return {"ok": True, "signal_id": row["id"], "symbol": row["symbol"],
            "status": row["status"], "expires_at": row["expires_at"]}

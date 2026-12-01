"""登录鉴权端点（CL-20261201-01 · 安全审查 H1+H2）。

前端看板不再打包 ``VITE_API_KEY``（密钥曾泄露进浏览器 bundle），改为：
  1. 用户在前端输入 API Key；
  2. POST /auth/login 校验后签发 httpOnly 会话 Cookie；
  3. 后续同源请求自动携带 Cookie，由 ``verify_api_key`` 放行。

密钥只存服务端，永不落前端构建产物。
"""
from __future__ import annotations

from fastapi import APIRouter, Response
from pydantic import BaseModel

from app.core.security import SESSION_COOKIE, _SESSION_TTL_SEC, login_with_key

router = APIRouter()


class LoginReq(BaseModel):
    api_key: str


class LoginResp(BaseModel):
    ok: bool = True
    ttl_seconds: int = _SESSION_TTL_SEC


@router.post("/login", response_model=LoginResp)
def login(body: LoginReq, response: Response) -> LoginResp:
    token = login_with_key(body.api_key)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="strict",
        secure=False,          # 内网 http 部署；如需 https 再置 True
        max_age=_SESSION_TTL_SEC,
        path="/",
    )
    return LoginResp(ttl_seconds=_SESSION_TTL_SEC)

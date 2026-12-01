"""
API 安全层（评估文档 §8.1 / P0#3：API 鉴权中间件 + 替换占位符 Key）

提供 ``verify_api_key`` 鉴权依赖，供路由以 ``Depends`` 挂载。

鉴权模型（CL-20261201-01 整改，安全审查 H1+H2）：
- **fail-closed**：部署侧未配置真实 ``INTEGRATION_API_KEY`` 时，除 ``/health``
  与静态看板外的所有路由**拒绝**（503），不再「未配置即放行」。这是对旧
  「守卫式放行」的彻底整改——旧行为等价于「忘了配 key = 全站裸奔」。
- **双通道凭证**：
  1. ``X-API-Key`` 请求头（供无限易 PythonGO 等非浏览器客户端，向后兼容）；
  2. ``qhyc_session`` httpOnly Cookie（供浏览器看板，密钥不落前端 bundle）。
  二者任一有效即放行。
- **会话**：登录端点 ``/auth/login`` 校验 API key 后签发随机 session token，
  写入 httpOnly Cookie；会话存内存、带 TTL 与容量上限（重启即失效，符合
  单机部署现状，无外部会话存储依赖）。

参考：评估文档 §8.1。
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time

from fastapi import HTTPException, Request, Security
from fastapi.security import APIKeyHeader

from app.core.config import get_settings

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

# 视为「未启用鉴权」的占位符清单（含历史遗留占位符，避免把已知弱值当真密钥强制）
_PLACEHOLDER_KEYS = {
    "", "changeme", "your-api-key-here", "FILL_ME_IN", "placeholder",
    "dev_placeholder", "dev_placeholder_change_before_m5",
}

# 会话 Cookie 名与 TTL/容量（CL-20261201-01）
SESSION_COOKIE = "qhyc_session"
_SESSION_TTL_SEC = 8 * 3600          # 8 小时
_SESSION_MAX = 256                   # 会话数上限（防内存膨胀）
_sessions: dict[str, float] = {}     # token -> 过期 epoch 秒
_sessions_lock = threading.Lock()


def auth_enabled() -> bool:
    """部署侧是否配置了真实 API Key（对外暴露，供 main.py 决定 /docs 是否开放）。"""
    key = (get_settings().env.INTEGRATION_API_KEY or "").strip()
    return key not in _PLACEHOLDER_KEYS


# 兼容旧名（内部使用）
_auth_enabled = auth_enabled


def _expected_key() -> str:
    return (get_settings().env.INTEGRATION_API_KEY or "").strip()


def _issue_session() -> str:
    """签发一个 session token 并登记过期时间（返回 token）。"""
    global _sessions
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _sessions_lock:
        # 惰性清理过期项 + 容量上限（淘汰最旧）
        _sessions = {k: v for k, v in _sessions.items() if v > now}
        if len(_sessions) >= _SESSION_MAX:
            oldest = sorted(_sessions.items(), key=lambda kv: kv[1])[: len(_sessions) - _SESSION_MAX + 1]
            for k, _ in oldest:
                _sessions.pop(k, None)
        _sessions[token] = now + _SESSION_TTL_SEC
    return token


def verify_session_token(token: str | None) -> bool:
    """校验会话 token（常量时间 + 过期判定）。无效返回 False。"""
    if not token:
        return False
    now = time.time()
    with _sessions_lock:
        exp = _sessions.get(token)
        if exp is None:
            return False
        if exp <= now:
            _sessions.pop(token, None)
            return False
    return True


def _constant_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


async def verify_api_key(request: Request, key: str | None = Security(_api_key_header)) -> None:
    """API Key 鉴权依赖（fail-closed）。

    放行条件（任一满足）：
      * 请求头 ``X-API-Key`` 与部署侧 key 常量时间匹配；
      * 会话 Cookie ``qhyc_session`` 为有效 session token。
    未配置真实 key 时，一律拒绝（503，提示需配置 INTEGRATION_API_KEY）。
    """
    if not auth_enabled():
        raise HTTPException(
            status_code=503,
            detail="API 鉴权未配置（INTEGRATION_API_KEY 缺失或为占位符）",
        )
    expected = _expected_key()

    # 通道 1：请求头
    if key is not None and _constant_time_eq(key, expected):
        return

    # 通道 2：会话 Cookie
    cookie_token = request.cookies.get(SESSION_COOKIE)
    if verify_session_token(cookie_token):
        return

    raise HTTPException(status_code=403, detail="Invalid or missing API Key")


def login_with_key(candidate: str | None) -> str:
    """登录校验：candidate 匹配部署 key 则签发 session token，否则抛 401。

    返回 session token；调用方负责把它写入 httpOnly Cookie。
    """
    if not auth_enabled():
        raise HTTPException(
            status_code=503,
            detail="API 鉴权未配置（INTEGRATION_API_KEY 缺失或为占位符）",
        )
    if candidate is None or not _constant_time_eq(candidate, _expected_key()):
        raise HTTPException(status_code=401, detail="Invalid API Key")
    return _issue_session()

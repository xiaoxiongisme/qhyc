# -*- coding: utf-8 -*-
"""API Key 鉴权验收（CL-20261201-01 整改：fail-closed + 会话 Cookie）。

覆盖分支：
  * 占位符 key（未配置）  → 一律 503（不再放行，杜绝"忘配 key = 裸奔"）
  * 真实 key + 缺头缺 Cookie → 403
  * 真实 key + 错误头值      → 403
  * 真实 key + 正确头值      → 放行（None，不抛异常）
  * 真实 key + 有效会话 Cookie → 放行
  * 会话过期/伪造 Cookie      → 403
  * login_with_key：正确 key 签发 session；错误 key 401；未配置 503

派生契约：
  * auth_enabled() 对占位符清单判定 False、真实 key True
  * 鉴权启用后 /docs 与 /openapi.json 自动隐藏
"""
from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import HTTPException

from app.core import security
from app.core.security import (
    SESSION_COOKIE,
    auth_enabled,
    login_with_key,
    verify_api_key,
    verify_session_token,
)

REAL_KEY = "unit_test_real_key_32bytes_min_len"


class _FakeEnv:
    def __init__(self, key: str) -> None:
        self.INTEGRATION_API_KEY = key


class _FakeSettings:
    def __init__(self, key: str) -> None:
        self.env = _FakeEnv(key)


class _FakeRequest:
    def __init__(self, cookies: dict | None = None) -> None:
        self.cookies = cookies or {}


def _set_key(monkeypatch, value: str) -> None:
    monkeypatch.setattr(security, "get_settings", lambda: _FakeSettings(value))


def _call(key, cookies: dict | None = None):
    return asyncio.run(verify_api_key(_FakeRequest(cookies), key))


# --- 1) 占位符 ⇒ 503（fail-closed，不再放行） --------------------------------

@pytest.mark.parametrize(
    "placeholder",
    ["", "changeme", "your-api-key-here", "FILL_ME_IN", "placeholder",
     "dev_placeholder", "dev_placeholder_change_before_m5"],
)
def test_placeholder_key_fails_closed(monkeypatch, placeholder):
    _set_key(monkeypatch, placeholder)
    assert auth_enabled() is False
    with pytest.raises(HTTPException) as ei:
        _call(None)
    assert ei.value.status_code == 503
    # 即便带了头也拒绝（未配置即拒绝）
    with pytest.raises(HTTPException) as ei:
        _call("whatever")
    assert ei.value.status_code == 503


# --- 2) 真实 key 的 header 分支 ----------------------------------------------

def test_real_key_missing_all_raises_403(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    assert auth_enabled() is True
    with pytest.raises(HTTPException) as ei:
        _call(None)
    assert ei.value.status_code == 403


def test_real_key_wrong_value_raises_403(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    with pytest.raises(HTTPException) as ei:
        _call(REAL_KEY + "_wrong")
    assert ei.value.status_code == 403


def test_real_key_correct_passes(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    assert _call(REAL_KEY) is None  # 放行：不抛异常


def test_real_key_trailing_space_treated_as_placeholder_family(monkeypatch):
    _set_key(monkeypatch, "   ")
    assert auth_enabled() is False


# --- 3) 会话 Cookie 分支 ------------------------------------------------------

def test_login_issues_valid_session(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    token = login_with_key(REAL_KEY)
    assert token
    assert verify_session_token(token) is True
    # 用该 Cookie 走 verify_api_key 应放行
    assert _call(None, cookies={SESSION_COOKIE: token}) is None


def test_login_wrong_key_401(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    with pytest.raises(HTTPException) as ei:
        login_with_key(REAL_KEY + "_wrong")
    assert ei.value.status_code == 401


def test_login_unconfigured_503(monkeypatch):
    _set_key(monkeypatch, "")
    with pytest.raises(HTTPException) as ei:
        login_with_key("whatever")
    assert ei.value.status_code == 503


def test_forged_cookie_rejected(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    with pytest.raises(HTTPException) as ei:
        _call(None, cookies={SESSION_COOKIE: "forged_token"})
    assert ei.value.status_code == 403


def test_expired_session_rejected(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    token = login_with_key(REAL_KEY)
    # 直接把过期时间改到过去
    with security._sessions_lock:
        security._sessions[token] = time.time() - 1
    assert verify_session_token(token) is False
    with pytest.raises(HTTPException) as ei:
        _call(None, cookies={SESSION_COOKIE: token})
    assert ei.value.status_code == 403


# --- 4) 派生契约：鉴权启用后文档自动隐藏 -------------------------------------

def test_docs_hidden_when_auth_enabled(monkeypatch):
    _set_key(monkeypatch, REAL_KEY)
    from app.main import create_app

    app = create_app()
    assert app.docs_url is None
    assert app.openapi_url is None


def test_docs_visible_when_auth_disabled(monkeypatch):
    _set_key(monkeypatch, "dev_placeholder")
    from app.main import create_app

    app = create_app()
    assert app.docs_url == "/docs"
    assert app.openapi_url == "/openapi.json"

"""broker_http 网关客户端契约测试（CL-20261203-02/10/11）。

锁定三个历史缺陷：
  1. H1：base_url 环境变量名不一致（BROKER_HTTP_BASE_URL vs EXECUTION_BROKER_BASE_URL）
     导致真实网关下单发不出去——现统一为标准名 + 旧名兼容回退；
  2. M11：submit 把 5xx 网关错误与「明确拒单」混为一谈（都归 REJECT 终态）——
     5xx 应归 TIMEOUT_UNKNOWN 走查单，因订单可能已受理；
  3. M12：query_order 无超时/网络异常处理，会裸抛打断回查——现捕获并返回可重试 UNKNOWN。
"""
from __future__ import annotations

import pytest

pytest.importorskip("httpx")  # httpx 为容器内依赖，本地缺失则整体 skip

from app.execution import broker_http


class _Resp:
    def __init__(self, status_code, text="", json_obj=None):
        self.status_code = status_code
        self.text = text
        self._json = json_obj

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


# ---------- H1：base_url 变量名 ----------
def test_base_url_reads_standard_env(monkeypatch):
    monkeypatch.setenv("EXECUTION_BROKER_BASE_URL", "http://gw:8770/")
    monkeypatch.delenv("BROKER_HTTP_BASE_URL", raising=False)
    assert broker_http._base_url() == "http://gw:8770"


def test_base_url_legacy_fallback(monkeypatch):
    """旧名仍可回退（兼容已部署环境），但新名优先。"""
    monkeypatch.delenv("EXECUTION_BROKER_BASE_URL", raising=False)
    monkeypatch.setenv("BROKER_HTTP_BASE_URL", "http://old:8770/")
    import warnings
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        assert broker_http._base_url() == "http://old:8770"
    assert any("deprecated" in str(x.message) for x in w)


def test_base_url_missing_fails_loud(monkeypatch):
    monkeypatch.delenv("EXECUTION_BROKER_BASE_URL", raising=False)
    monkeypatch.delenv("BROKER_HTTP_BASE_URL", raising=False)
    import pytest
    with pytest.raises(broker_http.BrokerUnavailable):
        broker_http._base_url()


# ---------- M11：submit 5xx 归 TIMEOUT_UNKNOWN ----------
def test_submit_5xx_is_timeout_unknown(monkeypatch):
    monkeypatch.setattr(broker_http, "_base_url", lambda: "http://gw")
    monkeypatch.setattr(broker_http.httpx, "post",
                        lambda *a, **k: _Resp(502, text="bad gateway"))
    r = broker_http.submit({"x": 1})
    assert r["state"] == "TIMEOUT_UNKNOWN"
    assert "5xx" in r["detail"]


def test_submit_4xx_is_reject(monkeypatch):
    monkeypatch.setattr(broker_http, "_base_url", lambda: "http://gw")
    monkeypatch.setattr(broker_http.httpx, "post",
                        lambda *a, **k: _Resp(400, text="invalid order"))
    r = broker_http.submit({"x": 1})
    assert r["state"] == "REJECT"
    assert r["http_status"] == 400


# ---------- M12：query_order 超时/网络异常 ----------
def test_query_order_timeout_returns_unknown(monkeypatch):
    monkeypatch.setattr(broker_http, "_base_url", lambda: "http://gw")
    import httpx
    def _timeout(*a, **k):
        raise httpx.TimeoutException("timeout")
    monkeypatch.setattr(broker_http.httpx, "get", _timeout)
    r = broker_http.query_order("bid-1")
    assert r["state"] == "TIMEOUT_UNKNOWN"


def test_query_order_5xx_returns_unknown(monkeypatch):
    monkeypatch.setattr(broker_http, "_base_url", lambda: "http://gw")
    monkeypatch.setattr(broker_http.httpx, "get",
                        lambda *a, **k: _Resp(500, text="boom"))
    r = broker_http.query_order("bid-1")
    assert r["state"] == "TIMEOUT_UNKNOWN"


def test_query_order_404_is_not_found(monkeypatch):
    monkeypatch.setattr(broker_http, "_base_url", lambda: "http://gw")
    monkeypatch.setattr(broker_http.httpx, "get",
                        lambda *a, **k: _Resp(404))
    r = broker_http.query_order("bid-x")
    assert r["state"] == "NOT_FOUND"

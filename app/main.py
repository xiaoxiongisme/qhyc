"""
FastAPI 入口（M1–M5）
- ROLE=api 时启动 Web 服务（含 M5 React 看板静态托管）
- ROLE=scheduler 时仅调度（参见 app.scheduler）
- ROLE=all 时两者一起跑（开发态）
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api import api_router
from app.core.config import get_settings
from app.core.db import get_engine, session_scope
from app.core.logging import logger, setup_logging

WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    settings = get_settings()
    logger.info(
        f"[main] startup version={__version__} role={settings.env.ROLE} "
        f"db_host={settings.env.POSTGRES_HOST}"
    )
    # 启动时校验 DB 连通
    try:
        with get_engine().connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        logger.info("[main] DB connection ok")
        # ★ P2-2 / CL-20261108-10：启动参数快照（先写、独立事务）。
        #   与 sync_symbols 分开两个 session_scope，避免品种同步失败时把快照一起回滚。
        #   record_config_snapshot 内部失败只告警；「快照没写」由守卫
        #   OPS-CONFIG-SNAPSHOT-FRESH 报 FAIL，不是静默失效。
        from app.core.bootstrap import sync_symbols
        from app.core.config_snapshot import record_config_snapshot

        with session_scope() as s:
            record_config_snapshot(s, role=settings.env.ROLE or "api")
        with session_scope() as s:
            sync_symbols(s)
        # CL-20261205-06：启动恢复必须真实接线。SIM 订单簿由 scheduler 持有，
        # API 角色会按策略跳过；真实网关则在 API 启动时回查未终态订单。
        from app.execution.execution_runtime import recover_on_startup

        recovered = recover_on_startup(role=settings.env.ROLE or "api")
        logger.info(f"[main] execution startup recovery processed={recovered}")
    except Exception as e:
        logger.error(f"[main] startup initialization failed: {e}")
    # ★ 2026-11-06 接线：网关模式 fail-loud（此前 log_mode_once 无任何调用方
    #   → 启动时不打印网关模式，"误把仿真当实盘"无从发现）。
    try:
        from app.execution.broker import log_mode_once

        log_mode_once()
    except Exception as exc:  # noqa: BLE001 —— 打印失败不阻断启动
        logger.warning(f"[main] 网关模式打印失败（已忽略，不阻断启动）: {exc}")
    yield
    logger.info("[main] shutdown")


def create_app() -> FastAPI:
    # 鉴权启用后自动隐藏交互式文档与 openapi 清单：未启用时保持开放，便于本地开发。
    # 与 verify_api_key 同源判据（真实 key ⇒ 隐藏），避免"配了 key 却仍把接口清单公开"。
    from app.core.security import auth_enabled

    _docs_on = not auth_enabled()
    app = FastAPI(
        title="期货预测平台 API",
        version=__version__,
        description="国内期货涨跌预测平台（M1 数据层 + M2/M3 预测引擎 + M4 回测 + M5 看板）",
        lifespan=lifespan,
        docs_url="/docs" if _docs_on else None,
        redoc_url="/redoc" if _docs_on else None,
        openapi_url="/openapi.json" if _docs_on else None,
    )
    # API 路由优先注册
    app.include_router(api_router)

    @app.get("/api-info")
    def api_info():
        return {
            "service": "qhyc",
            "version": __version__,
            "milestone": "M5",
            "caliber": get_settings().yaml.backtest.label_metric,
            "docs": "/docs",
            "dashboard": "/",
        }

    # M5：React 看板静态托管（注册在 API 路由之后，兜底 catch-all）
    if WEB_DIST.is_dir():
        app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(WEB_DIST / "index.html")

        logger.info("[main] dashboard static mounted from web/dist")
    else:

        @app.get("/", include_in_schema=False)
        def root():
            return {
                "service": "qhyc",
                "version": __version__,
                "milestone": "M5",
                "docs": "/docs",
                "note": "看板未构建（web/dist 不存在）",
            }

    return app


app = create_app()


def main():
    """uvicorn 入口（容器内调用）"""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.env.API_HOST,
        port=settings.env.API_PORT,
        log_level=settings.log_level.lower(),
        reload=False,
    )


if __name__ == "__main__":
    main()
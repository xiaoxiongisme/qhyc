"""FastAPI 路由聚合（M1 + M2 预测）"""
from fastapi import APIRouter, Depends

from app.api.routers import (
    anomalies,
    auth,        # 登录鉴权（CL-20261201-01：前端改会话 Cookie，密钥不落 bundle）
    backtest,
    blindspot,   # 少数面发现（L0 阅读线索，独立只读 schema；CL-20261116-01）
    bars,
    calendar,
    dashboard,
    execution,   # P0-1 执行反解层
    execution_bridge,   # P0-2 执行桥接（供无限易 PythonGO 取单/回报）
    fundamentals,  # 基本面记录模块只读区间 API（CL-20261230-03，独立影子 schema）
    fusion,      # 融合策略推送留痕（防漏看回查）
    health,
    imports,
    manual_signals,
    ingest,
    pipeline,    # M8 决策链路容器化
    position,    # §18.4/§18.5 M6a
    predict,
    risk_gate,   # P0 盘前门 / P1 离场 / P2 品种减法（迁移 044）
    scheduled_tasks,  # 2026-10-14 定时任务字典/流水查询（迁移 043）
    symbols,
    tasks,
)
from app.core.security import verify_api_key

api_router = APIRouter()

# 鉴权依赖（评估文档 §8.1，CL-20261201-01 改为 fail-closed）：
# 除 health 与 /auth/login 外所有路由统一校验；未配置真实 key 时拒绝（不再放行）。
_auth = [Depends(verify_api_key)]

api_router.include_router(health.router, prefix="", tags=["health"])  # 健康检查保持开放
# 登录端点保持开放（本身是鉴权入口，不挂 _auth）
api_router.include_router(auth.router, prefix="/auth", tags=["auth"])
# CL-20261206-07：公开页只靠高熵一次性token鉴权；设置/口令/记录仍走API Key。
api_router.include_router(manual_signals.public_router, prefix="", tags=["manual-reply"])
api_router.include_router(manual_signals.router, prefix="", tags=["manual-signals"], dependencies=_auth)
api_router.include_router(symbols.router, prefix="/symbols", tags=["symbols"], dependencies=_auth)
api_router.include_router(bars.router, prefix="/bars", tags=["bars"], dependencies=_auth)
api_router.include_router(ingest.router, prefix="/ingest", tags=["ingest"], dependencies=_auth)
api_router.include_router(anomalies.router, prefix="/anomalies", tags=["anomalies"], dependencies=_auth)
api_router.include_router(calendar.router, prefix="/calendar", tags=["calendar"], dependencies=_auth)
api_router.include_router(imports.router, prefix="/imports", tags=["imports"], dependencies=_auth)
api_router.include_router(tasks.router, prefix="/tasks", tags=["tasks"], dependencies=_auth)
api_router.include_router(predict.router, prefix="/predict", tags=["predict"], dependencies=_auth)
api_router.include_router(backtest.router, prefix="/backtest", tags=["backtest"], dependencies=_auth)
api_router.include_router(dashboard.router, prefix="/dashboard", tags=["dashboard"], dependencies=_auth)
api_router.include_router(position.router, prefix="", tags=["position"], dependencies=_auth)  # §18.4/§18.5 M6a
api_router.include_router(fusion.router, prefix="", tags=["fusion"], dependencies=_auth)
# P0-1 执行反解层（docs/PRD_P0-1_执行反解层_20261002.md）
api_router.include_router(execution.router, prefix="/execution", tags=["execution"], dependencies=_auth)
# P0-2 执行桥接（无限易 PythonGO 侧 QhycBridge 使用；docs/... 见 scripts/infinitrader/）
api_router.include_router(execution_bridge.router, prefix="/execution", tags=["execution-bridge"], dependencies=_auth)
# M8 决策链路容器化（docs/M8_决策链路容器化_PRD_20260922.md §8）
api_router.include_router(pipeline.router, prefix="/pipeline", tags=["pipeline"], dependencies=_auth)
# 定时任务字典/运行流水（migrations/043；用户 2026-10-14 需求）
api_router.include_router(scheduled_tasks.router, prefix="/ops/tasks", tags=["ops-tasks"], dependencies=_auth)
# 风控外壳（migrations/044；2026-10-26 甲醇提保事故后落地）
#   P0 盘前作战门 / P1 离场自动化 / P2 品种减法
api_router.include_router(risk_gate.router, prefix="/risk", tags=["risk-gate"], dependencies=_auth)
# 少数面发现：独立只读 schema，L0 阅读线索；不接交易链路（CL-20261116-01）
api_router.include_router(blindspot.router, prefix="/blindspot", tags=["blindspot"], dependencies=_auth)
# CL-20261230-03：基本面记录模块 Phase 1 只读影子 API（不接交易链路）
api_router.include_router(fundamentals.router, prefix="/fundamentals", tags=["fundamentals"], dependencies=_auth)

__all__ = ["api_router"]
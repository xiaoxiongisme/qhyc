"""健康检查 + 数据就绪门控（R3①）"""
from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter
from app.core.timefmt import utc_iso_z
from sqlalchemy import text

from app import __version__
from app.core.config import get_settings
from app.core.db import get_engine
from app.core.logging import logger

router = APIRouter()


def _readiness() -> dict:
    """R3① 数据就绪门控：
    - ready_ratio：**目标品种中**有数据的品种数 / 目标品种数（CL-20261206-10）
    - max_lag_days：**目标品种**最新数据日期距今天数

    ⚠ 口径修正：原实现分子取全库 `symbol LIKE '%888'`，分母取配置目标数，
    两者不同集：库内历史遗留的 `NI8888/AU8888` 等会把分子抬到 171，
    53/171 的比值变成 3.2264（>1），且目标品种全断更时只要非目标品种还在，
    门控仍会通过。必须把分子与最新日期都限定在 `settings.main_contracts`，
    比率才有 [0,1] 语义，gate 才真正防住目标断供。

    未就绪时 /predict（M2）应拒绝计算，避免基于不完整数据静默算错。
    """
    settings = get_settings()
    targets = [getattr(x, "symbol", str(x)) for x in settings.main_contracts]
    target = len(targets)
    try:
        with get_engine().connect() as conn:
            if not targets:
                ready_symbols, latest = 0, None
            else:
                # CL-20261228-13：无时间下界的 `symbol IN :targets` 在 daily_bar
                # 29 个 chunk 上生成 53×N 的 Append 计划，实测 API 侧稳定 8~9s，
                # 超过 S2 回执守卫 8s 探针与 cloudflared 源站超时（/health 200 但
                # 隧道日志 context canceled）。readiness 只关心「近 max_lag_days
                # 内是否就绪」，加 14 天冗余的时间剪枝后结果逐位一致、耗时 0.02s。
                cutoff = date.today() - timedelta(
                    days=int(settings.yaml.readiness.max_lag_days) + 14)
                row = conn.execute(
                    text(
                        """
                        SELECT count(DISTINCT symbol),
                               max(maxd)
                        FROM (
                            SELECT symbol, max(trade_date) AS maxd
                            FROM daily_bar
                            WHERE symbol = ANY(:targets)
                              AND trade_date >= :cutoff
                            GROUP BY symbol
                        ) t
                        """
                    ),
                    {"targets": targets, "cutoff": cutoff},
                ).one()
                ready_symbols, latest = int(row[0] or 0), row[1]
            lag_days = (
                (date.today() - latest).days if latest else None
            )
        ratio = ready_symbols / target if target else 0.0
        ready = (
            ratio >= settings.yaml.readiness.ready_ratio
            and lag_days is not None
            and lag_days <= settings.yaml.readiness.max_lag_days
        )
        return {
            "target_symbols": target,
            "ready_symbols": ready_symbols,
            "ready_ratio": round(ratio, 4),
            "latest_data_date": latest.isoformat() if latest else None,
            "lag_days": lag_days,
            "ready": ready,
            "gate": {
                "ready_ratio_min": settings.yaml.readiness.ready_ratio,
                "max_lag_days": settings.yaml.readiness.max_lag_days,
            },
        }
    except Exception as e:
        logger.warning(f"[health] readiness 查询失败: {e}")
        return {"ready": False, "error": str(e)}


@router.get("/health")
def health() -> dict:
    """健康检查：DB 连通 + 版本 + 时间 + 数据就绪状态（R3①）"""
    info: dict = {
        "status": "ok",
        "version": __version__,
        "milestone": "M1",
        # 修复：统一用带时区的 UTC，保持 +Z 后缀（API 消费方按 UTC 解析）。
        # 注意：写入的是「字符串时间戳」（非 timestamptz 对象），见 app.core.timefmt。
        "ts": utc_iso_z(),
    }
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        info["db"] = "ok"
    except Exception as e:
        info["status"] = "degraded"
        info["db"] = f"fail: {e}"
        logger.warning(f"[health] db fail {e}")
        return info

    rd = _readiness()
    info["readiness"] = rd
    if not rd.get("ready"):
        info["status"] = "ingesting"  # 数据就绪门控未通过
    return info

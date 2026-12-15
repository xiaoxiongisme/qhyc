"""
推送通道（微信 pushplus / 备用 webhook / 本地 spool 信箱）

主通道：pushplus（推送加）
- 端点：https://www.pushplus.plus/send
- 调用：POST application/json，字段 token / title / content / template
- template 用 "markdown"（融合信号内容为 markdown）
- 失败自动重试一次（网络抖动/限流），仍失败返回 False

备用通道：通用 webhook（企业微信 / 钉钉 / 飞书 群机器人）
- 用 fusion.fallback_webhook 配置；主通道失败时自动降级
- 企业微信 {"msgtype":"markdown","markdown":{"content":...}}
- 钉钉    {"msgtype":"markdown","markdown":{"title":...,"text":...}}
- 飞书    {"msg_type":"text","content":{"text":...}}（飞书机器人不带标题，标题并入正文）
自动按 URL 域名选择载荷格式。

兜底通道：本地 spool 信箱（CL-20261129-11）
- 主通道与备用通道都失败 → 消息落盘 ``runtime/push_spool/*.json``，**不直接丢弃**
- ``scripts/ops/push_spool_replay.py`` 定期重放，送达即删，超 72h 移入 ``dead/``
- 语义：把「静默丢失」降级为「延迟送达」
- ⚠ 如实边界：spool 防的是**投递丢失**，防不了**账号级封禁期间的持续失败**。
  11-06 事故（告警刷爆 pushplus 额度，交易信号静默 2.5 天）在 spool 下仍会
  全部积压到恢复后一起补发——用户在封禁期间依然收不到。要真正消除这个单点，
  仍需在 ``fusion.fallback_webhook`` 配一个独立通道（企业微信/钉钉/飞书机器人）。

推送是旁路：任何失败只记日志、不抛异常，绝不影响调度主流程。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.core.config import get_settings
from app.core.logging import logger

_ENDPOINT = "https://www.pushplus.plus/send"

#: 仓库根（容器内 /app）。**必须用绝对路径**：``send_notify`` 在调度器
#: 子进程、API 请求、运维脚本三种上下文都会被调用，cwd 不保证一致——
#: 用相对路径会让 spool 落到不同目录，重放作业扫不到，"降级"变成"分头丢弃"。
_REPO_ROOT = Path(__file__).resolve().parents[2]
#: 运行态根目录。**宿主调度器与容器 API 必须指向同一物理目录**，否则一边写
#: 一边读，"降级"退化成"分头丢弃"（CL-20261129-12 实测：容器写
#: /app/runtime/push_spool → share/runtime/push_spool，宿主写
#: /Docker/qhyc/runtime/push_spool，两边都看不到对方的消息）。
#: 宿主有 /app/runtime → share/runtime 的符号链接，容器内是 bind mount，
#: 因此两边取同一个 /app/runtime 即天然一致；该路径不存在时才退回仓内 runtime。
_RUNTIME_ROOT = Path(os.getenv("QHYC_RUNTIME_DIR") or "/app/runtime")
if not _RUNTIME_ROOT.is_dir():
    _RUNTIME_ROOT = _REPO_ROOT / "runtime"
#: spool 目录（宿主持久化挂载：/app/runtime → share/runtime，重启不丢）。
SPOOL_DIR = Path(os.getenv("PUSH_SPOOL_DIR") or (_RUNTIME_ROOT / "push_spool"))
#: 积压上限：超过则丢弃最旧（防止磁盘被无界写满，但会在日志里明确记数）。
SPOOL_MAX_PENDING = int(os.getenv("PUSH_SPOOL_MAX_PENDING", "500"))
#: 单条最长保留时长；超期移入 dead/ 留证，不再重放。
SPOOL_MAX_AGE_HOURS = float(os.getenv("PUSH_SPOOL_MAX_AGE_HOURS", "72"))

_CST = timezone(timedelta(hours=8))


def _post_json(url: str, payload: dict, timeout: int = 10) -> tuple[bool, str]:
    """POST JSON，返回 (是否 HTTP 成功, 响应正文)。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        return 200 <= getattr(resp, "status", 200) < 300, body
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _send_pushplus_once(key: str, title: str, content: str) -> bool:
    payload = {
        "token": key,
        "title": title,
        "content": content,
        "template": "markdown",
    }
    ok, body = _post_json(_ENDPOINT, payload)
    if not ok:
        logger.warning(f"[pushplus] HTTP 失败: {body[:200]}")
        return False
    try:
        js = json.loads(body)
    except Exception:
        logger.warning(f"[pushplus] 响应非 JSON: {body[:200]}")
        return False
    # pushplus 成功返回 code=200（部分镜像返回 0），其余为错误码
    if js.get("code") in (200, 0):
        return True
    logger.warning(f"[pushplus] 推送返回错误 code={js.get('code')} msg={js.get('msg')}")
    return False


def send_pushplus(title: str, content: str, token: str | None = None,
                  retries: int = 1) -> bool:
    """推送一条消息到微信（pushplus）。失败自动重试 `retries` 次。返回是否成功。"""
    key = token or get_settings().pushplus_token
    if not key:
        logger.warning(
            "[pushplus] TOKEN 未配置，跳过推送"
            "（可在 .env 的 PUSHPLUS_TOKEN 或 local.yaml 的 fusion.pushplus_token 填写）"
        )
        return False

    for attempt in range(retries + 1):
        if _send_pushplus_once(key, title, content):
            logger.info(f"[pushplus] 推送成功: {title}")
            return True
        if attempt < retries:
            time.sleep(1.5)  # 短暂退避后重试（网络抖动/限流）
    logger.warning(f"[pushplus] 重试 {retries} 次后仍失败: {title}")
    return False


def _webhook_payload(url: str, title: str, content: str) -> dict:
    """按 webhook 域名选择载荷格式（企业微信 / 钉钉 / 飞书）。"""
    host = urllib.parse.urlparse(url).netloc.lower()
    if "feishu" in host or "larksuite" in host:
        # 飞书机器人没有独立标题字段，标题并进正文
        return {"msg_type": "text", "content": {"text": f"{title}\n{content}"}}
    if "dingtalk" in host:
        return {"msgtype": "markdown", "markdown": {"title": title, "text": content}}
    # 企业微信群机器人（默认）
    return {"msgtype": "markdown", "markdown": {"content": f"**{title}**\n{content}"}}


def send_webhook(url: str, title: str, content: str) -> bool:
    """备用通道：企业微信/钉钉/飞书群机器人。返回是否成功。"""
    if not url:
        return False
    ok, body = _post_json(url, _webhook_payload(url, title, content))
    if not ok:
        logger.warning(f"[webhook] HTTP 失败: {body[:200]}")
        return False
    low = body.lower()
    # 三家成功都返回 errcode/StatusCode 为 0
    if '"errcode":0' in low.replace(" ", "") or '"statuscode":0' in low.replace(" ", ""):
        logger.info(f"[webhook] 备用通道推送成功: {title}")
        return True
    logger.warning(f"[webhook] 返回异常: {body[:200]}")
    return False


def _spool_id(title: str, content: str) -> str:
    """消息指纹：同一条消息反复推送（V5X 每轮重试、digest 重复触发）只占一个槽。"""
    raw = f"{title}\x00{content}".encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:16]


def spool_write(title: str, content: str, source: str = "",
                reason: str = "") -> Path | None:
    """投递失败落盘（CL-20261129-11）。返回 spool 路径；已存在同指纹也返回同一路径。

    CL-20261216-04：同指纹已存在时旧实现返回 None，被 ``send_notify`` 当成
    「落盘失败」记为 channel=none——消息其实仍在 spool 里等重放（12-15 重放
    6 条被误标丢失）。现在已存在时更新 last_seen/attempts 并返回 path，
    台账 channel 仍为 spool（待重放），只有真正写入异常才返回 None。

    旁路铁律：任何异常只记日志、返回 None，绝不向调用方抛。
    """
    try:
        SPOOL_DIR.mkdir(parents=True, exist_ok=True)
        path = SPOOL_DIR / f"{_spool_id(title, content)}.json"
        now = datetime.now(_CST).isoformat()
        if path.exists():
            try:
                cur = json.loads(path.read_text(encoding="utf-8"))
                cur["last_seen"] = now
                cur["attempts"] = int(cur.get("attempts", 0)) + 1
                path.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
            except Exception:  # noqa: BLE001 —— 文件损坏则直接覆盖
                pass
            return path
        path.write_text(
            json.dumps(
                {
                    "title": title,
                    "content": content,
                    "source": source,
                    "reason": reason[:300],
                    "first_seen": now,
                    "last_seen": now,
                    "attempts": 0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # 容量保护：超出上限丢最旧，并显式记数（绝不静默删）
        pending = sorted(SPOOL_DIR.glob("*.json"),
                         key=lambda p: p.stat().st_mtime)
        if len(pending) > SPOOL_MAX_PENDING:
            overflow = len(pending) - SPOOL_MAX_PENDING
            for p in pending[:overflow]:
                try:
                    p.unlink()
                except OSError:
                    pass
            logger.warning(
                f"[notify] spool 积压超上限 {SPOOL_MAX_PENDING}，丢弃最旧 {overflow} 条"
                f"（账号长期受限时请配置 fusion.fallback_webhook）")
        return path
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[notify] spool 落盘失败（消息将丢失）: {type(exc).__name__}: {str(exc)[:150]}")
        return None


def spool_pending() -> list[Path]:
    """待重放消息（按 mtime 升序，最旧优先）。"""
    try:
        if not SPOOL_DIR.exists():
            return []
        return sorted(SPOOL_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[notify] spool 扫描失败: {type(exc).__name__}: {exc}")
        return []


def spool_stats() -> dict:
    """spool 健康指标（守卫 V5X-PUSH-SINGLE-CHANNEL 读取）。"""
    try:
        if not SPOOL_DIR.exists():
            return {"pending": 0, "oldest_hours": 0.0, "dead": 0, "dir": str(SPOOL_DIR)}
        files = spool_pending()
        oldest_h = 0.0
        if files:
            oldest_h = (time.time() - files[0].stat().st_mtime) / 3600.0
        dead_dir = SPOOL_DIR / "dead"
        dead = len(list(dead_dir.glob("*.json"))) if dead_dir.exists() else 0
        return {
            "pending": len(files),
            "oldest_hours": round(oldest_h, 1),
            "dead": dead,
            "dir": str(SPOOL_DIR),
        }
    except Exception as exc:  # noqa: BLE001
        return {"pending": -1, "oldest_hours": -1.0, "dead": -1,
                "dir": str(SPOOL_DIR), "error": f"{type(exc).__name__}: {exc}"}


def _ledger(source: str, channel: str, ok: bool, title: str) -> None:
    """全来源发送留痕（CL-20261112-06 P1），旁路：绝不因留痕失败影响推送。

    11-06 事故的根源是「多来源共用 pushplus 服务端额度」，而旧配额闸门只
    统计 ``alerting.send_alert`` 一个函数、且是重启即归零的进程内 dict。
    这里记下每一次实际发送（含交易信号 / 简报 / 告警），让总量可见、可限额。
    """
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().begin() as conn:
            conn.execute(text("""
                INSERT INTO ops.push_send_ledger
                    (sent_at, source, channel, ok, title)
                VALUES (now(), :s, :ch, :ok, :t)
            """), {"s": source or "unknown", "ch": channel,
                   "ok": bool(ok), "t": (title or "")[:200]})
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[notify] 发送留痕失败（不影响推送）: "
            f"{type(exc).__name__}: {str(exc)[:120]}")


# CL-20261207-02 推送分级：交易时段（日盘+夜盘）只放 signal/alert，state 抑制到盘前盘后。
# 显式 opt-in：category="" 的旧调用点行为完全不变，避免一次性改 20+ 处引入回归。
CAT_SIGNAL = "signal"
CAT_STATE = "state"
CAT_ALERT = "alert"
_VALID_CATEGORIES = frozenset({CAT_SIGNAL, CAT_STATE, CAT_ALERT})


def _state_suppressed_now() -> bool:
    """是否处于交易时段（含夜盘延续）——state 类消息在此期间不实际发送。

    判定失败时按「可推」处理：宁可多推一条状态，也不能因推送层异常让用户
    失去系统存活回执（CL-20261110-21 的原始约束）。
    """
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from app.ingest.trading_window import is_collection_window
        # 必须显式带上海时区：容器系统时区若为 UTC，naive now() 会被
        # trading_window 当成上海时间，导致夜盘/日盘判定整体错 8 小时。
        return bool(is_collection_window(
            datetime.now(ZoneInfo("Asia/Shanghai"))))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[notify] 交易时段判定失败，state 按可推处理: "
                       f"{type(exc).__name__}: {str(exc)[:120]}")
        return False


def send_notify(title: str, content: str, fallback_webhook: str = "",
                source: str = "", category: str = "") -> tuple[bool, str]:
    """统一发送入口：主通道 pushplus → 失败降级备用 webhook → 仍失败落 spool。

    返回 (是否送达, 实际通道名)。``source`` 标记来源（alert / v5x / brief…），
    仅用于 ``ops.push_send_ledger`` 留痕，不改变任何既有调用语义。

    ``via="spool"`` 表示两条通道都没送达、消息已落盘待重放——调用方仍应把
    ``ok=False`` 当作"本轮未送达"处理（重试计数/信号补发逻辑不变），但消息
    不再永久丢失：``push_spool_replay`` 会在通道恢复后补发。
    """
    # CL-20261207-02：state 在交易时段只留痕不发送。
    # 返回 True 是刻意的——调用方据此写去重留痕，下一轮不会重试/误报推送失败；
    # channel="suppressed" 让流水可见「消息被分级拦截」而非「 silently lost」。
    if category == CAT_STATE and _state_suppressed_now():
        _ledger(source or "state", "suppressed", True, title)
        logger.info(f"[notify] state 交易时段抑制（盘前/盘后汇总）: {title}")
        return True, "suppressed:state-in-session"

    if send_pushplus(title, content):
        _ledger(source, "pushplus", True, title)
        return True, "pushplus"
    if fallback_webhook:
        logger.warning("[notify] pushplus 失败，降级备用 webhook")
        if send_webhook(fallback_webhook, title, content):
            _ledger(source, "webhook", True, title)
            return True, "webhook"
    # CL-20261129-11：两条通道都失败 → 落盘待重放，而非直接丢弃
    saved = spool_write(title, content, source=source, reason="all_channels_failed")
    _ledger(source, "spool" if saved else "none", False, title)
    if saved:
        logger.warning(f"[notify] 全部通道失败，已落 spool 待重放: {title}")
    return False, ("spool" if saved else "none")


__all__ = ["send_pushplus", "send_webhook", "send_notify",
           "spool_write", "spool_pending", "spool_stats", "SPOOL_DIR"]

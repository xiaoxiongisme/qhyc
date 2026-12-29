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
import threading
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


def _send_pushplus_once(key: str, title: str, content: str) -> tuple[bool, str, str, bool]:
    """发起**一次**真实 pushplus HTTP 请求。

    CL-20261229-02：返回 (ok, code, detail, transient)——
      · ok=True → code=""；
      · transient=True → 网络/HTTP 异常或未识别错误，可重试（并由状态机退避熔断）；
      · transient=False → 平台明确业务错误码（900/999/903/905/404/888…），重试
        只会再烧一次请求额度、并加重账号限制，必须交给状态机暂停。
    调用方必须先过 ``_channel_try_reserve()`` 门控；本函数只做一次请求与记账。
    """
    # CL-20261228-18：pushplus 按「请求次数」计日额度，失败/被拒请求同样计次，
    # 因此计数点必须在**每次真实 HTTP 请求前**（含重试），而不是在消息成功时。
    _budget_consume()
    payload = {
        "token": key,
        "title": title,
        "content": content,
        "template": "markdown",
    }
    ok, body = _post_json(_ENDPOINT, payload)
    if not ok:
        logger.warning(f"[pushplus] HTTP/网络失败: {body[:200]}")
        _channel_record_result(False, code="net", detail=body)
        return False, "net", body, True
    try:
        js = json.loads(body)
    except Exception:
        logger.warning(f"[pushplus] 响应非 JSON: {body[:200]}")
        _channel_record_result(False, code="badjson", detail=body)
        return False, "badjson", body, True
    # pushplus 成功返回 code=200（部分镜像返回 0），其余为错误码
    if js.get("code") in (200, 0):
        _channel_record_result(True)
        return True, "", "", False
    code = str(js.get("code"))
    data = js.get("data")
    detail = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    detail = (detail or "")[:300]
    # 官方返回码文档明确要求同时看 msg 与 data（999 的具体原因只在 data 里）
    logger.warning(
        f"[pushplus] 推送返回错误 code={code} msg={js.get('msg')} data={detail[:160]}")
    transient = code not in _PERMANENT_CODES
    _channel_record_result(False, code=code,
                           detail=f"{js.get('msg')}|{detail}")
    return False, code, detail, transient


#: ``_send_pushplus_detail`` 的 outcome：客户端侧拦截（未发起任何真实 HTTP 请求）。
_CLIENT_BLOCK_OUTCOMES = frozenset({"daily_cap", "channel_gated"})

#: 线程本地传递最近一次 ``send_pushplus`` 的 outcome，使 ``send_notify`` 仍能调用
#: 公开 ``send_pushplus``（保留既有 monkeypatch seam），同时拿到细粒度失败分类。
#: monkeypatch 替换 ``send_pushplus`` 时该值为 None，按普通失败（spool）处理。
_TL = threading.local()


def _send_pushplus_detail(title: str, content: str, token: str | None = None,
                          retries: int = 1) -> tuple[bool, str]:
    """``send_pushplus`` 的内部实现，额外返回失败原因分类 ``outcome``。

    outcome 取值：
      · ``ok``：已送达；
      · ``no_token``：未配置 token，未发起请求；
      · ``daily_cap``：客户端日预算硬上限拦截，0 次 HTTP 请求；
      · ``channel_gated``：通道暂停/60s 滑窗门控拦截，0 次 HTTP 请求；
      · ``send_failed``：真实发起过 HTTP 请求但被平台拒绝或网络失败。

    ``daily_cap`` / ``channel_gated`` 属于**客户端主动限流**而非投递故障，调用方
    记账时必须与 ``send_failed`` 区分（CL-20261229-06）。
    """
    key = token or get_settings().pushplus_token
    if not key:
        logger.warning(
            "[pushplus] TOKEN 未配置，跳过推送"
            "（可在 .env 的 PUSHPLUS_TOKEN 或 local.yaml 的 fusion.pushplus_token 填写）"
        )
        return False, "no_token"

    limit = daily_request_limit()
    if limit > 0 and _budget_used() >= limit:
        logger.warning(
            f"[pushplus] 已达客户端日请求上限 {limit}，跳过发送（0 请求）: {title[:60]}")
        return False, "daily_cap"

    for attempt in range(retries + 1):
        allowed, why = _channel_try_reserve()
        if not allowed:
            logger.warning(
                f"[pushplus] 通道门控拦截（0 请求{why}）: {title[:60]}")
            return False, "channel_gated"
        ok, _code, _detail, transient = _send_pushplus_once(key, title, content)
        if ok:
            logger.info(f"[pushplus] 推送成功: {title}")
            return True, "ok"
        if not transient:
            break
        if attempt < retries:
            time.sleep(1.5)  # 仅瞬态错误重试（网络抖动）；业务错重试只会加重限制
    logger.warning(f"[pushplus] 重试 {retries} 次后仍失败: {title}")
    return False, "send_failed"


def send_pushplus(title: str, content: str, token: str | None = None,
                  retries: int = 1) -> bool:
    """推送一条消息到微信（pushplus）。返回是否成功。

    CL-20261229-02 约定变化：
      1) 每次真实请求前先过通道门控（``_channel_try_reserve``）：通道暂停中或
         60s 滑窗已满 → **不发起请求、不消耗平台额度**（返回 False，由调用方
         落 spool / 收盘汇总）；
      2) 客户端每日总上限在本函数统一拦截——任何直调 ``send_pushplus`` 的脚本
         都逃不出去，到达 ``daily_request_limit()`` 后 0 请求返回 False；
      3) 只对瞬态错误重试；900/999 等平台业务错误不重试并触发通道暂停
         （重试只会加重账号限制——官方返回码文档原话）。
    """
    ok, outcome = _send_pushplus_detail(title, content, token=token, retries=retries)
    _TL.last_outcome = outcome
    return ok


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
                reason: str = "", category: str = "",
                priority: str = "") -> Path | None:
    """投递失败落盘（CL-20261129-11）。返回 spool 路径；已存在同指纹也返回同一路径。

    CL-20261229-04：spool 记录同时持久化 ``category`` 与**已解析的优先级**
    （critical / normal）。旧版不落盘导致重放时丢失 category（v5x live 的
    交易信号 source 为空、只靠 category=CAT_SIGNAL 判紧急）→ 交易信号被
    降级进收盘汇总；本次落盘后重放按原始优先级裁决，不再重算丢语义。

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
                if category:
                    cur["category"] = category
                if priority:
                    cur["priority"] = priority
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
                    "category": category,
                    "priority": priority,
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


#: 客户端侧拦截（0 次真实 HTTP 请求：预算硬上限 / 通道暂停或滑窗门控）的记账 channel。
#: ok=False 表示「本轮未送达」，但 channel 与真实投递失败（channel='spool'）区分，
#: 使 ops_monitor 的 push_unsent 与 OPS-PUSH-DELIVERY-HEALTHY 只统计真实发送失败（CL-20261229-06）。
CHANNEL_CLIENT_BLOCKED = "client_blocked"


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


# ===========================================================================
# CL-20261228-18：客户端每日请求预算 + 优先级分级 + 非紧急消息收盘一次汇总
#
# 根因（12-28 实证）：pushplus 微信服务号渠道额度按**账号**计（实名 200 次/日，
# 失败请求也计次），qhyc 只占 37 次，其余 278 次来自同账号的外部调用方；
# qhyc 侧旧实现只有「告警条数配额」且只在 alerting 生效，交易信号与告警共用
# 一个额度池、没有客户端请求上限，盘中状态类信号还会逐条外发。一旦账号额度
# 被耗尽，先被拒的反而是交易信号（11-06 事故同根因）。
#
# 三层控制：
#   1) 请求预算（DB 原子计数，跨进程/重启）：每次真实 HTTP 请求 +1；
#      默认总上限 150（给平台 200 留 50 余量），其中 80 预留给紧急类，
#      非紧急类只能用前 70 次。
#   2) 优先级：交易信号（CAT_SIGNAL 且非 mkt_temp）与 CRIT 标题 = critical，
#      始终实时；其余 = normal。critical 只在总上限处拦（落 spool 待重放）。
#   3) 非紧急消息：交易时段内或预算不足时不发起请求，写入 ops.push_deferred；
#      收盘后（非交易时段）由 flush_deferred_digest 合并为**一条**汇总发送，
#      同一收盘窗口只发一次、无积压 0 请求。
# 降级约定：DB 不可用时计数退回进程内、入队失败退回直接发送——绝不因预算设施
# 故障阻断推送（与 spool/ledger 同一条旁路铁律）。
# ===========================================================================
PRIORITY_CRITICAL = "critical"
PRIORITY_NORMAL = "normal"

#: 交易信号来源白名单（source 显式标记的）；V5X live/brief 的交易信号以
#: category=CAT_SIGNAL 且 source="" 传入，由 _resolve_priority 按 category 判紧急。
_TRADE_SIGNAL_SOURCES = frozenset({
    "five_min_s2", "s2_manual_plan", "v5x_signal", "v5x_live",
})
#: 虽以 CAT_SIGNAL 发送、但属「状态/观察类」的来源（非交易触发）→ 非紧急。
_NON_URGENT_SIGNAL_SOURCES = frozenset({"mkt_temp"})

_REQ_BUDGET_FALLBACK: dict = {"day": None, "used": 0}


def _env_int(name: str, default: int) -> int:
    try:
        v = os.getenv(name)
        return default if v in (None, "") else int(v)
    except Exception:  # noqa: BLE001
        return default


def daily_request_limit() -> int:
    """客户端每日 pushplus 请求上限（0=不限）。默认 150，平台限额 200。"""
    return max(0, _env_int("PUSH_DAILY_REQUEST_LIMIT", 150))


def critical_reserve() -> int:
    """预留给交易信号与 CRIT 紧急告警的请求额度（默认 80）。"""
    return max(0, _env_int("PUSH_CRITICAL_RESERVE", 80))


def _today_cst():
    return datetime.now(_CST).date()


def _budget_used() -> int:
    """当日已消耗的 pushplus 请求数（DB 为准，跨进程/重启一致）。"""
    day = _today_cst()
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().connect() as conn:
            v = conn.execute(text(
                "SELECT used FROM ops.push_request_budget WHERE day = :d"
            ), {"d": day}).scalar()
        return int(v or 0)
    except Exception:  # noqa: BLE001 —— 预算设施故障不得阻断推送
        if _REQ_BUDGET_FALLBACK.get("day") == day:
            return int(_REQ_BUDGET_FALLBACK.get("used", 0))
        return 0


def _budget_consume() -> int:
    """每发起一次真实 pushplus HTTP 请求前调用（成功/失败/被拒都计一次）。"""
    day = _today_cst()
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().begin() as conn:
            used = conn.execute(text("""
                INSERT INTO ops.push_request_budget (day, used, updated_at)
                VALUES (:d, 1, now())
                ON CONFLICT (day) DO UPDATE
                    SET used = ops.push_request_budget.used + 1,
                        updated_at = now()
                RETURNING used
            """), {"d": day}).scalar()
        return int(used or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[notify] 请求预算计数 DB 不可用({type(exc).__name__})，退回进程内计数: "
            f"{str(exc)[:100]}")
        if _REQ_BUDGET_FALLBACK.get("day") != day:
            _REQ_BUDGET_FALLBACK.update(day=day, used=0)
        _REQ_BUDGET_FALLBACK["used"] = int(_REQ_BUDGET_FALLBACK.get("used", 0)) + 1
        return int(_REQ_BUDGET_FALLBACK["used"])


def _normal_budget_available() -> bool:
    """非紧急消息是否还有预算（总上限 - 紧急预留）。"""
    limit = daily_request_limit()
    if limit <= 0:
        return True
    reserve = min(critical_reserve(), limit)
    return _budget_used() < max(0, limit - reserve)


# ===========================================================================
# CL-20261229-02：pushplus 通道状态机（平台限频/受限时的客户端治理）
#
# 12-28/29 实测（一手证据见 CL-20261229-02 台账）：
#   · 20:10 起推送全部 code=900（账号当日请求额度耗尽，平台按自然日重置）；
#   · 00:02 日额度重置后 spool 重放 3 秒内连发 17 条 → 前 5 条成功，第 6 条起
#     全部 code=999（平台每分钟 5 次上限）；
#   · 旧 send_pushplus 对任何失败都「1.5s 后立即重试 1 次」——每次重试又是一次
#     计次请求（pushplus 失败也计次），越限越重试、越重试越限；
#   · 旧 spool 重放在通道不可用时每 10 分钟逐条重放全部积压并 exit 1 → 调度
#     流水记 failed → CRIT「调度作业失败」→ 自己又落 spool → 正反馈（近 4h 17 次）。
#
# 治理：所有真实 pushplus HTTP 请求前必须过 _channel_try_reserve()：
#   1) paused_until > now → 拒绝（0 请求、0 额度消耗）。900 暂停到次日 00:00:30；
#      903/905 暂停 6h（需人工）；999 频率/相同内容 → 暂停 60s；其余 999/404/888
#      → 600s；网络/5xx 等瞬态：连续失败 ≥2 次才熔断，指数退避 60s→120s…≤1800s；
#   2) 60s 滑窗请求数 ≥ PUSH_MINUTE_REQUEST_LIMIT（默认 4 < 平台 5）→ 拒绝；
#   3) 每日总上限在 send_pushplus 统一拦截（含绕过 send_notify 的直调脚本）。
# 响应成功后清零连续失败并清空暂停。DB 不可用一律放行（治理设施故障不得阻断推送）。
# ===========================================================================
_CHANNEL = "pushplus"

#: 平台明确业务错误码：重试无意义（继续请求只会加重账号限制 / 白烧额度）
_PERMANENT_CODES = frozenset({
    "900", "903", "905", "999", "404", "888", "401", "403", "805",
})


def minute_request_limit() -> int:
    """pushplus 每分钟请求上限（客户端留余量，平台实测 5 次/分）。"""
    return max(1, _env_int("PUSH_MINUTE_REQUEST_LIMIT", 4))


def _channel_state_read() -> dict | None:
    """读 pushplus 通道状态；DB 不可用返回 None（调用方按放行处理）。"""
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().connect() as conn:
            r = conn.execute(text("""
                SELECT paused_until, pause_reason, consecutive_failures,
                       last_error_code, last_error_detail, last_failure_at,
                       last_success_at, win_started_at, win_count
                FROM ops.push_channel_state WHERE channel = :ch
            """), {"ch": _CHANNEL}).first()
        if not r:
            return None
        return {
            "paused_until": r[0], "pause_reason": r[1] or "",
            "consecutive_failures": int(r[2] or 0),
            "last_error_code": r[3] or "", "last_error_detail": r[4] or "",
            "last_failure_at": r[5], "last_success_at": r[6],
            "win_started_at": r[7], "win_count": int(r[8] or 0),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[pushplus] 通道状态读取失败({type(exc).__name__})，放行: {str(exc)[:100]}")
        return None


def channel_status(now: datetime | None = None) -> dict:
    """通道当前是否暂停（供 spool 重放 / 告警巡检 / 守卫读取）。"""
    st = _channel_state_read()
    ref = now or datetime.now(timezone.utc)
    if not st:
        return {"channel": _CHANNEL, "paused": False, "reason": "",
                "paused_until": None, "consecutive_failures": 0,
                "last_error_code": "", "state": "unavailable-or-empty"}
    pu = st.get("paused_until")
    paused = bool(pu and pu > ref)
    return {
        "channel": _CHANNEL, "paused": paused,
        "reason": st.get("pause_reason") or "",
        "paused_until": pu.isoformat() if pu else None,
        "consecutive_failures": st.get("consecutive_failures", 0),
        "last_error_code": st.get("last_error_code", ""),
        "state": "paused" if paused else "active",
    }


def _channel_try_reserve(limit: int | None = None) -> tuple[bool, str]:
    """原子检查暂停 + 占用 60s 滑窗的一个请求名额。返回 (是否放行, 拒绝原因)。

    未放行时**不得**发起真实 HTTP 请求（平台不计次、不消耗额度）。
    DB 不可用 → 放行（旁路铁律）。
    """
    lim = int(limit if limit is not None else minute_request_limit())
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().begin() as conn:
            r = conn.execute(text("""
                INSERT INTO ops.push_channel_state
                    (channel, win_started_at, win_count, updated_at)
                VALUES (:ch, now(), 1, now())
                ON CONFLICT (channel) DO UPDATE SET
                    win_started_at = CASE
                        WHEN ops.push_channel_state.win_started_at IS NULL
                          OR ops.push_channel_state.win_started_at
                             <= now() - interval '60 seconds'
                        THEN now()
                        ELSE ops.push_channel_state.win_started_at END,
                    win_count = CASE
                        WHEN ops.push_channel_state.win_started_at IS NULL
                          OR ops.push_channel_state.win_started_at
                             <= now() - interval '60 seconds'
                        THEN 1
                        ELSE ops.push_channel_state.win_count + 1 END,
                    updated_at = now()
                WHERE (ops.push_channel_state.paused_until IS NULL
                       OR ops.push_channel_state.paused_until <= now())
                  AND (ops.push_channel_state.win_started_at IS NULL
                       OR ops.push_channel_state.win_started_at
                          <= now() - interval '60 seconds'
                       OR ops.push_channel_state.win_count < :lim)
                RETURNING win_count
            """), {"ch": _CHANNEL, "lim": lim}).first()
            if r:
                return True, ""
            deny = conn.execute(text("""
                SELECT (paused_until IS NOT NULL AND paused_until > now()),
                       coalesce(pause_reason, '')
                FROM ops.push_channel_state WHERE channel = :ch
            """), {"ch": _CHANNEL}).first()
        if deny is not None and deny[0]:
            return False, f"，通道暂停中（{deny[1]}）"
        return False, f"，60s 滑窗请求数已达上限 {lim}"
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[pushplus] 通道门控不可用({type(exc).__name__})，放行: {str(exc)[:100]}")
        return True, ""


def _pause_plan(code: str, detail: str, prev_failures: int,
                now: datetime | None = None) -> tuple[int, str]:
    """纯决策：按返回码与已连续失败次数给出 (暂停秒数, 原因标签)。"""
    ref = now or datetime.now(_CST)
    if code == "900":
        # 平台按自然日重置额度；次日 00:00:30 后再放行一次探测（仍 900 会再停一天）
        nxt = (ref + timedelta(days=1)).replace(
            hour=0, minute=0, second=30, microsecond=0)
        return max(60, int((nxt - ref).total_seconds())), "code=900 账号请求受限(当日额度用尽)"
    if code in ("903", "905"):
        return 6 * 3600, f"code={code} 令牌/实名异常(需人工处理)"
    if code == "999":
        if any(k in (detail or "") for k in ("频繁", "频率", "过快", "相同", "相同内容")):
            return 60, f"code=999 平台限频/重复内容({detail[:60]})"
        return 600, f"code=999 服务端验证错误({detail[:60]})"
    if code in ("404", "888", "401", "403", "805"):
        return 600, f"code={code} 平台拒绝({detail[:60]})"
    # 瞬态（网络 / HTTP 非 2xx / 未识别）：连续失败 2 次才熔断，指数退避
    fails = int(prev_failures) + 1
    if fails <= 1:
        return 0, f"瞬态失败 {code}({detail[:60]})"
    pause = min(1800, 60 * (2 ** (fails - 2)))
    return pause, f"连续 {fails} 次瞬态失败 {code}({detail[:60]})"


def _channel_record_result(ok: bool, code: str = "", detail: str = "") -> None:
    """记录一次真实请求的结果：成功清零；失败按码暂停/退避（写库跨进程生效）。"""
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        if ok:
            with get_engine().begin() as conn:
                conn.execute(text("""
                    INSERT INTO ops.push_channel_state
                        (channel, paused_until, pause_reason, consecutive_failures,
                         last_success_at, updated_at)
                    VALUES (:ch, NULL, '', 0, now(), now())
                    ON CONFLICT (channel) DO UPDATE SET
                        paused_until = NULL, pause_reason = '',
                        consecutive_failures = 0,
                        last_success_at = now(), updated_at = now()
                """), {"ch": _CHANNEL})
            return
        st = _channel_state_read() or {}
        prev = int(st.get("consecutive_failures", 0) or 0)
        pause, reason = _pause_plan(code, detail, prev)
        with get_engine().begin() as conn:
            conn.execute(text("""
                INSERT INTO ops.push_channel_state
                    (channel, paused_until, pause_reason, consecutive_failures,
                     last_error_code, last_error_detail, last_failure_at, updated_at)
                VALUES (:ch,
                        CASE WHEN :pause > 0
                             THEN now() + (:pause * interval '1 second')
                             ELSE NULL END,
                        :reason, 1, :code, :detail, now(), now())
                ON CONFLICT (channel) DO UPDATE SET
                    paused_until = CASE WHEN :pause > 0
                        THEN GREATEST(
                            coalesce(ops.push_channel_state.paused_until, now()),
                            now() + (:pause * interval '1 second'))
                        ELSE ops.push_channel_state.paused_until END,
                    pause_reason = CASE WHEN :pause > 0
                        THEN :reason
                        ELSE ops.push_channel_state.pause_reason END,
                    consecutive_failures =
                        ops.push_channel_state.consecutive_failures + 1,
                    last_error_code = :code,
                    last_error_detail = :detail,
                    last_failure_at = now(), updated_at = now()
            """), {"ch": _CHANNEL, "pause": int(pause), "reason": reason,
                   "code": str(code)[:32], "detail": str(detail)[:300]})
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[pushplus] 通道状态写入失败({type(exc).__name__})，继续: {str(exc)[:100]}")


def _base_source(source: str) -> str:
    """去掉重放前缀 ``spool_replay:`` 得到原始来源（CL-20261229-04）。

    旧版重放把 source 改成 ``spool_replay:s2_manual_plan``，该字符串不在
    ``_TRADE_SIGNAL_SOURCES`` 白名单里 → 交易信号被误判为 normal 入收盘汇总
    （12-28 21:12 实证：重放的 S2 人工盘前计划进了 deferred）。
    """
    s = source or ""
    return s[len("spool_replay:"):] if s.startswith("spool_replay:") else s


def _resolve_priority(category: str = "", source: str = "", title: str = "",
                      priority: str = "") -> str:
    """优先级判定：显式 priority > CRIT 标题 > 交易信号来源/category > 其余。"""
    if priority in (PRIORITY_CRITICAL, PRIORITY_NORMAL):
        return priority
    t = title or ""
    if "CRIT" in t:
        return PRIORITY_CRITICAL
    base = _base_source(source)
    if base in _TRADE_SIGNAL_SOURCES:
        return PRIORITY_CRITICAL
    if category == CAT_SIGNAL and base not in _NON_URGENT_SIGNAL_SOURCES:
        return PRIORITY_CRITICAL
    return PRIORITY_NORMAL


def _policy_applies(source: str = "", category: str = "", title: str = "",
                    priority: str = "") -> bool:
    """是否纳入预算/分级策略。

    旧式裸调用（无 source、无 category、无 priority、标题也不带 [qhyc/CRIT，
    如单测里的 ``send_notify("T", "C")``）保持历史语义「直接发送、不读库」，
    避免把测试/孤立脚本变成预算消费者。
    """
    if priority or category or source:
        return True
    t = title or ""
    return t.startswith("[qhyc") or "CRIT" in t


def _deferred_fp(title: str, content: str) -> str:
    return hashlib.sha1(
        f"{title or ''}\x00{content or ''}".encode("utf-8", "replace")
    ).hexdigest()[:16]


def deferred_enqueue(title: str, content: str, source: str = "") -> bool:
    """非紧急消息写入收盘汇总队列（同指纹未发送期内幂等）。

    返回 False 表示入队失败（DB 不可用等），调用方必须回退为直接发送，
    不能把消息静默吞掉。
    """
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        fp = _deferred_fp(title, content)
        with get_engine().begin() as conn:
            conn.execute(text("""
                INSERT INTO ops.push_deferred (source, title, content, fp)
                VALUES (:s, :t, :c, :fp)
                ON CONFLICT DO NOTHING
            """), {"s": source or "unknown", "t": title or "",
                   "c": content or "", "fp": fp})
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[notify] 收盘汇总入队失败({type(exc).__name__})，回退直接发送: "
            f"{str(exc)[:120]}")
        return False


def deferred_pending(limit: int = 200) -> list[dict]:
    """待汇总消息（按入队顺序）。DB 不可用返回空表（本轮不汇总）。"""
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().connect() as conn:
            rows = conn.execute(text("""
                SELECT id, source, title, content FROM ops.push_deferred
                WHERE sent_at IS NULL ORDER BY id LIMIT :n
            """), {"n": max(1, int(limit))}).all()
        return [{"id": int(r[0]), "source": r[1] or "",
                 "title": r[2] or "", "content": r[3] or ""} for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[notify] 读取收盘汇总队列失败({type(exc).__name__}): {str(exc)[:120]}")
        return []


def deferred_mark_sent(ids: list[int], batch: str) -> None:
    """汇总送达后标记已发，并清理 60 天前的历史行（防表无界增长）。"""
    if not ids:
        return
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().begin() as conn:
            conn.execute(text("""
                UPDATE ops.push_deferred SET sent_at = now(), sent_batch = :b
                WHERE id = ANY(:ids) AND sent_at IS NULL
            """), {"b": batch, "ids": [int(x) for x in ids]})
            conn.execute(text(
                "DELETE FROM ops.push_deferred "
                "WHERE sent_at IS NOT NULL AND sent_at < now() - interval '60 days'"
            ))
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[notify] 收盘汇总标记已发失败({type(exc).__name__}): {str(exc)[:120]}")


def _flush_window_key(now: datetime) -> str:
    """收盘窗口标识：日盘收盘（15:00 后）与夜盘收盘（23:00 后）各一次。"""
    h = int(now.hour)
    d = now.date()
    if h >= 23:
        return f"{d.isoformat()}:nightclose"
    if h >= 15:
        return f"{d.isoformat()}:dayclose"
    return f"{(d - timedelta(days=1)).isoformat()}:nightclose"


def _flush_claim(key: str) -> bool:
    """抢占窗口（ops.notify_dedup 主键原子去重）；设施不可用时放行不阻塞。"""
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().begin() as conn:
            r = conn.execute(text(
                "INSERT INTO ops.notify_dedup(kind, dedup_key, fingerprint, sent_at) "
                "VALUES ('push_deferred_flush', :k, NULL, now()) "
                "ON CONFLICT (kind, dedup_key) DO NOTHING"
            ), {"k": key})
        return bool(r.rowcount)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[notify] 收盘汇总去重不可用({type(exc).__name__})，放行: {str(exc)[:100]}")
        return True


def _flush_release(key: str) -> None:
    try:
        from sqlalchemy import text

        from app.core.db import get_engine

        with get_engine().begin() as conn:
            conn.execute(text(
                "DELETE FROM ops.notify_dedup "
                "WHERE kind = 'push_deferred_flush' AND dedup_key = :k"
            ), {"k": key})
    except Exception:  # noqa: BLE001
        pass


#: 状态快照类来源：同一来源只需保留最新一条（CL-20261229-04）。
#: 12-28 实证：mkt_temp 每 5 分钟入队一条，收盘时积压 42+ 条，若全列进汇总
#: 会把一条收盘汇总撑成几十行同源温度读数。
_SNAPSHOT_SOURCES = frozenset({"mkt_temp"})


def _render_deferred_digest(rows: list[dict]) -> tuple[str, str, list[int]]:
    """把积压的非紧急消息合并成一条（标题, 正文, ids）。"""
    ids = [int(r["id"]) for r in rows]
    n = len(rows)
    display: list[tuple[dict, str]] = []
    snapshots: dict[str, list[dict]] = {}
    for r in rows:
        src = r.get("source") or "-"
        if src in _SNAPSHOT_SOURCES:
            snapshots.setdefault(src, []).append(r)
        else:
            display.append((r, ""))
    for _src, rs in snapshots.items():
        latest = max(rs, key=lambda x: int(x["id"]))
        display.append((latest, f"（同源共 {len(rs)} 条快照，仅列最新）"))
    display.sort(key=lambda pair: int(pair[0]["id"]))
    title = f"[qhyc] 收盘汇总 {n} 条"
    lines = [f"## 📥 收盘汇总（{n} 条）", ""]
    shown = display[:40]
    for r, suffix in shown:
        t = (r.get("title") or "").strip().replace("\n", " ")[:80]
        c = " ".join((r.get("content") or "").split())[:120]
        src = r.get("source") or "-"
        lines.append(f"- `{src}` {t}{suffix}" + (f"：{c}" if c else ""))
    if len(display) > len(shown):
        lines.append(f"- …另有 {len(display) - len(shown)} 项未列出（见 ops.push_deferred）")
    lines += [
        "",
        "> 交易信号与 CRIT 紧急告警已实时推送；本条只汇总其余消息，收盘后一条。",
    ]
    return title, "\n".join(lines), ids


def _fallback_webhook() -> str:
    try:
        from app.core.config import get_settings

        return getattr(get_settings().fusion, "fallback_webhook", "") or ""
    except Exception:  # noqa: BLE001
        return ""


def flush_deferred_digest(now: datetime | None = None, force: bool = False) -> dict:
    """收盘后把积压的非紧急消息合并为一条发送（CL-20261228-18）。

    仅当「非交易时段 + 有积压 + 该收盘窗口未汇总过」时发起请求；
    无积压或窗口已用 → 0 请求直接返回。发送成功（含落 spool 待重放）才标记
    已发；两条通道都失败则释放窗口占位，下一轮巡检重试。
    """
    try:
        from zoneinfo import ZoneInfo

        local = (now or datetime.now(ZoneInfo("Asia/Shanghai")))
        if local.tzinfo is None:
            local = local.replace(tzinfo=_CST)
        local = local.astimezone(_CST)
    except Exception:  # noqa: BLE001
        local = datetime.now(_CST)
    if not force and _state_suppressed_now():
        return {"flushed": False, "reason": "in-session", "items": 0}
    rows = deferred_pending()
    if not rows:
        return {"flushed": False, "reason": "empty", "items": 0}
    key = _flush_window_key(local)
    if not force and not _flush_claim(key):
        return {"flushed": False, "reason": "already-flushed",
                "window": key, "items": 0}
    title, content, ids = _render_deferred_digest(rows)
    ok, via = send_notify(
        title, content, _fallback_webhook(),
        source="deferred_digest", category=CAT_ALERT,
        priority=PRIORITY_CRITICAL,
    )
    if ok or via == "spool":
        deferred_mark_sent(ids, key)
        logger.info(f"[notify] 收盘汇总已发送 {len(ids)} 条 via={via} window={key}")
        return {"flushed": True, "via": via, "items": len(ids), "window": key}
    _flush_release(key)
    logger.warning(f"[notify] 收盘汇总发送失败 via={via}，保留积压待下轮重试")
    return {"flushed": False, "reason": f"send-failed:{via}", "items": len(ids)}


def send_notify(title: str, content: str, fallback_webhook: str = "",
                source: str = "", category: str = "",
                priority: str = "") -> tuple[bool, str]:
    """统一发送入口：主通道 pushplus → 失败降级备用 webhook → 仍失败落 spool。

    返回 (是否送达, 实际通道名)。``source`` 标记来源（alert / v5x / brief…），
    仅用于 ``ops.push_send_ledger`` 留痕，不改变任何既有调用语义。

    ``via="spool"`` 表示两条通道都没送达、消息已落盘待重放——调用方仍应把
    ``ok=False`` 当作"本轮未送达"处理（重试计数/信号补发逻辑不变），但消息
    不再永久丢失：``push_spool_replay`` 会在通道恢复后补发。

    CL-20261228-18：``priority`` 缺省时按标题/source/category 自动判定——
    交易信号与 CRIT 标题实时发送；其余消息在交易时段内或非紧急预算耗尽时
    入 ``ops.push_deferred`` 队列（返回 ``via="deferred:*"``，与 suppressed
    一样视为「本轮已接管」），收盘后由 :func:`flush_deferred_digest` 一次汇总。
    """
    # CL-20261207-02：state 在交易时段只留痕不发送。
    # 返回 True 是刻意的——调用方据此写去重留痕，下一轮不会重试/误报推送失败；
    # channel="suppressed" 让流水可见「消息被分级拦截」而非「 silently lost」。
    if category == CAT_STATE and _state_suppressed_now():
        _ledger(source or "state", "suppressed", True, title)
        logger.info(f"[notify] state 交易时段抑制（盘前/盘后汇总）: {title}")
        return True, "suppressed:state-in-session"

    eff_prio = priority
    if _policy_applies(source, category, title, priority):
        prio = _resolve_priority(category, source, title, priority)
        eff_prio = prio
        if prio == PRIORITY_CRITICAL:
            # 紧急类只在客户端总上限处拦下（给平台 200 次留余量），落 spool 待重放
            limit = daily_request_limit()
            if limit > 0 and _budget_used() >= limit:
                saved = spool_write(title, content, source=source,
                                    reason="daily_request_budget_hard_cap",
                                    category=category, priority=eff_prio)
                _ledger(source,
                        (CHANNEL_CLIENT_BLOCKED if saved else "none"),
                        False, title)
                logger.warning(
                    f"[notify] 今日 pushplus 请求已达客户端上限 {limit}，"
                    f"紧急消息暂存 spool: {title}")
                return False, ("spool" if saved else "none")
        else:
            reason = ""
            if _state_suppressed_now():
                reason = "in-session"
            elif not _normal_budget_available():
                reason = "daily-budget"
            if reason and deferred_enqueue(title, content, source=source):
                _ledger(source, "deferred", True, title)
                logger.info(f"[notify] 非紧急消息暂存收盘汇总({reason}): {title}")
                return True, f"deferred:{reason}"

    _TL.last_outcome = None
    if send_pushplus(title, content):
        _ledger(source, "pushplus", True, title)
        return True, "pushplus"
    outcome = getattr(_TL, "last_outcome", None)
    if fallback_webhook:
        logger.warning("[notify] pushplus 失败，降级备用 webhook")
        if send_webhook(fallback_webhook, title, content):
            _ledger(source, "webhook", True, title)
            return True, "webhook"
    # CL-20261129-11：两条通道都失败 → 落盘待重放，而非直接丢弃
    # CL-20261229-06：客户端侧拦截（0 HTTP 请求）记 client_blocked，与真实投递失败区分；
    #   但若连 spool 都落不下（saved=None），仍记 none（真丢失风险，守卫必须 FAIL）。
    saved = spool_write(title, content, source=source,
                        reason=("client_blocked" if outcome in _CLIENT_BLOCK_OUTCOMES
                                else "all_channels_failed"),
                        category=category, priority=eff_prio)
    if not saved:
        ledger_ch = "none"
    elif outcome in _CLIENT_BLOCK_OUTCOMES:
        ledger_ch = CHANNEL_CLIENT_BLOCKED
    else:
        ledger_ch = "spool"
    _ledger(source, ledger_ch, False, title)
    if saved:
        logger.warning(f"[notify] 全部通道失败，已落 spool 待重放: {title}")
    return False, ("spool" if saved else "none")


__all__ = ["send_pushplus", "send_webhook", "send_notify",
           "spool_write", "spool_pending", "spool_stats", "SPOOL_DIR",
           "CHANNEL_CLIENT_BLOCKED",
           "daily_request_limit", "critical_reserve", "minute_request_limit",
           "channel_status",
           "flush_deferred_digest", "deferred_enqueue", "deferred_pending"]

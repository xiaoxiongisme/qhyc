# -*- coding: utf-8 -*-
"""CL-20261206-07：S2 人工信号账本、一次性回执与持仓提醒。

边界：本模块只写 manual_trading.*，绝不调用券商/SIM 下单，绝不写
execution_order / execution_position / five_min_exit_plan。正式盘中信号必须
同时满足总开关开启和手机可访问的公网回执地址已配置，否则保持关闭。
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import secrets
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterator
from urllib.parse import urlparse

from sqlalchemy import text

from app.core.logging import logger
from app.strategies.five_min.indicators import S2_PRESET, S2_SYMBOLS

CST = timezone(timedelta(hours=8))
REPLIES = {"PLACED", "FILLED", "SKIPPED", "NOT_SEEN"}
# PLACED（已挂单）状态的额度占用上限：超时后由 expire_stale 强制释放，避免单笔未回执永久阻塞全部品种。
# 同时用作二次回执窗口（PLACED 后允许在此时限内改为 FILLED/SKIPPED）。
PLACED_HOLD_MINUTES = 60
MANUAL_CFG = {**S2_PRESET, "risk_r": 1000.0, "max_open": 1,
              "max_signal_age_bars": 1}
DAY_SLOTS = ((time(9), time(10, 15)), (time(10, 30), time(11, 30)),
             (time(13, 30), time(15)))


def cst_now(now: datetime | None = None) -> datetime:
    n = now or datetime.now(CST)
    return n.replace(tzinfo=CST) if n.tzinfo is None else n.astimezone(CST)


def floor_5m(value: datetime) -> datetime:
    n = cst_now(value)
    return n.replace(minute=n.minute // 5 * 5, second=0, microsecond=0)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def valid_base_url(value: str) -> bool:
    try:
        p = urlparse((value or "").strip())
        return p.scheme == "https" and bool(p.hostname) and not p.username and not p.password \
            and not p.query and not p.fragment
    except ValueError:
        return False


def reply_url_reachable(base_url: str, *, timeout: float = 6.0) -> bool:
    """CL-20261213-04: 推送前探测回执域名 /health 是否真实可达。

    trycloudflare 临时隧道重启后域名会漂移；同步脚本虽每分钟回写新域名并验证可达，
    但两次同步之间仍可能出现隧道不可用。推送不可达链接毫无意义（用户点了打不开），
    故生产路径在发 PushPlus 前做一次轻量探测。网络异常一律视为不可达（fail-closed）。
    CL-20261213-06: 切固定域名 qh6688.ccwu.cc 后，Cloudflare 会拦截 urllib 默认
    User-Agent（Python-urllib/*）返回 403，必须用浏览器 UA 构造 Request，否则
    全部信号被误判为不可达而拒绝推送（curl 实测 200 / urllib 默认 403）。
    """
    import urllib.request
    target = (base_url or "").rstrip("/") + "/health"
    req = urllib.request.Request(
        target, headers={"User-Agent": "Mozilla/5.0 (compatible; QHYC-HealthProbe/1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 0)) == 200
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[manual] 回执域名探测失败 target={target} err={type(exc).__name__}")
        return False


def active_session(now: datetime) -> bool:
    """完整日盘；午休/小节休市/收盘后一律 false，不跨时段执行。"""
    n = cst_now(now)
    return any(lo <= n.time() < hi for lo, hi in DAY_SLOTS)


def _bar_close_grace(now: datetime, minutes: int = 5) -> bool:
    """CL-20261214-04：时段末根bar收盘后的扫描宽限窗。

    末根bar的收盘时刻恰等于时段上界（10:15/11:30/15:00），此时
    active_session(now) 已 false，但 floor_5m(now)==bar+5min 仍成立。
    若按 now 判时段会把这根bar永久丢弃且不留事件痕迹。
    纯整数分钟比较，避开 aware/naive datetime 混比。
    """
    t = cst_now(now).time()
    tm = t.hour * 60 + t.minute
    for _, hi in DAY_SLOTS:
        hm = hi.hour * 60 + hi.minute
        if hm <= tm < hm + minutes:
            return True
    return False


def session_scan_ok(now: datetime) -> bool:
    """CL-20261214-04：新信号扫描时段门 = 连续时段内 或 末根收盘宽限窗内。"""
    return active_session(now) or _bar_close_grace(now)


def signal_window(bar_ts: datetime, now: datetime, validity_minutes: int = 10) -> bool:
    """只接受刚收盘的完整5m桶，且bar本身属于有效交易时段、未过有效期。

    CL-20261214-04：时段归属改由 bar 决定（active_session(b)），不再要求
    「扫描当下」仍在时段内——否则时段末根bar（10:10/11:25/14:55）在收盘
    时刻扫描时会被静默拒绝。时效与时效上限仍按 now 判定，不放宽。

    CL-20261214-10 口径正名：validity_minutes 是「从 bar 起点起算的信号总有效期」，
    不是用户看到信号后的可回执时长。信号在 bar 收盘（bar+5min）才落库，
    用户实际回执窗口 = validity_minutes - 5 分钟；expires_at 恒为 bar+validity。
    """
    b, n = cst_now(bar_ts), cst_now(now)
    if b != floor_5m(b) or not active_session(b):
        return False
    if not any(lo <= b.time() < hi for lo, hi in DAY_SLOTS):
        return False
    return floor_5m(n) == b + timedelta(minutes=5) and n < b + timedelta(minutes=validity_minutes)


def size_lots(*, risk_budget: float, atr: float, multiplier: float, tick: float,
              entry_px: float, side: int, margin_rate: float, margin_cap: float,
              fee_open: float, fee_close: float, slip_ticks: float = 1.0) -> dict[str, Any]:
    """与人工回测一致：计划风险含1.75ATR止损、两边费用和两边1跳滑点。"""
    vals = (risk_budget, atr, multiplier, tick, entry_px, margin_rate,
            margin_cap, fee_open, fee_close, slip_ticks)
    if side not in (-1, 1) or not all(math.isfinite(float(x)) for x in vals):
        raise ValueError("手数计算参数非法")
    if min(atr, multiplier, tick, entry_px, margin_rate, margin_cap) <= 0 or margin_rate > 1:
        raise ValueError("手数计算参数必须为正，保证金率必须位于(0,1]")
    if min(risk_budget, fee_open, fee_close, slip_ticks) < 0:
        raise ValueError("风险/费用/滑点不能为负")
    r_unit = 1.75 * atr * multiplier
    reserved = 2 * tick * slip_ticks + fee_open + fee_close
    denom = r_unit + reserved
    risk_lots = math.floor((risk_budget - reserved) / denom) if risk_budget > reserved else 0
    margin_lots = math.floor(margin_cap / (entry_px * multiplier * margin_rate))
    lots = max(0, min(risk_lots, margin_lots))
    return {"lots": lots, "r_unit": r_unit, "risk_lots": risk_lots,
            "margin_lots": margin_lots, "margin_estimate": lots * entry_px * multiplier * margin_rate,
            "stop_px": entry_px - side * r_unit / multiplier,
            "reserved_cost": reserved,
            "planned_risk": lots * denom}


@contextmanager
def serialized(session) -> Iterator[None]:
    """人工信号与回执共用一把事务锁，防推送/回执/扫描并发穿透。"""
    session.execute(text("SELECT pg_advisory_xact_lock(2026120707)"))
    yield


def _setting(session, *, lock: bool = False) -> dict[str, Any]:
    row = session.execute(text(
        "SELECT * FROM manual_trading.setting WHERE id=true" + (" FOR UPDATE" if lock else "")
    )).mappings().first()
    if not row:
        raise RuntimeError("人工信号设置缺失（迁移104未应用）")
    return dict(row)


def get_setting(session) -> dict[str, Any]:
    out = _setting(session)
    for key in ("capital", "risk_budget", "margin_cap", "margin_rate", "slip_ticks"):
        out[key] = float(out[key])
    return out


def update_setting(session, *, enabled: bool | None = None, public_base_url: str | None = None,
                   **values: Any) -> dict[str, Any]:
    """受API Key保护的设置入口。启用前强制要求HTTPS公网回执地址。"""
    allowed = {"capital", "risk_budget", "margin_cap", "margin_rate", "slip_ticks"}
    unknown = set(values) - allowed
    if unknown:
        raise ValueError(f"不允许修改的字段: {sorted(unknown)}")
    with serialized(session):
        cur = _setting(session, lock=True)
        enabled = cur["enabled"] if enabled is None else bool(enabled)
        base = cur["public_base_url"] if public_base_url is None else str(public_base_url).strip().rstrip("/")
        if enabled and not valid_base_url(base):
            raise ValueError("启用正式人工信号前必须配置手机可访问的HTTPS公网回执地址")
        sets, params = ["enabled=:enabled", "public_base_url=:base", "updated_at=now()"], {
            "enabled": enabled, "base": base}
        for key, val in values.items():
            if key in {"margin_rate"} and not 0 < float(val) <= 1:
                raise ValueError("margin_rate 必须位于 (0,1]")
            if key in {"capital", "risk_budget", "margin_cap", "slip_ticks"} and float(val) < 0:
                raise ValueError(f"{key} 不能为负")
            sets.append(f"{key}=:{key}")
            params[key] = val
        session.execute(text("UPDATE manual_trading.setting SET " + ",".join(sets) + " WHERE id=true"), params)
    return get_setting(session)


def _event(session, signal_id: int | None, kind: str, payload: dict | None = None) -> None:
    session.execute(text("INSERT INTO manual_trading.event(signal_id,kind,payload) "
                         "VALUES (:s,:k,CAST(:p AS jsonb))"),
                    {"s": signal_id, "k": kind, "p": json.dumps(payload or {}, ensure_ascii=False)})


def _fee(session, real_symbol: str, action: str, px: float, day: date) -> float:
    from app.data.cost import fee_yuan_per_lot
    return float(fee_yuan_per_lot(real_symbol, action, px, contract=real_symbol, on_date=day))


def _coerce_trade_date(value: object) -> date:
    """把 signal.trade_date（date/datetime/ISO 字符串）统一为 date，供费率字典查询。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def reported_stop_px(sig: Any, reported_px: float) -> float:
    """CL-20261227-06：按信号的价格单位初损距离重建上报价止损。

    ``r_unit = 1.75 * atr * multiplier`` 是「元/手」风险距离，不是价格单位；
    ``signal.stop_px = entry_px - side * r_unit / multiplier`` 才是价格。
    上报价成交后应平移同一价格初损距离，否则把元/手直接当价格偏移会令
    初损错配 ``(1 - 1/multiplier) * r_unit``（实测 0.80~0.99R）。
    """
    side = int(sig["side"])
    stop_dist_price = abs(float(sig["entry_px"]) - float(sig["stop_px"]))
    return float(reported_px) - side * stop_dist_price


def _contract(session, symbol: str, day: date) -> tuple[str, str]:
    from app.execution.roll_policy import select_real_contract
    real, exchange, _, _ = select_real_contract(session, symbol, day)
    if not real or not exchange:
        raise ValueError(f"{symbol} 无真实合约映射")
    return str(real).upper(), str(exchange).upper()


def create_from_intents(session, intents: list[dict[str, Any]], *, now: datetime | None = None
                        ) -> list[int]:
    """把 READY 意图转成人工信号。无开关/无地址/有时段外意图时安全跳过。"""
    n = cst_now(now)
    ids: list[int] = []
    with serialized(session):
        cfg = _setting(session, lock=True)
        if not cfg["enabled"] or not valid_base_url(cfg["public_base_url"]):
            return ids
        if _has_active(session):
            return ids
        # max_open=1：按品种字典序择一，创建成功后即停。不能依赖唯一索引兜底，
        # 否则第二条INSERT抛IntegrityError会回滚整轮（含第一条信号）。
        for it in sorted(intents, key=lambda x: str(x.get("symbol_continuous", ""))):
            if it.get("status") != "READY":
                continue
            sig = it.get("signal") or {}
            bar = cst_now(datetime.fromisoformat(str(sig.get("dt")).replace("Z", "+00:00")))
            if not signal_window(bar, n, int(cfg["validity_minutes"])):
                continue
            sym = str(it["symbol_continuous"])
            if sym not in S2_SYMBOLS:
                raise ValueError(f"非S2白名单品种: {sym}")
            real, exchange = _contract(session, sym, n.date())
            side = int(sig["side"])
            if side not in (-1, 1):
                raise ValueError("方向非法")
            entry = float(it["entry_px"])
            tick = float(it["tick"])
            from app.data.barstore import variety_spec
            multiplier = float(variety_spec(sym)["multiplier"])
            fo = _fee(session, real, "OPEN", entry, n.date())
            # 跨日平仓按较贵档预留，不用便宜的CLOSE_TODAY冒充全生命周期成本。
            fc = max(_fee(session, real, "CLOSE_TODAY", entry, n.date()),
                     _fee(session, real, "CLOSE_YEST", entry, n.date()))
            sized = size_lots(risk_budget=float(cfg["risk_budget"]), atr=float(it["atr"]),
                              multiplier=multiplier,
                              tick=tick, entry_px=entry, side=side, margin_rate=float(cfg["margin_rate"]),
                              margin_cap=float(cfg["margin_cap"]), fee_open=fo, fee_close=fc,
                              slip_ticks=float(cfg["slip_ticks"]))
            if sized["lots"] < 1:
                _event(session, None, "SIZE_BLOCKED", {"symbol": sym, **sized})
                continue
            key = f"MANUAL-S2:{sym}:{bar.isoformat()}"
            # CL-20261214-10：有效期从 bar 起点起算（非用户回执窗口）；本轮
            # 在 bar+5min 收盘落库，故用户实际回执窗口 = validity_minutes - 5 分钟。
            expires = bar + timedelta(minutes=int(cfg["validity_minutes"]))
            ep = dict(it["exit_plan"])
            plan = {"exit_mode": "evx", "direction": "LONG" if side > 0 else "SHORT",
                    "atr": float(it["atr"]), "trail_atr": 2.0, "be_atr": 1.0,
                    "max_bars": 240, "init_stop": sized["stop_px"],
                    "r_unit": sized["r_unit"], "mult": multiplier,
                    "tick": tick, "signal": sig, "cfg": MANUAL_CFG}
            sid = session.execute(text("""
                INSERT INTO manual_trading.signal
                  (signal_key,trade_date,symbol,real_symbol,exchange,side,lots,entry_px,stop_px,
                   atr,r_unit,margin_estimate,fee_open,fee_close,bar_ts,expires_at,plan)
                VALUES (:key,:day,:sym,:real,:ex,:side,:lots,:entry,:stop,:atr,:r,:margin,:fo,:fc,:bar,:exp,CAST(:plan AS jsonb))
                ON CONFLICT (signal_key) DO NOTHING RETURNING id
            """), {"key": key, "day": n.date(), "sym": sym, "real": real, "ex": exchange,
                   "side": side, "lots": sized["lots"], "entry": entry, "stop": sized["stop_px"],
                   "atr": float(it["atr"]), "r": sized["r_unit"], "margin": sized["margin_estimate"],
                   "fo": fo, "fc": fc, "bar": bar, "exp": expires,
                   "plan": json.dumps(plan, ensure_ascii=False, default=str)}).scalar()
            if sid:
                ids.append(int(sid))
                _event(session, int(sid), "CREATED", {"lots": sized["lots"], "bar_ts": str(bar)})
                break
    return ids


def _has_active(session) -> bool:
    return bool(session.execute(text("""
        SELECT 1 FROM manual_trading.signal
         WHERE status IN ('PENDING','PUSHED','PLACED') LIMIT 1
    """)).first() or session.execute(text("""
        SELECT 1 FROM manual_trading.position
         WHERE status IN ('OPEN','EXIT_PENDING') LIMIT 1
    """)).first())


def expire_stale(session, *, now: datetime | None = None) -> int:
    n = cst_now(now)
    rows = session.execute(text("""
        UPDATE manual_trading.signal SET status='EXPIRED', reply='NOT_SEEN', updated_at=now()
         WHERE status IN ('PENDING','PUSHED') AND expires_at <= :n
        RETURNING id
    """), {"n": n}).all()
    for (sid,) in rows:
        _event(session, int(sid), "EXPIRED", {"at": str(n)})
    # PLACED 独立超时：以 reply_at 为基准，超过 PLACED_HOLD_MINUTES 强制释放额度。
    # 不改写 reply（用户确实挂过单，保留审计语义），仅清空 token 防止迟到的二次回执。
    cutoff = n - timedelta(minutes=PLACED_HOLD_MINUTES)
    placed = session.execute(text("""
        UPDATE manual_trading.signal
           SET status='EXPIRED', reply_token_hash=NULL, reply_expires_at=NULL, updated_at=now()
         WHERE status='PLACED' AND reply_at IS NOT NULL AND reply_at <= :cutoff
        RETURNING id
    """), {"cutoff": cutoff}).all()
    for (sid,) in placed:
        _event(session, int(sid), "PLACED_TIMEOUT",
               {"at": str(n), "hold_min": PLACED_HOLD_MINUTES})
    return len(rows) + len(placed)


def render_signal(row: dict[str, Any], *, base_url: str, token: str,
                  now: datetime | None = None) -> tuple[str, str]:
    n = cst_now(now)
    side = "多" if int(row["side"]) > 0 else "空"
    px = lambda x: f"{float(x):,.4f}".rstrip("0").rstrip(".")
    link = f"{base_url}/manual/reply/{token}"
    title = f"S2人工信号 {n:%H:%M}｜{row['symbol']} {side} {row['lots']}手"
    body = "\n".join([
        f"## S2 盘中正式信号 {n:%m-%d %H:%M}", "",
        f"- **{row['symbol']} → {row['real_symbol']} {side} {row['lots']}手**",
        f"- 参考限价 **{px(row['entry_px'])}**；初损 **{px(row['stop_px'])}**",
        f"- 计划风险预算1000元；1R={px(row['r_unit'])}元；保证金预估{float(row['margin_estimate']):,.0f}元",
        f"- ATR {px(row['atr'])}；1ATR保本 / 2ATR吊灯 / 240根5m TIME",
        f"- 信号bar {cst_now(row['bar_ts']):%H:%M}，有效期至 {cst_now(row['expires_at']):%H:%M}；过号不追。", "",
        "**这是人工决策信号，不是自动成交。请勿在午休/小节休市跨时段执行。**",
        f"[打开固定回执页]({link})", "",
        "回执：已挂单 / 已成交 / 不执行 / 未看到。未回执且到期将记为未看到。",
        "> 1000元是计划风险预算，跳空可导致实际亏损超过预算。",
    ])
    return title, body


def _send_pushplus(title: str, body: str) -> tuple[bool, str]:
    """人工交易消息只走PushPlus，禁止进入通用spool造成过期信号补发。

    retries=0：本调用在 serialized() 事务锁内，重试与 10s 超时会阻塞并发回执/上传；
    人工信号本就靠下轮扫描在有效期内重试（失败仍 PENDING），无需在同一次调用内重试
    （CL-20261206-13）。
    """
    from app.notify.pushplus import send_pushplus
    try:
        return (True, "pushplus") if send_pushplus(title, body, retries=0) else (False, "none")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[manual] PushPlus异常: {type(exc).__name__}: {exc}")
        return False, "none"


def push_pending(session, *, now: datetime | None = None, send=None, probe=None) -> int:
    """发送待推信号；成功才PUSHED，spool/失败仍PENDING，有效期由expire_stale截断。

    CL-20261213-04: send 被注入时为测试态，跳过真实网络探测以保留既有测试语义；
    生产路径用 probe（默认 reply_url_reachable）探测回执域名可达后才推送。
    探测放在 serialized 锁外，避免网络等待阻塞回执/上传并发。
    """
    n = cst_now(now)
    sent = 0
    if send is None:
        cfg_probe = _setting(session)
        base = str(cfg_probe["public_base_url"] or "")
        if valid_base_url(base) and not (probe or reply_url_reachable)(base):
            logger.warning("[manual] 回执域名不可达，跳过本轮推送（信号保持PENDING待下轮重试）")
            return 0
    with serialized(session):
        cfg = _setting(session, lock=True)
        if not cfg["enabled"] or not valid_base_url(cfg["public_base_url"]):
            return 0
        rows = session.execute(text("""
            SELECT * FROM manual_trading.signal
             WHERE status='PENDING' AND expires_at > :n ORDER BY id
             FOR UPDATE SKIP LOCKED
        """), {"n": n}).mappings().all()
        for raw in rows:
            row = dict(raw)
            token = secrets.token_urlsafe(32)
            token_h = token_hash(token)
            # 先持久化哈希再发送；进程在发送中崩溃也不会生成第二个不同回执链接。
            session.execute(text("UPDATE manual_trading.signal SET reply_token_hash=:h, "
                                 "reply_expires_at=:e, push_attempts=push_attempts+1, updated_at=now() WHERE id=:i"),
                            {"h": token_h, "e": row["expires_at"], "i": row["id"]})
            title, body = render_signal(row, base_url=cfg["public_base_url"], token=token, now=n)
            ok, via = (send or _send_pushplus)(title, body)
            if ok:
                session.execute(text("UPDATE manual_trading.signal SET status='PUSHED', pushed_at=now(), "
                                     "last_error=NULL, updated_at=now() WHERE id=:i"), {"i": row["id"]})
                _event(session, int(row["id"]), "PUSHED", {"via": via})
                sent += 1
            else:
                session.execute(text("UPDATE manual_trading.signal SET last_error=:e, updated_at=now() WHERE id=:i"),
                                {"i": row["id"], "e": f"via={via}"})
                _event(session, int(row["id"]), "PUSH_FAILED", {"via": via})
    return sent


def lookup_reply(session, token: str, *, now: datetime | None = None) -> dict[str, Any]:
    if not token or len(token) > 128:
        raise ValueError("回执链接无效")
    n = cst_now(now)
    row = session.execute(text("SELECT * FROM manual_trading.signal WHERE reply_token_hash=:h"),
                          {"h": token_hash(token)}).mappings().first()
    if not row:
        raise ValueError("回执链接无效")
    out = dict(row)
    if out["status"] not in ("PUSHED", "PLACED") or cst_now(out["reply_expires_at"]) < n:
        raise ValueError("回执已失效或已处理")
    return out


def _proxy_position(session, row: dict[str, Any], reply: str) -> None:
    if reply == "PLACED":
        return  # 已挂单占额度但尚无持仓；成交后由记录上传/FILLED回执补建。
    if reply == "FILLED":
        session.execute(text("""
            INSERT INTO manual_trading.position
              (signal_id,symbol,real_symbol,side,lots,entry_px,entry_px_source,init_stop,r_unit,
               atr,cur_stop,peak_px,max_bars,entry_bar_ts)
            VALUES (:s,:sym,:real,:side,:lots,:px,'limit_proxy',:stop,:r,:atr,:stop,:px,240,:bar)
            ON CONFLICT (signal_id) DO NOTHING
        """), {"s": row["id"], "sym": row["symbol"], "real": row["real_symbol"], "side": row["side"],
               "lots": row["lots"], "px": row["entry_px"], "stop": row["stop_px"], "r": row["r_unit"],
               "atr": row["atr"], "bar": floor_5m(cst_now(row["bar_ts"])) + timedelta(minutes=5)})


def reply(session, token: str, choice: str, *, now: datetime | None = None) -> str:
    """capability回执。PLACED/FILLED占额度；SKIPPED/NOT_SEEN释放。
    PLACED 为非终结态：保留 token 并给 PLACED_HOLD_MINUTES 窗口，允许二次回执改为
    FILLED/SKIPPED（撤单）；终结态清空 token。超时由 expire_stale 兜底释放额度，
    防止 PLACED 无出口导致 _has_active 永久阻塞全部品种。"""
    if choice not in REPLIES:
        raise ValueError("回执选项非法")
    n = cst_now(now)
    with serialized(session):
        _setting(session, lock=True)  # 持设置行锁，串行化并发回执
        sig = lookup_reply(session, token, now=n)
        was_placed = sig["status"] == "PLACED"
        terminal = choice in ("FILLED", "SKIPPED", "NOT_SEEN")
        if terminal:
            # 终结态：清空 token，回执一次性失效
            session.execute(text("""
                UPDATE manual_trading.signal SET status=:st,reply=:rp,reply_at=:n,
                  reply_token_hash=NULL,reply_expires_at=NULL,updated_at=now()
                 WHERE id=:i AND status IN ('PUSHED','PLACED')
            """), {"st": choice, "rp": choice, "n": n, "i": sig["id"]})
        else:
            # PLACED 非终结：首次（PUSHED→PLACED）刷新 reply_at 并给宽限窗；
            # 二次（PLACED→PLACED）幂等，不刷新 reply_at 防无限续期。
            if was_placed:
                session.execute(text("""
                    UPDATE manual_trading.signal SET reply=:rp,updated_at=now()
                     WHERE id=:i AND status='PLACED'
                """), {"rp": choice, "i": sig["id"]})
            else:
                session.execute(text("""
                    UPDATE manual_trading.signal SET status='PLACED',reply=:rp,reply_at=:n,
                      reply_expires_at=:e,updated_at=now()
                     WHERE id=:i AND status='PUSHED'
                """), {"rp": choice, "n": n,
                       "e": n + timedelta(minutes=PLACED_HOLD_MINUTES), "i": sig["id"]})
        _proxy_position(session, sig, choice)
        _event(session, int(sig["id"]), "REPLY", {"reply": choice, "was_placed": was_placed})
    return choice


def reply_html(*, title: str, message: str, status: int = 200) -> str:
    safe_title, safe_message = html.escape(title), html.escape(message)
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{safe_title}</title>
<body style="font-family:system-ui;max-width:32rem;margin:3rem auto;padding:1rem">
<h1>{safe_title}</h1><p>{safe_message}</p><p><a href="/">返回系统</a></p></body></html>"""


def reply_page(session, token: str) -> tuple[str, dict[str, Any]]:
    row = lookup_reply(session, token)
    side = "多" if int(row["side"]) > 0 else "空"
    body = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>S2 固定回执</title>
<body style="font-family:system-ui;max-width:32rem;margin:2rem auto;padding:1rem">
<h1>S2 人工信号回执</h1><p><b>{html.escape(row['symbol'])}</b> {side} {row['lots']}手，
参考价 {float(row['entry_px']):.4f}，有效期至 {cst_now(row['expires_at']):%H:%M}。</p>
<p>1000元是计划风险预算，不是实际亏损硬上限。系统不会自动下单。</p>
<form id="r" method="post" action="/manual/reply/{html.escape(token)}">
<button name="reply" value="PLACED" form="r">已挂单</button>
<button name="reply" value="FILLED" form="r">已成交</button>
<button name="reply" value="SKIPPED" form="r">不执行</button>
<button name="reply" value="NOT_SEEN" form="r">未看到</button></form>
<p>「已成交/不执行/未看到」提交后立即失效，不可修改；「已挂单」保留 {PLACED_HOLD_MINUTES} 分钟内可再次回执改为「已成交/不执行」，超时自动失效并释放额度。已成交先按参考限价代理，记录上传后修正。</p>
</body></html>"""
    return body, row


def record_execution(session, *, signal_id: int, request_id: str, kind: str,
                     occurred_at: datetime, lots: int, price: float, source: str,
                     fee: float | None = None, attachment_path: str | None = None,
                     note: str | None = None) -> dict[str, Any]:
    """上传开/平仓记录；request_id幂等，重复请求返回原记录，绝不重复改持仓。"""
    import json
    if kind not in ("OPEN", "CLOSE") or source not in ("screenshot", "statement", "manual"):
        raise ValueError("记录类型/来源非法")
    if not request_id or len(request_id) > 128 or lots <= 0 or not math.isfinite(price) or price <= 0:
        raise ValueError("记录字段非法")
    if fee is not None and (not math.isfinite(fee) or fee < 0):
        raise ValueError("费用非法")
    with serialized(session):
        existing = session.execute(text("SELECT * FROM manual_trading.execution_report WHERE request_id=:r"),
                                   {"r": request_id}).mappings().first()
        if existing:
            return dict(existing)
        sig = session.execute(text("SELECT * FROM manual_trading.signal WHERE id=:i FOR UPDATE"),
                              {"i": signal_id}).mappings().first()
        if not sig:
            raise ValueError("信号不存在")
        if kind == "OPEN":
            if sig["status"] not in ("PLACED", "FILLED"):
                raise ValueError("该信号未报已挂单/已成交，不能补开仓记录")
            if lots != int(sig["lots"]):
                raise ValueError("开仓手数与信号不一致；部分成交请先修改信号再继续")
            # CL-20261213-09：上报价偏离校验（用户拍板口径，2026-12-13）。
            #   拒绝线 = 0.5 × r_unit（半个止损距离 = 0.5R）；告警线 = 信号价 1%。
            #   r_unit 是多倍 ATR 的风险距离（实测 8.75~175×ATR），不是 ATR 本身；
            #   选 R 口径而非 ATR/百分比，是为了让「1% 告警 → 0.5R 拒绝」形成
            #   真正分级：若用 0.5ATR（≈价格0.08%）或 0.5%，拒绝会先于 1% 告警
            #   触发，告警级形同虚设（实测 ATR≈价格0.17%）。
            #   拒绝 = 硬失败不落库；告警 = 留痕 + 推送，但允许上报（可纠正真实成本）。
            entry_px = float(sig["entry_px"])
            r_unit = float(sig["r_unit"])
            deviation = abs(float(price) - entry_px)
            reject_limit = 0.5 * r_unit
            warn_limit = 0.01 * entry_px
            if deviation > reject_limit:
                raise ValueError(
                    f"上报价 {price:.4g} 偏离信号价 {entry_px:.4g} 达 {deviation:.4g}，"
                    f"超过 0.5R({reject_limit:.4g})，拒绝上报；请核对成交回报"
                )
            if deviation > warn_limit:
                # 告警不阻断：真实成交价本就可能偏离信号价，允许修正成本，但必须留痕可追。
                _event(session, signal_id, "PRICE_DEVIATION_WARN", {
                    "signal_px": entry_px, "reported_px": float(price),
                    "deviation": deviation, "deviation_pct": round(deviation / entry_px, 6),
                    "warn_limit_1pct": round(warn_limit, 6),
                    "reject_limit_0p5r": round(reject_limit, 6),
                })
                try:
                    _send_pushplus(
                        f"⚠ 上报价偏离告警 {sig['symbol']}",
                        f"信号价 {entry_px:.4g}，上报价 {float(price):.4g}，"
                        f"偏离 {deviation/entry_px*100:.2f}%（>1% 告警线，<0.5R 拒绝线）。"
                        f"已按上报价建仓，请复核成交回报。")
                except Exception:  # noqa: BLE001 —— 告警推送失败不影响落库
                    logger.warning("[manual] 上报价偏离告警推送失败")
            # CL-20261227-06：用信号的价格单位初损距离重建止损，替代把元/手 r_unit
            # 直接当价格偏移的旧口径；显式复核重建止损仍在 CL-20261213-09 拍板的
            # 0.5R 覆盖边界内，防未来字段错配静默穿透。
            stop_reported = reported_stop_px(sig, price)
            if abs(stop_reported - float(sig["stop_px"])) > reject_limit + 1e-9:
                raise ValueError("上报价重建止损偏离信号初损超过 0.5R，拒绝上报")
            pos = session.execute(text("SELECT * FROM manual_trading.position WHERE signal_id=:i"),
                                  {"i": signal_id}).mappings().first()
            if not pos:
                session.execute(text("""
                    INSERT INTO manual_trading.position
                      (signal_id,symbol,real_symbol,side,lots,entry_px,entry_px_source,init_stop,r_unit,
                       atr,cur_stop,peak_px,max_bars,entry_bar_ts)
                    VALUES (:s,:sym,:real,:side,:lots,:px,:src,:stop,:r,:atr,:stop,:px,240,:bar)
                    ON CONFLICT (signal_id) DO NOTHING
                """), {"s": signal_id, "sym": sig["symbol"], "real": sig["real_symbol"],
                       "side": sig["side"], "lots": lots, "px": price, "src": "reported",
                       "stop": stop_reported,
                       "r": sig["r_unit"], "atr": sig["atr"],
                       "bar": floor_5m(cst_now(occurred_at)) + timedelta(minutes=5)})
            else:
                session.execute(text("UPDATE manual_trading.position SET entry_px=:px,"
                                     "entry_px_source='reported',init_stop=:stop,cur_stop=:stop,"
                                     "peak_px=:px,be_done=false WHERE signal_id=:s"),
                                {"px": price, "stop": stop_reported,
                                 "s": signal_id})
            session.execute(text("UPDATE manual_trading.signal SET status='FILLED',updated_at=now() WHERE id=:i"),
                            {"i": signal_id})
        else:
            pos = session.execute(text("SELECT * FROM manual_trading.position WHERE signal_id=:i FOR UPDATE"),
                                  {"i": signal_id}).mappings().first()
            # 离场提醒触发后持仓为EXIT_PENDING，用户按提醒平仓仍须能上传记录修正真实成本。
            if not pos or pos["status"] not in ("OPEN", "EXIT_PENDING"):
                raise ValueError("无在场人工持仓或已有平仓记录")
            if lots != int(pos["lots"]):
                raise ValueError("人工模式只支持全手数平仓记录")
            session.execute(text("UPDATE manual_trading.position SET status='CLOSED',exit_kind='REPORTED',"
                                 "exit_reference_px=:px,closed_at=:n WHERE id=:i"),
                            {"px": price, "n": occurred_at, "i": pos["id"]})
            gross = (price - float(pos["entry_px"])) * int(pos["side"]) * lots * float(sig["plan"]["mult"])
            # fee 是用户上报的平仓总费用；开仓费是「元/手」，必须乘手数（CL-20261206-13）。
            # CL-20261227-06：开仓费须按真实开仓上报价重算，而非沿用信号价预估；
            # 优先取 OPEN 上报记录价（FILLED 代理建仓无上报时回退持仓 entry_px）。
            # 注意此处 price 是平仓上报价，绝不可用于开仓费率查询。
            open_report_px = session.execute(text("""
                SELECT price FROM manual_trading.execution_report
                 WHERE signal_id=:i AND kind='OPEN' ORDER BY id DESC LIMIT 1
            """), {"i": signal_id}).scalar()
            open_px = float(open_report_px if open_report_px is not None else pos["entry_px"])
            fee_open_reported = _fee(session, str(sig["real_symbol"]), "OPEN",
                                     open_px, _coerce_trade_date(sig["trade_date"]))
            total_fee = float(fee or 0) + fee_open_reported * lots
            session.execute(text("UPDATE manual_trading.signal SET status='CLOSED' WHERE id=:i"), {"i": signal_id})
            _event(session, signal_id, "CLOSED", {"gross": gross, "fee": total_fee,
                                                  "net": gross - total_fee,
                                                  "fee_open_signal": float(sig["fee_open"]),
                                                  "fee_open_reported": fee_open_reported,
                                                  "open_px_for_fee": open_px})
        rid = session.execute(text("""
            INSERT INTO manual_trading.execution_report
              (request_id,signal_id,kind,occurred_at,lots,price,fee,source,attachment_path,note)
            VALUES (:r,:s,:k,:t,:l,:p,:f,:src,:a,:n) RETURNING id
        """), {"r": request_id, "s": signal_id, "k": kind, "t": occurred_at, "l": lots,
               "p": price, "f": fee, "src": source, "a": attachment_path, "n": note}).scalar()
        _event(session, signal_id, "RECORDED", {"kind": kind, "request_id": request_id})
        return dict(session.execute(text("SELECT * FROM manual_trading.execution_report WHERE id=:i"),
                                    {"i": rid}).mappings().first())


def _latest_contract_bar(session, real_symbol: str) -> datetime:
    return session.execute(text("""
        SELECT max(ts) FROM l0_raw.minute_bar
         WHERE layer='contract' AND symbol=:s AND ts > now() - interval '2 days'
    """), {"s": real_symbol}).scalar()


def _count_complete_bars(session, real_symbol: str, start: datetime, end: datetime) -> int:
    """只统计 entry_bar 之后、末分钟之前的完整5m桶；缺一根则fail-loud。"""
    rows = session.execute(text("""
        SELECT floor(extract(epoch FROM ts)/300)::bigint AS bucket, count(*) AS n
          FROM l0_raw.minute_bar
         WHERE layer='contract' AND symbol=:s AND ts > :start AND ts <= :end
         GROUP BY 1 ORDER BY 1
    """), {"s": real_symbol, "start": start, "end": end}).all()
    expected = int((cst_now(end) - cst_now(start)).total_seconds() // 300)
    if len(rows) != expected or any(int(n) != 5 for _, n in rows):
        raise ValueError(f"{real_symbol} 持仓窗口5m桶不完整：{len(rows)}/{expected}")
    return expected


def monitor_positions(session, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """复用EVX原语；仅生成离场提醒，绝不自动平仓。真实合约缺数据则跳过。"""
    from app.data.contract_price import load_contract_5m_close
    from app.strategies.five_min.exit_executor import update_evx_stop, decide_evx
    n = cst_now(now)
    out = []
    rows = session.execute(text("SELECT * FROM manual_trading.position "
                                "WHERE status='OPEN' OR (status='EXIT_PENDING' AND exit_notified_at IS NULL) "
                                "ORDER BY id"))
    for raw in rows.mappings():
        p = dict(raw)
        if p["status"] == "EXIT_PENDING":
            # 已触发但上一轮推送失败：按已锁定的触发类型/参考价重试，不重新判信号。
            out.append({"id": p["id"], "signal_id": p["signal_id"], "symbol": p["symbol"],
                        "real_symbol": p["real_symbol"], "side": p["side"], "lots": p["lots"],
                        "kind": p["exit_kind"], "reference_px": p["exit_reference_px"],
                        "bar_ts": str(p["exit_bar_ts"])})
            continue
        try:
            latest = _latest_contract_bar(session, p["real_symbol"])
            if latest is None:
                continue
            bar = floor_5m(cst_now(latest)) - timedelta(minutes=5)
            px = load_contract_5m_close(session, p["real_symbol"], bar_ts=bar)
            held = _count_complete_bars(session, p["real_symbol"], cst_now(p["entry_bar_ts"]), bar)
            state = update_evx_stop(p, last_price=px)
            session.execute(text("UPDATE manual_trading.position SET cur_stop=:stop,peak_px=:peak,"
                                 "be_done=:be,bars_held=:held WHERE id=:i"),
                            {"stop": state["cur_stop"], "peak": state["peak_px"], "be": state["be_done"],
                             "held": held, "i": p["id"]})
            p.update(state)
            kind = decide_evx(p, last_price=px, bars_held=held)
            if kind:
                session.execute(text("UPDATE manual_trading.position SET status='EXIT_PENDING',exit_kind=:k,"
                                     "exit_reference_px=:px,exit_bar_ts=:bar WHERE id=:i"),
                                {"k": kind, "px": px, "bar": bar, "i": p["id"]})
                _event(session, int(p["signal_id"]), "EXIT_ALERT", {"kind": kind, "reference_px": px})
                out.append({"id": p["id"], "signal_id": p["signal_id"], "symbol": p["symbol"],
                            "real_symbol": p["real_symbol"], "side": p["side"], "lots": p["lots"],
                            "kind": kind, "reference_px": px, "bar_ts": str(bar)})
        except Exception as exc:
            logger.warning(f"[manual] 持仓监控跳过 {p['real_symbol']}: {type(exc).__name__}: {exc}")
    return out


def push_exit_alerts(session, alerts: list[dict[str, Any]], *, now: datetime | None = None,
                     send=None) -> int:
    if not alerts:
        return 0
    with serialized(session):
        cfg = _setting(session, lock=True)
        if not cfg["enabled"] or not valid_base_url(cfg["public_base_url"]):
            return 0
        send = send or _send_pushplus
        sent = 0
        for a in alerts:
            side = "多" if int(a["side"]) > 0 else "空"
            kind = {"TRAIL": "止损/吊灯触发", "TIME": "240根TIME到期"}.get(a["kind"], a["kind"])
            title = f"S2人工离场提醒｜{a['symbol']} {kind}"
            body = (f"## S2 人工离场提醒\n\n- **{a['symbol']} → {a['real_symbol']} {side} {a['lots']}手**\n"
                    f"- {kind}；完整5m参考价 **{float(a['reference_px']):.4f}**\n"
                    f"- 数据bar {a['bar_ts'][:16]}\n\n> 请人工核对真实合约行情并决定平仓；系统不会自动下单。\n"
                    "> 平仓后请上传成交截图/记录，用于修正真实成本与R。")
            ok, _ = send(title, body)
            if ok:
                session.execute(text("UPDATE manual_trading.position SET exit_notified_at=now() WHERE id=:i"),
                                {"i": a["id"]})
                sent += 1
    return sent


def build_plan(session, *, now: datetime | None = None) -> dict[str, Any]:
    from app.strategies.five_min.brief import build_watchlist
    with serialized(session):
        cfg = _setting(session, lock=True)
        if not cfg["enabled"] or not valid_base_url(cfg["public_base_url"]):
            return {"sent": False, "skip": "人工信号未启用或未配置回执地址"}
        rows = build_watchlist(session, S2_SYMBOLS, MANUAL_CFG)
        candidates = [{k: r[k] for k in ("symbol", "side", "state", "close", "trigger_px",
                                         "stop_px", "atr", "dist_atr")} for r in rows if r["side"]]
        title, body = _render_plan(candidates, cst_now(now))
        from app.notify.pushplus import CAT_STATE, send_notify
        ok, via = send_notify(title, body, source="s2_manual_plan",
                              category=CAT_STATE)
        _event(session, None, "PLAN", {"candidates": len(candidates), "sent": ok})
    return {"sent": ok, "via": via, "candidates": len(candidates)}


def _render_plan(rows: list[dict[str, Any]], now: datetime) -> tuple[str, str]:
    title = f"S2人工盘前计划 {now:%m-%d}｜候选{len(rows)}"
    lines = [f"## S2 人工盘前计划 {now:%m-%d %H:%M}", "",
             "资金5万 / 计划风险1000元 / 保证金≤2万 / 最多1笔。候选不是下单指令。", ""]
    for r in rows[:10]:
        lines.append(f"- **{r['symbol']} {'多' if r['side']>0 else '空'}** {r['state']}；"
                     f"现价{r['close']:.4f}，EMA21={r['trigger_px']:.4f}，ATR={r['atr']:.4f}")
    if not rows:
        lines.append("今日无方向候选。不交易也是一种仓位。")
    lines += ["", "正式信号须盘中完整5m收盘上穿EMA21且hist/ATR>0.10；下一根开盘代理人工成交。",
              "信号自bar起点起10分钟有效（用户回执窗口约5分钟）；午休、10:15小节休市、15:00收盘后不跨时段执行。",
              "> 初损1.75ATR，1ATR保本，2ATR吊灯，240根TIME。跳空可能超过1000元计划风险。"]
    return title, "\n".join(lines)


def build_review(session, *, now: datetime | None = None) -> dict[str, Any]:
    n = cst_now(now)
    day = n.date()
    counts = dict(session.execute(text("""
        SELECT status,count(*) FROM manual_trading.signal WHERE trade_date=:d GROUP BY status
    """), {"d": day}).all())
    open_positions = int(session.execute(text(
        "SELECT count(*) FROM manual_trading.position WHERE status IN ('OPEN','EXIT_PENDING')"
    )).scalar() or 0)
    reports = int(session.execute(text("SELECT count(*) FROM manual_trading.execution_report WHERE occurred_at::date=:d"), {"d": day}).scalar() or 0)
    unreported = int(session.execute(text("""
        SELECT count(*) FROM manual_trading.position p JOIN manual_trading.signal s ON s.id=p.signal_id
         WHERE p.status IN ('OPEN','EXIT_PENDING') AND NOT EXISTS
           (SELECT 1 FROM manual_trading.execution_report r WHERE r.signal_id=p.signal_id AND r.kind='OPEN')
    """)).scalar() or 0)
    with serialized(session):
        cfg = _setting(session, lock=True)
        if not cfg["enabled"] or not valid_base_url(cfg["public_base_url"]):
            return {"sent": False, "counts": counts}
        title = f"S2人工复盘 {n:%m-%d}｜在场{open_positions}"
        body = ("## S2 人工收盘复盘\n\n" + "\n".join(f"- {k}: {v}" for k, v in sorted(counts.items()))
                + f"\n- 当前在场/待离场确认：{open_positions}\n- 今日上传记录：{reports}\n"
                  f"- 待补开仓记录：{unreported}\n\n"
                  "请上传成交截图或CSV/JSON记录，确认真实成交价、手续费与最终R。"
                  "PLACED未成交前仍占用信号额度；隔夜持仓须确认EVX止损。")
        from app.notify.pushplus import CAT_STATE, send_notify
        ok, via = send_notify(title, body, source="s2_manual_review",
                              category=CAT_STATE)
        _event(session, None, "REVIEW", {"counts": counts, "sent": ok})
    return {"sent": ok, "via": via, "counts": counts, "open_positions": open_positions,
            "reports": reports, "unreported": unreported}


def scan_and_notify(session, *, now: datetime | None = None) -> dict[str, Any]:
    from app.strategies.five_min.runner import scan_once
    n = cst_now(now)
    expire_stale(session, now=n)
    # 离场监控覆盖夜盘/午休；只有新信号扫描受连续日盘时段门限制。
    alerts = monitor_positions(session, now=n)
    exits = push_exit_alerts(session, alerts, now=n)
    # CL-20261214-04：末根bar收盘时刻（10:15/11:30/15:00）active_session 已 false，
    # 但那正是处理该bar的唯一窗口，用 session_scan_ok 放行宽限窗。
    if not session_scan_ok(n):
        return {"created": 0, "sent": 0, "exits": exits}
    # runner.session_now_ok 以 hour<15 判白盘，15:00 收盘末根会被拦；
    # 仅在宽限窗内放宽该门的 session 上界，signal_window 的bar时段判定仍严格。
    scan_cfg = MANUAL_CFG if active_session(n) else {**MANUAL_CFG, "session": (9, 16)}
    intents = scan_once(session, S2_SYMBOLS, now=n, cfg=scan_cfg, pool_id=None,
                        max_signal_age_bars=1)
    ids = create_from_intents(session, intents, now=n)
    sent = push_pending(session, now=n)
    return {"created": len(ids), "sent": sent, "exits": exits}

"""推送组装与发送门控（_format_push / _deliver / _heartbeat 推送包装）。

S2（CL-20261226-34）由 app/scheduler.py 纯搬运生成：函数体 AST 逐位等价，
仅对跨目录 __file__ 相对深度做 parents[1]→parents[2] 等价补偿。
"""
from __future__ import annotations


import time
from datetime import datetime, timezone
from sqlalchemy import text
from app.core.logging import logger
from app.data.tsdb_window import recent_max_sql
from app.notify import send_notify
from app.notify.pushplus import CAT_SIGNAL
from app.jobs.notify_format import (
    _fmt_money,
    _px_of,
)
from app.jobs.runtime import (
    _SH_TZ,
)


def _fusion_action(db: str, eng: str) -> str:
    if db == "FLAT" and eng == "LONG":
        return "买（开多）"
    if db == "FLAT" and eng == "SHORT":
        return "卖（开空）"
    if db == "LONG" and eng == "FLAT":
        return "平（平多）"
    if db == "SHORT" and eng == "FLAT":
        return "平（平空）"
    if db == "LONG" and eng == "SHORT":
        return "平多+反手开空"
    if db == "SHORT" and eng == "LONG":
        return "平空+反手开多"
    return "状态变化"


def _row_line(r: dict, show_levels: bool) -> str:
    """持仓一览的一行（紧凑）：方向 + 代码 名称 + 入场→现价 + 浮盈% [+ 止损/保本]。

    单根K超过 1 天（隔夜/周末/长假）时在行尾标注数据时间，避免误以为是最新价。
    """
    sym = r["symbol"]
    pnl = f"{r['pnl']:+.1%}" if r["pnl"] is not None else "-"
    line = (f"{r['icon']} {r['label']} "
            f"{_px_of(sym, r['entry'])}→{_px_of(sym, r['px'])} "
            f"{pnl} / {_fmt_money(r.get('pnl_yuan'))}")
    # 同 C1：0 是有意义的「清仓」，不能被 `or 1` 吞掉
    if (int(r["lots"]) if r.get("lots") is not None else 1) > 1:
        line += f" ×{int(r['lots'])}手"          # P1 加码：标明已加到手数
    if show_levels:
        if r["stop"] is not None:
            line += f" ｜⛔{_px_of(sym, r['stop'])}"
        if r["be_done"]:
            line += " 🎯✅"
        elif r["be_trigger"] is not None:
            line += f" 🎯{_px_of(sym, r['be_trigger'])}"
    if (r.get("age_min") or 0) > 1440:
        line += f" ⏱{r['latest_dt']:%m-%d %H:%M}"
    return line


def _format_push(rows: list[dict], signals: list[dict], changes: list[dict],
                 pending: list[dict], now: datetime, *, kind: str, max_rows: int,
                 show_levels: bool, data_asof: str | None = None) -> tuple[str, str]:
    """渲染推送正文（不发送）。返回 (title, content)。

    三段式，按"越靠上越需要动作"排序；无内容的段自动省略：
      ① 🚨 新信号   —— 开/平/反手，附 ⛔止损 / 🎯保本触发
      ② ⚠️ 止损变动 —— 吊灯止损上移、首次触发保本（可选推项）
      ③ 📋 持仓一览 —— 一行一个品种（代码 + 中文名）
    另加 ⏳ 待执行：近 signal_repeat_min 分钟内的开仓信号复提（防漏看）。
    kind: presession / signal / heartbeat
    """
    n_long = sum(1 for r in rows if r["side"] == "LONG")
    n_short = len(rows) - n_long
    if kind == "presession":
        head = "🌅 盘前持仓"
    elif signals:
        head = "🚨 融合策略信号"
    else:
        head = "📊 持仓简报"
    lines = [f"## {head} {now:%m-%d %H:%M}", ""]
    if rows:
        seg = f"持仓 **{len(rows)}** 个（多{n_long} 空{n_short}）"
        pnl_values = [r.get("pnl_yuan") for r in rows if r.get("pnl_yuan") is not None]
        if pnl_values:
            seg += f" ｜ 估算浮盈合计 **{_fmt_money(sum(pnl_values))}**"
            if len(pnl_values) < len(rows):
                seg += f"（{len(pnl_values)}/{len(rows)}个可估算）"
        if data_asof:
            seg += f" ｜ 数据截至 {data_asof}"
        lines.append(seg)
        lines.append("")

    if signals:
        opens = [x for x in signals if x.get("to") and x["to"] != "FLAT"]
        closes = [x for x in signals if x.get("action", "").startswith("平")]
        others = [x for x in signals if x not in opens and x not in closes]
        for title, group in (("开仓", opens), ("平仓", closes), ("其他", others)):
            if not group:
                continue
            lines.append(f"### 🚨 {title} {len(group)} 个")
            for sig in group:
                sym = sig["symbol"]
                a = sig["action"]
                icon = "🔴" if "开多" in a else ("🟢" if "开空" in a else "🟡")
                entry_px = sig.get("new_entry") or sig.get("close")
                line = f"{icon} {sig['label']}　{a} @ {_px_of(sym, entry_px)}"
                lines.append(line)
                if sig.get("pnl_yuan") is not None:
                    pnl_pct = f"{sig['pnl']:+.1%}" if sig.get("pnl") is not None else "-"
                    lines.append(
                        f"　　平仓估算盈亏 **{_fmt_money(sig['pnl_yuan'])}**（{pnl_pct}，未含费用）"
                    )
                if sig.get("levels"):
                    lv = sig["levels"]
                    lines.append(
                        f"　　⛔ 止损 {_px_of(sym, lv['stop'])} ｜ 🎯 保本 {_px_of(sym, lv['be_trigger'])}"
                    )
            lines.append("")

    if changes:
        lines.append(f"### ⚠️ 止损/加码变动 {len(changes)} 个")
        for c in changes:
            sym = c["symbol"]
            if c["kind"] == "be":
                lines.append(f"✅ {c['label']}　已挂保本 · 止损提到 {_px_of(sym, c['new'])}")
            elif c["kind"] == "add":
                # P1 利弗莫尔加码：止损此刻已在加权均价之上 → 整仓最差=保本
                tail = (f" ｜ 均价 {_px_of(sym, c['avg'])} ｜ ⛔止损 {_px_of(sym, c['stop'])}"
                        if c.get("avg") is not None and c.get("stop") is not None else "")
                lines.append(f"➕ {c['label']}　加码 至 **{c['new']}手**（{c['old']}→{c['new']}）"
                             f"　整仓已锁保本{tail}")
            else:
                lines.append(
                    f"↑ {c['label']}　止损 {_px_of(sym, c['old'])} → **{_px_of(sym, c['new'])}**"
                )
        lines.append("")

    if pending:
        lines.append(f"### ⏳ 待执行（{len(pending)} 个）")
        for p in pending:
            icon = "🔴" if p["side"] == "LONG" else "🟢"
            verb = "开多" if p["side"] == "LONG" else "开空"
            lines.append(
                f"{icon} {p['label']}　{verb} @ {_px_of(p['symbol'], p['entry'])}"
                f"（{p['at']:%H:%M} 推送，如已执行请忽略）"
            )
        lines.append("")

    if rows:
        shown = sorted(rows, key=lambda x: (0 if x["side"] == "LONG" else 1, x["symbol"]))
        if len(shown) > max_rows:
            shown = shown[:max_rows]
        lines.append("### 📋 持仓一览")
        for r in shown:
            lines.append(_row_line(r, show_levels))
        if len(rows) > max_rows:
            lines.append(f"…另有 {len(rows) - max_rows} 个未列")
        lines.append("")
        lines.append("> ⛔止损=入场∓2×ATR 与吊灯止损取更紧者；🎯触发保本后止损提到成本价。")
        lines.append("> 金额按信号价×合约乘数×手数估算，未含手续费/滑点，非实际成交账户盈亏。")
    elif not signals and not changes:
        lines.append("当前无持仓、无信号。")

    content = "\n".join(lines).rstrip()
    parts = [now.strftime("%H:%M")]
    if signals:
        parts.append(f"信号{len(signals)}")
    if changes:
        parts.append(f"止损{len(changes)}")
    if rows:
        parts.append(f"持仓{len(rows)}")
    title = "融合策略 " + "·".join(parts)
    return title, content


_PUSH_GATE: dict[str, datetime | None] = {"last_at": None, "startup_day": None}


def _deliver(title: str, content: str, settings) -> bool:
    """发送（主通道→备用通道），返回是否送达。

    ★ 2026-11-09（CL-20261109-18）：**不再写留痕表**。`fusion_push_log` 已 DROP ——
      它存的是「推送文本」（给人看的），对程序没有消费方；而 11-08 起生产推送源
      唯一化为 V5X.3 后它不再增长，却被 ops_monitor 当成推送活性数据源，
      造成「已 79 小时无成功推送」的永久误报。325 行历史已归档 CSV。
      唯一需要它的两处**节奏闸门**（上线通知同日去重、心跳最小间隔）改用进程内
      ``_PUSH_GATE``，语义退化为「同一进程内」，重启后最多多推一条。
      V3.4 自 2026-11-06 起停用（``fusion_v34_live_enabled=f``），本函数在生产
      不可达；若将来要复活 V3.4，必须补一个持久化留痕表，否则闸门跨重启失效。
    """
    ok, via = send_notify(title, content, settings.fusion.fallback_webhook,
                          category=CAT_SIGNAL)
    if not ok:
        logger.warning(f"[fusion] 推送未送达: {title}（via={via}）")
    if ok:
        _PUSH_GATE["last_at"] = datetime.now(timezone.utc)
    return ok


def _push_startup_notice(n_symbols: int, now: datetime, settings) -> None:
    """冷启动：只发一条极简上线通知（不列方向清单，避免与'新信号'混淆）

    两道闸门（2026-09-24 修复「每 15/30 分钟重复推送」）：
      ① 品种数为 0（无数据）时不推——此时"已记录 0 个品种基线"无意义；
      ② 同一自然日只推一次——数据表为空时 is_cold 会反复为真（无基线可建），
         否则用户每半小时收到一条"已启动"。
    闸门②原查 ``fusion_push_log(kind='startup')``；该表 2026-11-09 已删（CL-20261109-18），
    改记进程内 ``_PUSH_GATE['startup_day']``，且**只在送达成功后置位** —— 原实现是先落行
    再发送，发送失败也会被记成「今日已推」而永不重试。
    """
    if n_symbols <= 0:
        logger.info("[fusion] 冷启动但品种数为 0（无数据），跳过上线通知")
        return
    day_start = datetime(now.year, now.month, now.day, tzinfo=now.tzinfo)
    if _PUSH_GATE["startup_day"] == day_start:
        logger.info("[fusion] 今日已推送过上线通知，跳过")
        return
    f = settings.fusion
    content = "\n".join([
        "## 融合策略监控已启动",
        f"时间：{now:%Y-%m-%d %H:%M}",
        f"已记录 **{n_symbols}** 个品种的当前持仓基准。",
        "",
        "> 推送形态：**开/平/反手信号**即时推（附 ⛔止损 / 🎯保本位），"
        "**吊灯止损上移**≥0.5×ATR 补推，**盘前**（" + " / ".join(f.pre_session_times) + "）"
        "与盘中每 30 分钟各一份持仓清单。",
        "> 推送时段：" + " ｜ ".join(f.push_windows) + "；非交易日静默。",
        "> 同一笔开仓信号会在 2 小时内的每份简报里重复置顶，直到出现平仓/反手，避免你漏看。",
        "> 之前已持有的仓位属于历史信号，不会重复提醒。",
    ])
    if _deliver(f"融合策略已启动 {now:%H:%M}", content, settings):
        _PUSH_GATE["startup_day"] = day_start


def _collect_hourly_settled(s, f) -> None:
    """采集小时线，并对「刚收盘的那根K」做定稿复核（防用未定稿收盘价推信号）。

    起因（2026-09-15 JD 案例）：09:00-10:00 这根K在 10:00:00 收盘，而我们在 10:00:20
    就采集了 —— 数据源（新浪分钟线）此时还没定稿，返回 close=3814；1~2 分钟后被改写为 3810。
    后果：推送的入场价 3814 / 止损 3870 / 保本 3800 全套平移 4 点，用户在盘面上"找不到这个价"
    （他自己看的是定稿后的 3810），方向虽未变，但价位全部对不上。

    对策：若库中最新的小时K距当前时间不足 settle_delay_sec 秒，说明它可能尚未定稿
    —— 等够该秒数后再重采一次，用重采值覆盖。并在值确实被改写时留下告警日志，
    便于长期观测这个"数据源定稿漂移"的规模。
    """
    from app.ingest.hourly_collector import HourlyCollector
    from app.ingest.trading_window import is_hourly_collection_allowed
    if not is_hourly_collection_allowed():
        logger.info("[scheduler] B5 gate: 非交易日/非交易时段，跳过 hourly 定稿复核采集")
        return

    hc = HourlyCollector(s)
    hc.collect_all(data_length=800)

    settle = int(getattr(f, "settle_delay_sec", 0) or 0)
    if settle <= 0:
        return
    # CL-20261228-06：hourly_bar 620 chunks 无下界 max() 单次 6.1-7.9s、放大后端 RSS；
    # 加 7 天下界后 8.7ms，返回值逐位一致。
    mx = s.execute(text(recent_max_sql("hourly_bar", "trade_datetime"))).scalar()
    if mx is None:
        return
    if mx.tzinfo is None:
        mx = mx.replace(tzinfo=_SH_TZ)
    age = (datetime.now(_SH_TZ) - mx).total_seconds()
    if not (0 <= age < settle):
        return

    # 定稿指纹：同一时刻所有品种的 (根数, close 总和)
    fp = lambda: s.execute(  # noqa: E731
        text("select count(*), coalesce(sum(close),0) from hourly_bar where trade_datetime = :d"),
        {"d": mx},
    ).one()
    fp1 = fp()
    wait = settle - age + 3
    logger.info(f"[fusion] 最新K({mx:%Y-%m-%d %H:%M}) 刚收盘 {age:.0f}s，等 {wait:.0f}s 定稿后重采")
    time.sleep(wait)
    try:
        hc.collect_all(data_length=800)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[fusion] 定稿重采失败（沿用首采值）: {e}")
        return
    fp2 = fp()
    if fp1 != fp2:
        logger.warning(
            f"[fusion] ⚠ 定稿复核：{mx:%Y-%m-%d %H:%M} 这根K的值被数据源改写了 "
            f"(根数/收盘和 {fp1} → {fp2})，首采值已覆盖为定稿值"
        )
    else:
        logger.info(f"[fusion] 定稿复核通过：{mx:%Y-%m-%d %H:%M} 首采值即为定稿值")

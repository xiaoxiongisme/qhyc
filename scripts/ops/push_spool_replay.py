#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推送 spool 信箱重放（CL-20261129-11 / CL-20261229-02 / CL-20261229-04）。

背景
----
``fusion.fallback_webhook`` 在生产为空（2026-11-09 起实测），pushplus 是唯一
推送通道，且与运维告警共用同一账号额度。2026-11-06 真实发生过：告警刷爆额度后
返回 ``code=900 用户账号使用受限``，把**共用同一 token 的交易信号**一起打成静默，
``fusion_push_log`` 连续 7 条 ``delivered=f via=none``，用户侧表现为"这两天没信号"。

用户 2026-11-29 决定不引入外部 webhook，改为「本地 spool 信箱 + 定期重放」：
投递失败的消息不再直接丢弃，而是落盘待重放，账号恢复后自动补发——
把「静默丢失」降级为「延迟送达」。

如实边界（不要把它当成双通道）
------------------------------
spool **只能**防投递丢失，防不了账号级封禁期间的持续失败：封禁期间重放同样
失败，消息只会积压到恢复后一起补发，用户在封禁期间依然收不到。要真正消除
这个单点，仍需配置 ``fusion.fallback_webhook``（企业微信/钉钉/飞书机器人）。

CL-20261229-02（12-28/29 事故根治）
----------------------------------
12-28 20:10 起 pushplus 返回 code=900，本脚本每 10 分钟把全部积压逐条重放：
每条 ``send_notify`` → ``send_pushplus(retries=1)`` = 至多 2 次真实请求；23:52
前 22 轮全失败且 exit 1 → 调度流水记 failed → CRIT「调度作业失败: push_spool_replay」
→ 自己又落 spool，形成正反馈（用户侧近 4h 17 条 jobfail CRIT）；00:02 额度重置后
3 秒内连发 17 条 → 超过平台每分钟 5 次上限，后续全部 code=999。

现在改为：
  1. **通道暂停感知**：``channel_status().paused`` 为真 → 本轮 0 请求直接返回
     （通道状态机由 pushplus.py 维护；900 暂停到次日 00:00:30）；
  2. **同标题告警快照折叠**：``source=alert`` 且同标题只保留最新一条，旧快照
     移入 ``dead/superseded/`` 留证（告警摘要是状态快照，旧份已被新份覆盖）；
  3. **fail-fast**：任一消息发送失败即停止本轮（通道/额度/限频问题下继续逐条
     尝试只会白烧请求）；每条失败后通道状态已被 pushplus 记录，下一轮尊重它；
  4. **退出码语义**：0 = 本轮按策略执行完毕（含暂停跳过 / 有积压待下轮补发）；
     非 0 仅来自未捕获异常（脚本级崩溃）。通道受限不再记成 cron 作业失败，
     由 ``OPS-PUSH-DELIVERY-HEALTHY`` 守卫与 ``pushpaused`` 告警巡检覆盖。

CL-20261229-04（「为什么还连收 10 条」根治）
------------------------------------------
12-29 00:00 额度重置后旧重放把 20:10–23:52 积压的告警快照逐条补发：00:02 发 5 条
（3 条同标题摘要 + 2 条调度失败）、00:12 又发 5 条（4 条同标题摘要 + 1 条），
合计 10 条。三点残留缺陷：
  a. 超过时效的积压告警仍按实时 CRIT 逐条补发（内容早已过时、且同一事件散成
     digest + 单作业 alert 多条）→ 合并为**一条**历史告警补发汇总，原文件归档
     ``dead/folded/``；
  b. 旧版把 source 改写成 ``spool_replay:<orig>``，破坏交易信号白名单判定 →
     交易信号（12-28 21:12 S2 人工盘前计划）被误降级进收盘汇总；现同时透传
     落盘时保存的 ``category`` / ``priority``，并按原始 source 判定；
  c. 告警年龄必须按 ``first_seen`` 而非 mtime（失败重放会重写文件刷新 mtime，
     导致 3 小时前的积压看起来像刚生成）。

用法
----
    python scripts/ops/push_spool_replay.py              # 重放一轮
    python scripts/ops/push_spool_replay.py --dry-run    # 只统计不发
    python scripts/ops/push_spool_replay.py --max 20     # 本轮最多检查 20 条

退出码
------
  0  本轮按策略执行完毕（含通道暂停跳过、有积压待下轮补发；状态见 stdout JSON）
  非 0 仅来自未捕获异常（脚本级崩溃），保持 jobfail 对真崩溃的灵敏度
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(os.getenv("QHYC_ROOT") or Path(__file__).resolve().parents[2])
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: 超过该分钟数的积压告警不再逐条实时补发，折叠成一条历史告警汇总
#: （默认 15 分钟 > 告警巡检周期 10 分钟；env 可调）。
SPOOL_ALERT_STALE_MINUTES = float(os.getenv("SPOOL_ALERT_STALE_MINUTES", "15"))


def _message_age_minutes(rec: dict, p: Path) -> float:
    """按 ``first_seen`` 计算消息年龄（分钟）；缺失/非法回退文件 mtime。

    不能用 mtime：投递失败重放会重写 spool 文件刷新 mtime，导致数小时前的积压
    被误判成「刚生成」而继续逐条实时补发（CL-20261229-04）。
    """
    raw = str(rec.get("first_seen") or "")
    try:
        from datetime import datetime, timedelta, timezone

        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
        return max(0.0, (time.time() - dt.timestamp()) / 60.0)
    except Exception:  # noqa: BLE001 —— 旧文件/损坏格式回退 mtime
        try:
            return max(0.0, (time.time() - p.stat().st_mtime) / 60.0)
        except OSError:
            return 0.0


def _supersede_alert_snapshots(files, dead_dir, logger):
    """同标题 alert 快照只保留最新一条，旧份归档 ``dead/superseded/`` 留证。

    仅作用于 ``source == "alert"`` 的消息（告警摘要是「当前状态快照」，每轮按最新
    计数重算标题相同、正文不同；通道受限期间每轮都会生成新快照，逐份补发只会
    刷屏）。交易信号 / 其他来源不折叠。文件不删除，可审计。
    """
    groups: dict[str, list] = {}
    recs: dict = {}
    for p in files:
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 —— 损坏文件留给主循环按 skipped 处理
            continue
        if str(rec.get("source", "")) != "alert":
            continue
        title = rec.get("title", "")
        groups.setdefault(title, []).append(p)
        recs[p] = rec
    superseded = []
    sup_dir = dead_dir / "superseded"
    for title, ps in groups.items():
        if len(ps) < 2:
            continue
        ps.sort(key=lambda x: (str(recs[x].get("first_seen") or ""),
                               x.stat().st_mtime))
        for old in ps[:-1]:
            try:
                sup_dir.mkdir(parents=True, exist_ok=True)
                old.replace(sup_dir / old.name)
                superseded.append(old)
                logger.info(
                    f"[spool] 同标题告警旧快照归档 dead/superseded/: "
                    f"{title[:60]} ({old.name})")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[spool] 归档旧快照失败 {old.name}: {exc}")
    drop = set(superseded)
    return [p for p in files if p not in drop], superseded


def _fold_stale_alert_messages(stale, dead_dir, logger, fallback):
    """把过期积压告警合并为一条历史补发汇总（CL-20261229-04）。

    返回 ``(ok, folded_count, via, blocked)``：
      * ``folded_count > 0`` 表示原文件已归档/dead/folded（汇总已接管，
        含 ``via=spool`` 安全落盘待下轮）；
      * ``blocked=True`` 表示本轮不应继续尝试（通道受限/落盘失败，fail-fast）。
    """
    from app.notify.pushplus import CAT_ALERT, PRIORITY_CRITICAL, send_notify

    recs = []
    for p in stale:
        try:
            recs.append((p, json.loads(p.read_text(encoding="utf-8"))))
        except Exception:  # noqa: BLE001
            continue
    recs.sort(key=lambda pr: (str(pr[1].get("first_seen") or ""), pr[0].name))
    if not recs:
        return True, 0, "", False

    n = len(recs)
    lines = [f"## 📬 通道恢复补发：积压告警 {n} 条（已折叠为一条）", ""]
    for p, rec in recs:
        first = str(rec.get("first_seen") or "")[:16].replace("T", " ")
        title = (rec.get("title") or "").strip()[:80]
        body = " ".join((rec.get("content") or "").split())[:160]
        lines.append(f"- `{first}` **{title}**" + (f"：{body}" if body else ""))
    lines += [
        "",
        "> 超过 {0:.0f} 分钟的积压告警不再逐条实时补发，已合并为一条；"
        "最新告警仍按优先级单独发送。".format(SPOOL_ALERT_STALE_MINUTES),
    ]
    title = f"[qhyc] 历史告警补发 {n} 条（通道已恢复）"
    # 显式 critical：整批积压只发这一条，既避免连发轰炸，也保证通道刚恢复时
    # 不会被交易时段再延后一轮；合成消息若落 spool 由下一轮按普通文件补发。
    ok, via = send_notify(title, "\n".join(lines), fallback,
                          source="spool_replay:alert_digest",
                          category=CAT_ALERT, priority=PRIORITY_CRITICAL)
    if ok or via == "spool":
        folder = dead_dir / "folded"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for p, _rec in recs:
                p.replace(folder / p.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[spool] 折叠归档失败: {exc}")
        logger.info(
            f"[spool] 积压告警 {n} 条折叠为一条补发 via={via}"
            f"（原文件归档 dead/folded/）")
        return bool(ok), n, via, (not bool(ok))
    logger.warning(f"[spool] 折叠补发失败 via={via}，保留 {n} 条积压待下轮")
    return False, 0, via, True


def replay(max_items: int = 200, dry_run: bool = False) -> dict:
    from app.core.config import get_settings
    from app.core.logging import logger
    from app.notify.pushplus import (
        SPOOL_DIR,
        SPOOL_MAX_AGE_HOURS,
        channel_status,
        send_notify,
        spool_pending,
    )

    fallback = getattr(get_settings().fusion, "fallback_webhook", "") or ""
    files = spool_pending()[:max_items]
    dead_dir = SPOOL_DIR / "dead"

    stat = {"scanned": len(files), "sent": 0, "failed": 0,
            "dead": 0, "skipped": 0, "superseded": 0, "folded": 0,
            "status": "ok", "paused": "", "pending": len(files)}

    if dry_run:
        for p in files:
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
                age_h = _message_age_minutes(rec, p) / 60.0
                print(f"[dry] {age_h:6.1f}h attempts={rec.get('attempts', 0)} "
                      f"source={rec.get('source', '')} :: {rec.get('title', '')[:60]}")
            except Exception as exc:  # noqa: BLE001
                print(f"[dry] 无法解析 {p.name}: {exc}")
        return stat

    # ① 同标题告警快照折叠（旧快照已被新快照覆盖）
    files, superseded = _supersede_alert_snapshots(files, dead_dir, logger)
    stat["superseded"] = len(superseded)
    stat["pending"] = len(files)

    # ② 通道暂停中 → 本轮 0 请求（不消耗平台额度、不刷 999/900）
    cst = channel_status()
    if cst.get("paused"):
        stat["status"] = "paused"
        stat["paused"] = str(cst.get("reason") or "")
        logger.info(
            f"[spool] 推送通道暂停中（{stat['paused']}），本轮不重放，"
            f"积压 {len(files)} 条待恢复后补发")
        return stat

    # ③ 过期告警折叠（CL-20261229-04）：年龄按 first_seen，>阈值的告警快照
    #    不再逐条实时补发，合并为一条历史汇总；新鲜告警保留原优先级。
    stale_alert = []
    fresh_files = []
    for p in files:
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 —— 损坏文件留给主循环按 skipped 处理
            fresh_files.append(p)
            continue
        if (str(rec.get("source", "")) == "alert"
                and _message_age_minutes(rec, p) > SPOOL_ALERT_STALE_MINUTES):
            stale_alert.append(p)
        else:
            fresh_files.append(p)

    if stale_alert:
        ok, folded, via, blocked = _fold_stale_alert_messages(
            stale_alert, dead_dir, logger, fallback)
        if folded:
            stat["folded"] = folded
            stat["sent"] += 1 if ok else 0
            if not ok:
                stat["failed"] += 1
            stat["pending"] = len(spool_pending())
        if blocked:
            stat["status"] = "blocked"
            cst = channel_status()
            stat["paused"] = str(cst.get("reason") or "")
            stat["pending"] = len(spool_pending())
            logger.info(f"[spool] 重放中止（折叠补发受阻）{stat}")
            return stat
    files = fresh_files

    for p in files:
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[spool] 跳过损坏文件 {p.name}: {exc}")
            stat["skipped"] += 1
            continue

        title = rec.get("title", "")
        content = rec.get("content", "")
        orig_source = rec.get("source", "") or ""
        source = (f"spool_replay:{orig_source}" if orig_source
                  else "spool_replay")
        # CL-20261229-04：透传落盘时保存的 category / 已解析优先级，
        # 避免 v5x live 等「source 为空、靠 category=CAT_SIGNAL 判紧急」的
        # 交易信号在重放时丢失语义被降级进收盘汇总。
        category = rec.get("category", "") or ""
        priority = rec.get("priority", "") or ""
        age_h = _message_age_minutes(rec, p) / 60.0

        # 超期：不再重放，移入 dead/ 留证（绝不直接删除）
        if age_h > SPOOL_MAX_AGE_HOURS:
            try:
                dead_dir.mkdir(parents=True, exist_ok=True)
                p.replace(dead_dir / p.name)
                stat["dead"] += 1
                logger.warning(
                    f"[spool] 超期 {age_h:.1f}h 未送达，移入 dead/: {title[:60]}")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[spool] 移入 dead 失败 {p.name}: {exc}")
                stat["failed"] += 1
            continue

        # 走统一入口（预算/优先级/通道门控由 pushplus 统一裁决）；
        # 失败会再次落 spool（同指纹只更新 last_seen/attempts，不新增文件）。
        ok, via = send_notify(title, content, fallback,
                              source=source, category=category,
                              priority=priority)

        if ok:
            try:
                p.unlink()
            except OSError as exc:
                logger.warning(f"[spool] 已送达但删除失败 {p.name}: {exc}")
            stat["sent"] += 1
            logger.info(f"[spool] 补发成功 via={via} age={age_h:.1f}h :: {title[:60]}")
        else:
            stat["failed"] += 1
            logger.warning(
                f"[spool] 补发失败 via={via} age={age_h:.1f}h :: {title[:60]}")
            # ③ fail-fast：任一失败立即停本轮（通道不可用/预算耗尽/限频时继续逐条
            #    尝试只会白烧请求并放大账号限制）；剩余积压留给下一轮。
            cst = channel_status()
            stat["status"] = "paused" if cst.get("paused") else "blocked"
            stat["paused"] = str(cst.get("reason") or "")
            break

    stat["pending"] = len(spool_pending())
    logger.info(f"[spool] 重放完成 {stat}")
    return stat


def main() -> int:
    ap = argparse.ArgumentParser(description="推送 spool 信箱重放")
    ap.add_argument("--max", type=int, default=200, help="单轮最多重放条数")
    ap.add_argument("--dry-run", action="store_true", help="只统计不发送")
    args = ap.parse_args()

    stat = replay(max_items=args.max, dry_run=args.dry_run)
    if args.dry_run:
        return 0
    print(json.dumps(stat, ensure_ascii=False))
    # 退出码约定（CL-20261229-02）：
    #   0 = 本轮按策略执行完毕（含通道暂停/限流跳过、有积压待下轮补发）；
    #       通道状态与积压已写入 ops.push_channel_state 与调度流水 message，
    #       由 OPS-PUSH-DELIVERY-HEALTHY 守卫 + pushpaused 告警巡检覆盖；
    #   非 0 仅来自未捕获异常（脚本级崩溃），保持 jobfail 对真崩溃的灵敏度。
    return 0

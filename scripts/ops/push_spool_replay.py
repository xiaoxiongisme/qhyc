#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推送 spool 信箱重放（CL-20261129-11 / CL-20261229-02）。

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
            "dead": 0, "skipped": 0, "superseded": 0,
            "status": "ok", "paused": "", "pending": len(files)}

    if dry_run:
        for p in files:
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
                age_h = (time.time() - p.stat().st_mtime) / 3600.0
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

    for p in files:
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[spool] 跳过损坏文件 {p.name}: {exc}")
            stat["skipped"] += 1
            continue

        title = rec.get("title", "")
        content = rec.get("content", "")
        source = rec.get("source", "") or "spool_replay"
        age_h = (time.time() - p.stat().st_mtime) / 3600.0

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
                              source=f"spool_replay:{source}")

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

    stat["pending"] = len(files) - stat["sent"] - stat["dead"]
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


if __name__ == "__main__":
    sys.exit(main())

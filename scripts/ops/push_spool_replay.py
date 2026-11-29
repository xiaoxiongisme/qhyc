#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推送 spool 信箱重放（CL-20261129-11）。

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

用法
----
    python scripts/ops/push_spool_replay.py              # 重放一轮
    python scripts/ops/push_spool_replay.py --dry-run    # 只统计不发
    python scripts/ops/push_spool_replay.py --max 20     # 本轮最多重放 20 条

退出码
------
  0  正常（零积压，或本轮有送达）
  1  有积压且**本轮零送达**（通道确实不通，需人工介入；让调度流水记 failed）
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


def replay(max_items: int = 200, dry_run: bool = False) -> dict:
    from app.core.config import get_settings
    from app.core.logging import logger
    from app.notify.pushplus import (
        SPOOL_DIR,
        SPOOL_MAX_AGE_HOURS,
        send_notify,
        spool_pending,
    )

    fallback = getattr(get_settings().fusion, "fallback_webhook", "") or ""
    files = spool_pending()[:max_items]
    dead_dir = SPOOL_DIR / "dead"

    stat = {"scanned": len(files), "sent": 0, "failed": 0,
            "dead": 0, "skipped": 0}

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

        # 走统一入口：成功返回 True；失败会再次落 spool（同指纹只更新
        # last_seen/attempts，不会新增文件），ledger 也由它统一记。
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
    # 有积压却一条都没送出去 = 通道确实不通，必须让调度流水记 failed
    if stat["failed"] and not stat["sent"] and not stat["dead"]:
        print(f"[spool] 积压 {stat['failed']} 条全部重放失败——推送通道不可用",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

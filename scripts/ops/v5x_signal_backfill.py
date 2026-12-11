#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V5X 漏扫 bar 增量补扫（CL-20261211-03）。

要解决什么
==========
``scan_once`` 每轮只处理「最后一根已收盘 bar」。一旦 v5x_scan 作业在某根 bar
上 aborted/failed（实测 12-07 有 13 failed + 2 aborted），那根 bar 的信号
**永久丢失**：后续每轮只看新的末根，从不回头补。2026-12-11 实证 11-02 以来
应出 142 条、实际只落库 101 条（漏 39 OPEN / 9 ADD / 17 CLOSE，净 -7,325 元）。

本脚本用同一套 :func:`app.strategies.v5x.live.scan_range` 一次重放区间内所有
信号，与 ``v5x_signal_log`` 现有去重键对账，**只补缺失**的（``source='replay'``），
幂等。与已归档的一次性 ``v5x_replay_backfill.py`` 的区别：
  * 常态化工具，默认起点对齐 :data:`PNL_SINCE`（2026-11-02）；
  * 增量语义：报告明确列出「补了多少 / 已存在多少」；
  * 只落库不推送（历史 bar 价格已过时，补推会误导下单）。

落库的 replay 行 ``notify_ok=NULL``，累计盈亏文案已按 source 分两行展示
（``pnl_by_source``），不会再混入「已推送实盘」口径。

用法
====
    python scripts/ops/v5x_signal_backfill.py --dry-run          # 只算不写
    python scripts/ops/v5x_signal_backfill.py                    # 真补（幂等）
    python scripts/ops/v5x_signal_backfill.py --start "2026-11-02" --end "2026-12-11 23:59"
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import text  # noqa: E402

from app.core.db import session_scope  # noqa: E402
from app.core.logging import logger  # noqa: E402
from app.strategies.v5x.live import _persist, scan_range  # noqa: E402
from app.strategies.v5x.snapshot import PNL_SINCE  # noqa: E402

SH = ZoneInfo("Asia/Shanghai")
DEFAULT_START = PNL_SINCE.strftime("%Y-%m-%d") + " 00:00"


def _parse(s: str) -> datetime:
    s = s.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=SH)
        except ValueError:
            continue
    raise SystemExit(f"[fail-loud] 无法解析时间 {s!r}，期望 'YYYY-MM-DD HH:MM'")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="V5X 漏扫 bar 增量补扫（只落库不推送）")
    ap.add_argument("--start", default=DEFAULT_START,
                    help=f"回放起点（上海时间），默认 {DEFAULT_START}")
    ap.add_argument("--end", default=None, help="回放终点，默认此刻")
    ap.add_argument("--dry-run", action="store_true", help="只算不写库")
    a = ap.parse_args(argv)

    start = _parse(a.start)
    end = _parse(a.end) if a.end else datetime.now(SH)
    if end <= start:
        raise SystemExit("[fail-loud] end 必须晚于 start")

    logger.info(f"[v5x.backfill] 区间 {start:%Y-%m-%d %H:%M} → {end:%Y-%m-%d %H:%M} "
                f"（dry_run={a.dry_run}）")
    with session_scope() as s:
        sigs = scan_range(s, start=start, end=end)
        if not sigs:
            logger.warning("[v5x.backfill] 区间内无信号 → 不写库")
            return 0

        if a.dry_run:
            keys = [x.dedupe_key for x in sigs]
            rows = s.execute(text(
                "SELECT dedupe_key FROM public.v5x_signal_log WHERE dedupe_key = ANY(:ks)"
            ), {"ks": keys}).fetchall()
            existing = {r[0] for r in rows}
            new_keys = [k for k in keys if k not in existing]
            by_act = Counter(x.action for x in sigs if x.dedupe_key in set(new_keys))
            pnl = round(sum(float(x.net_yuan or 0) for x in sigs
                            if x.dedupe_key in set(new_keys) and x.action == "CLOSE"), 2)
            logger.info(f"[v5x.backfill] dry-run：共 {len(sigs)} 条，新增 {len(new_keys)}、"
                        f"已存在 {len(existing)}；新增动作 "
                        f"{dict(by_act)}；新增平仓净额 {pnl:+.2f} 元（未写库）")
        else:
            new = _persist(s, sigs, source="replay")
            s.commit()
            by_act = Counter(x.action for x in new)
            pnl = round(sum(float(x.net_yuan or 0) for x in new
                            if x.action == "CLOSE"), 2)
            logger.info(f"[v5x.backfill] 已写库：新增 {len(new)} / 共 {len(sigs)}"
                        f"（重复 {len(sigs) - len(new)} 被去重键挡下）；新增动作 "
                        f"{dict(by_act)}；新增平仓净额 {pnl:+.2f} 元")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

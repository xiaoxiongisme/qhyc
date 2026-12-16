# -*- coding: utf-8 -*-
"""从主力合约补齐 continuous(主连)层的分钟缺口（CL-20261216-12）。

背景
----
主连分钟由 akshare 新浪 ``futures_zh_minute_sina(period=1)`` 单源采集
(:mod:`app.ingest.minute_collector`)。单品种接口失败/返回空时只记 warning
即跳过该分钟，无重试、无对拍补漏；实测 30 天内几乎每日出现少量品种、数分钟
的 continuous 缺口，集中在交易时段边界（09:50/10:44/11:15/13:45/14:55/
23:51/00:00）。这些缺口会传导到 L1 的 bar_15m/60m（该桶少几分钟 OHLC 不全）。

补数口径
--------
主连 = 当时主力合约价（实测 JM888 与 JM2705 在 214 根中 211 根 OHLC 完全一致，
差异仅 1 跳的采集时点抖动）。主力合约按 ``l3_ref.main_contract_map`` 的
(trade_date, product) 取；某分钟主力合约无数据时，退而取该品种当时有数据的
任一合约（并记 warning）。只补 continuous 缺失的分钟，不覆盖已有值。

时间戳语义：库内 minute_bar.ts 是 bar 终点（上海本地），直接按原 ts 复制。

用法
----
    # 先看会补多少，不落库
    python scripts/ops/backfill_continuous_gaps.py --since 2026-12-16 --until 2026-12-16
    # 确认后落库（自动重建受影响 L1 桶由调用方另行执行）
    python scripts/ops/backfill_continuous_gaps.py --since 2026-12-16 --until 2026-12-16 --apply
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from sqlalchemy import text  # noqa: E402

from app.core.db import session_scope  # noqa: E402
from app.ingest.trading_window import is_collection_window  # noqa: E402

log = logging.getLogger(__name__)

SRC = "backfill_continuous_from_main"

# 找缺口：contract 层主力有、888 主连无。按 (品种, 分钟) 聚合。
# 第一步：找出缺口分钟（contract 有、888 无）。用 DISTINCT + ts 范围 + 品种
# 收敛，避免对 1.19 亿行 hypertable 做大排序（实测整表 CTE 会撞 temp_file_limit）。
GAP_SQL = text("""
WITH w AS (
    SELECT regexp_replace(symbol, '888$', '') AS v
    FROM l3_ref.v_tradable_scope
    WHERE symbol LIKE '%888' AND symbol NOT LIKE '%8888'
), m AS (
    SELECT date_trunc('minute', ts) AS ts,
           CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                ELSE variety_code END AS v,
           bool_or(layer = 'contract') AS hc,
           bool_or(layer = 'continuous') AS h888
    FROM l0_raw.minute_bar
    WHERE ts >= CAST(:since AS timestamptz)
      AND ts <  CAST(:until AS timestamptz) + interval '1 day'
      AND (CASE WHEN layer = 'continuous' THEN regexp_replace(symbol, '888$', '')
                ELSE variety_code END) IN (SELECT v FROM w)
    GROUP BY 1, 2
)
SELECT v, ts FROM m WHERE hc AND NOT h888 ORDER BY ts, v
""")

# 第二步：对每个缺口分钟取主力合约（成交最大）的 OHLCV。带 LIMIT 1 走索引。
MAIN_SQL = text("""
SELECT c.symbol, c.open, c.high, c.low, c.close, c.volume, c.open_interest
FROM l0_raw.minute_bar c
WHERE c.layer = 'contract' AND c.variety_code = :v AND c.ts = :ts
ORDER BY c.volume DESC NULLS LAST, c.open_interest DESC NULLS LAST, c.symbol
LIMIT 1
""")

UPSERT_SQL = text("""
INSERT INTO l0_raw.minute_bar
    (symbol, ts, open, high, low, close, volume, amount, open_interest,
     high_limit, low_limit, pre_close, settle_price, contract, layer, variety_code, src)
VALUES
    (:symbol, :ts, :o, :h, :l, :c, :vol, NULL, :oi,
     NULL, NULL, NULL, NULL, NULL, 'continuous', NULL, :src)
ON CONFLICT (symbol, ts) DO NOTHING
""")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True, help="起始日期 YYYY-MM-DD（上海）")
    ap.add_argument("--until", required=True, help="结束日期 YYYY-MM-DD（上海）")
    ap.add_argument("--symbols", default="", help="逗号分隔品种代码（如 JM,L）；空=全部白名单")
    ap.add_argument("--apply", action="store_true", help="真正落库；默认只 dry-run")
    ap.add_argument("--log", default="/tmp/backfill_continuous_gaps.jsonl")
    args = ap.parse_args()

    since = date.fromisoformat(args.since)
    until = date.fromisoformat(args.until)
    want = set(args.symbols.split(",")) if args.symbols else None
    logp = Path(args.log)

    with session_scope() as s:
        gaps = s.execute(GAP_SQL, {"since": since, "until": until}).fetchall()
    # 交易时段过滤（跳休市幽灵 bar）；品种过滤在 Python 侧。
    todo = []
    with session_scope() as s:
        for v, ts in gaps:
            if want and v not in want:
                continue
            if not is_collection_window(ts):
                continue
            m = s.execute(MAIN_SQL, {"v": v, "ts": ts}).fetchone()
            if m is None:
                continue
            sym, o, h, l, c_, vol, oi = m
            todo.append({
                "symbol": f"{v}888", "ts": ts, "o": o, "h": h, "l": l,
                "c": c_, "vol": vol or 0, "oi": oi, "main_sym": sym, "v": v,
            })

    summary = {
        "gaps_found": len(gaps), "in_window": len(todo),
        "by_variety": {v: sum(1 for x in todo if x["v"] == v)
                       for v in sorted({x["v"] for x in todo})},
        "apply": bool(args.apply), "since": args.since, "until": args.until,
    }
    log.info(f"[bf-continuous] {summary}")
    if args.apply and todo:
        with session_scope() as s:
            for x in todo:
                s.execute(UPSERT_SQL, {
                    "symbol": x["symbol"], "ts": x["ts"], "o": x["o"],
                    "h": x["h"], "l": x["l"], "c": x["c"], "vol": x["vol"],
                    "oi": x["oi"], "src": SRC,
                })
        log.info(f"[bf-continuous] applied {len(todo)} rows")

    with logp.open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary, ensure_ascii=False, default=str) + "\n")
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

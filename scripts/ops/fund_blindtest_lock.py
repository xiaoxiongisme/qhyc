# -*- coding: utf-8 -*-
"""CL-20261230-03：Phase 1 门槛 B 事前锁定反常事件清单（A＋B 池）。

客观规则（在归因执行前锁定，禁止事后挑样本）：
  1. 日收盘 = 北京时间自然日最后一根 60m bar 的 close（MA888/EG888/CU888 主连口径）；
     涨跌幅 = 当日收盘 / 前一交易日收盘 - 1（%）。
  2. sigma = 该品种全样本日涨跌幅样本标准差；入选 |ret| >= 1.5*sigma 或年度极端 Top-3。
  3. 相邻 <=2 个交易日的连续触发合并为 1 个事件段，以段内 |ret| 最大日为代表。
  4. MA/EG 排除跨年窗口（12-28..次年 01-05）；CU 不排除（上轮未做 CU 归因）。
  5. 每品种取 Top-3 事件段 → 9 个反常事件（N=9 >= 8，每品种 >=3）；
     另设 2 个对照事件（|ret| <= 0.5*sigma 且前后 5 交易日无 >=1.5*sigma 触发）。
  6. 清单输出 SHA256 封存指纹；归因通道禁止接触首轮 MA/EG 跨年归因文本（污染样本）。

用法：
    python scripts/ops/fund_blindtest_lock.py
    python scripts/ops/fund_blindtest_lock.py --write-shadow
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date, timedelta

from sqlalchemy import text

from app.core.db import session_scope

SYMBOLS = ("MA888", "EG888", "CU888")
VARIETY = {"MA888": "MA", "EG888": "EG", "CU888": "CU"}
START = "2016-01-01"
END = "2026-11-07"
K_SIGMA = 1.5
PER_VARIETY = 3
N_CONTROLS = 2


def _fetch_daily():
    sql = text("""
        WITH d AS (
            SELECT symbol, (bucket AT TIME ZONE 'Asia/Shanghai')::date AS day,
                   (ARRAY_AGG(close ORDER BY bucket DESC))[1] AS c
            FROM l1_mkt.bar_60m
            WHERE symbol IN ('MA888','EG888','CU888')
              AND bucket >= CAST(:st AS timestamptz)
              AND bucket < CAST(:en AS timestamptz)
            GROUP BY 1, 2
        )
        SELECT symbol, day, c,
               (c / LAG(c) OVER (PARTITION BY symbol ORDER BY day) - 1) * 100 AS ret
        FROM d ORDER BY symbol, day
    """)
    with session_scope() as s:
        rows = s.execute(sql, {
            "st": START + " 00:00:00+08",
            "en": (date.fromisoformat(END) + timedelta(days=1)).isoformat() + " 00:00:00+08",
        }).fetchall()
    out = {sym: [] for sym in SYMBOLS}
    for sym, day, c, ret in rows:
        if ret is not None and c is not None:
            out[sym].append({"day": day, "close": float(c), "ret": float(ret)})
    return out


def _is_cross_year_window(d: date) -> bool:
    return (d.month == 12 and d.day >= 28) or (d.month == 1 and d.day <= 5)


def _sigma(vals: list[float]) -> float:
    n = len(vals)
    mu = sum(vals) / n
    return (sum((x - mu) ** 2 for x in vals) / (n - 1)) ** 0.5


def build_manifest() -> dict:
    daily = _fetch_daily()
    stats, events, controls = {}, [], []
    for sym in SYMBOLS:
        arr = daily[sym]
        sd = _sigma([x["ret"] for x in arr])
        thr = K_SIGMA * sd
        stats[sym] = {"n_days": len(arr), "sigma_pct": round(sd, 4),
                      "threshold_pct": round(thr, 4),
                      "first": str(arr[0]["day"]), "last": str(arr[-1]["day"])}
        eligible = [x for x in arr
                    if abs(x["ret"]) >= thr
                    and (sym == "CU888" or not _is_cross_year_window(x["day"]))]
        # 合并相邻 <=2 个交易日的连续触发段
        segs: list[list[dict]] = []
        for x in eligible:
            if segs and (x["day"] - segs[-1][-1]["day"]).days <= 4:
                segs[-1].append(x)
            else:
                segs.append([x])
        reps = sorted((max(seg, key=lambda z: abs(z["ret"])) for seg in segs),
                      key=lambda z: abs(z["ret"]), reverse=True)[:PER_VARIETY]
        for i, x in enumerate(reps, 1):
            events.append({
                "event_id": f"BT-{VARIETY[sym]}-A{i:02d}",
                "variety": VARIETY[sym], "symbol": sym, "day": str(x["day"]),
                "ret_pct": round(x["ret"], 3), "sigma": round(x["ret"] / sd, 2),
                "rule": "abs(ret)>=1.5sigma" if abs(x["ret"]) >= thr else "annual_top3",
                "pool": "A+NonCrossYear" if sym != "CU888" else "B+CU",
            })
        # 对照事件：|ret| <= 0.5*sigma 且前后 5 个交易日无触发
        trig_days = {x["day"] for x in eligible}
        for idx, x in enumerate(arr):
            if abs(x["ret"]) > 0.5 * sd:
                continue
            window = arr[max(0, idx - 5): idx + 6]
            if any(z["day"] in trig_days for z in window):
                continue
            if sym in ("MA888", "CU888") and not _is_cross_year_window(x["day"]):
                controls.append({
                    "event_id": f"BT-{VARIETY[sym]}-CTRL",
                    "variety": VARIETY[sym], "symbol": sym, "day": str(x["day"]),
                    "ret_pct": round(x["ret"], 3), "sigma": round(x["ret"] / sd, 2),
                    "rule": "abs(ret)<=0.5sigma and no trigger within +-5 trading days",
                })
                break
    manifest = {
        "cl_id": "CL-20261230-03",
        "rule_version": "v1-lock-before-attribution",
        "source": "l1_mkt.bar_60m aggregated to Beijing-calendar-day close; MA888/EG888/CU888",
        "sample_window": [START, END],
        "k_sigma": K_SIGMA,
        "per_variety": PER_VARIETY,
        "min_sample_n": 8,
        "actual_n": len(events),
        "n_controls": len(controls),
        "contaminated_excluded": "MA/EG 2011-2025 跨年窗口逐年中国归因（首轮对话已生成，禁入盲测计分）",
        "stats": stats,
        "events": events,
        "controls": controls[:N_CONTROLS],
    }
    body = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
    manifest["sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return manifest


def write_shadow(manifest: dict) -> int:
    """把封存清单写入影子库（event_kind=blindtest_manifest，仅行情侧事实，无归因文本）。"""
    n = 0
    with session_scope() as s:
        for row in manifest["events"] + manifest["controls"]:
            eid = row["event_id"]
            payload = json.dumps(row, ensure_ascii=False, sort_keys=True)
            s.execute(text("""
                INSERT INTO fund_shadow.fund_archive_event
                    (event_id, variety, event_date, event_type, headline, fact_a,
                     mechanism_c, unexplained_residual, source_grade, published_at,
                     source_code, url, content_sha256, backfill_flag, event_kind)
                VALUES (:id, :v, :ed, 'blindtest_manifest', :hl, :fact,
                        '', '', 'A', :pub, 'QHYC_BAR60M', '', :sha, false,
                        'blindtest_manifest')
                ON CONFLICT (event_id) DO UPDATE SET
                    headline=EXCLUDED.headline, fact_a=EXCLUDED.fact_a,
                    content_sha256=EXCLUDED.content_sha256
            """), {
                "id": eid, "v": row["variety"], "ed": row["day"],
                "hl": f"事前锁定行情事件 {row['ret_pct']:+.3f}% (z={row['sigma']})",
                "fact": payload,
                "pub": row["day"] + " 23:59:59+08",
                "sha": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            })
            n += 1
        s.commit()
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description="CL-20261230-03 盲测清单事前锁定")
    ap.add_argument("--write-shadow", action="store_true")
    args = ap.parse_args()
    m = build_manifest()
    if args.write_shadow:
        m["written_rows"] = write_shadow(m)
    print(json.dumps(m, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

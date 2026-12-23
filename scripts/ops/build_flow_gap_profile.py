# -*- coding: utf-8 -*-
"""CL-20261223-05：复算路径 B 逐品种换月价差画像 l3_ref.flow_roll_gap_profile。

口径（与 2026-12-23 双数据源实测一致）
--------------------------------------
* 换月事件取自 ``l3_ref.v_plf_mi_roll_events``（影子层 vol_max K=2 纯事前规则）；
* 每次换月价差 = |新合约收盘 − 旧合约收盘| ÷ 旧合约收盘，取 90 分位 gap_p90；
* 分档窗口：gap_p90 ≥5% → ±3 交易日；1%~5% → ±2；<1% → ±1；
* 高价差品种（双侧一致）：JD、SA、SH、AP、JM、FG、MA。

幂等：窗口内先 DELETE 再 INSERT；异常不吞（非 0 退出，避免流水假绿）。
用法：``python scripts/ops/build_flow_gap_profile.py --dry-run`` / ``--apply``
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

import numpy as np
import psycopg2
from psycopg2.extras import execute_values

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pgconn import add_conn_args, conn_from_args  # noqa: E402

RULE_VERSION = "plf_vol_max_k2_v2"
DEFAULT_TIERS = ((0.05, 3), (0.01, 2), (0.0, 1))


def window_for(gap_p90: float) -> int:
    for thr, w in DEFAULT_TIERS:
        if gap_p90 >= thr:
            return w
    return 3


def compute(conn, start: date | None = None, end: date | None = None) -> list[tuple]:
    sql = """
        WITH cd AS (
            SELECT DISTINCT ON (symbol, trade_date) symbol, trade_date, close
            FROM l0_raw.contract_daily
            WHERE close IS NOT NULL AND close > 0
            ORDER BY symbol, trade_date, version DESC, created_at DESC
        )
        SELECT ev.product, ev.trade_date, ev.from_contract, ev.to_contract,
               fc.close AS from_close, tc.close AS to_close
        FROM l3_ref.v_plf_mi_roll_events ev
        JOIN cd fc ON fc.symbol = ev.from_contract AND fc.trade_date = ev.trade_date
        JOIN cd tc ON tc.symbol = ev.to_contract   AND tc.trade_date = ev.trade_date
        WHERE ev.rule_k = 2
          AND (%(start)s IS NULL OR ev.trade_date >= %(start)s)
          AND (%(end)s IS NULL OR ev.trade_date <= %(end)s)
        ORDER BY ev.product, ev.trade_date
    """
    with conn.cursor() as cur:
        cur.execute(sql, {"start": start, "end": end})
        rows = cur.fetchall()
    gaps: dict[str, list[float]] = defaultdict(list)
    for prod, _dt, _frm, _to, fc, tc in rows:
        gaps[str(prod)].append(abs(float(tc) - float(fc)) / float(fc))
    if not gaps:
        raise RuntimeError("[fail-loud] 换月价差样本为空，拒绝写入空画像")
    out = []
    for prod, vals in sorted(gaps.items()):
        arr = np.asarray(vals, dtype=float)
        p90 = float(np.percentile(arr, 90))
        out.append((prod, p90, float(arr.max()), int(arr.size), window_for(p90), RULE_VERSION))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="复算路径 B 逐品种换月价差分档画像")
    add_conn_args(ap)
    ap.add_argument("--start", type=date.fromisoformat, default=None)
    ap.add_argument("--end", type=date.fromisoformat, default=None)
    ap.add_argument("--dry-run", action="store_true", help="只打印不写库（默认即此模式）")
    ap.add_argument("--apply", action="store_true", help="实际写库（默认只打印不写）")
    args = ap.parse_args()
    if args.dry_run and args.apply:
        ap.error("--dry-run 与 --apply 互斥")

    conn = psycopg2.connect(**conn_from_args(args))
    try:
        rows = compute(conn, args.start, args.end)
        print(f"[flow-gap] 品种数={len(rows)} 事件数={sum(r[3] for r in rows)}")
        for prod, p90, gmax, n, w, ver in rows:
            print(f"  {prod:3s} gap_p90={p90*100:6.2f}%  max={gmax*100:6.2f}%  n={n:4d}  W=±{w}")
        if args.apply:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM l3_ref.flow_roll_gap_profile")
                execute_values(cur, """
                    INSERT INTO l3_ref.flow_roll_gap_profile
                        (product, gap_p90, gap_max, n_rolls, window_days, rule_version)
                    VALUES %s
                """, rows, page_size=100)
            conn.commit()
            print(f"[flow-gap] 已幂等写入 {len(rows)} 行")
        else:
            print("[flow-gap] dry-run，未写库（加 --apply 生效）")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

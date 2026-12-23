# -*- coding: utf-8 -*-
"""CL-20261223-01 方案A：生成盘立方主连换月影子对齐表 l3_ref.plf_mi_map。

规则（38 品种 78,011 品种日实证，逐日一致率 98.33%）
----------------------------------------------------
盘立方 MI 是单合约直接拼接、不做复权/平滑，其换月规律为：
    当日成交量最大的具体月份合约，连续 2 个交易日确认后切换（vol_max + K=2）。

实证对照（77,804 高置信日）：
    vol_max K=2  98.33%  |  vol_max K=1  97.15%  |  oi_max K=5  95.40%
    main_contract_map K=2  91.46%  |  加 map 连续>=5日仲裁  94.01%（反而更差，已弃用）

口径边界
--------
* 本脚本是**影子对齐层**，只写 l3_ref.plf_mi_map；绝不改动生产 X888 采集、
  l0_raw / l1_mkt / l2_adj、V5X 实盘回测与任何生产调度。
* 数据源只用服务器已有的 l0_raw.contract_daily（不调用盘立方客户端、不保存 K 线）。
* CL-20261223-04：未来年份过滤阈值由 +2 放宽至 +3，纳入 SC 原油 3 年远月
  （CL-20261223-02 已单列 contract_year_suspect 工单确认系真实挂牌）。
* 写入窗口内先 DELETE 再 INSERT，保证幂等重跑。

用法
----
    python scripts/ops/build_plf_mi_map.py --full --apply     # 2017 起全量回填
    python scripts/ops/build_plf_mi_map.py --apply            # 增量近 30 日
    python scripts/ops/build_plf_mi_map.py --dry-run          # 只算不写
    python scripts/ops/build_plf_mi_map.py --products MA,EG --start 2026-01-01 --end 2026-12-23 --apply
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pgconn import add_conn_args, conn_from_args  # noqa: E402

RULE_VERSION = "plf_vol_max_k2_v2"  # CL-20261223-04：未来年份过滤阈值 +2→+3
CONFIRM_K = 2
NUM_SUFFIX = re.compile(r"(\d{3,4})$")
EXCLUDE_SUFFIX = re.compile(r"(888|9998|9999)$")


def norm4(symbol: str, td: date) -> str | None:
    """郑商所 3 位码按交易日十位补年份（201x/202x），4 位码原样保留。"""
    if not isinstance(symbol, str):
        return None
    m = NUM_SUFFIX.search(symbol)
    if not m:
        return None
    digits = m.group(1)
    if len(digits) == 3:
        digits = str((td.year // 10) % 10) + digits
    return symbol[:m.start()] + digits


def simulate_vol_max_k2(signals: list[str | None], k: int = CONFIRM_K,
                        init: str | None = None) -> list[str | None]:
    """连续 k 个交易日出现与当前跟随合约不同的成交量最大合约后，才切换。

    与实证脚本 b108_confirm_fit.py::simulate 逐行等价；init 用于增量重放时
    锚定窗口前最后一天的已落库跟随状态。
    """
    cur = init
    streak_sym, streak = None, 0
    out: list[str | None] = []
    for x in signals:
        if x is None:
            out.append(cur)
            continue
        if cur is None:
            cur = x
            out.append(cur)
            continue
        if x == cur:
            streak_sym, streak = None, 0
        else:
            if streak_sym == x:
                streak += 1
            else:
                streak_sym, streak = x, 1
            if streak >= k:
                cur = x
                streak_sym, streak = None, 0
        out.append(cur)
    return out


def load_whitelist(cur) -> list[str]:
    cur.execute("""
        SELECT variety_code FROM l3_ref.tradable_variety
        WHERE effective_from <= CURRENT_DATE
          AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)
        ORDER BY variety_code
    """)
    return [r[0] for r in cur.fetchall()]


def main() -> int:
    ap = argparse.ArgumentParser(description="生成盘立方主连换月影子对齐表（方案A）")
    ap.add_argument("--start", default=None, help="起始交易日 YYYY-MM-DD（默认 end-30 天）")
    ap.add_argument("--end", default=None, help="截止交易日 YYYY-MM-DD（默认 CURRENT_DATE）")
    ap.add_argument("--full", action="store_true", help="全量回填 2017-01-01 起")
    ap.add_argument("--products", default=None, help="逗号分隔品种，默认全部白名单品种")
    ap.add_argument("--apply", action="store_true", help="实际写库（默认只 dry-run）")
    ap.add_argument("--dry-run", action="store_true", help="只算不写（默认）")
    add_conn_args(ap)
    a = ap.parse_args()

    end = date.fromisoformat(a.end) if a.end else date.today()
    if a.full:
        start = date(2017, 1, 1)
    elif a.start:
        start = date.fromisoformat(a.start)
    else:
        start = end - timedelta(days=30)
    if start > end:
        raise SystemExit("--start 不能晚于 --end")

    conn = psycopg2.connect(**conn_from_args(a))
    conn.autocommit = False
    cur = conn.cursor()
    try:
        # 同一影子作业串行，避免并发重算互相覆盖
        cur.execute("SELECT pg_advisory_xact_lock(20261223)")

        products = ([p.strip() for p in a.products.split(",") if p.strip()]
                    if a.products else load_whitelist(cur))
        if not products:
            raise SystemExit("白名单为空，拒绝生成")

        # 仅读 l0_raw.contract_daily：窗口向外多取 40 天，用于首个交易日之前的 K=2 状态预热
        warm_start = (start - timedelta(days=40)).isoformat()
        cur.execute("""
            SELECT product, symbol, trade_date, close, volume, oi
            FROM l0_raw.contract_daily
            WHERE product = ANY(%s)
              AND trade_date >= %s::date AND trade_date <= %s::date
              AND symbol ~ '[0-9]{3,4}$'
              AND symbol !~ '(888|9998|9999)$'
            ORDER BY product, trade_date, oi DESC NULLS LAST
        """, (products, warm_start, end.isoformat()))
        raw = cur.fetchall()

        # 逐日计算 vol_max：过滤未来年份错标重复行 + 同 (product, td, norm4) 去重
        # 平局按 (volume, oi, symbol) 降序；按 oi 降序读取保证重复行先留高持仓者
        by_pd: dict[tuple[str, date], dict[str, dict]] = {}
        for product, symbol, td, close, volume, oi in raw:
            if isinstance(td, str):
                td = date.fromisoformat(td)
            norm = norm4(symbol, td)
            if not norm:
                continue
            yy = int(norm[-4:-2]) + 2000
            mm = int(norm[-2:])
            # 剔除年份错标脏行：未来 >3 年、过期 >3 年（与 CL-20261223-02 源表修复口径一致）。
            # 未来恰好 3 年（如 SC 原油 3 年远月，CL-20261223-02 实证 1,539 行系真实挂牌、
            # 成交 1~18 手）不再误滤；强证据错标行已在源表修复中隔离删除，无需 +2 保守阈值。
            if not (1 <= mm <= 12) or yy > td.year + 3 or yy < td.year - 3:
                continue
            key = (product, td)
            slot = by_pd.setdefault(key, {})
            prev = slot.get(norm)
            rank = (float(volume or 0), float(oi or 0), symbol)
            if prev is None or rank > prev["rank"]:
                slot[norm] = {"rank": rank, "symbol": norm}

        signal: dict[tuple[str, date], str | None] = {}
        for (product, td), slot in by_pd.items():
            if not slot:
                continue
            best = max(slot.values(), key=lambda x: x["rank"])
            signal[(product, td)] = best["symbol"] if best["rank"][0] > 0 else None

        all_dates = sorted({td for (_, td) in signal})
        dates = [td for td in all_dates if start <= td <= end]
        if not dates:
            raise SystemExit(f"窗口 {start} ~ {end} 无具体合约日线，拒绝写库")
        pos = {td: i for i, td in enumerate(all_dates)}

        # 读窗口前最后一天已落库的 plf_contract 作为初始跟随状态（增量无缝衔接）
        cur.execute("""
            SELECT DISTINCT ON (product) product, plf_contract
            FROM l3_ref.plf_mi_map
            WHERE trade_date < %s::date
            ORDER BY product, trade_date DESC
        """, (start.isoformat(),))
        init_cur = dict(cur.fetchall())

        rows = []
        for product in products:
            prev_plf = init_cur.get(product)
            sigs = [signal.get((product, td)) for td in all_dates]
            preds = simulate_vol_max_k2(sigs, CONFIRM_K)
            # 用窗口前最后一天的已落库状态锚定并从该日起重放（增量=全量逐行一致）
            if prev_plf is not None:
                before = [i for i, td in enumerate(all_dates) if td < start]
                if before:
                    anchor = before[-1]
                    preds[anchor:] = simulate_vol_max_k2(sigs[anchor:], CONFIRM_K, init=prev_plf)
            prev = prev_plf
            for td in dates:
                i = pos[td]
                sig, plf = sigs[i], preds[i]
                if plf is None or sig is None:
                    continue
                rows.append((td.isoformat(), product, plf, sig, CONFIRM_K,
                             bool(prev is not None and plf != prev), RULE_VERSION))
                prev = plf

        n_change = sum(1 for r in rows if r[5])
        n_prod = len({r[1] for r in rows})
        print(f"[plf_mi_map] window={start}~{end} products={n_prod}/{len(products)} "
              f"days={len(dates)} rows={len(rows)} roll_events={n_change} "
              f"rule={RULE_VERSION} apply={a.apply}")

        if a.apply:
            cur.execute("DELETE FROM l3_ref.plf_mi_map WHERE trade_date >= %s::date AND trade_date <= %s::date "
                        "AND product = ANY(%s)", (start.isoformat(), end.isoformat(), products))
            execute_values(cur, """
                INSERT INTO l3_ref.plf_mi_map
                    (trade_date, product, plf_contract, signal_vol_max, rule_k, change_flag, rule_version)
                VALUES %s
                ON CONFLICT (trade_date, product) DO UPDATE SET
                    plf_contract   = EXCLUDED.plf_contract,
                    signal_vol_max = EXCLUDED.signal_vol_max,
                    rule_k         = EXCLUDED.rule_k,
                    change_flag    = EXCLUDED.change_flag,
                    rule_version   = EXCLUDED.rule_version,
                    updated_at     = now()
            """, rows, page_size=2000)
            conn.commit()
            print("[plf_mi_map] 写入完成（仅 l3_ref.plf_mi_map，生产 888 / L1 / L2 未改动）")
        else:
            conn.rollback()
            print("[plf_mi_map] dry-run 未写库")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

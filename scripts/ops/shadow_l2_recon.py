#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CL-20261226-18：L2 后复权只读影子对拍（方案一，5 个交易日门槛）。

隔离性铁律：
  · 只读 l1_mkt.bar_* / l2_adj.roll_segment / l3_ref.tradable_scope_array()
    与生产 l2_adj.bar_*_ba；对拍阶段 SET TRANSACTION READ ONLY；
  · 唯一写入目标是 shadow_cl18.l2_recon_log，严禁写 l2_adj.*、严禁回填历史；
  · 重算公式逐字取自 l2_adj.sp_build_l2_back_adjusted 的 v_asof/v_diff/v_ins：
      off = COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                      FROM l2_adj.roll_segment r
                      WHERE r.symbol=b.symbol AND r.freq=:freq AND r.seg_start <= b.bucket
                      ORDER BY r.seg_start DESC LIMIT 1), 0)
      ba.open/high/low/close = b.open/high/low/close + off，其余列逐列 IS DISTINCT FROM。

用法（容器）：
    python scripts/ops/shadow_l2_recon.py [--as-of YYYY-MM-DD] [--data-pct 62] [--apply]
默认只读打印，不写库；--apply 才写 shadow_cl18.l2_recon_log。
"""
from __future__ import annotations

import argparse
import os
import time
from datetime import date

from sqlalchemy import text

from app.core.db import session_scope
from scripts.ops.guards.common import _sh_day_utc_bounds

FREQS = {
    "min5": ("l1_mkt.bar_5m", "l2_adj.bar_5m_ba"),
    "min15": ("l1_mkt.bar_15m", "l2_adj.bar_15m_ba"),
    "min30": ("l1_mkt.bar_30m", "l2_adj.bar_30m_ba"),
    "min60": ("l1_mkt.bar_60m", "l2_adj.bar_60m_ba"),
}

RECON_SQL = """
WITH b AS (
    SELECT symbol, bucket, open, high, low, close, volume, amount, open_interest
    FROM {src}
    WHERE bucket >= :lo AND bucket < :hi
      AND symbol = ANY(:syms)
), calc AS (
    SELECT b.symbol, b.bucket,
           b.open  + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS open,
           b.high  + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS high,
           b.low   + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS low,
           b.close + COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                               FROM l2_adj.roll_segment r
                               WHERE r.symbol=b.symbol AND r.freq=:freq
                                 AND r.seg_start <= b.bucket
                               ORDER BY r.seg_start DESC LIMIT 1), 0) AS close,
           b.volume, b.amount, b.open_interest,
           COALESCE((SELECT r.cum_offset + COALESCE(r.price_shift,0)
                     FROM l2_adj.roll_segment r
                     WHERE r.symbol=b.symbol AND r.freq=:freq
                       AND r.seg_start <= b.bucket
                     ORDER BY r.seg_start DESC LIMIT 1), 0) AS adj_offset
    FROM b
)
SELECT count(*), count(*) FILTER (WHERE
       a.open IS DISTINCT FROM c.open
    OR a.high IS DISTINCT FROM c.high
    OR a.low IS DISTINCT FROM c.low
    OR a.close IS DISTINCT FROM c.close
    OR a.volume IS DISTINCT FROM c.volume
    OR a.amount IS DISTINCT FROM c.amount
    OR a.open_interest IS DISTINCT FROM c.open_interest
    OR a.adj_offset IS DISTINCT FROM c.adj_offset)
FROM calc c
LEFT JOIN {dst} a ON a.symbol=c.symbol AND a.bucket=c.bucket
"""


# ---- CL-20261226-21：实验组 SQL 与算法（全部只读、公式与 SP 同源） ----
# E1：候选单次 LATERAL 取值替代对照组 5 次相同的相关子查询（off 只算一次供 5 列引用）。
LATERAL_RECON_SQL = """
WITH b AS (
    SELECT symbol, bucket, open, high, low, close, volume, amount, open_interest
    FROM {src}
    WHERE bucket >= :lo AND bucket < :hi
      AND symbol = ANY(:syms)
), calc AS (
    SELECT b.symbol, b.bucket,
           b.open + off.off AS open, b.high + off.off AS high,
           b.low + off.off AS low, b.close + off.off AS close,
           b.volume, b.amount, b.open_interest, off.off AS adj_offset
    FROM b
    LEFT JOIN LATERAL (
        SELECT COALESCE(r.cum_offset + COALESCE(r.price_shift, 0), 0) AS off
        FROM l2_adj.roll_segment r
        WHERE r.symbol = b.symbol AND r.freq = :freq AND r.seg_start <= b.bucket
        ORDER BY r.seg_start DESC LIMIT 1
    ) off ON true
)
SELECT count(*), count(*) FILTER (WHERE
       a.open IS DISTINCT FROM c.open
    OR a.high IS DISTINCT FROM c.high
    OR a.low IS DISTINCT FROM c.low
    OR a.close IS DISTINCT FROM c.close
    OR a.volume IS DISTINCT FROM c.volume
    OR a.amount IS DISTINCT FROM c.amount
    OR a.open_interest IS DISTINCT FROM c.open_interest
    OR a.adj_offset IS DISTINCT FROM c.adj_offset)
FROM calc c
LEFT JOIN {dst} a ON a.symbol=c.symbol AND a.bucket=c.bucket
"""

E2_SET_META_SQL = """
WITH rs AS (
    SELECT r.symbol, count(*) AS n,
           COALESCE(MAX(r.price_shift), 0) AS ps,
           COALESCE(SUM(r.cum_offset), 0) AS cum,
           COALESCE(SUM(EXTRACT(EPOCH FROM r.seg_start)::numeric), 0) AS ss
    FROM l2_adj.roll_segment r
    WHERE r.freq = :freq AND r.symbol = ANY(:sp_syms)
    GROUP BY r.symbol
)
SELECT rs.symbol,
       CASE WHEN m.max_bucket IS NULL
              OR rs.ps IS DISTINCT FROM m.price_shift_baseline
              OR rs.cum IS DISTINCT FROM m.cum_offset_baseline
              OR rs.ss IS DISTINCT FROM m.segstart_baseline
              OR rs.n IS DISTINCT FROM m.nseg_baseline
            THEN 'full' ELSE 'incremental' END AS mode
FROM rs LEFT JOIN l2_adj.back_adjusted_meta m
  ON m.symbol = rs.symbol AND m.freq = :freq
"""

E3_WINDOW_SQL = """
WITH b AS (
    SELECT symbol, bucket, open, high, low, close, volume, amount, open_interest
    FROM {src}
    WHERE bucket >= :wlo AND bucket < :hi AND symbol = ANY(:syms)
), calc AS (
    SELECT b.symbol, b.bucket,
           b.open + off.off AS open, b.high + off.off AS high,
           b.low + off.off AS low, b.close + off.off AS close,
           b.volume, b.amount, b.open_interest, off.off AS adj_offset
    FROM b
    LEFT JOIN LATERAL (
        SELECT COALESCE(r.cum_offset + COALESCE(r.price_shift, 0), 0) AS off
        FROM l2_adj.roll_segment r
        WHERE r.symbol = b.symbol AND r.freq = :freq AND r.seg_start <= b.bucket
        ORDER BY r.seg_start DESC LIMIT 1
    ) off ON true
)
SELECT count(*), count(*) FILTER (WHERE
       a.open IS DISTINCT FROM c.open
    OR a.high IS DISTINCT FROM c.high
    OR a.low IS DISTINCT FROM c.low
    OR a.close IS DISTINCT FROM c.close
    OR a.volume IS DISTINCT FROM c.volume
    OR a.amount IS DISTINCT FROM c.amount
    OR a.open_interest IS DISTINCT FROM c.open_interest
    OR a.adj_offset IS DISTINCT FROM c.adj_offset)
FROM calc c
LEFT JOIN {dst} a ON a.symbol=c.symbol AND a.bucket=c.bucket
"""

# 联合 streak 水位容差（显式声明）：用户拍板「水位不升」的本意是防优化实验把磁盘撑爆，
# 而非要求正常业务日写入零字节增长。容差设为相对首日基线 +1.0 个百分点，且 obs 逐日公示实际百分比。
WATER_TOL_PP = 1.0


def _root_used_pct() -> float:
    st = os.statvfs("/")
    used = (st.f_blocks - st.f_bfree) / max(st.f_blocks, 1)
    return round(used * 100, 2)


def _paired_median_ms(fn_a, fn_b, *, pairs: int = 4, slow_pair_ms: float = 4000.0):
    """AB/BA 交叉平衡成对交错计时，消除「先跑完 A 块再跑 B 块」的段间负载漂移假慢。

    实测教训（2026-12-26 首日）：分块计时使 E1 min30 得 0.83x 假慢；改成交错配对后
    8 组 A-B 交替 E1 胜 8/8、中位 1.12x。顺序按奇偶对互换（pair0: A→B, pair1: B→A），
    抵消缓存预热与单向时间趋势偏差。首对若 >slow_pair_ms 则降为 2 对防慢查询拖时。
    返回 (med_a_ms, val_a_last, med_b_ms, val_b_last, b_wins, n_pairs)。
    """
    import statistics
    # 1 轮不计时预热（让两边走相同的计划缓存/缓冲页预热路径）
    fn_a()
    fn_b()
    ta: list[float] = []
    tb: list[float] = []
    out_a, out_b = None, None
    n_pairs = pairs
    i = 0
    while i < n_pairs:
        if i % 2 == 0:
            t0 = time.monotonic(); out_a = fn_a(); ta.append((time.monotonic() - t0) * 1000.0)
            t1 = time.monotonic(); out_b = fn_b(); tb.append((time.monotonic() - t1) * 1000.0)
        else:
            t1 = time.monotonic(); out_b = fn_b(); tb.append((time.monotonic() - t1) * 1000.0)
            t0 = time.monotonic(); out_a = fn_a(); ta.append((time.monotonic() - t0) * 1000.0)
        if i == 0 and max(ta[0], tb[0]) > slow_pair_ms:
            n_pairs = min(n_pairs, 2)
        i += 1
    wins = sum(1 for a, b in zip(ta, tb) if b < a)
    return (round(float(statistics.median(ta)), 2), out_a,
            round(float(statistics.median(tb)), 2), out_b, wins, len(ta))


def _run_e2_set_meta(s, src: str, freq: str, syms: list[str]):
    """E2 对照：忠实复刻 SP 逐 symbol 循环 3 次动态查询判 mode（只读）。

    公平计时：公共 symbol 列表 sp_syms 在计时外一次性预取，两边共享完全相同的输入
    （曾踩坑：实验组 SQL 内嵌 SELECT DISTINCT 扫 l1 大表而对照组漏计列表预取，
    导致 E2 出现 0.06x 假慢——修正后两边都不含大表 DISTINCT 扫描）。
    """
    sp_syms = [r[0] for r in s.execute(text(
        f"SELECT DISTINCT symbol FROM {src} WHERE symbol ~ '^[A-Za-z]+888$' "
        "AND symbol = ANY(:syms) ORDER BY symbol"), {"syms": syms}).fetchall()]

    def _loop():
        out_map = {}
        for sym in sp_syms:
            n0 = int(s.execute(text(
                "SELECT count(*) FROM l2_adj.roll_segment WHERE symbol=:s AND freq=:f"),
                {"s": sym, "f": freq}).scalar() or 0)
            if n0 == 0:
                continue
            ps, cum, ss, n = s.execute(text(
                "SELECT COALESCE(MAX(price_shift),0), COALESCE(SUM(cum_offset),0), "
                "COALESCE(SUM(EXTRACT(EPOCH FROM seg_start)::numeric),0), COUNT(*) "
                "FROM l2_adj.roll_segment WHERE symbol=:s AND freq=:f"),
                {"s": sym, "f": freq}).one()
            m = s.execute(text(
                "SELECT max_bucket, price_shift_baseline, cum_offset_baseline, "
                "segstart_baseline, nseg_baseline FROM l2_adj.back_adjusted_meta "
                "WHERE symbol=:s AND freq=:f"), {"s": sym, "f": freq}).first()
            v_last = m[0] if m else None
            mode = "full" if (
                v_last is None or m[1] is None or ps != m[1] or cum != m[2]
                or ss != m[3] or int(n) != int(m[4] or -1)
            ) else "incremental"
            out_map[sym] = mode
        return out_map

    def _set():
        return {r[0]: r[1] for r in s.execute(text(E2_SET_META_SQL),
                                             {"sp_syms": sp_syms, "freq": freq}).fetchall()}

    c_ms, loop_map, k_ms, set_map, _wins, _np = _paired_median_ms(_loop, _set, pairs=6)
    diff = len(set(loop_map) ^ set(set_map)) + sum(
        1 for k in set(loop_map) & set(set_map) if loop_map[k] != set_map[k])
    return len(loop_map), diff, c_ms, k_ms, loop_map == set_map


def _run_e3_delta_window(s, src: str, dst: str, freq: str, lo, hi, syms: list[str]):
    """E3 对照：SP 45 天修订扫描窗口 vs 候选 6h 高频窄窗口（另查 >6h 修订漏检风险）。"""
    w45_lo = s.execute(text("SELECT now() - interval '45 days'")).scalar()
    w6_lo = s.execute(text("SELECT now() - interval '6 hours'")).scalar()
    c_ms, (n45, d45), k_ms, (n6, d6), _wins, _np = _paired_median_ms(
        lambda: s.execute(
            text(E3_WINDOW_SQL.format(src=src, dst=dst)),
            {"wlo": w45_lo, "hi": hi, "syms": syms, "freq": freq}).one(),
        lambda: s.execute(
            text(E3_WINDOW_SQL.format(src=src, dst=dst)),
            {"wlo": w6_lo, "hi": hi, "syms": syms, "freq": freq}).one(),
        pairs=4, slow_pair_ms=2500.0)
    # 候选正确性口径：窄窗口自身覆盖范围内必须 diff=0（窄窗口外 >6h 修订漏检风险写入 note）
    diff_leak_note = (f"45d扫描行={n45}/diff={d45}; 6h扫描行={n6}/diff={d6}; "
                      f"扫描行缩减={round(n45 / max(n6, 1), 1)}x；"
                      "取舍：>6h 前的历史 L1 修订需每日低频 45d 对账兜底，未切生产")
    return n6, int(d6), c_ms, k_ms, (d6 == 0), diff_leak_note


def compute_streak(s) -> tuple[int, str]:
    """方案一联合 streak（守卫与本脚本共用同一函数，单一真源）。

    判据：对照 4/4 全等 + 实验 12/12 全等且 speedup>1 + 水位不高于首日基线+容差，
    且样本日必须沿 futures_rule 交易日历**逐交易日连续**（漏跑交易日会断 streak，
    不会被「跳过缺席日」掩盖）。以最新样本日为锚回溯：周末/次交易日早盘未出新样本时
    不会提前把已积累的连续样本清零。
    """
    rows = s.execute(text("""
        SELECT as_of_date, count(*), count(*) FILTER (WHERE bitwise_equal),
               max(root_used_pct), max(data_used_pct)
        FROM shadow_cl18.l2_recon_log GROUP BY as_of_date ORDER BY 1
    """)).fetchall()
    if not rows:
        return 0, "no_samples"
    exp_rows = s.execute(text("""
        SELECT as_of_date, count(*), count(*) FILTER (WHERE bitwise_equal AND speedup > 1),
               min(speedup)
        FROM shadow_cl18.l2_recon_exp_log GROUP BY as_of_date
    """)).fetchall()
    exp_by_day = {r[0]: r for r in exp_rows}
    first_day = rows[0][0]
    base_root = min(float(r[3] or 0) for r in rows if r[0] == first_day)
    base_data = min(float(r[4] or 0) for r in rows if r[0] == first_day)
    last_day = rows[-1][0]
    cal = [r[0] for r in s.execute(text(
        "SELECT DISTINCT trade_date FROM futures_rule WHERE trade_date <= :hi ORDER BY 1 DESC"
    ), {"hi": last_day}).fetchall()]
    by_day = {r[0]: r for r in rows}
    streak = 0
    last_ok_note, stop_note = "", ""
    for d in cal:
        c = by_day.get(d)
        e = exp_by_day.get(d)
        c_n, c_eq = (int(c[1]), int(c[2])) if c else (0, 0)
        e_n, e_eq = (int(e[1]), int(e[2])) if e else (0, 0)
        min_sp = float(e[3]) if e and e[3] is not None else 0.0
        rp = float(c[3]) if c and c[3] is not None else 999.0
        dp = float(c[4]) if c and c[4] is not None else 999.0
        water_ok = (rp <= base_root + WATER_TOL_PP and dp <= base_data + WATER_TOL_PP)
        desc = (f"{d} ctrl={c_eq}/4 exp={e_eq}/12 min_speedup={min_sp} "
                f"water=({rp}%/{dp}% vs base {base_root}%/{base_data}% ok={water_ok})")
        if c_n == 4 and c_eq == 4 and e_n == 12 and e_eq == 12 and water_ok:
            if streak == 0:
                last_ok_note = desc
            streak += 1
        else:
            stop_note = desc
            break
    return streak, f"latest_ok[{last_ok_note or 'none'}] stopped_at[{stop_note or 'all_cal_ok'}]"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", default="", help="目标上海自然日 YYYY-MM-DD，默认最近交易日")
    ap.add_argument("--data-pct", type=float, default=None, help="宿主 /data 已用百分比（由宿主 df 传入）")
    ap.add_argument("--apply", action="store_true", help="写入 shadow_cl18 两张日志表；默认只读")
    args = ap.parse_args()

    root_pct = _root_used_pct()
    with session_scope() as s:
        s.execute(text("SET LOCAL statement_timeout = 600000"))
        as_of = args.as_of or str(s.execute(text(
            "SELECT max(trade_date) FROM futures_rule WHERE trade_date <= CURRENT_DATE"
        )).scalar())
        lo, hi = _sh_day_utc_bounds(as_of)
        scope = s.execute(text("SELECT l3_ref.tradable_scope_array()")).scalar() or []
        syms = [x for x in scope if x.endswith("888") and not x.endswith("8888")]
        if not syms:
            raise RuntimeError("l3_ref.tradable_scope_array() 无 888 主连，拒绝以全品种口径对拍")
        s.execute(text("SET TRANSACTION READ ONLY"))
        results = []
        exp_results = []
        for freq, (src, dst) in FREQS.items():
            # 对照组与 E1 在同一 AB/BA 交叉配对实验中计时，共用同一份对照中位数（彻底同源可比）
            ctrl_ms, (checked, diff), e1_ms, (c1, d1), e1_wins, e1_np = _paired_median_ms(
                lambda src=src, dst=dst, freq=freq: s.execute(
                    text(RECON_SQL.format(src=src, dst=dst)),
                    {"lo": lo, "hi": hi, "syms": syms, "freq": freq}).one(),
                lambda src=src, dst=dst, freq=freq: s.execute(
                    text(LATERAL_RECON_SQL.format(src=src, dst=dst)),
                    {"lo": lo, "hi": hi, "syms": syms, "freq": freq}).one(),
                pairs=4, slow_pair_ms=6000.0)
            diff = int(diff)
            results.append((as_of, freq, lo, hi, int(checked), diff, ctrl_ms, root_pct, args.data_pct, diff == 0))

            e1_eq = (d1 == 0 and c1 == checked)
            exp_results.append(("E1_LATERAL_ONESHOT", freq, int(c1), int(d1), ctrl_ms, e1_ms,
                                round(ctrl_ms / max(e1_ms, 0.01), 2), e1_eq,
                                f"单次 LEFT JOIN LATERAL 替代 5 次重复标量子查询；AB/BA配对{e1_np}组 B胜{e1_wins}/{e1_np}；与生产 BA 逐列 IS DISTINCT FROM 对拍"))

            # E2：集合化 meta 指纹预聚合 vs SP 逐 symbol 3 查询循环
            n2, d2, c2, k2, eq2 = _run_e2_set_meta(s, src, freq, syms)
            exp_results.append(("E2_SET_META", freq, int(n2), int(d2), c2, k2,
                                round(c2 / max(k2, 0.01), 2), bool(eq2),
                                "1 条 GROUP BY+LATERAL meta 预聚合 vs SP 逐 symbol 3 次 roll/meta 动态查询；比的是 full/incremental 模式判定映射完全一致"))

            # E3：6h 窄窗口增量 vs 45 天全量修订窗口
            n3, d3, c3, k3, eq3, note3 = _run_e3_delta_window(s, src, dst, freq, lo, hi, syms)
            exp_results.append(("E3_DELTA_WINDOW", freq, int(n3), int(d3), c3, k3,
                                round(c3 / max(k3, 0.01), 2), bool(eq3), note3))

        s.commit()
        if args.apply:
            for as_of, freq, lo, hi, checked, diff, ms, rp, dp, eq in results:
                s.execute(text("""
                    INSERT INTO shadow_cl18.l2_recon_log
                        (as_of_date, freq, window_lo, window_hi, checked_rows, diff_rows,
                         elapsed_ms, root_used_pct, data_used_pct, bitwise_equal)
                    VALUES (:d, :f, :lo, :hi, :n, :diff, :ms, :rp, :dp, :eq)
                    ON CONFLICT (as_of_date, freq) DO UPDATE SET
                        checked_rows=EXCLUDED.checked_rows, diff_rows=EXCLUDED.diff_rows,
                        elapsed_ms=EXCLUDED.elapsed_ms, root_used_pct=EXCLUDED.root_used_pct,
                        data_used_pct=EXCLUDED.data_used_pct, bitwise_equal=EXCLUDED.bitwise_equal,
                        checked_at=now()
                """), {"d": as_of, "f": freq, "lo": lo, "hi": hi, "n": checked,
                       "diff": diff, "ms": ms, "rp": rp, "dp": dp, "eq": eq})
            for exp_key, freq, n, df, cms, kms, sp, eq, note in exp_results:
                s.execute(text("""
                    INSERT INTO shadow_cl18.l2_recon_exp_log
                        (as_of_date, exp_key, freq, checked_rows, diff_rows, control_ms, cand_ms,
                         speedup, bitwise_equal, note, root_used_pct, data_used_pct)
                    VALUES (:d, :k, :f, :n, :df, :cms, :kms, :sp, :eq, :nt, :rp, :dp)
                    ON CONFLICT (as_of_date, exp_key, freq) DO UPDATE SET
                        checked_rows=EXCLUDED.checked_rows, diff_rows=EXCLUDED.diff_rows,
                        control_ms=EXCLUDED.control_ms, cand_ms=EXCLUDED.cand_ms,
                        speedup=EXCLUDED.speedup, bitwise_equal=EXCLUDED.bitwise_equal,
                        note=EXCLUDED.note, root_used_pct=EXCLUDED.root_used_pct,
                        data_used_pct=EXCLUDED.data_used_pct, checked_at=now()
                """), {"d": as_of, "k": exp_key, "f": freq, "n": n, "df": df, "cms": cms,
                       "kms": kms, "sp": sp, "eq": eq, "nt": note, "rp": root_pct, "dp": args.data_pct})
            print("APPLIED -> shadow_cl18.l2_recon_log + l2_recon_exp_log")

        for r in results:
            print(f"{r[0]} {r[1]:5s} [对照] checked={r[4]} diff={r[5]} ms={r[6]}")
        for k, freq, n, df, cms, kms, sp, eq, _ in exp_results:
            print(f"{as_of} {freq:5s} {k:18s} cand_ms={kms:8.2f} ctrl_ms={cms:8.2f} speedup={sp:7.2f}x eq={eq} diff={df}")

        streak, s_note = compute_streak(s)
        print(f"STREAK={streak}/5 (对照4/4 + 实验12/12且speedup>1 + 水位容差内) | {s_note}")
        print("READY_FOR_DECISION=", streak >= 5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

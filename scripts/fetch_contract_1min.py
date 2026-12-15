# -*- coding: utf-8 -*-
"""全品种全部合约 1 分钟行情补采（cron_fetch_1min 入口）。

背景
----
``cron_fetch_1min`` 原引用的 ``scripts/fetch_contract_1min.py`` 已于
63163ce (2026-10-09) 删除，任务每 15 分钟空转报 No such file，2026-10-31 被软禁用。
2026-11-06 按用户要求重建：改为「全市场活跃品种 → 全部上市合约」采集，
并落地 ``l3_ref.contract_universe`` 合约清单。

效率优化（2026-11-06 晚）
-------------------------
1. **交易时段门控**：非交易时段直接返回，省掉整轮 668 次 HTTP。
   见 :mod:`app.ingest.trading_window`；``--force`` / ``--no-session-gate`` 可绕过。
2. **增量提交**：写库前按每合约 ``max(ts)`` 水位线过滤，收盘后每轮从
   「提交 68 万行」降到「提交 0 行」；``--force`` 恢复全量重提。
3. 统计新增 ``rows_fetched`` / ``rows_skipped`` / ``gated``，便于验收与看板。

调用（crontab，外层已有 flock -n /tmp/fetch_1min.lock 防重入）
--------------------------------------------------------------
    docker exec qhyc-api python scripts/fetch_contract_1min.py --all --data-length 8000

    # 手动：强制全量补采（忽略时段门控与水位线）
    docker exec qhyc-api python scripts/fetch_contract_1min.py --force
    # 手动：忽略门控但保留增量（休市期验证增量逻辑）
    docker exec qhyc-api python scripts/fetch_contract_1min.py --no-session-gate
    # 灰度：只采 RB 的 3 个合约
    docker exec qhyc-api python scripts/fetch_contract_1min.py --varieties RB --max-contracts 3

说明
----
* ``--data-length`` 保留仅为兼容旧 crontab 命令；akshare 1 分钟接口固定返回
  最近约 1024 根（跨约 6 个交易日），参数不生效。
* 每次运行会按 ``--universe-ttl-hours``（默认 12h）判断是否重刷合约清单；
  清单刷新需 86 次接口调用，故不每次都刷。
* 写入 ``l0_raw.minute_bar`` 的 ``layer='contract'``：同源近 7 天修订值 ON CONFLICT DO UPDATE（值变化才写），跨源 keep-first；热路径等目标分钟 5/5 齐全且 OHLC 连续两轮一致。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.db import session_scope  # noqa: E402
from app.core.logging import logger  # noqa: E402
from app.ingest import contract_universe as uni  # noqa: E402
from app.ingest.contract_minute_collector import (  # noqa: E402
    ContractMinuteCollector,
    load_watermarks,
)
from app.ingest.trading_window import (  # noqa: E402
    describe, is_bucket_close_boundary, is_cold_layer_window, is_collection_window,
)

_SH_TZ = ZoneInfo("Asia/Shanghai")


def _run_hot(args: argparse.Namespace) -> int:
    """热路径：仅采 S2∪默认池当前主力真实合约 + 开放离场计划 real_symbol（约 50 个）。

    CL-20261215-10：每 5 分钟一轮，只在 5m 闭合桶时点运行；在源发布边界分钟后再
    采集（``--hot-delay-sec``，默认 4s），一次把该桶 5 根分钟全部补齐写入，
    供 5m 离场取价（contract 层 5/5 完整桶）与换月/执行元数据使用。
    """
    import time as _time

    now = datetime.now(_SH_TZ)
    if not is_collection_window(now):
        print("[fetch_contract_hot] " + json.dumps(
            {"gated": True, "reason": "非采集窗口", "now": describe(now)},
            ensure_ascii=False), flush=True)
        return 0
    if not is_bucket_close_boundary(now):
        print("[fetch_contract_hot] " + json.dumps(
            {"gated": True, "reason": "非 5m 闭合桶时点", "now": describe(now)},
            ensure_ascii=False), flush=True)
        return 0
    delay = max(0.0, float(getattr(args, "hot_delay_sec", 4.0) or 0.0))
    if delay and now.second < delay + 1:
        _time.sleep(delay + 0.5 - now.second)

    from app.ingest.contract_hot import resolve_hot_contracts
    from sqlalchemy import text

    target_min = now.replace(second=0, microsecond=0)
    incremental = not (args.force or args.no_incremental)
    with session_scope() as s:
        contracts, diag = resolve_hot_contracts(s)
        if not contracts:
            print("[fetch_contract_hot] 热合约清单为空（fail-loud）", file=sys.stderr)
            return 2
        # 边界分钟后源发布可能晚 1-5s，且新浪分钟是非落定数据（CL-20261215-17：
        # 首次返回的边界分钟可能是残值，后续几十秒仍会修订 volume/OHLC）。故就绪
        # 判据不是「ts 存在」，而是：① 目标桶 5/5 分钟齐全；② 目标分钟 OHLC 在
        # 连续两轮采集完全一致（落定）。未就绪合约 2s 后定向重抓，最多 5 轮。
        # 仍不就绪时保留 missing_target 计数给审计/守卫观测，不盲信残值。
        pending = list(contracts)
        all_missing: list[str] = []
        inactive_syms: list[str] = []
        contract_syms = [c["symbol"] for c in contracts]
        prev_target_ohlc: dict[str, tuple | None] = {}
        agg: dict = {}
        attempts = 0
        for attempt in range(1, 6):
            attempts = attempt
            wm = None
            if incremental:
                wm = load_watermarks(
                    s, [c["symbol"] for c in pending],
                    lookback_days=_lookback_days(args),
                )
            st = ContractMinuteCollector(
                s, workers=args.workers, pause_sec=args.pause_sec
            ).collect(pending, dry_run=args.dry_run, watermarks=wm,
                      incremental=incremental)
            for k in ("ok", "failed", "rows", "submitted", "rows_fetched",
                      "rows_skipped", "n_skipped_cross_src"):
                agg[k] = agg.get(k, 0) + int(st.get(k) or 0)
            agg["guard_failed"] = bool(agg.get("guard_failed") or st.get("guard_failed"))
            agg["incremental"] = bool(st.get("incremental"))
            agg["watermarks"] = len(wm or {})
            agg["seconds"] = round(
                float(agg.get("seconds") or 0) + float(st.get("seconds") or 0), 1)
            agg["errors"] = list(agg.get("errors") or []) + list(st.get("errors") or [])
            if args.dry_run or not pending:
                all_missing = []
                break
            syms = [c["symbol"] for c in pending]
            expected = {target_min - timedelta(minutes=i) for i in range(5)}
            win_rows = s.execute(text(
                "SELECT symbol, ts, open, high, low, close "
                "FROM l0_raw.minute_bar WHERE layer = 'contract' "
                "AND symbol = ANY(:syms) AND ts > :lo AND ts <= :t"),
                {"syms": syms, "lo": target_min - timedelta(minutes=5),
                 "t": target_min}).all()
            by_sym: dict[str, dict] = {}
            for _sym, _ts, _o, _h, _l, _c in win_rows:
                by_sym.setdefault(str(_sym), {})[ _ts ] = (
                    _o, _h, _l, _c)
            # 只对「当前在交易」的合约要求目标分钟落定：非活跃合约（例如夜盘 23:00
            # 已收市的 36 个白盘品种）永远没有目标分钟，若也计入就绪判据，会让每轮
            # 夜间热采集空转 5 轮（~50s）+ 每轮误报 warning「未落定」。
            # 判据：本 5m 桶窗口内（target_min-5min 之后）在 L0 contract 层有任意分钟；
            # 一旦其新行情出现即自动回到就绪判据内，不会漏采开启瞬间。
            recent_syms = {
                str(_r[0]) for _r in s.execute(text(
                    "SELECT DISTINCT symbol FROM l0_raw.minute_bar "
                    "WHERE layer = 'contract' AND symbol = ANY(:syms) "
                    "AND ts > :lo_active"),
                    {"syms": contract_syms,
                     "lo_active": target_min - timedelta(minutes=5)}).all()
            }
            missing_syms: list[str] = []
            for c in pending:
                _sym = c["symbol"]
                if _sym not in recent_syms:
                    continue
                got = by_sym.get(_sym, {})
                tgt = got.get(target_min)
                prev = prev_target_ohlc.get(_sym)
                stable = prev is not None and tgt is not None and prev == tgt
                prev_target_ohlc[_sym] = tgt
                if not expected.issubset(set(got)) or not stable:
                    missing_syms.append(_sym)
            inactive_syms = sorted(
                c["symbol"] for c in contracts if c["symbol"] not in recent_syms)
            missing_syms = sorted(missing_syms)
            all_missing = missing_syms
            if not missing_syms:
                break
            if attempt >= 5:
                logger.warning(
                    f"[fetch_contract_hot] 目标分钟 {target_min:%H:%M} 未落定/缺分钟"
                    f"（重试 5 轮后仍缺 {len(missing_syms)} 合约）："
                    f"{missing_syms[:8]}")
                print("[fetch_contract_hot] " + json.dumps({
                    "target_minute": f"{target_min:%H:%M}",
                    "missing_target": len(missing_syms),
                    "missing_sample": missing_syms[:8],
                }, ensure_ascii=False), flush=True)
                break
            print(
                f"[fetch_contract_hot] 等待目标分钟 {target_min:%H:%M} 落定/补齐"
                f"（第 {attempt} 次采集仍有 {len(missing_syms)}/{len(pending)} 合约"
                f"未就绪，2s 后重试）", flush=True)
            _time.sleep(2.0)
            want = set(missing_syms)
            pending = [c for c in contracts if c["symbol"] in want]
        stats = {
            "contracts": len(contracts),
            "ok": agg.get("ok", 0),
            "failed": agg.get("failed", 0),
            "rows": agg.get("rows", 0),
            "submitted": agg.get("submitted", 0),
            "rows_fetched": agg.get("rows_fetched", 0),
            "rows_skipped": agg.get("rows_skipped", 0),
            "n_skipped_cross_src": agg.get("n_skipped_cross_src", 0),
            "guard_failed": bool(agg.get("guard_failed")),
            "incremental": bool(agg.get("incremental")),
            "watermarks": agg.get("watermarks", 0),
            "seconds": agg.get("seconds", 0),
            "errors": list(agg.get("errors") or [])[:20],
            "attempts": attempts,
            "missing_target": len(all_missing),
            "inactive_target": len(inactive_syms),
            "target_minute": f"{target_min:%Y-%m-%d %H:%M}",
        }
        stats.update({
            "mode": "hot", "dry_run": args.dry_run, "gated": False,
            "force": bool(args.force), "diag": diag,
        })
        print("[fetch_contract_hot] " + json.dumps(stats, ensure_ascii=False, default=str),
              flush=True)
        from app.ingest.l0_write_guard import record_ingest_audit

        record_ingest_audit(
            "contract",
            {
                "n_symbols": stats.get("contracts", 0),
                "n_candidates": stats.get("rows_fetched", 0),
                "n_written": stats.get("submitted", 0),
                "n_skipped_cross_src": stats.get("n_skipped_cross_src", 0),
                "max_lookback_bars": 0, "min_ts": None, "max_ts": None,
            },
            {
                "guard_failed": bool(stats.get("guard_failed")),
                "incremental": bool(stats.get("incremental")),
                "dry_run": bool(args.dry_run),
                "mode": "hot",
                "attempts": attempts,
                "missing_target": len(all_missing),
                "inactive_target": len(inactive_syms),
                "missing_varieties": diag.get("missing_varieties", []),
            },
        )
        return 0 if stats["ok"] > 0 else 1


def _run_cold_index() -> None:
    """冷层：扩展 XXXX8888 指数层分钟 → 增量合成 L1（含 index 层）。

    原在 minute_and_bars 热路径内每轮跑（≈33s，且依赖全市场合约层）；移入冷层
    后只在休盘窗口执行：先由同一轮冷层全市场合约抓取把合约分钟补齐，再扩展
    指数层并合成四张 bar 表。整段（extend + purge + synth）持同一把
    ``minute_pipeline_lock``，与 minute_and_bars / 其它合成就串行，避免扩展只写了
    一半 index 分钟时合成读到半截数据（02:30 边界与夜盘尾轮重叠时尤其重要）。
    """
    import subprocess

    from app.data.tradable_scope import load_scope
    from app.ingest.synthesizer import (
        minute_pipeline_lock, purge_recent_buckets, resolve_synth_window,
        synthesize_bars_incremental,
    )

    repo = Path(__file__).resolve().parents[1]
    with minute_pipeline_lock():
        try:
            p = subprocess.run(
                [sys.executable, "scripts/ops/extend_index_8888.py"],
                cwd=str(repo), capture_output=True, text=True, timeout=1800,
            )
            tail = (p.stdout or "").strip().splitlines()[-3:]
            print(f"[cold_index] extend_index_8888 rc={p.returncode} "
                  f"{' | '.join(tail)}", flush=True)
            if p.returncode not in (0, 2):
                logger.error(f"[cold_index] extend_index_8888 失败 rc={p.returncode}: "
                             f"{(p.stderr or '')[-400:]}")
                print(f"[cold_index] stderr={(p.stderr or '')[-400:]}", flush=True)
        except Exception as exc:  # noqa: BLE001 —— 失败不阻断后续合成，但必须打印留痕
            logger.error(f"[cold_index] extend_index_8888 异常：{type(exc).__name__}: {exc}")
            print(f"[cold_index] extend_exc={type(exc).__name__}: {exc}", flush=True)

        with session_scope() as s:
            scope = load_scope(s)
            since_sess, wm_src = resolve_synth_window(s, days_back=3)
            purge_recent_buckets(s, days_back=4, scope=scope,
                                 since_session=since_sess)
            stats = synthesize_bars_incremental(
                s, days_back=3, scope=scope, since_session=since_sess)
    print(f"[cold_index] synth done since={since_sess:%F %H:%M}({wm_src}) "
          f"stats={stats}", flush=True)


def _gate_enabled(args: argparse.Namespace) -> bool:
    """配置里的门控开关（可被 CLI 覆盖）。"""
    if args.no_session_gate or args.force:
        return False
    try:
        from app.core.config import get_settings
        return bool(get_settings().yaml.ingest.contract_session_gate)
    except Exception:  # noqa: BLE001  配置缺失时默认开启，保守跳过无效轮次
        return True


def _lookback_days(args: argparse.Namespace) -> int:
    if args.watermark_lookback_days:
        return args.watermark_lookback_days
    try:
        from app.core.config import get_settings
        return int(get_settings().yaml.ingest.contract_watermark_lookback_days)
    except Exception:  # noqa: BLE001
        return 8


def main() -> int:
    ap = argparse.ArgumentParser(description="全品种全部合约 1 分钟行情补采")
    ap.add_argument("--all", action="store_true", help="全品种（默认行为，兼容旧 crontab）")
    ap.add_argument("--data-length", type=int, default=8000,
                    help="兼容旧参数：akshare 固定 1024 根，不生效")
    ap.add_argument("--refresh-universe", action="store_true", help="强制重刷合约清单")
    ap.add_argument("--universe-ttl-hours", type=float, default=12.0)
    ap.add_argument("--workers", type=int, default=6, help="并发拉取线程数")
    ap.add_argument("--pause-sec", type=float, default=0.05, help="每完成一合约后的节流")
    ap.add_argument("--max-contracts", type=int, default=0, help="调试/灰度：只采前 N 个合约")
    ap.add_argument("--varieties", default="", help="逗号分隔品种码，如 RB,CU")
    ap.add_argument("--dry-run", action="store_true", help="只拉取不写库")
    # ---- 效率优化参数 ----
    ap.add_argument("--force", action="store_true",
                    help="强制全量：跳过交易时段门控 + 跳过水位线过滤（历史补采用）")
    ap.add_argument("--no-session-gate", action="store_true",
                    help="只跳过交易时段门控，保留增量提交")
    ap.add_argument("--no-incremental", action="store_true",
                    help="只跳过水位线过滤，保留门控（等价于全量提交）")
    ap.add_argument("--watermark-lookback-days", type=int, default=0,
                    help="水位线查询回看天数（0=读配置，默认 8）")
    # ---- CL-20261215-10 热/冷分层 ----
    ap.add_argument("--hot", action="store_true",
                    help="热路径：仅采 S2∪默认池当前主力真实合约 + 开放离场计划 real_symbol")
    ap.add_argument("--hot-delay-sec", type=float, default=4.0,
                    help="热路径在 5m 边界后延迟多少秒再抓（等源发布边界分钟，默认 4）")
    ap.add_argument("--cold-only", action="store_true",
                    help="冷路径：仅在休盘冷层窗口（02:45-08:50 / 12:00-13:00 / 16:00-20:00）跑全市场")
    ap.add_argument("--with-index", action="store_true",
                    help="冷路径采集后追加 extend_index_8888 + L1 增量合成")
    args = ap.parse_args()

    if args.hot:
        return _run_hot(args)

    # 1) 门控：必须放在任何网络/DB 操作之前
    if args.cold_only:
        now_chk = datetime.now(_SH_TZ)
        if not is_cold_layer_window(now_chk):
            print("[fetch_1min] " + json.dumps({
                "gated": True, "cold_only": True,
                "reason": "非冷层窗口（02:45-08:50 / 12:00-13:00 / 16:00-20:00）",
                "now": describe(now_chk),
            }, ensure_ascii=False), flush=True)
            return 0
    elif _gate_enabled(args) and not is_collection_window():
        msg = {
            "gated": True,
            "reason": "非交易时段（见 app/ingest/trading_window.py）",
            "now": describe(),
            "hint": "--force 或 --no-session-gate 可绕过",
        }
        print("[fetch_1min] " + json.dumps(msg, ensure_ascii=False), flush=True)
        return 0

    incremental = not (args.force or args.no_incremental)

    with session_scope() as s:
        age = uni.universe_age_hours(s)
        if args.refresh_universe or age is None or age > args.universe_ttl_hours:
            logger.info(f"[fetch_1min] 刷新合约清单 (age={age})")
            n = uni.refresh(s)
            print(f"[universe] active_contracts={n}", flush=True)
        else:
            print(f"[universe] 复用清单 age={age:.1f}h", flush=True)

        contracts = uni.load_active(s)
        if args.varieties:
            want = {v.strip().upper() for v in args.varieties.split(",") if v.strip()}
            contracts = [c for c in contracts if c["variety_code"].upper() in want]
        if args.max_contracts:
            contracts = contracts[: args.max_contracts]
        if not contracts:
            print("[fetch_1min] 合约清单为空，退出", file=sys.stderr)
            return 2

        # 2) 批量水位线（一条 SQL，避免 668 次查询）
        wm = None
        if incremental:
            wm = load_watermarks(
                s, (c["symbol"] for c in contracts),
                lookback_days=_lookback_days(args),
            )
            print(f"[watermark] contracts={len(contracts)} watermarked={len(wm)} "
                  f"new_or_cold={len(contracts) - len(wm)}", flush=True)

        stats = ContractMinuteCollector(
            s, workers=args.workers, pause_sec=args.pause_sec
        ).collect(contracts, dry_run=args.dry_run,
                  watermarks=wm, incremental=incremental)
        stats["dry_run"] = args.dry_run
        stats["gated"] = False
        stats["force"] = bool(args.force)
        print("[fetch_1min] " + json.dumps(stats, ensure_ascii=False, default=str), flush=True)
        # CL-20261112-09：写一条采集审计，供守卫验证「跨源占位过滤真在跑」。
        # 独立事务，失败只记日志，绝不影响行情落库。
        from app.ingest.l0_write_guard import record_ingest_audit

        record_ingest_audit(
            "contract",
            {
                "n_symbols": stats.get("contracts", 0),
                "n_candidates": stats.get("rows_fetched", 0),
                "n_written": stats.get("submitted", 0),
                "n_skipped_cross_src": stats.get("n_skipped_cross_src", 0),
                # contract 链路靠水位线增量（收盘后提交 0 行），不做根数裁切
                "max_lookback_bars": 0,
                "min_ts": None,
                "max_ts": None,
            },
            {
                "guard_failed": bool(stats.get("guard_failed")),
                "incremental": bool(stats.get("incremental")),
                "dry_run": bool(args.dry_run),
                # CL-20261215-10：冷层全市场采集标记（守卫按 mode=hot 校验热心跳）
                "mode": "cold" if args.cold_only else "full",
                "cold_index": bool(args.with_index and args.cold_only),
            },
        )
        # 单合约失败属常态（退市/无成交/接口空），只有「全部失败」才判非零
        rc = 0 if stats["ok"] > 0 else 1
    if args.with_index and rc == 0:
        _run_cold_index()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

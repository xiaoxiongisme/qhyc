"""
实时 1 分钟采集器（M?，#5 改造核心）—— C9 去天勤后 akshare 单一源
- 唯一源：akshare futures_zh_minute_sina(symbol, period="1")（新浪主连，免登录）
- 输出：标准化分钟行，upsert 入 minute_bar（主键 symbol, ts，冲突跳过）

说明：
- C9 去天勤：原为 天勤 get_kline_serial(...,60) 主源，现改为 akshare 新浪主连 1 分钟。
- akshare 1 分钟标签即该分钟棒的上海时间，直接按上海本地解析入库（不叠加任何 +1h）。
- ⚠ 已知限制：``futures_zh_minute_sina`` **全周期都是 1023 根硬上限**，周期越短回溯
  越浅。1 分钟只够约 **3 个交易日**（2026-11-09 实测 BR0 回到 11-05 09:13；
  此前注释写「约 6 个交易日」是按 172 根/日估的，实际 345 根/日，估错了）。
  故本采集器仅能刷新最近 ~3 个交易日的实时分钟；更长的 1 分钟历史
  **该源取不回**（local_csv 快照止于 2026-10-30），CL-20261215-17 起同源
  仅回写近 7 天值变化行，更早旧历史不会被覆盖。
  ★ 但 5 分钟及以上能取回得多得多（period=5 约 15 个交易日、period=60 约 8.5 个月），
  缺口日用 ``scripts/ops/backfill_bars_from_5m.py`` 以 period=5 为唯一源重建即可，
  详见 _fetch_akshare 的实测表（CL-20261109-20）。
- 不强行对齐交易时段整点（那会丢分钟），仅剔除 NaN 价 / 1970 脏戳 / 未来戳，
  以及**时间戳落在非交易时段的合成 bar**（CL-20261109-04，见 _fetch_akshare 内注释）。
- 写入幂等：ON CONFLICT 主键，重复跑安全（CL-20261215-17 起同源近期值变化时 UPDATE，见下）。
  ★ CL-20261215-17：新浪 1 分钟是**非落定数据**——同一分钟会被后续拉取修订
  （边界分钟首次返回残值/在途 volume，之后几十秒到几分钟仍会改 OHLC/volume）。
  旧实现有两处缺陷叠成脏数据：① ``_valid_minute_row`` 允许 now+2min，在途分钟
  （标签为下一分钟）被当正式 bar 写入；② ``DO NOTHING`` 把首次见到的残值永久
  冻结，后续修订全部丢弃。日盘实测每品种 36-73/225 根分钟与源最终值不一致，
  bar_5m 与 5m 信号随之失真。现改为：丢弃 > 当前分钟 floor 的在途/未来行；
  同源近 7 天允许 ``ON CONFLICT DO UPDATE``（仅值确实变化才更新，跨源仍 keep-first）。
  ``collected_symbol_ohlc()`` 暴露本轮逐品种最新行 OHLC，供热路径等待目标分钟
  连续两轮一致（真正落定）后再合成。
- ★ CL-20261112-09（2026-11-12）：上面「刷新最近 ~3 个交易日」正是 309 行
  跨源冲突的根因——实时任务每轮重放整段历史窗口，撞上先到的历史源占住的键。
  现由 ``app/ingest/l0_write_guard.py`` 做两件事：入库前把窗口裁成最近 N 根
  （默认 120，``QHYC_L0_REALTIME_BARS`` 可调），并显式剔除已被其它 src 占据的键。
  长缺口不再靠实时重放补，改由 15:20 的日终作业用完整窗口补缺。
  ``full_window=True`` 保留完整窗口，仅供日终校验/手工排查使用。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import and_, column, func, literal_column, or_, table, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import MainContractSpec, get_settings
from app.core.logging import logger
from app.ingest.l0_write_guard import (
    bars_span,
    filter_cross_src_occupied,
    realtime_bars_limit,
    record_ingest_audit,
    tail_bars,
)
from app.ingest.trading_window import is_collection_window
from app.ops.collect_range_meta import (
    POLICY_ACTUAL_BARS, infer_exhaustion, record_range_meta,
)

_SH_TZ = ZoneInfo("Asia/Shanghai")


# minute_bar 无 ORM 模型（plain table），用 core table 描述以便 upsert
_MINUTE_BAR = table(
    "minute_bar",
    column("symbol"), column("ts"), column("open"), column("high"), column("low"),
    column("close"), column("volume"), column("amount"), column("open_interest"),
    column("high_limit"), column("low_limit"), column("pre_close"),
    column("settle_price"), column("contract"), column("src"),
    column("caliber_amt"),  # CL-20261226-09: align with update_cols / DB
    column("caliber_vol"),  # CL-20261228-11: 首根累计量剔除标记
    schema="l0_raw",  # CL-20261226-09: 直写主表，避免 public.minute_bar 兼容视图缺新列
)


def _sh_hm(ts) -> str:
    """上海时间 HH:MM（ts 为 aware datetime；非 datetime 返回空串）。"""
    return (ts.astimezone(_SH_TZ).strftime("%H:%M")
            if hasattr(ts, "astimezone") else "")


def first_cumulative_audit(rows: list[dict]) -> dict:
    """CL-20261231-05：按自然日显式定位 09:01 日盘首根，输出剔除与起点截断审计。

    根因：futures_zh_minute_sina（主连 cf0 与其跟踪的具体合约）在休市后首根
    09:01 返回跨休市累计成交量（实测 CF888 2026-12-21 首根 175,475，盘立方
    锚点反推真实首分钟仅 8,283），同源具体合约同样受污染，无法从同源恢复真实值。
    判据经盘立方 8 品种 × 10 日共 70 格锚点校准：
        first > 10 * median(当日其余分钟量) 且 first > 0.25 * 当日总量
    11/11 命中、0 误报。保守置 volume=0 并标 caliber_vol='first_cumulative_excluded'，
    保留 OHLC/OI 不臆造，避免下游 bar_60m 首小时虚增 2–3 倍。

    CL-20261228-14：夜盘起点日不把 rn=1 当休市后日盘首根，只检 09:01。
    CL-20261231-05：旧实现只检查 ``grp[0]`` 是否 09:01，当 ``--full-window``
    起点恰落在 09:01 之后（生产实测 min_ts=10:56/10:58）时静默 ``continue``，
    起点日是否漏检完全不可观测。现改为按 ``(symbol, day)`` 显式定位 09:01 行，
    并如实输出 ``truncated_start_days``（该日最早分钟严格晚于 09:01 且早于
    15:00，即 09:01 被窗口起点截断），供采集侧自动化断言消费。
    """
    by_day: dict = {}
    for r in rows:
        ts = r.get("ts")
        if ts is None:
            continue
        d = ts.astimezone(_SH_TZ).date() if hasattr(ts, "astimezone") else ts
        by_day.setdefault((r.get("symbol"), d), []).append(r)
    masked_days: list[str] = []
    truncated_start_days: list[str] = []
    checked_days = 0
    for (sym, d), grp in by_day.items():
        if len(grp) < 30:
            continue
        grp.sort(key=lambda r: r["ts"])
        key = f"{sym or ''}:{d}"
        first = next((r for r in grp if _sh_hm(r["ts"]) == "09:01"), None)
        if first is None:
            fhm = _sh_hm(grp[0]["ts"])
            if "09:01" < fhm < "15:00":
                truncated_start_days.append(key)
            continue
        checked_days += 1
        vols = sorted(float(r.get("volume") or 0) for r in grp if r is not first)
        med = vols[len(vols) // 2]
        tot = sum(float(r.get("volume") or 0) for r in grp)
        fv = float(first.get("volume") or 0)
        if fv > 10 * max(med, 1) and fv > 0.25 * max(tot, 1):
            first["volume"] = 0
            first["caliber_vol"] = "first_cumulative_excluded"
            masked_days.append(key)
    return {
        "masked_days": masked_days,
        "truncated_start_days": truncated_start_days,
        "checked_days": checked_days,
    }


def _mask_first_cumulative(rows: list[dict]) -> int:
    """CL-20261228-11：剔除新浪 1min 休市后首根 volume 中的跨休市累计量。"""
    return len(first_cumulative_audit(rows)["masked_days"])


# CL-20261231-05：起点日 09:01 截断覆盖查证 SQL（显式时间下界，禁全表扫）。
FIRST_CUM_BOUNDARY_SQL = """
            SELECT count(*), max(volume), max(caliber_vol)
            FROM l0_raw.minute_bar
            WHERE src='akshare_1min' AND layer='continuous'
              AND symbol = :sym
              AND ts >= :lo AND ts < :hi
              AND (ts AT TIME ZONE 'Asia/Shanghai')::date = CAST(:day AS date)
              AND (ts AT TIME ZONE 'Asia/Shanghai')::time = '09:01:00'
        """


def assert_first_cumulative_start_boundary(session, rows: list[dict]) -> dict:
    """CL-20261231-05：起点日 09:01 被截断时，断言已由相邻重采覆盖且无漏网污染。

    ``--full-window`` 受新浪 1023 根硬上限约束，起点常落在 10:56/10:58，
    起点日 09:01 不在本轮窗口内。连续日重采虽在事实上覆盖了该日，但此前
    没有任何自动化断言证明这一点。本函数对每个截断日查 DB 中 09:01 落库行：
      - 缺失 → ``missing_start_days``（fail-loud）
      - 已标 ``first_cumulative_excluded`` 且 volume=0 → 覆盖成立
      - 否则按同源判据复算（以本轮 rows 该日其余分钟为 med/tot 基准）：
        若仍命中累计量判据 → ``leaked_days``（fail-loud）
    """
    from sqlalchemy import text as _text

    trunc = first_cumulative_audit(rows)["truncated_start_days"]
    if not trunc:
        return {"truncated_start_days": [], "missing_start_days": [],
                "leaked_days": [], "covered_days": [], "ok": True}
    by_key: dict = {}
    for r in rows:
        ts = r.get("ts")
        if ts is None:
            continue
        d = ts.astimezone(_SH_TZ).date() if hasattr(ts, "astimezone") else ts
        by_key.setdefault(f"{r.get('symbol') or ''}:{d}", []).append(r)
    missing: list[str] = []
    leaked: list[str] = []
    covered: list[str] = []
    for key in trunc:
        sym, day = key.rsplit(":", 1)
        d = date.fromisoformat(day)
        lo = datetime.combine(d, time.min, tzinfo=_SH_TZ) - timedelta(hours=1)
        hi = datetime.combine(d + timedelta(days=1), time.min, tzinfo=_SH_TZ) + timedelta(hours=1)
        # 显式时间下界/上界：既满足 hypertable 聚合时间下界契约
        # （CL-20261228-06/08/09，防 OOM 全表扫），又把扫描窗口锁在目标自然日 ±1h。
        row = session.execute(_text(FIRST_CUM_BOUNDARY_SQL),
                              {"sym": sym, "day": day, "lo": lo, "hi": hi}).first()
        n, v, cvol = (int(row[0]), row[1], row[2]) if row else (0, None, None)
        if n == 0:
            missing.append(key)
            continue
        fv = float(v or 0)
        if cvol == "first_cumulative_excluded" and fv == 0:
            covered.append(key)
            continue
        others = [float(x.get("volume") or 0)
                  for x in by_key.get(key, []) if _sh_hm(x["ts"]) != "09:01"]
        if len(others) < 30:
            missing.append(key)
            continue
        vols = sorted(others)
        med = vols[len(vols) // 2]
        tot = sum(others) + fv
        if fv > 10 * max(med, 1) and fv > 0.25 * max(tot, 1):
            leaked.append(key)
        else:
            covered.append(key)
    return {
        "truncated_start_days": trunc,
        "missing_start_days": missing,
        "leaked_days": leaked,
        "covered_days": covered,
        "ok": not missing and not leaked,
    }


def _parse_ak_minute_dt(s) -> datetime | None:
    """新浪 1 分钟 datetime 标签解析为 SH 本地时间 → UTC 感知。

    C9 去天勤后 akshare 为唯一源；T4 实测确认 akshare 标签即正确上海时间（offset≈0），
    故直接按上海本地解析，不叠加任何 +1h。
    """
    if not s:
        return None
    if isinstance(s, datetime):
        dt = s
    else:
        s = str(s).strip()
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except Exception:
                continue
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SH_TZ)
    return dt.astimezone(timezone.utc)


def _valid_minute_row(dt: datetime | None, o, h, l, c) -> bool:
    """剔除脏行：空戳 / 1970 / 未来戳 / 非数 OHLC。"""
    if dt is None or dt.tzinfo is None:
        return False
    if dt.year <= 1970:
        return False
    # CL-20261215-17：只接受「已进入当前分钟之前」的行。新浪返回的分钟标签
    # 是终点标签，且在分钟尚未走完时就会给出下一分钟标签的残 bar（实测
    # 22:35:34 已返回 22:36 行、volume 仅 8/590）。旧规则允许 now+2min，
    # 这些在途行一旦写入就被后续 DO NOTHING 冻结。现在 > 当前分钟 floor 一律丢弃；
    # 当前分钟 floor 本身（终点标签）已收完，保留。
    now_floor = datetime.now(_SH_TZ).replace(second=0, microsecond=0)
    if dt > now_floor:
        return False
    for v in (o, h, l, c):
        if v is None:
            return False
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return False
        if fv != fv or fv in (float("inf"), float("-inf")):
            return False
    return True


class MinuteCollector:
    """实时 1 分钟采集（单 session 内批量 upsert）—— C9 去天勤后 akshare 单一源"""

    def __init__(self, session: Session):
        self.session = session
        # CL-20261112-09：本轮护栏统计，collect_all 结束时写 ops.l0_ingest_audit。
        # 守卫据此验证「裁切与跨源跳过真在跑」，而不是只看配置文件里有没有参数。
        self._guard: dict = {
            "n_symbols": 0, "n_candidates": 0, "n_written": 0,
            "n_skipped_cross_src": 0, "max_lookback_bars": 0,
            "min_ts": None, "max_ts": None, "guard_failed": False,
            "correction_count": 0, "upsert_touched": 0,  # CL-20261226-06
        }
        # CL-20261215-11：逐品种最新分钟（本轮实际抓取到的最大 ts），用于判定
        # 「所有仍在交易的品种」是否都拿到了闭合桶最后一分钟，而不是只看全局 max。
        self._symbol_latest: dict[str, datetime] = {}
        # CL-20261215-17：逐品种最新分钟 OHLC（(ts, o, h, l, c)），用于判断
        # 目标分钟的值是否已在源落定（连续两轮采集一致）才允许合成/出信号。
        self._symbol_ohlc: dict[str, tuple] = {}

    def close(self) -> None:
        """释放资源（C9 后无外部连接需关闭，保留接口以兼容调用方）。"""
        return

    def collected_max_ts(self):
        """本轮实际抓到的最新一分钟时间戳（终点标签口径；无行返回 None）。

        CL-20261215-10：minute_and_bars 用它判定「本轮目标闭合桶的最后一分钟是否
        已从源到达」——未到达则短重试，避免把 4/5 分钟的残桶当闭合桶合成。
        """
        return self._guard.get("max_ts")

    def collected_symbol_latest(self) -> dict:
        """本轮逐品种最新分钟 ts（CL-20261215-11；供全活跃品种到达校验）。"""
        return dict(self._symbol_latest)

    def collected_symbol_ohlc(self) -> dict:
        """本轮逐品种最新分钟 OHLC：``{symbol: (ts, open, high, low, close)}``。

        CL-20261215-17：源分钟值会修订，「ts 已到」不等于「值已落定」。热路径
        连续两轮采到同一组 OHLC 才认为目标分钟落定，供 scheduler 判定合成就绪。
        """
        return dict(self._symbol_ohlc)

    def _check_first_cum_boundary(self, rows: list[dict], mode: str = "realtime") -> None:
        """CL-20261231-05/06：串行路径调用，聚合起点日 09:01 截断断言到巡检审计。

        实时 120 根路径与 --full-window 重采都会截断起点日 09:01
        （生产 continuous 链实测实时 min_ts 常为 10:35/10:43），两条路径
        统一执行 DB 覆盖断言；无截断时零 DB 查询，不影响非交易时段开销。
        """
        audit = assert_first_cumulative_start_boundary(self.session, rows)
        keys = ("truncated_start_days", "missing_start_days",
                "leaked_days", "covered_days")
        agg = self._guard.setdefault(
            "first_cum_boundary", {**{k: [] for k in keys}, "modes": []})
        for k in keys:
            agg[k] = sorted(set(agg[k]) | set(audit[k]))
        if mode not in agg["modes"]:
            agg["modes"].append(mode)
        if not audit["ok"]:
            self._guard["guard_failed"] = True
            logger.error(
                f"[minute] 起点日 09:01 截断断言失败（mode={mode}）："
                f"missing={audit['missing_start_days']} "
                f"leaked={audit['leaked_days']}（CL-20261231-05/06）")
        elif audit["truncated_start_days"]:
            logger.warning(
                f"[minute] {mode} 起点日 09:01 已截断，"
                f"相邻覆盖成立：{audit['covered_days']}（CL-20261231-05/06）")

    # ---------- 公开 API ----------
    def collect_symbol(
        self, spec: MainContractSpec, data_length: int = 5000,
        dry_run: bool = False, full_window: bool = False,
    ) -> int:
        # full_window=True 仅供日终校验 / 手工排查：保留接口返回的完整窗口。
        rows = self._fetch_akshare(spec, bars=0 if full_window else None)
        if not rows:
            logger.warning(f"[minute] {spec.symbol} akshare 无数据")
            return 0
        if dry_run:
            logger.info(f"[minute] {spec.symbol} DRY-RUN 拉取 {len(rows)} 行（未写库）")
            return len(rows)
        self._check_first_cum_boundary(
            rows, mode="full_window" if full_window else "realtime")
        written = self._upsert(rows)
        logger.info(f"[minute] {spec.symbol} upserted {written}/{len(rows)}")
        return len(rows)

    def collect_all(
        self,
        only_products: Iterable[str] | None = None,
        data_length: int = 5000,
        dry_run: bool = False,
        workers: int = 1,
        symbols: Iterable[str] | None = None,
        full_window: bool = False,
    ) -> list[dict]:
        """采集全部（或指定）主连的分钟线。

        ``workers > 1``（2026-11-09，CL-20261109-17）：**并发抓取、串行落库**。
        收盘即时扫描要在 K 线收盘后十几秒内拿到数据，串行 53 个品种约 37 秒
        （实测 14:07:00→14:07:37），并发 6 路约 7 秒。抓取是纯 HTTP（akshare 新浪
        接口），落库才需要单线程：``Session`` 非线程安全，并发 upsert 还会互相等锁。

        ``full_window=True``（CL-20261215-17）：不做 tail 裁切，拉满接口返回的
        约 1024 根（≈3 交易日），供一次性修复历史被冻结残值（日终/手工运维）。
        实时热路径保持默认 False（尾部 120 根）。
        """
        self._symbol_latest = {}
        self._symbol_ohlc = {}
        specs = get_settings().main_contracts
        if only_products:
            specs = [s for s in specs if s.product in set(only_products)]
        if symbols:
            want = {str(s) for s in symbols}
            specs = [s for s in specs if s.symbol in want]
        results: list[dict] = []
        try:
            if workers and workers > 1:
                results = self._collect_parallel(
                    specs, int(workers), dry_run, full_window=full_window)
            else:
                for spec in specs:
                    try:
                        n = self.collect_symbol(
                            spec, data_length=data_length, dry_run=dry_run,
                            full_window=full_window,
                        )
                        results.append({"symbol": spec.symbol, "rows": n})
                    except Exception as e:
                        logger.exception(f"[minute] {spec.symbol} 异常: {e}")
                        results.append({"symbol": spec.symbol, "error": str(e)})
        finally:
            self.close()
        ok = sum(1 for r in results if "error" not in r)
        logger.info(f"[minute] collect_all done: {ok}/{len(results)} symbols")
        # 独立事务写审计：即使本轮全部失败也要留痕，守卫才不会把「采集停了」
        # 误判成「跨源冲突已消失」。
        extra = {
            "ok": ok,
            "total": len(results),
            "bars_limit": realtime_bars_limit(),
            "guard_failed": bool(self._guard.get("guard_failed")),
            # CL-20261228-14：区分实时裁切链路与收盘后 3 天窗口幂等重采，
            # 让 OPS-L0-REPLAY-BOUNDED 对两者分别断言，不混在同一 120 根上限里。
            "full_window": bool(full_window),
            # CL-20261231-05：起点日 09:01 截断断言留痕，供守卫核对相邻重采覆盖
            "first_cum_boundary": self._guard.get("first_cum_boundary"),
        }
        record_ingest_audit("continuous", self._guard, extra)
        # CL-20261226-06：旁路落取数元数据（独立事务，失败不影响采集）。
        # 与盘立方账号权限零耦合；无智策权限时照样记录。
        record_range_meta(
            chain="continuous",
            collect_key="continuous:" + datetime.now(_SH_TZ).strftime("%Y%m%d%H%M%S"),
            source="akshare_1min",
            bar_count=int(self._guard.get("n_candidates") or 0),
            completed_windows=ok,
            history_exhaustion=infer_exhaustion(
                int(self._guard.get("max_lookback_bars") or 0), 1024),
            correction_count=int(self._guard.get("correction_count") or 0),
            data_range_policy=POLICY_ACTUAL_BARS,
            extra=extra,
        )
        return results

    def _collect_parallel(
        self, specs: list, workers: int, dry_run: bool, full_window: bool = False,
    ) -> list[dict]:
        """并发抓取 + 串行落库（见 :meth:`collect_all` 的 workers 说明）。"""
        from concurrent.futures import ThreadPoolExecutor

        bars = 0 if full_window else None

        def _fetch(spec):
            try:
                return spec, self._fetch_akshare(spec, bars=bars), None
            except Exception as e:  # noqa: BLE001 —— 单品种失败不能拖垮整轮
                return spec, None, e

        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            fetched = list(ex.map(_fetch, specs))

        results: list[dict] = []
        for spec, rows, err in fetched:
            if err is not None:
                logger.warning(f"[minute] {spec.symbol} 抓取失败: {err}")
                results.append({"symbol": spec.symbol, "error": str(err)})
                continue
            if not rows:
                logger.warning(f"[minute] {spec.symbol} akshare 无数据")
                results.append({"symbol": spec.symbol, "rows": 0})
                continue
            if dry_run:
                results.append({"symbol": spec.symbol, "rows": len(rows)})
                continue
            self._check_first_cum_boundary(
                rows, mode="full_window" if full_window else "realtime")
            try:
                self._upsert(rows)
                results.append({"symbol": spec.symbol, "rows": len(rows)})
            except Exception as e:  # noqa: BLE001
                logger.exception(f"[minute] {spec.symbol} 落库异常: {e}")
                results.append({"symbol": spec.symbol, "error": str(e)})
        return results


    # ---------- akshare 唯一源 ----------
    def _fetch_akshare(
        self, spec: MainContractSpec, bars: int | None = None
    ) -> list[dict]:
        """akshare 新浪主连 1 分钟（period=1）唯一源。

        ``bars``：``None`` = 按 ``realtime_bars_limit()`` 裁切（实时链路默认）；
        ``0`` 或负数 = 保留完整窗口（日终校验）；正数 = 指定根数（测试/灰度）。

        ⚠ 限制（2026-11-09 实测，不是猜的）：``futures_zh_minute_sina`` 全周期
        都是 **1023 根硬上限**，周期越短回溯越浅：

            period=1   1023 根 → 约 3 个交易日（BR0 实测回到 11-05 09:13）
            period=5   1023 根 → 约 15 个交易日（→ 10-20）
            period=15  1023 根 → 约 50 个交易日（→ 08-28）
            period=60  1023 根 → 约 8.5 个月（→ 02-25）

        ``datalen`` / ``num`` / ``date`` 参数均被服务端忽略（实测无效），
        故 1 分钟超过 3 个交易日的历史**无法从该源取回**。

        但 **5 分钟及以上可以**：缺口日用 ``scripts/ops/backfill_bars_from_5m.py``
        以 period=5 为唯一源重建（经生产同源聚合 SQL 派生 15/30/60，
        保证跨周期对拍自洽）。CL-20261109-20 即按此法补了 BR888/PF888 的
        10-30、11-02、11-03 三天。
        """
        import akshare as ak  # type: ignore

        sina_sym = f"{spec.product.lower()}0"  # 新浪主连 = 品种小写 + 0
        try:
            df = ak.futures_zh_minute_sina(symbol=sina_sym, period="1")
        except Exception as e:
            logger.warning(f"[minute] akshare {spec.symbol} ({sina_sym}) 失败: {e}")
            return []
        if df is None or df.empty:
            return []
        rows: list[dict] = []
        n_offhour = 0
        n_bad_vol = 0
        for _, r in df.iterrows():
            dt = _parse_ak_minute_dt(r.get("datetime"))
            o = r.get("open"); h = r.get("high"); l = r.get("low"); c = r.get("close")
            if not _valid_minute_row(dt, o, h, l, c):
                continue
            # ★ CL-20261109-04（2026-11-09）：休市期新浪会返回「时间戳落在非交易时段」的
            # 合成 bar。实测 ag0 收盘于 11-07 02:30，紧接着给出 2026-11-09 00:00
            # （volume=121，OHLC 齐全），而 11-09 是周一、周一凌晨无夜盘。
            # 这类 bar 进了 l0 → 60m 聚合 → bar_60m_ba（V5X 唯一信号源），会**占住状态机
            # 上一根的位置**参与 EMA/ATR/开平判定，且全程不报错。故在入库前逐根按
            # 交易时段判据（与 cron_fetch_1min 同一函数）拦掉。
            # 注意判的是「这根 bar 自己的时间戳」，不是 now()——历史窗口里的合法 bar
            # 必须放行，否则 1024 根历史会被整体误杀。
            if not is_collection_window(dt):
                n_offhour += 1
                continue
            vol = r.get("volume")
            # CL-20261226-13 写入侧防线：源 CSV 2^63 溢出成 INT64_MIN 会污染
            # L0 负量哨兵并传导到 L1/L2 量汇总；在入库前逐根拒绝并记录，
            # 避免事后靠 3.8 亿行全表扫守卫才发现。
            try:
                vol_i = int(vol) if vol is not None else 0
            except (TypeError, ValueError):
                vol_i = -1
            if vol_i < 0 or vol_i > 9_223_372_036_854_775_807:
                n_bad_vol += 1
                continue
            oi = r.get("hold")
            rows.append(
                {
                    "symbol": spec.symbol,
                    "ts": dt,
                    "open": float(o),
                    "high": float(h),
                    "low": float(l),
                    "close": float(c),
                    "volume": vol_i,
                    "amount": None,  # akshare 1 分钟 K 无成交额字段
                    # CL-20261225-04：显式标不可用，避免沿用库默认 caliber_amt='true'
                    # 让下游把 NULL 误当「真实单边成交额」。
                    "caliber_amt": "unavailable",
                    "open_interest": int(oi) if oi is not None else None,
                    "high_limit": None,
                    "low_limit": None,
                    "pre_close": None,
                    "settle_price": None,
                    "contract": None,  # 主连无单一合约
                    "src": "akshare_1min",
                    "caliber_vol": "single_side",
                }
            )
        n_first_cum = _mask_first_cumulative(rows)
        if n_first_cum:
            logger.warning(
                f"[minute] {spec.symbol} 剔除 {n_first_cum} 根跨休市累计量首根 volume"
                f"（CL-20261228-11）")
        # CL-20261231-05：起点日 09:01 被截断时不再静默跳过，显式留痕
        trunc = first_cumulative_audit(rows)["truncated_start_days"]
        if trunc:
            logger.warning(
                f"[minute] {spec.symbol} 窗口起点截断 09:01 日盘首根：{trunc}"
                f"（CL-20261231-05，须由相邻重采覆盖并经断言核验）")
        if n_offhour:
            logger.warning(
                f"[minute] {spec.symbol} 丢弃 {n_offhour} 根非交易时段 bar"
                f"（休市期合成 bar，CL-20261109-04）")
        if n_bad_vol:
            logger.warning(
                f"[minute] {spec.symbol} 丢弃 {n_bad_vol} 根负量/INT64 溢出 bar"
                f"（写入侧防线，CL-20261226-13）")
        # ★ CL-20261112-09：在逐根过滤**之后**裁切。先裁切再过滤会被尾部的
        # 非交易时段合成 bar 吃掉窗口，导致有效根数不足。
        limit = realtime_bars_limit() if bars is None else bars
        return tail_bars(rows, limit)

    # ---------- upsert ----------
    def _upsert(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        # ★ CL-20261112-09：显式跳过已被其它 src 占据的历史键。
        # 此前每轮重放都会尝试 INSERT、被 DO NOTHING 吞掉、再被 078 触发器记一笔，
        # 于是 309 个键的 n_attempts 永久累加。现在源头不提交，冲突表自然安静。
        src = str(rows[0].get("src") or "akshare_1min")
        kept, n_skipped, guard_failed = filter_cross_src_occupied(
            self.session, rows, src
        )
        self._tally(rows, len(kept), n_skipped, guard_failed)
        if not kept:
            self.session.commit()
            return 0
        # PostgreSQL 单条 INSERT 参数上限 65535；minute_bar 每行 15 列，
        # 单品种 data_length=5000 行会超限，故按 ~4000 行分块执行。
        # CL-20261215-17：同源近 7 天允许 UPDATE 修订值（仅当 OHLC/量确实变化），
        # 跨源仍 keep-first（filter_cross_src_occupied + WHERE src = excluded.src）。
        update_cols = (
            "open", "high", "low", "close", "volume", "amount", "open_interest",
            "high_limit", "low_limit", "pre_close", "settle_price", "contract",
            "caliber_amt", "caliber_vol",
        )
        n = 0
        for i in range(0, len(kept), 4000):
            batch = kept[i:i + 4000]
            ins = insert(_MINUTE_BAR).values(batch)
            ex = ins.excluded
            diff = or_(*[
                _MINUTE_BAR.c[name].is_distinct_from(ex[name])
                for name in ("open", "high", "low", "close", "volume",
                             "amount", "open_interest")
            ])
            stmt = ins.on_conflict_do_update(
                index_elements=["symbol", "ts"],
                set_={name: getattr(ex, name) for name in update_cols},
                where=and_(
                    _MINUTE_BAR.c.src == ex.src,
                    _MINUTE_BAR.c.ts >= func.now() - text("INTERVAL '7 days'"),
                    # CL-20261228-14：3 天窗口幂等重采不得把已剔除的首根累计量写回
                    # （CL-20261228-11 防线保护；is_distinct_from 对 NULL 为真）。
                    _MINUTE_BAR.c.caliber_vol.is_distinct_from(
                        "first_cumulative_excluded"),
                    diff,
                ),
            )
            # CL-20261226-06：RETURNING 区分 INSERT(xmax=0) 与同源修订 UPDATE，
            # 精确统计 correction_count，供 ops.collect_range_metadata 披露。
            ret = stmt.returning(literal_column("xmax = 0").label("is_insert"))
            rows_ret = self.session.execute(ret).all()
            self._guard["correction_count"] += sum(1 for r in rows_ret if not r[0])
            self._guard["upsert_touched"] += len(rows_ret)
            n += len(batch)
        self.session.commit()
        if n_skipped:
            logger.info(
                f"[minute] 跳过 {n_skipped} 个已被其它 src 占据的历史键（keep-first）"
            )
        return n

    def _tally(
        self, rows: list[dict], n_written: int, n_skipped: int, guard_failed: bool
    ) -> None:
        """累计本轮护栏指标，供 collect_all 写 ops.l0_ingest_audit。"""
        g = self._guard
        g["n_symbols"] += 1
        g["n_candidates"] += len(rows)
        g["n_written"] += n_written
        g["n_skipped_cross_src"] += n_skipped
        g["max_lookback_bars"] = max(int(g["max_lookback_bars"]), bars_span(rows))
        ts_all = [r["ts"] for r in rows]
        lo, hi = min(ts_all), max(ts_all)
        sym = str(rows[0].get("symbol") or "") if rows else ""
        if sym:
            prev = self._symbol_latest.get(sym)
            if prev is None or hi > prev:
                self._symbol_latest[sym] = hi
            # CL-20261215-17：记录最新分钟 OHLC，供热路径判断值是否落定。
            newest = max(rows, key=lambda r: r["ts"])
            self._symbol_ohlc[sym] = (
                newest["ts"], float(newest["open"]), float(newest["high"]),
                float(newest["low"]), float(newest["close"]),
            )
        if g["min_ts"] is None or lo < g["min_ts"]:
            g["min_ts"] = lo
        if g["max_ts"] is None or hi > g["max_ts"]:
            g["max_ts"] = hi
        g["guard_failed"] = bool(g["guard_failed"] or guard_failed)


__all__ = ["MinuteCollector"]


def _main() -> None:
    """临时独立入口：akshare 拉 1 分钟 → upsert 入 minute_bar（幂等，重复跑安全）。

    用法（在 scheduler 容器内执行，本地 docker 即 qhyc 的「本地」部署）：
        # 1) 先 dry-run 验证：只拉取统计、不写库
        docker compose exec -T scheduler python -m app.ingest.minute_collector \\
            --products RB --dry-run

        # 2) 真实写入单品种最近 ~1024 根 1 分钟（akshare 硬上限）
        docker compose exec -T scheduler python -m app.ingest.minute_collector \\
            --products RB

        # 3) 全主连品种
        docker compose exec -T scheduler python -m app.ingest.minute_collector

    说明：
    - akshare futures_zh_minute_sina(period=1) 硬上限约 1024 根（约最近 6 个交易日）；
      1 分钟更长历史由历史 CSV 批量导入维护。
    - upsert 同源近 7 天值变化才 UPDATE，可反复跑；跨源仍 keep-first。
    - 本入口仅供临时/手动补采；常规实时采集仍由 scheduler._minute_and_bars_job 负责。
    """
    import argparse

    from app.core.db import session_scope

    p = argparse.ArgumentParser(
        description="临时 1 分钟采集（akshare → minute_bar，幂等 upsert）"
    )
    p.add_argument(
        "--products",
        help="逗号分隔品种码，如 RB,FG；省略=全部主连",
        default=None,
    )
    p.add_argument(
        "--data-length",
        type=int,
        default=5000,
        help="预留参数（akshare period=1 实际返回约 1024 根，忽略此值）",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="只拉取统计、不写库（用于先验证连通与行数）",
    )
    p.add_argument(
        "--full-window",
        action="store_true",
        help="拉满接口返回窗口（≈3 交易日）并同源修订更新，供修复历史残值",
    )
    p.add_argument("--workers", type=int, default=1, help="并发拉取线程数")
    args = p.parse_args()

    only = (
        [x.strip().upper() for x in args.products.split(",") if x.strip()]
        if args.products
        else None
    )

    with session_scope() as s:
        mc = MinuteCollector(s)
        results = mc.collect_all(
            only_products=only, data_length=args.data_length, dry_run=args.dry_run,
            workers=args.workers, full_window=args.full_window,
        )

    ok = [r for r in results if "error" not in r]
    err = [r for r in results if "error" in r]
    total = sum(r.get("rows", 0) for r in ok)
    tag = " [DRY-RUN 未写库]" if args.dry_run else ""
    print(
        f"[minute] 完成: 成功 {len(ok)}/{len(results)} 品种, 累计 {total} 行{tag}"
    )
    for r in err:
        print(f"  ! {r['symbol']}: {r['error']}")


if __name__ == "__main__":
    _main()

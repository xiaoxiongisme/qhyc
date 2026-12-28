# -*- coding: utf-8 -*-
"""G-2 守卫分级生命周期元数据（每条 INVARIANTS key 必填显式声明）。

四类 guard_kind：
  INVARIANT     长期数据/业务不变量，永驻跑批；
  WIRING        代码接线/结构契约，迁往 pytest 双跑（双跑满 7 个自然日一致后才从每日守卫下线）；
  MILESTONE     一次性 CL 验收断言，必须绑 cl_id + expires_after，CL 关闭或到期自动转归档；
  OBSERVABILITY 趋势/指标观测，记 observed 不挂 block（对应 severity=info）。

真空通过收口：allow_empty 默认 False；时段型跳过必须显式列 expected_skip_reasons，
runner 命中后保持 status=PASS 不扰动存量状态统计，但在 observed 加 [SKIP-WINDOW] 前缀单独计数。
"""
from __future__ import annotations

from dataclasses import dataclass

GUARD_KINDS = frozenset({"INVARIANT", "WIRING", "MILESTONE", "OBSERVABILITY"})


@dataclass(frozen=True)
class GuardMeta:
    guard_kind: str
    allow_empty: bool = False
    expected_skip_reasons: tuple[str, ...] = ()
    cl_id: str | None = None
    expires_after: str | None = None  # ISO 日期 YYYY-MM-DD（含当日到期，now.date() >= 即到期）
    dual_run_pytest: bool = False
    allow_empty_reason: str = ''

    def __post_init__(self) -> None:
        if self.guard_kind not in GUARD_KINDS:
            raise ValueError(f'illegal guard_kind={self.guard_kind}')
        if self.guard_kind == 'MILESTONE':
            if not self.cl_id or not self.expires_after:
                raise ValueError('MILESTONE requires cl_id and expires_after')
        if self.allow_empty and not self.allow_empty_reason:
            raise ValueError('allow_empty=True must give allow_empty_reason')


# 显式逐条注册表：key -> GuardMeta（禁通配默认，validate_guard_meta 校验与 INVARIANTS 一一对应）
GUARD_META: dict[str, GuardMeta] = {
    '5M-BAR-FRESH': GuardMeta("INVARIANT"),
    '5M-BAR-GRID': GuardMeta("INVARIANT"),
    '5M-BUCKET-MINUTE-SET': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-CLOSED-BAR-LAG': GuardMeta("INVARIANT", expected_skip_reasons=("非采集时段",)),  # 非采集时段合法跳过，observed 打 [SKIP-WINDOW] 前缀
    '5M-COMPLETE-GATE': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-DATA-CADENCE': GuardMeta("INVARIANT"),
    '5M-DT-BEIJING-CALIBER': GuardMeta("INVARIANT"),
    '5M-EXEC-GATE': GuardMeta("INVARIANT"),
    '5M-EXIT-CALIBER': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-EXIT-FILL-CLOSED': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-EXIT-POLL-CADENCE': GuardMeta("INVARIANT"),
    '5M-EXIT-REAL-CONTRACT-PRICE': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-EXIT-WIRED': GuardMeta("INVARIANT"),
    '5M-FRESHNESS-ISOLATED': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-GATE-INDEX-LAYER': GuardMeta("INVARIANT"),
    '5M-HOT-CONTRACT-FRESH': GuardMeta("INVARIANT", expected_skip_reasons=("非采集时段",)),  # 非采集时段合法跳过，observed 打 [SKIP-WINDOW] 前缀
    '5M-LIMIT-ORDER': GuardMeta("INVARIANT"),
    '5M-MINUTE-VALUE-SETTLED': GuardMeta("INVARIANT"),
    '5M-ORPHAN-PLAN-FREE': GuardMeta("INVARIANT"),
    '5M-PUSH-WIRED': GuardMeta("INVARIANT"),
    '5M-RISK-R': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-S2-CALIBER': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-S2-EXEC-PARITY': GuardMeta("INVARIANT"),
    '5M-S2-SCAN-WIRED': GuardMeta("INVARIANT"),
    '5M-S2-TIME-EXIT': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-S2-VARIETY-EXPOSURE': GuardMeta("WIRING", dual_run_pytest=True),
    '5M-SCAN-TIMING-WIRED': GuardMeta("INVARIANT"),
    '5M-SCHEDULE-PARITY': GuardMeta("INVARIANT"),
    '5M-SIM-SCAN-WIRED': GuardMeta("INVARIANT"),
    '5M-SINGLE-POS': GuardMeta("INVARIANT"),
    'BA-NONPOSITIVE-GUARDED': GuardMeta("INVARIANT"),
    'BA-PRICE-IDENTITY': GuardMeta("INVARIANT"),
    'BA-REAL-PRICE-DERIVED': GuardMeta("WIRING", dual_run_pytest=True),
    'BACKFILL-GAP-CALENDAR-WIRED': GuardMeta("INVARIANT"),
    'BAR-GRID-VALID': GuardMeta("INVARIANT"),
    'BS-ISOLATED-FROM-TRADING': GuardMeta("INVARIANT"),
    'BS-SCHEMA-WIRED': GuardMeta("INVARIANT"),
    'BT-B1-PENALTY-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-BA-PRICE-SPACE': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-EXEC-FORK-DECLARED': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-FILL-MODE-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-FUSION-LAZY-IMPORT': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-GAP-FILTER-WIRED': GuardMeta("INVARIANT"),
    'BT-LIVE-LIKE-PINNED': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-POOL-IN-WHITELIST': GuardMeta("INVARIANT"),
    'BT-V5X-ENDPOINT-LIVE': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-V5X-FILL-MODE-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'BT-WALKFORWARD-SAME-SOURCE': GuardMeta("INVARIANT"),
    'CAL-FUTURES-RULE-FRESH': GuardMeta("INVARIANT"),
    'CAL-RULE-COVERAGE': GuardMeta("INVARIANT"),
    'CALENDAR-COVERAGE-HORIZON': GuardMeta("INVARIANT"),
    'CALENDAR-FORWARD-COVERAGE': GuardMeta("INVARIANT"),
    'CFG-STRATEGY-OVERRIDE-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'CI-SAME-SOURCE-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'DATA-AMOUNT-CALIBER-CONSISTENT': GuardMeta("INVARIANT"),
    'DATA-ANOMALY-TICKETS-CLEAN': GuardMeta("INVARIANT"),
    'DATA-BA-ORPHAN-GUARD-WIRED': GuardMeta("INVARIANT"),
    'DATA-CALENDAR-FRESH': GuardMeta("INVARIANT"),
    'DATA-CALIBER-CROSS-YEAR-OI': GuardMeta("INVARIANT"),
    'DATA-CALIBER-LOADER-WIRED': GuardMeta("INVARIANT"),
    'DATA-CALIBER-SINGLE-SIDE-2020': GuardMeta("INVARIANT"),
    'DATA-CHUNK-BASELINE-PINNED': GuardMeta("INVARIANT"),
    'DATA-COLLECT-RANGE-METADATA': GuardMeta("OBSERVABILITY"),
    'DATA-CONTRACT-DAILY-CLEAN': GuardMeta("INVARIANT"),
    'DATA-CONTRACT-INTRADAY-FRESH': GuardMeta("INVARIANT", expected_skip_reasons=("非采集时段",)),  # 非采集时段合法跳过，observed 打 [SKIP-WINDOW] 前缀
    'DATA-CROSS-TF-CHUNK-PRUNE': GuardMeta("WIRING", dual_run_pytest=True),
    'DATA-CROSS-TF-SESSION-GRID': GuardMeta("INVARIANT"),
    'DATA-DAILY-DERIVED-FRESH': GuardMeta("INVARIANT"),
    'DATA-EQUITY-FRESH': GuardMeta("INVARIANT"),
    'DATA-L0-FIRST-BAR-CUMULATIVE': GuardMeta("INVARIANT"),
    'DATA-FACTOR-STATS-HEALTHY': GuardMeta("INVARIANT"),
    'DATA-GAP-BACKFILL-TS-WINDOW': GuardMeta("INVARIANT"),
    'DATA-INDEX-8888-LAG': GuardMeta("INVARIANT"),
    'DATA-INDEX-8888-SEAM': GuardMeta("INVARIANT"),
    'DATA-L0-EOD-RECONCILE': GuardMeta("INVARIANT"),
    'DATA-L0-INDEX-COVERAGE': GuardMeta("INVARIANT"),
    'DATA-L0-INDEX-HIST-COVERAGE': GuardMeta("INVARIANT"),
    'DATA-L0-LAYERS-FRESH': GuardMeta("INVARIANT"),
    'DATA-L0-REALTIME-FRESH': GuardMeta("INVARIANT"),
    'DATA-L0-SRC-AUDIT': GuardMeta("INVARIANT"),
    'DATA-L0-UPSERT-SCHEMA-PINNED': GuardMeta("INVARIANT"),
    'DATA-L1-NO-FUTURE-BUCKET': GuardMeta("INVARIANT"),
    'DATA-L2-FRESH': GuardMeta("INVARIANT"),
    'DATA-MAIN-CONTRACT-FOLLOW': GuardMeta("INVARIANT"),
    'DATA-MAIN-CONTRACT-INFER-FRESH': GuardMeta("INVARIANT"),
    'DATA-NO-VOLUME-SENTINEL': GuardMeta("INVARIANT"),
    'DATA-OHLC-SELF-CONSISTENT': GuardMeta("INVARIANT"),
    'DATA-SMOOTH-EXT-FRESH': GuardMeta("INVARIANT"),
    'DATA-WR-BROWSER-READY': GuardMeta("INVARIANT"),
    'EVID-BRAKE-DECLARATION-HONESTY': GuardMeta("INVARIANT"),
    'EVID-WAIVER-DECISION-GATE': GuardMeta("INVARIANT"),
    'EXEC-BRIDGE-FILL-UNITS': GuardMeta("INVARIANT"),
    'EXEC-BRIDGE-SCOPE': GuardMeta("WIRING", dual_run_pytest=True),
    'EXEC-COST-AUDIT-WIRED': GuardMeta("INVARIANT"),
    'EXEC-FILL-ATOMIC': GuardMeta("WIRING", dual_run_pytest=True),
    'EXEC-FILL-IDEMPOTENT': GuardMeta("WIRING", dual_run_pytest=True),
    'EXEC-FILL-NO-ORPHAN': GuardMeta("INVARIANT"),
    'EXEC-FILL-WRITEBACK-WIRED': GuardMeta("INVARIANT"),
    'EXEC-STARTUP-RECOVERY-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'EXIT-ENGINE-NONZERO-EVAL': GuardMeta("INVARIANT"),
    'FACTOR-Z-TS-DISTINCT': GuardMeta("INVARIANT"),
    'FEE-WHITELIST-UNIQUE': GuardMeta("INVARIANT"),
    'FLOW-EXEC-GATE': GuardMeta("INVARIANT"),
    'FLOW-MARGIN-CALIBER': GuardMeta("INVARIANT"),
    'FLOW-OVERLAY-WIRED': GuardMeta("INVARIANT"),
    'FLOW-PLF-BASELINE': GuardMeta("INVARIANT"),
    'L0-NO-OFFHOURS-BAR': GuardMeta("INVARIANT"),
    'L0-UNIVERSE-NOT-STALE': GuardMeta("INVARIANT"),
    'L1-SESSION-GRID': GuardMeta("INVARIANT"),
    'L2-POSITIVITY-SHORTCIRCUIT': GuardMeta("INVARIANT"),
    'L2-ROLL-GAP-AWARE': GuardMeta("INVARIANT"),
    'L2-ROLL-GAP-DATA': GuardMeta("INVARIANT"),
    'LOGURU-FMT-BRACES': GuardMeta("WIRING", dual_run_pytest=True),
    'MIG-PROC-BASELINE': GuardMeta("INVARIANT"),
    'MINUTE-COLLECT-WINDOW-GATED': GuardMeta("WIRING", dual_run_pytest=True),
    'MINUTE-CONTINUOUS-CONTINUITY': GuardMeta("INVARIANT"),
    'MKT-TEMP-SIGNAL-WIRED': GuardMeta("INVARIANT"),
    'ML-GATE-DRIFT-DAILY-SOURCE': GuardMeta("WIRING", dual_run_pytest=True),
    'ML-WEIGHT-DB-NO-OVERRIDE-ZERO': GuardMeta("INVARIANT"),
    'ML-XGB-GATE-MONITOR-PARAMS': GuardMeta("OBSERVABILITY"),
    'ML-XGB-SHADOW-LOGGED': GuardMeta("INVARIANT"),
    'ML-ZERO-WEIGHT-INERT': GuardMeta("WIRING", dual_run_pytest=True),
    'NOTIFY-CATEGORY-ROUTED': GuardMeta("INVARIANT"),
    'OPS-ALERT-DEPLOY-WINDOW': GuardMeta("INVARIANT"),
    'OPS-ALERT-DIGEST-DEDUP': GuardMeta("INVARIANT"),
    'OPS-ALERT-JOBFAIL-WINDOW': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-AUTH-FAIL-CLOSED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-BACKUP-CAPACITY-SAFE': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-BT-RUN-COMPLETE': GuardMeta("INVARIANT"),
    'OPS-COLLECT-CONCURRENCY-BOUNDED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-COMPRESS-EFFECTIVE': GuardMeta("INVARIANT"),
    'OPS-COMPRESS-LOG-PATH': GuardMeta("INVARIANT"),
    'OPS-CONFIG-SNAPSHOT-FRESH': GuardMeta("INVARIANT"),
    'OPS-DAILY-REFRESH-WIRED': GuardMeta("INVARIANT"),
    'OPS-DATA-DISK-SAFE': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-DATA-LAG-TRADE-DAY': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-DB-OOM-KILL-WATCH': GuardMeta("INVARIANT"),
    'OPS-DCE-SINA-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-DEPLOY-MARK-HEAD': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-DR-RESTORE-DRILL': GuardMeta("INVARIANT", expected_skip_reasons=("尚无演练记录",)),  # CL-20261226-204 已完成根因修复与收编，保留显式跳过理由登记
    'OPS-DR-RESTORE-DRILL-PRESENT': GuardMeta("INVARIANT"),
    'OPS-EXIT-SCAN-FAIL': GuardMeta("INVARIANT"),
    'OPS-FACTOR-FRESHNESS-COVERAGE': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-FACTOR-MPR-COVERAGE': GuardMeta("INVARIANT"),
    'OPS-FACTOR-RETIRED-CONSIST': GuardMeta("INVARIANT"),
    'OPS-FRESH-READY-HOUR': GuardMeta("INVARIANT"),
    'OPS-FRESH-TRADE-DAY': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-FUSION-PROFILE-PINNED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-GAP-BACKFILL-LOCK-GUARD': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-GIT-SYNC-ENV-GUARD': GuardMeta("INVARIANT"),
    'OPS-GUARD-MODULAR-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-GUARD-RUN-COMPLETE': GuardMeta("INVARIANT"),
    'OPS-GUARD-SELF-LIVENESS': GuardMeta("INVARIANT"),
    'OPS-GUARD-SPLIT-AST-COMPLETE': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-GUARD-UTC-SEMI-OPEN': GuardMeta("INVARIANT"),
    'OPS-HEALTH-READY-RATIO': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-INFER-AFTER-MAP-REFRESH': GuardMeta("INVARIANT"),
    'OPS-JOB-FAILURE-LOUD': GuardMeta("INVARIANT"),
    'OPS-JOBHB-CRON-AWARE': GuardMeta("INVARIANT"),
    'OPS-JOBHB-STATUS-SOURCE': GuardMeta("INVARIANT"),
    'OPS-KPI-ARCHIVE-CALIBER': GuardMeta("INVARIANT"),
    'OPS-KPI-BREACH-ACTION': GuardMeta("INVARIANT"),
    'OPS-KPI-GUARDRAIL-PINNED': GuardMeta("INVARIANT"),
    'OPS-KPI-SNAPSHOT-FRESH': GuardMeta("INVARIANT"),
    'OPS-KPI-SNAPSHOT-TIMEOUT': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-KPI-SNAPSHOT-WIRED': GuardMeta("INVARIANT"),
    'OPS-L0-CROSS-SRC-QUIET': GuardMeta("INVARIANT"),
    'OPS-L0-REPLAY-BOUNDED': GuardMeta("INVARIANT"),
    'OPS-LOGGER-BOUND-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-LSTM-SNAPSHOT-WRITE': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-MEM-CALIBER': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-MPR-DCE-CONTRACT-CONTINUITY': GuardMeta("INVARIANT"),
    'OPS-MPR-DCE-COVERAGE': GuardMeta("INVARIANT"),
    'OPS-MPR-EXCHANGE-COVERAGE': GuardMeta("INVARIANT"),
    'OPS-MPR-EXIT-EXEMPTION-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-OOM-KILL-WATCH': GuardMeta("INVARIANT"),
    'OPS-OVERLAY-COLD-RECLAIM': GuardMeta("INVARIANT"),
    'OPS-PGDATA-BIND-MOUNT': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-PLF-MI-AUTO-WIRED': GuardMeta("INVARIANT"),
    'OPS-PUSH-DELIVERY-HEALTHY': GuardMeta("INVARIANT"),
    'OPS-PG-MEM-CALIBER': GuardMeta("INVARIANT"),  # CL-20261228-01
    'OPS-TSDB-AGG-BOUND': GuardMeta("INVARIANT"),  # CL-20261228-06
    'MKT-TEMP-3SECTION': GuardMeta("INVARIANT"),  # CL-20261228-07
    'OPS-PUSH-GUARD-R3': GuardMeta("INVARIANT"),
    'OPS-PUSH-PNL-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-PUSH-QUOTA': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-QHYC-PIPELINE-OFF': GuardMeta("INVARIANT"),
    'OPS-REAPED-ABORT-ONLY': GuardMeta("INVARIANT"),
    'OPS-REAPER-PERIODIC-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-REPO-HYGIENE-AUDIT': GuardMeta("INVARIANT"),
    'OPS-ROLL-YIELD-ZERO-LOUD': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-S2-SESSION-BOUNDARY-SKIP': GuardMeta("INVARIANT"),
    'OPS-SCHEDULE-PARITY': GuardMeta("INVARIANT"),
    'OPS-SCHEDULE-SOURCE-ALIGNED': GuardMeta("INVARIANT"),
    'OPS-SHADOW-L2-BOUNDARY': GuardMeta("INVARIANT"),
    'OPS-SIGNAL-WRITER-UNIQUE': GuardMeta("INVARIANT"),
    'OPS-SWITCH-JOB-CONSIST': GuardMeta("INVARIANT"),
    'OPS-SYNTH-L1-STALE-WINDOW': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-TASK-DICT-ALIGNED': GuardMeta("INVARIANT"),
    'OPS-TASK-RUN-DURATION-SANITY': GuardMeta("INVARIANT"),
    'OPS-TASK-STATUS-SOURCE': GuardMeta("INVARIANT"),
    'OPS-TSDB-COMPRESSION-HEALTHY': GuardMeta("INVARIANT"),
    'OPS-V5X-BRAKE-CLOSE-SAFE': GuardMeta("WIRING", dual_run_pytest=True),
    'OPS-V5X-BRAKE-WIRED': GuardMeta("INVARIANT"),
    'OPS-V5X-BRIEF-WIRED': GuardMeta("INVARIANT"),
    'OPS-V5X-HOURLYBRIEF-WIRED': GuardMeta("INVARIANT"),
    'OPS-V5X-TWO-BATCH': GuardMeta("INVARIANT"),
    'OPS-VWAP-CALIBER-WIRED': GuardMeta("INVARIANT"),
    'OPS-WAREHOUSE-RECEIPT-COVERAGE': GuardMeta("INVARIANT"),
    'OPS-WEEKLY-DOW': GuardMeta("INVARIANT"),
    'PLF-DATA-CLEAN': GuardMeta("INVARIANT"),
    'PLF-MECH-01-CAPABILITY': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MECH-02-QUOTA': GuardMeta("INVARIANT"),
    'PLF-MECH-03-ERROR-CODES': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MECH-04-RECEIPT': GuardMeta("INVARIANT"),
    'PLF-MECH-05-CLEANUP': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MECH-06-DEFAULT-IMMUTABLE': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MECH-07-ACTUAL-BARS': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MECH-08-UNIQUE-RESOLVE': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MECH-09-NO-WORKAROUND': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MECH-10-EQUITY-CURVE': GuardMeta("WIRING", dual_run_pytest=True),
    'PLF-MI-SHADOW-FRESH': GuardMeta("INVARIANT"),
    'PLF-MI-SHADOW-WIRED': GuardMeta("INVARIANT"),
    'POSITION-SYNC-SINGLE-ENTRY': GuardMeta("WIRING", dual_run_pytest=True),
    'POSITION-SYNC-SWITCH-DECLARED': GuardMeta("INVARIANT"),
    'PUSH-LOG-RETIRED': GuardMeta("INVARIANT"),
    'PUSH-LOG-REVIVAL-GUARD': GuardMeta("INVARIANT"),
    'PUSH-SPOOL-REPLAY-HEALTHY': GuardMeta("INVARIANT"),
    'PUSH-SPOOL-WRITABLE': GuardMeta("WIRING", dual_run_pytest=True),
    'RES-AB-GATES-ENFORCED': GuardMeta("WIRING", dual_run_pytest=True),
    'RES-CALIBER-NO-LOOKAHEAD': GuardMeta("WIRING", dual_run_pytest=True),
    'RES-DUPLICATE-CALIBER-CONTROLLED': GuardMeta("WIRING", dual_run_pytest=True),
    'ROLL-FINER-ANCHOR-WIRED': GuardMeta("INVARIANT"),
    'ROLL-FREQ-PARITY': GuardMeta("INVARIANT"),
    'ROLL-MIN5-NO-FAKE-JUMP': GuardMeta("INVARIANT"),
    'ROLL-SEG-PENDING': GuardMeta("INVARIANT"),
    'S2-BOUNDARY-BAR-WINDOW': GuardMeta("WIRING", dual_run_pytest=True),
    'S2-DUAL-ATTRIBUTION-WIRED': GuardMeta("INVARIANT"),
    'S2-DUAL-TRACK-RECON-WIRED': GuardMeta("INVARIANT"),
    'S2-MANUAL-BACKTEST-REPRO': GuardMeta("WIRING", dual_run_pytest=True),
    'S2-MANUAL-FIXED-DOMAIN': GuardMeta("INVARIANT"),
    'S2-MANUAL-ISOLATED': GuardMeta("WIRING", dual_run_pytest=True),
    'S2-MANUAL-PUSH-WIRED': GuardMeta("INVARIANT"),
    'S2-MANUAL-SHADOW-VERIFIED': GuardMeta("INVARIANT"),
    'S2-MANUAL-REPORTED-STOP-FEE': GuardMeta("INVARIANT"),
    'S2-MANUAL-REPLY-REACHABLE': GuardMeta("INVARIANT"),
    'S2-MANUAL-REPLY-SAFE': GuardMeta("INVARIANT"),
    'S2-MANUAL-TUNNEL-SINGLE': GuardMeta("INVARIANT"),
    'S2-MANUAL-VALIDITY-CALIBER': GuardMeta("INVARIANT"),
    'S2-PLACED-NO-DEADLOCK': GuardMeta("INVARIANT"),
    'S2-REPORT-PRICE-GUARD': GuardMeta("WIRING", dual_run_pytest=True),
    'SPOT-BASIS-AKSHARE-UNKNOWN-VARIETY': GuardMeta("WIRING", dual_run_pytest=True),
    'STRATEGY-PRIMARY-PUSH-S2': GuardMeta("INVARIANT"),
    'STRATEGY-SINGLE-PUSH-SOURCE': GuardMeta("INVARIANT"),
    'SYNTH-WATERMARK-SAFE': GuardMeta("INVARIANT"),
    'SYNTH-WATERMARK-WIRED': GuardMeta("INVARIANT"),
    'V5X-CLOSE-SCAN-WIRED': GuardMeta("INVARIANT"),
    'V5X-DATA-SAFETY': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-ENGINE-PARITY': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-LIVE-WIRED': GuardMeta("INVARIANT"),
    'V5X-P6-SESSIONS': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-PNL-SCOPE-LABEL': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-POSITION-RECONCILE': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-PUSH-FAILURE-LOUD': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-PUSH-FALLBACK-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-PUSH-SINGLE-CHANNEL': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-PUSH-TRADE-ONLY': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-REPLAY-SEEDED': GuardMeta("INVARIANT"),
    'V5X-SCAN-OFF': GuardMeta("INVARIANT"),
    'V5X-SIGNAL-COMPLETENESS': GuardMeta("INVARIANT"),
    'V5X-SIGNAL-PAIRING': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-SNAPSHOT-LIVE-PRICE': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-SNAPSHOT-WIRED': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-STOP-KIND': GuardMeta("INVARIANT"),
    'V5X-STOP-KIND-LABEL': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-STOP-MODE-DEFAULT-ATR': GuardMeta("WIRING", dual_run_pytest=True),
    'V5X-T1-GATE-NO-LEAK': GuardMeta("WIRING", dual_run_pytest=True),
    'VAR-CONFIG-IN-WHITELIST': GuardMeta("OBSERVABILITY"),
    'VAR-INDEX-IN-SCOPE': GuardMeta("INVARIANT"),
    'VAR-L1-IN-WHITELIST': GuardMeta("INVARIANT"),
    'VAR-L2-NO-INDEX': GuardMeta("INVARIANT"),
    'VAR-SCOPE-VIEW-OK': GuardMeta("INVARIANT"),
    'VAR-SCOPE-WIRED': GuardMeta("INVARIANT"),
    'VAR-SIGNAL-IN-WHITELIST': GuardMeta("INVARIANT", allow_empty=True, allow_empty_reason="窗口无信号属正常市况（品种越界逻辑在窗口非空时仍 block），observed 显式标 NO_SIGNALS_IN_WINDOW"),  # 显式 allow_empty 白名单登记替代隐性真空 PASS
    'VAR-WHITELIST-IN-CONFIG': GuardMeta("INVARIANT"),
    'VAR-WHITELIST-NONEMPTY': GuardMeta("INVARIANT"),
}


def validate_guard_meta(invariants) -> None:
    """强制校验元数据注册表与 INVARIANTS 键集合严格一一对应（多/少/错键即抛错）。"""
    want = {item[0] for item in invariants}
    have = set(GUARD_META)
    missing = sorted(want - have)
    extra = sorted(have - want)
    if missing or extra or len(want) != len(invariants):
        raise RuntimeError(f'guard_meta 注册表失配 missing={missing} extra={extra}')


def match_expected_skip(meta: GuardMeta, ok: bool, observed: str) -> bool:
    """ok=True 且命中显式登记的 expected_skip_reasons 子串时判为预期时段跳过。"""
    if not ok or not meta.expected_skip_reasons:
        return False
    obs = observed or ''
    return any(reason and reason in obs for reason in meta.expected_skip_reasons)


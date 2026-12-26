# -*- coding: utf-8 -*-
"""P2 · 5M-* 守卫：注册与默认兼容行为单测（离线）。"""
from __future__ import annotations
from scripts.ops.guards.aggregate import guard_source

import ast
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "scripts" / "ops"))
import guard_invariants as gi  # noqa: E402


class FakeCtx:
    def __init__(self, rows=None, scalar=0):
        self._rows = rows or []
        self._scalar = scalar

    def rows(self, sql, **params):
        return self._rows

    def scalar(self, sql, **params):
        return self._scalar


EXPECTED_KEYS = {
    "5M-BAR-FRESH", "5M-BAR-GRID", "5M-COMPLETE-GATE", "5M-EXIT-CALIBER",
    "5M-LIMIT-ORDER", "5M-EXEC-GATE", "5M-SCHEDULE-PARITY",
    "5M-SINGLE-POS", "5M-RISK-R", "5M-SIM-SCAN-WIRED",
    # CL-20261124-06：离场执行两环守卫
    "5M-EXIT-WIRED",
    # CL-20261128-01：S2 口径（EB夜盘动能+1.5R）真接线
    "5M-S2-CALIBER",
    # CL-20261128-02：S2 独立扫描入口真接线
    "5M-S2-SCAN-WIRED",
    # CL-20261129-09：离场作业 5 分钟轮询（原 :05/:35 恒早于采集，延迟≈30min）
    "5M-EXIT-POLL-CADENCE",
    # CL-20261129-16：四段推送真接线 + 数据/决策同频
    "5M-PUSH-WIRED",
    "5M-DATA-CADENCE",
    # CL-20261129-17：旧白盘池孤儿持仓清理 + 信号时效门（防「建了没人管」）
    "5M-ORPHAN-PLAN-FREE",
    # CL-20261130-02：UTC dt 归一北京时间 + 夜盘扫描硬门
    "5M-DT-BEIJING-CALIBER",
    # CL-20261205-04/05：S2 执行口径与 EVX 计划
    "5M-S2-EXEC-PARITY",
    # CL-20261205-08：新鲜度异常逐品种隔离
    "5M-FRESHNESS-ISOLATED",
    # CL-20261206-03：同品种敞口、TIME、成交关计划、桶集合、真实合约价
    "5M-S2-VARIETY-EXPOSURE", "5M-S2-TIME-EXIT", "5M-EXIT-FILL-CLOSED",
    "5M-BUCKET-MINUTE-SET", "5M-EXIT-REAL-CONTRACT-PRICE",
    # CL-20261215-10：热/冷分层（闭合桶 90s 追平、热合约 5m 新鲜、热路径接线）
    "5M-CLOSED-BAR-LAG", "5M-HOT-CONTRACT-FRESH", "5M-SCAN-TIMING-WIRED",
    # CL-20261226-20：同步后续已正式注册的 2 个 5M-* block 守卫（非降级，集合仍精确相等）
    "5M-MINUTE-VALUE-SETTLED", "5M-GATE-INDEX-LAYER",
}


def test_nine_guards_registered_as_block():
    src = guard_source()
    tree = ast.parse(src)
    registered: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "INVARIANTS":
            for elt in node.value.elts:
                k, _title, sev, fn = elt.elts
                if str(k.value).startswith("5M-"):
                    registered[k.value] = (sev.value, getattr(fn, "id", ""))
    assert set(registered) == EXPECTED_KEYS
    assert all(v[0] == "block" for v in registered.values())


def test_source_wiring_guards_pass():
    c = FakeCtx()
    for fn in (gi._c_5m_complete_gate, gi._c_5m_exit_caliber,
               gi._c_5m_risk_r, gi._c_5m_limit_order, gi._c_5m_s2_caliber,
               gi._c_5m_freshness_isolated):
        ok, label, obs, detail = fn(c)
        assert ok, f"{label}: {obs} {detail}"


def test_s2_scan_wired_guard_passes_with_db_rows():
    """CL-20261128-02：S2 独立作业守卫需 DB 侧开关/task 行存在才全绿。"""
    class CtxWithS2Rows(FakeCtx):
        def rows(self, sql, **params):
            if "five_min_s2_sim_enabled" in sql:
                return [(False,)]  # 开关默认 off
            if "five_min_s2_scan" in sql:
                # CL-20261129-03 守卫已扩到三列（gap / meta.symbols 长度 / exit_mode），
                # 旧的 [(True,)] 会在解包处抛错被 except 吞成全部 N（测试自 3234515 起假红）。
                return [(3, 38, "evx")]
            return []

    ok, label, obs, detail = gi._c_5m_s2_scan_wired(CtxWithS2Rows())
    assert ok, f"{label}: {obs} {detail}"
    assert "switch_registered=Y" in obs
    assert "white_job_intact=Y" in obs
    assert "ast_s2_cfg=Y" in obs


def test_s2_scan_wired_guard_catches_polluted_white_job():
    """白盘作业被改成 S2_SYMBOLS 时必须拦截（防污染白盘链路）。"""
    from app.jobs.source_tree import find_function_file
    sched_path = find_function_file(_REPO, "_five_min_scan_job")
    assert sched_path is not None
    # 容器内 /app/app 是只读 bind mount（宿主 /Docker/qhyc/app），源码变异测试
    # 无法写回。这是环境限制而不是守卫失效：在可写工作树里仍然真跑变异。
    # 不静默 pass —— 显式 skip 并说明原因，否则"变异没跑"会被误读成"守卫生效"。
    try:
        orig = sched_path.read_text(encoding="utf-8")
        sched_path.write_text(orig, encoding="utf-8")
    except OSError:
        pytest.skip("app/ 只读挂载（容器内），跳过源码变异测试；改用可写工作树跑")
    try:
        polluted = orig.replace('scan_once(s, DEFAULT_SYMBOLS, pool_id="5m-sim")',
                                'scan_once(s, S2_SYMBOLS, cfg=S2_PRESET, pool_id="5m-sim")')
        assert polluted != orig, "fixture: 未命中白盘 scan_once 调用"
        sched_path.write_text(polluted, encoding="utf-8")
        ok, _label, obs, detail = gi._c_5m_s2_scan_wired(FakeCtx())
        assert not ok and "white_job_intact=N" in obs, f"{obs} {detail}"
    finally:
        sched_path.write_text(orig, encoding="utf-8")


def test_bar_fresh_guard_catches_one_stale_symbol():
    now_utc = datetime.now(timezone.utc)
    ok, _label, _obs, detail = gi._c_5m_bar_fresh(FakeCtx(rows=[], scalar=now_utc))
    assert ok and "追平" in _obs
    # CL-20261214-13：守卫 rows 由 4 列(sym,mts,bk,exp)改为 3 列(sym,mts,bk)，
    # exp 由实现用 min(floor5(mts), ref) 在 Python 侧计算；fixture 必须给 datetime
    # 类型的 mts（DB 返回带时区 timestamp），否则新实现判 hard_bad（不再是真落后断言）。
    # CL-20261215-01：修正旧 fixture（第2列 None+写死第4列 exp）导致的假通过。
    tz8 = timezone(timedelta(hours=8))
    now_utc = datetime.now(timezone.utc)
    mts = datetime(2026, 11, 21, 14, 35, tzinfo=tz8)
    # CL-20261215-07 后守卫需读合成水位（c.scalar 第 1 次）与 max(bucket)（第 2 次）：
    # 旧 fixture 用 int 0 会在 _aware(water) 崩。水位取当前时刻，bar 落后 40 分钟
    # （> 30 分钟容差）才是真落后。
    stale = [("CU888", mts, mts - timedelta(minutes=40))]
    ok, _label, obs, detail = gi._c_5m_bar_fresh(FakeCtx(rows=stale, scalar=now_utc))
    assert not ok and "CU888" in detail and "异常 1 个" in obs


def test_bar_fresh_guard_tolerates_in_progress_bucket():
    """正常中间态（bar 略落后分钟层但 ≤30 分钟容差）不得误报 block。"""
    tz8 = timezone(timedelta(hours=8))
    now_utc = datetime.now(timezone.utc)
    mts = datetime(2026, 11, 21, 14, 35, tzinfo=tz8)
    # exp=floor5(mts)=14:35；bar=14:30 落后 1 格（≤30min 容差）→ 计入在途、放行
    in_progress = [("CU888", mts, mts - timedelta(minutes=5))]
    ok, _label, obs, _detail = gi._c_5m_bar_fresh(
        FakeCtx(rows=in_progress, scalar=now_utc))
    assert ok and "在途1" in obs


def test_bar_grid_guard_counts_illegal_labels():
    assert gi._c_5m_bar_grid(FakeCtx(scalar=0))[0] is True
    ok, _label, _obs, detail = gi._c_5m_bar_grid(FakeCtx(scalar=7))
    assert not ok and "7 根" in detail


def test_switched_off_guards_are_default_compatible():
    # CL-20261123-02：schedule_parity 改为「三处任一有痕迹即要求三处齐全」。
    # 生产实测 db_job=Y/job_spec=Y/scheduler_fn=Y 且功能开关 off，两项均 PASS。
    # fixture 必须给一行 DB 作业记录（enabled=0），空 rows 会让守卫如实报
    # 「三处不齐」——那是夹具失真，不是守卫误报。
    c = FakeCtx(rows=[(0, "*/5 * * * *")])
    for fn in (gi._c_5m_exec_gate, gi._c_5m_schedule_parity, gi._c_5m_single_pos):
        assert fn(c)[0] is True


def test_switch_on_requires_live_broker_and_single_position(monkeypatch):
    on = FakeCtx(rows=[("5m-core", 2)])
    assert gi._c_5m_single_pos(on)[0] is False
    monkeypatch.setenv("EXECUTION_ENABLED", "1")
    monkeypatch.setenv("EXECUTION_BROKER", "sim")
    ok, _label, _obs, detail = gi._c_5m_exec_gate(on)
    assert not ok and "broker=sim" in detail
    monkeypatch.setenv("EXECUTION_BROKER", "ctp")
    assert gi._c_5m_exec_gate(on)[0] is True


def test_exit_poll_cadence_guard_pins_code_and_db():
    """CL-20261129-09：离场轮询频率必须代码/字典双一致，且开关名对齐。"""
    class Good(FakeCtx):
        def rows(self, sql, **params):
            return [("*/5 * * * *", "five_min_exit_sim_enabled")]

    ok, label, obs, detail = gi._c_5m_exit_poll_cadence(Good())
    assert ok, f"{label}: {obs} {detail}"
    assert "cron_every5=Y" in obs and "db_schedule=Y" in obs and "db_switch_key=Y" in obs

    class Drifted(FakeCtx):
        def rows(self, sql, **params):
            return [("5,35 * * * *", "five_min_exit_scan_enabled")]

    ok2, _l, obs2, _d = gi._c_5m_exit_poll_cadence(Drifted())
    assert not ok2 and "db_schedule=N" in obs2 and "db_switch_key=N" in obs2

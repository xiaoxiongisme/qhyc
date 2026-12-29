"""ops_monitor 遗留代码 characterization 测试（Feathers《与遗留代码有效工作》法）。

目的：在给 collect() 引入 seam（sh_fn/psql_fn/system_fn 可注入）后，纯函数式
刻画并锁定 2026-10-08 P3 迁云修复后的**正确**行为——

  scheduler / pipeline 已改为 systemd 单元、不再是 Docker 容器；旧版 collect()
  把它们当容器 `docker inspect`，会持续误报「容器未运行」。

这些测试不连 docker / systemctl / psql，只验证 collect() 的判定逻辑，因而可在
任意环境下运行，作为该修复的回归护栏：若有人把 scheduler/pipeline 重新塞回
CONTAINERS（坏版本），test_scheduler_pipeline_systemd_no_false_container_alarm
会立刻变红。
"""
from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timedelta, timezone

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "ops_monitor_under_test",
    os.path.join(_REPO, "scripts", "ops", "ops_monitor.py"),
)
ops_monitor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ops_monitor)


def _make_sh(table):
    """按命令特征分发伪造的子进程返回值（docker inspect / systemctl / curl）。"""
    def sh_fn(cmd, timeout=20):
        s = " ".join(cmd)
        if s.startswith("docker inspect"):
            for c in ("qhyc-timescaledb", "qhyc-api", "qhyc-scheduler", "qhyc-pipeline"):
                if c in s:
                    return table["docker:" + c]
        if s.startswith("systemctl is-active"):
            for u in ("qhyc-scheduler.service", "qhyc-pipeline.service"):
                if u in s:
                    return table["systemd:" + u]
        if "/health" in s:
            return table["curl"]
        return (0, "")
    return sh_fn


def _fake_psql(table):
    def psql_fn(sql, timeout=30):
        return table.get(sql, (False, ""))
    return psql_fn


def _healthy_system():
    return {"load5": 0.5, "cores": 4, "disk_pct": 50.0, "disk_free_gb": 100.0,
            "mem_pct": 40.0, "mem_total_gb": 8.0, "swap_pct": 0.0}


def _base_tables():
    sh_table = {
        "docker:qhyc-timescaledb": (0, "true"),
        "docker:qhyc-api": (0, "true"),
        "docker:qhyc-scheduler": (1, ""),       # 非容器：docker inspect 失败
        "docker:qhyc-pipeline": (1, ""),
        "systemd:qhyc-scheduler.service": (0, "active"),
        "systemd:qhyc-pipeline.service": (0, "active"),
        "curl": (0, "200"),
    }
    # 新鲜度用「相对 now」的时间戳，避免硬编码日期随时间跨阈值被误判为过期（时间炸弹：
    # 原写死 2026-10-13 的推送时间，跨天后 push_silence 误报使本用例变红）。
    _now = datetime.now(timezone.utc)
    psql_table = {
        "SELECT 1": (True, ""),
        "SELECT max(trade_date)::text FROM daily_bar": (True, _now.date().isoformat()),
    }
    return sh_table, psql_table


def test_scheduler_pipeline_systemd_no_false_container_alarm():
    """迁云后 scheduler/pipeline 不是容器：绝不触发「容器未运行」误报。"""
    sh_table, psql_table = _base_tables()
    data = ops_monitor.collect(
        sh_fn=_make_sh(sh_table),
        psql_fn=_fake_psql(psql_table),
        system_fn=_healthy_system,
    )
    crit_keys = [k for lvl, k, _ in data["issues"] if lvl == "crit"]
    assert "container" not in crit_keys, f"误报容器未运行: {data['issues']}"
    assert data["metrics"]["containers_down"] == []
    assert data["metrics"]["units_down"] == []          # systemd 单元均 active
    assert data["metrics"]["db_ok"] is True
    assert data["metrics"]["api_code"] == "200"
    # 数据/推送新鲜度正常，不应有 lag / push 静默告警
    assert "data_lag" not in [k for _, k, _ in data["issues"]]
    assert "push_silence" not in [k for _, k, _ in data["issues"]]


def test_real_container_down_raises_container_alarm():
    """真实容器宕机仍必须触发「容器未运行」（修复不能丢失真实告警）。"""
    sh_table, psql_table = _base_tables()
    sh_table["docker:qhyc-timescaledb"] = (1, "")      # 真·容器宕机
    data = ops_monitor.collect(
        sh_fn=_make_sh(sh_table),
        psql_fn=_fake_psql(psql_table),
        system_fn=_healthy_system,
    )
    container_issues = [d for lvl, k, d in data["issues"] if k == "container"]
    assert container_issues, "真实容器宕机必须触发「容器未运行」"
    assert "qhyc-timescaledb" in container_issues[0]


def test_systemd_unit_down_raises_service_alarm():
    """systemd 单元宕机必须触发「systemd 服务未运行」（迁云后的关键覆盖）。"""
    sh_table, psql_table = _base_tables()
    sh_table["systemd:qhyc-scheduler.service"] = (1, "inactive")  # 真·systemd 宕机
    data = ops_monitor.collect(
        sh_fn=_make_sh(sh_table),
        psql_fn=_fake_psql(psql_table),
        system_fn=_healthy_system,
    )
    service_issues = [d for lvl, k, d in data["issues"] if k == "service"]
    assert service_issues, "systemd 单元宕机必须触发「systemd 服务未运行」"
    assert "qhyc-scheduler.service" in service_issues[0]


def test_db_unreachable_raises_db_alarm():
    """DB 不可查询必须触发 db 告警。"""
    sh_table, psql_table = _base_tables()
    psql_table["SELECT 1"] = (False, "connection refused")
    psql_table["SELECT max(trade_date)::text FROM daily_bar"] = (False, "")
    data = ops_monitor.collect(
        sh_fn=_make_sh(sh_table),
        psql_fn=_fake_psql(psql_table),
        system_fn=_healthy_system,
    )
    db_issues = [d for lvl, k, d in data["issues"] if k == "db"]
    assert db_issues, "DB 不可查询必须触发 db 告警"


def test_monitor_sql_never_references_dropped_push_log():
    """CL-20261109-18：`fusion_push_log` 已 DROP，监控 SQL 里不得再出现它。

    这不是「洁癖」：查一张不存在的表会让**整条**多列 SELECT 失败 → `cols` 为空
    → `silence_h=None` → push_silence 既不告警也不报错，判据悄悄消失。
    表还在时它是「永久误报」（CL-20261109-15），表没了就变成「永久沉默」——
    两种都没人看得见，所以锁死在 SQL 文本层面。

    断言的载体是**实际传给 psql 的语句**，不是源码注释（注释里提到旧表名是正常的）。
    """
    seen: list[str] = []

    def psql_fn(sql, timeout=30):
        seen.append(sql)
        return (False, "")

    ops_monitor.collect(
        sh_fn=_make_sh(_base_tables()[0]),
        psql_fn=psql_fn,
        system_fn=_healthy_system,
    )
    assert seen, "collect() 一句 SQL 都没查，用例失效"
    bad = [s for s in seen if "fusion_push_log" in s]
    assert not bad, f"监控仍在查已删除的表: {bad}"


# ---- CL-20261215-02：推送活性判据迁移到 ops.push_send_ledger 后的回归护栏 ----
_PUSH_SQL = (
    "SELECT "
    " (SELECT max(sent_at)::text FROM ops.push_send_ledger WHERE ok),"
    " (SELECT max(sent_at)::text FROM ops.push_send_ledger),"
    " (SELECT count(*) FROM ops.push_send_ledger"
    "   WHERE ok IS NOT TRUE"
    "   AND channel NOT IN ('client_blocked', 'suppressed')"
    "   AND sent_at > now() - interval '2 hours'),"
    " (SELECT enabled::text FROM cfg_feature_switch"
    "   WHERE switch_key='five_min_s2_push_enabled'),"
    " (SELECT count(*)::text FROM ops.push_send_ledger"
    "   WHERE sent_at > now() - interval '24 hours')")
_MARKET_SQL = ("SELECT max(ts)::text FROM minute_bar "
               "WHERE ts > now() - interval '10 days'")


def _iso_hours_ago(h):
    return (datetime.now(timezone.utc) - timedelta(hours=h)).isoformat()


def _push_table(last_ok_h, last_attempt_h, failed_2h, s2_on=True):
    """构造推送活性 mock 表；市场与扫描链路保持健康，隔离 push 判据。"""
    sh_table, psql_table = _base_tables()
    psql_table[_MARKET_SQL] = (True, _iso_hours_ago(0.1))     # 市场活跃
    psql_table[_PUSH_SQL] = (True, "|".join([
        _iso_hours_ago(last_ok_h) if last_ok_h is not None else "None",
        _iso_hours_ago(last_attempt_h) if last_attempt_h is not None else "None",
        str(failed_2h), "true" if s2_on else "false", "12"]))
    psql_table[("SELECT max(finished_at)::text FROM ops.scheduled_task_run"
                " WHERE task_id IN ('five_min_s2_scan','five_min_s2_brief',"
                "'five_min_s2_eod') AND status='success'"
                "   AND finished_at > now() - interval '2 days'")] = (
        True, _iso_hours_ago(0.2))
    return sh_table, psql_table


def _issues_of(sh_table, psql_table):
    data = ops_monitor.collect(sh_fn=_make_sh(sh_table),
                               psql_fn=_fake_psql(psql_table),
                               system_fn=_healthy_system)
    return [k for _, k, _ in data["issues"]]


def test_replay_backfill_no_longer_fools_push_silence():
    """CL-20261215-02：V5X 回放补录只写 v5x_signal_log，不再被当成推送需求。

    场景：近 84h 无成功推送，但真实推送流水近 1h 仍在正常发送 → 不报通道故障。
    这是 12-15「84 小时无成功推送（近 1.5 小时仍有信号产出）」误报的回归护栏。
    """
    sh, ps = _push_table(last_ok_h=1.0, last_attempt_h=1.0, failed_2h=0)
    assert "push_silence" not in _issues_of(sh, ps)


def test_real_push_failure_still_alerts():
    """真故障不能丢：近 24h 有推送尝试但 84h 无成功 → 仍报通道故障。"""
    sh, ps = _push_table(last_ok_h=84.0, last_attempt_h=0.5, failed_2h=0)
    assert "push_silence" in _issues_of(sh, ps)


def test_no_push_attempt_is_natural_silence_not_fault():
    """无推送尝试（周末/无事件）属自然静默，不报（防 11-08 60h 误报翻版）。"""
    sh, ps = _push_table(last_ok_h=84.0, last_attempt_h=84.0, failed_2h=0)
    assert "push_silence" not in _issues_of(sh, ps)


def test_recent_send_failure_raises_push_unsent():
    """近 2h 发送失败直接告警，且与长窗口衰减无关。"""
    sh, ps = _push_table(last_ok_h=1.0, last_attempt_h=0.2, failed_2h=3)
    assert "push_unsent" in _issues_of(sh, ps)

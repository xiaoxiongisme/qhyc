#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宿主内核 cgroup OOM kill 采集器（CL-20261216-01）。

背景：2026-12-07~14 内核 OOM killer 在 qhyc-timescaledb 的 4GiB cgroup 内杀
postgres 后端 13 次（PG 日志 "server process ... was terminated by signal 9"；
cgroup memory.events oom=110 / oom_kill=16；容器 RestartCount=0，postmaster 存活，
无容器重启痕迹）。旧守卫 OPS-OOM-KILL-WATCH 只看 ops.scheduled_task_run.exit_code=137
（作业进程被杀），对 DB 侧 cgroup OOM 完全失明。

本脚本**在宿主上运行**（ubuntu 用户，crontab 经 task_runner.py 每 10 分钟调起），
只依赖标准库 + `docker exec -i qhyc-timescaledb psql`（与 task_runner 同一 DB 通道）：
  1. `journalctl -k -o json --since <lookback>` 解析内核日志中的
     "Memory cgroup out of memory: Killed process <pid> (<name>)" 行；
  2. 幂等写入 ops.host_oom_event（UNIQUE(killed_at,pid,process) 去重）；
  3. 刷新 ops.host_oom_collect_state(id=1) 心跳，守卫 OPS-DB-OOM-KILL-WATCH 据此刻判定。

用法：
  python3 scripts/ops/host_oom_collect.py                 # 默认回看 180 分钟
  python3 scripts/ops/host_oom_collect.py --lookback-minutes 43200   # 首次回填 30 天
  python3 scripts/ops/host_oom_collect.py --dry-run       # 只打印不写库
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

PSQL = ["docker", "exec", "-i", "qhyc-timescaledb", "psql", "-U", "futures", "-d", "futures",
        "-v", "ON_ERROR_STOP=1", "-t", "-A"]

# 例：Memory cgroup out of memory: Killed process 951507 (postgres) total-vm:3546020kB,
#     anon-rss:1617332kB, file-rss:4436kB, shmem-rss:610848kB, UID:70 pgtables:6560kB
#     oom_score_adj:0
_OOM_RE = re.compile(
    r"Memory cgroup out of memory: Killed process (\d+) \(([^)]+)\)"
    r"(?:.*?anon-rss:(\d+)kB)?"
)


def parse_journal_lines(lines: list[str]) -> list[dict]:
    """把 `journalctl -k -o json` 输出行解析成 OOM 事件列表（按 killed_at,pid 去重）。"""
    events: dict[tuple[str, int, str], dict] = {}
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except Exception:  # noqa: BLE001 —— 非 JSON 行跳过
            continue
        msg = rec.get("MESSAGE")
        if isinstance(msg, list):
            try:
                msg = bytes(msg).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                continue
        if not isinstance(msg, str):
            continue
        m = _OOM_RE.search(msg)
        if not m:
            continue
        ts_raw = rec.get("__REALTIME_TIMESTAMP")
        if not ts_raw:
            continue
        try:
            ts = datetime.fromtimestamp(int(ts_raw) / 1e6, tz=timezone.utc)
        except Exception:  # noqa: BLE001
            continue
        pid = int(m.group(1))
        proc = m.group(2)
        killed_at = ts.isoformat()
        key = (killed_at, pid, proc)
        events[key] = {
            "killed_at": killed_at,
            "pid": pid,
            "process": proc,
            "anon_rss_kb": int(m.group(3)) if m.group(3) else None,
            "detail": msg[:600],
        }
    return sorted(events.values(), key=lambda e: e["killed_at"])


def _journal_json(since: datetime) -> list[str]:
    cmd = ["journalctl", "-k", "-o", "json", "--no-pager",
           "--since", since.strftime("%Y-%m-%d %H:%M:%S")]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"journalctl rc={p.returncode}: {(p.stderr or '')[:200]}")
    return p.stdout.splitlines()


def _sql_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def build_sql(events: list[dict], scanned_since: datetime) -> str:
    stmts = ["BEGIN;"]
    for e in events:
        stmts.append(
            "INSERT INTO ops.host_oom_event (killed_at, pid, process, detail) VALUES ("
            f"{_sql_quote(e['killed_at'])}::timestamptz, {e['pid']}, "
            f"{_sql_quote(e['process'])}, {_sql_quote(e['detail'])}) "
            "ON CONFLICT (killed_at, pid, process) DO NOTHING;"
        )
    detail = f"lookback_events={len(events)}"
    stmts.append(
        "INSERT INTO ops.host_oom_collect_state (id, last_run_at, scanned_since, events_seen, detail) "
        f"VALUES (1, now(), {_sql_quote(scanned_since.isoformat())}::timestamptz, "
        f"{len(events)}, {_sql_quote(detail)}) "
        "ON CONFLICT (id) DO UPDATE SET last_run_at = EXCLUDED.last_run_at, "
        "scanned_since = EXCLUDED.scanned_since, events_seen = EXCLUDED.events_seen, "
        "detail = EXCLUDED.detail;"
    )
    stmts.append("COMMIT;")
    return "\n".join(stmts)


def main() -> int:
    ap = argparse.ArgumentParser(description="采集宿主内核 cgroup OOM kill 事件")
    ap.add_argument("--lookback-minutes", type=int, default=180,
                    help="回看分钟数（默认 180，重叠扫描靠 UNIQUE 去重）")
    ap.add_argument("--dry-run", action="store_true", help="只解析打印，不写库")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    since = now - timedelta(minutes=max(1, args.lookback_minutes))
    try:
        lines = _journal_json(since.astimezone())
    except Exception as exc:  # noqa: BLE001
        print(f"[host_oom_collect] journalctl 失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    events = parse_journal_lines(lines)
    summary = {
        "lookback_minutes": args.lookback_minutes,
        "events": len(events),
        "postgres_events": sum(1 for e in events if e["process"] == "postgres"),
        "latest": events[-1]["killed_at"] if events else None,
    }
    if args.dry_run:
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    sql = build_sql(events, since)
    p = subprocess.run(PSQL, input=sql, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        print(f"[host_oom_collect] 写库失败 rc={p.returncode}: {(p.stderr or p.stdout)[:300]}",
              file=sys.stderr)
        return 3
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

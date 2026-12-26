#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qhyc 定时任务统一入口（crontab 包装器）——查字典 → 抢互斥锁 → 执行 → 记流水。

背景（2026-10-14 用户需求）：所有定时任务登记到数据库字典表
``ops.scheduled_task``，后期通过字典表控制；每次运行的成败记录落
``ops.scheduled_task_run``。本脚本是**宿主 crontab 侧**的执行入口：

    python3 task_runner.py --task-id cron_fetch_1min --shell-cmd 'docker exec ...'

行为（与容器内 app/ops/task_registry.py 语义一致）：
  1. 字典表不存在（迁移 043 未应用）/ 查询失败 → WARNING 后**照常执行**
     （fail-open：记账基础设施故障不得阻断生产任务）；
  2. 字典 enabled=false → 记一条 disabled_skipped 流水，**不执行**，退出 0；
  3. task_id 未登记 → 自动补一行最小字典行（purpose=待补录，executor='crontab'）+ WARNING，照常执行；
  4. S4 互斥：优先在常驻 ``psql`` 会话上持有 PG 会话级 advisory lock
     （默认键 ``qhyc_tr:<task_id>``，与 ``publish.py`` 持锁重启同一命名空间）。
     抢不到锁 → 记 ``status='skipped'``（``payload.reason='locked'``），退出 0；
     锁后端不可用（psql/容器/握手异常）→ fail-open 降级到宿主 ``fcntl.flock``
     文件锁（仍防同宿主并发），流水显式标注 ``mutex_degraded``；
     进程被杀（含 exit 137）→ psql stdin EOF 退出 → PG 自动释放会话锁；
  5. 执行命令，按真实退出码记 success/failed（含耗时），并原样透传退出码。

DB 访问走 ``docker exec qhyc-timescaledb psql``（与 ops_monitor.py 同方式）——
宿主无 psycopg2，不引第三方依赖。防注入：task_id 限定 ``[A-Za-z0-9_.-]``，
mutex_key 限定 ``[A-Za-z0-9_:.-]``，字符串一律经 psql ``:'var'`` 变量插值。

用法：
  python3 task_runner.py --task-id cron_fetch_1min \\
      --shell-cmd 'cd /Docker/qhyc && docker exec qhyc-api python scripts/fetch_contract_1min.py --cold-only'
  python3 task_runner.py --task-id cron_ops_monitor -- /usr/bin/python3 /opt/qhyc-ops/ops_monitor.py
  python3 task_runner.py --task-id cron_fetch_1min --shell-cmd 'true' --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import select
import subprocess
import sys
import time
from datetime import datetime, timezone

PSQL = ["docker", "exec", "-i", "qhyc-timescaledb", "psql", "-U", "futures", "-d", "futures",
        "-v", "ON_ERROR_STOP=1", "-t", "-A"]
#: S4 常驻会话专用 psql 命令：-X 忽略 ~/.psqlrc，-q 静默命令标签，ON_ERROR_STOP=1
#: 保证会话内 SQL 一旦报错 psql 立即退出（从而释放已持有的 advisory lock）。
PSQL_LOCK = ["docker", "exec", "-i", "qhyc-timescaledb", "psql", "-X", "-q",
             "-U", "futures", "-d", "futures",
             "-v", "ON_ERROR_STOP=1", "-t", "-A"]
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")
MUTEX_KEY_RE = re.compile(r"^[A-Za-z0-9_:.\-]{1,160}$")
TR_VER = "s4_lock"
APP_NAME = "qhyc_task_runner"


def _psql_query(sql: str, vars: dict | None = None, timeout: int = 30) -> tuple[bool, str]:
    """执行一条 SQL，返回 (ok, 输出)。

    SQL 经 stdin 传入（``docker exec -i ... psql``，不带 ``-c``）：已实测云端该方式
    下 psql 变量插值（``:'var'``）正常工作，避免 ``-c`` 模式下插值/引号差异导致的语法错。
    """
    cmd = list(PSQL)
    for k, v in (vars or {}).items():
        cmd += ["-v", f"{k}={v}"]
    try:
        p = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001 —— docker 不在/超时都算不可用
        return False, f"{type(e).__name__}: {e}"
    if p.returncode != 0:
        return False, (p.stderr or p.stdout or "").strip()
    return True, (p.stdout or "").strip()


class _PgSessionLock:
    """常驻 psql 子进程上的 PG 会话级 advisory lock。

    会话存在即持锁；本进程退出（含 SIGKILL 导致 stdin 管道关闭）时 psql 收到 EOF
    退出，PG 服务端自动释放会话锁，绝不残留孤儿锁。
    """

    def __init__(self, mutex_key: str):
        if not MUTEX_KEY_RE.match(mutex_key):
            raise ValueError(f"非法 mutex_key: {mutex_key!r}")
        self.mutex_key = mutex_key
        self.proc: subprocess.Popen | None = None
        self._buf = b""
        self._seq = 0
        self.acquired = False

    def _exec(self, sql: str, timeout: float = 15.0) -> str:
        if self.proc is None or self.proc.poll() is not None:
            raise RuntimeError(f"锁会话 psql 已退出（rc={None if self.proc is None else self.proc.returncode}）")
        self._seq += 1
        marker = f"__QHYC_TR_MARK_{self._seq}__"
        body = sql.strip()
        if not body.endswith(";"):
            body += ";"
        payload = f"{body}\n\\echo {marker}\n".encode("utf-8")
        self.proc.stdin.write(payload)
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        mline = marker.encode("ascii")
        while True:
            # 输出按行扫描 marker（marker 由 \echo 独占一行输出）
            lines = self._buf.split(b"\n")
            for i, ln in enumerate(lines[:-1]):
                if ln.strip() == mline:
                    out = b"\n".join(lines[:i]).decode("utf-8", errors="replace").strip()
                    self._buf = b"\n".join(lines[i + 1:])
                    return out
            if self.proc.poll() is not None:
                err = b""
                try:
                    err = self.proc.stderr.read() or b""
                except Exception:  # noqa: BLE001
                    pass
                raise RuntimeError(
                    f"锁会话 psql 提前退出 rc={self.proc.returncode} "
                    f"stderr={err.decode('utf-8', errors='replace')[-300:]!r} "
                    f"buf={self._buf[-200:]!r}")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"锁会话 SQL 超时（>{timeout}s）：{sql[:80]}")
            r, _, _ = select.select([self.proc.stdout], [], [], min(rem, 1.0))
            if r:
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk:
                    raise RuntimeError("锁会话 psql stdout EOF")
                self._buf += chunk

    def acquire(self, timeout: float = 15.0) -> bool:
        """尝试非阻塞拿锁：拿到返回 True，被占用返回 False，后端异常抛异常。"""
        self.proc = subprocess.Popen(
            PSQL_LOCK, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0)
        self._buf = b""
        self._seq = 0
        try:
            self._exec(f"SET application_name = '{APP_NAME}'", timeout=timeout)
            out = self._exec(
                f"SELECT pg_try_advisory_lock(hashtextextended('{self.mutex_key}', 0))",
                timeout=timeout)
            last = out.splitlines()[-1].strip() if out.splitlines() else ""
            if last == "t":
                self.acquired = True
                return True
            if last == "f":
                self.close()
                return False
            raise RuntimeError(f"pg_try_advisory_lock 非预期输出: {out!r}")
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        p = self.proc
        self.proc = None
        if p is None:
            return
        try:
            if p.poll() is None and self.acquired and p.stdin is not None:
                try:
                    p.stdin.write(
                        f"SELECT pg_advisory_unlock(hashtextextended('{self.mutex_key}', 0));\n"
                        .encode("utf-8"))
                    p.stdin.flush()
                except Exception:  # noqa: BLE001
                    pass
            self.acquired = False
            if p.stdin is not None:
                try:
                    p.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                p.kill()
                p.wait(timeout=5)
        finally:
            for s in (p.stdout, p.stderr):
                try:
                    if s is not None:
                        s.close()
                except Exception:  # noqa: BLE001
                    pass


class _FlockFallback:
    """PG 锁后端不可用时的同宿主降级文件锁（fcntl.flock 非阻塞排他锁）。"""

    def __init__(self, mutex_key: str):
        self.mutex_key = mutex_key
        h = hashlib.sha1(mutex_key.encode("utf-8")).hexdigest()[:16]
        self.path = f"/tmp/qhyc_tr_{h}.lock"
        self.fd: int | None = None
        self.acquired = False

    def acquire(self) -> bool:
        import fcntl  # 延迟导入：保证 Windows 本地单测可 import 本模块
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.acquired = True
            return True
        except BlockingIOError:
            self.close()
            return False

    def close(self) -> None:
        if self.fd is not None:
            try:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
            try:
                os.close(self.fd)
            except Exception:  # noqa: BLE001
                pass
            self.fd = None
        self.acquired = False


def _dict_enabled(task_id: str) -> tuple[bool, str]:
    """返回 (放行与否, 状态说明)。查询失败 → 放行（fail-open）。"""
    ok, out = _psql_query(
        "SELECT enabled::text FROM ops.scheduled_task WHERE task_id = :'task_id'",
        {"task_id": task_id},
    )
    if not ok:
        # 表不存在（迁移未应用）与库不可用是两种情形，但都按 fail-open 处理
        return True, f"dict_unreadable({out[:120]})"
    if out == "":
        # 未登记：补最小字典行留痕（S4 起如实标 crontab 归属，不再标 manual），再放行
        ok2, err2 = _psql_query(
            "INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule) "
            "VALUES (:'task_id', :'task_id', '待补录：由 task_runner 自动创建，"
            "请补全 name/purpose/schedule/target', 'crontab', 'unknown') "
            "ON CONFLICT (task_id) DO NOTHING",
            {"task_id": task_id},
        )
        if not ok2:
            print(f"[task_runner] WARNING 自动补登记失败: {err2[:200]}", file=sys.stderr)
        else:
            print(f"[task_runner] WARNING task_id={task_id} 未登记，已自动补最小字典行（待补录）",
                  file=sys.stderr)
        return True, "unregistered_autocreated"
    if out in ("t", "true", "1"):
        return True, "enabled"
    return False, "disabled"


def _host_cron_spec(task_id: str) -> str | None:
    """镜像宿主 crontab 真相：返回本 task_id 对应行的 cron 五字段。

    CL-20261214-15：ops.scheduled_task.schedule 只是元数据，真正触发时刻在宿主
    crontab。过去两处曾不一致（cron_invariant_guard 只改 DB 未改 crontab），
    且没有机器断言。这里在每次真实触发时把宿主行读回来写进流水 payload，
    守卫即可在容器内直接比对「字典声称」与「宿主实际」，不再靠人肉双写记忆。
    读不到 crontab（手工调用 / 权限不足）返回 None，只降级不阻断任务。
    """
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:  # noqa: BLE001 —— 镜像失败绝不阻断生产任务
        return None
    pat = re.compile(r"(?:--task-id[ =]+)" + re.escape(task_id) + r"(?=\s|$)")
    for line in out.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or not pat.search(s):
            continue
        parts = s.split()
        if len(parts) >= 5:
            return " ".join(parts[:5])
    return None


def _record_run(task_id: str, status: str, started_at: datetime, duration_s: float,
                exit_code: int | None, message: str,
                extra: dict | None = None) -> None:
    """写流水。失败只 WARNING——记账不得反过来搞挂任务。"""
    msg = (message or "").replace("'", "''")[:500]
    payload: dict = {}
    spec = _host_cron_spec(task_id)
    if spec:
        payload["host_cron"] = spec
    if extra:
        payload.update(extra)
    ok, err = _psql_query(
        "INSERT INTO ops.scheduled_task_run "
        "(task_id, status, trigger, started_at, finished_at, duration_s, exit_code, message, payload) "
        "VALUES (:'task_id', :'status', 'auto', :'started_at', now(), :duration_s, "
        "        NULLIF(:'exit_code', '')::integer, :'message', CAST(:'payload' AS jsonb))",
        {
            "task_id": task_id,
            "status": status,
            "started_at": started_at.isoformat(),
            "duration_s": f"{duration_s:.3f}",
            "exit_code": "" if exit_code is None else str(exit_code),
            "message": msg,
            "payload": json.dumps(payload, ensure_ascii=False),
        },
    )
    if not ok:
        print(f"[task_runner] WARNING 流水记录失败: {err[:200]}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description="qhyc 定时任务统一入口（查字典→互斥锁→执行→记流水）")
    ap.add_argument("--task-id", required=True, help="字典任务 id（须登记于 ops.scheduled_task）")
    ap.add_argument("--shell-cmd", dest="shell_cmd", default=None,
                    help="以 bash -c 执行的完整命令串（crontab 原生命令含重定向时用）")
    ap.add_argument("--mutex-key", dest="mutex_key", default=None,
                    help="自定义互斥锁键（默认 qhyc_tr:<task_id>；须匹配 [A-Za-z0-9_:.-]）")
    ap.add_argument("--dry-run", action="store_true", help="只查字典与试跑判定，不执行")
    ap.add_argument("cmd", nargs=argparse.REMAINDER,
                    help="-- 之后的 argv（与 --shell-cmd 二选一）")
    args = ap.parse_args()

    task_id = args.task_id
    if not TASK_ID_RE.match(task_id):
        print(f"[task_runner] ERROR 非法 task_id: {task_id!r}", file=sys.stderr)
        return 2

    mutex_key = args.mutex_key or f"qhyc_tr:{task_id}"
    if not MUTEX_KEY_RE.match(mutex_key):
        print(f"[task_runner] ERROR 非法 mutex_key: {mutex_key!r}", file=sys.stderr)
        return 2

    argv = [c for c in args.cmd if c != "--"]
    if not args.shell_cmd and not argv:
        print("[task_runner] ERROR 未提供执行命令（--shell-cmd 或 -- argv）", file=sys.stderr)
        return 2

    allowed, why = _dict_enabled(task_id)
    if not allowed:
        _record_run(task_id, "disabled_skipped", datetime.now(timezone.utc), 0.0, None,
                    f"字典禁用（{why}），未执行",
                    {"tr_ver": TR_VER, "mutex_key": mutex_key, "reason": "disabled"})
        print(f"[task_runner] {task_id} 被字典禁用（ops.scheduled_task.enabled=false），跳过执行")
        return 0

    if args.dry_run:
        print(f"[task_runner] dry-run: {task_id} 放行（{why}），mutex_key={mutex_key}")
        return 0

    # ---- S4 互斥锁：PG 会话 advisory lock 优先，后端异常降级 fcntl.flock ----
    lock_obj = None
    backend = "pg_advisory"
    degraded_reason = ""
    try:
        pg_lock = _PgSessionLock(mutex_key)
        got = pg_lock.acquire(timeout=15.0)
        if got:
            lock_obj = pg_lock
        else:
            # PG 明确返回 false = 锁被别的会话持有：记 skipped 并退出 0
            started = datetime.now(timezone.utc)
            msg = f"reason=locked mutex_key={mutex_key} backend=pg_advisory（前一趟仍在运行，本次跳过）"
            _record_run(task_id, "skipped", started, 0.0, 0, msg,
                        {"tr_ver": TR_VER, "mutex_key": mutex_key,
                         "reason": "locked", "lock_backend": "pg_advisory"})
            print(f"[task_runner] {task_id} skipped (locked, mutex_key={mutex_key})")
            return 0
    except Exception as exc:  # noqa: BLE001 —— 锁基础设施异常降级文件锁，不阻断任务
        degraded_reason = f"{type(exc).__name__}: {str(exc)[:160]}"
        fb = _FlockFallback(mutex_key)
        try:
            if not fb.acquire():
                started = datetime.now(timezone.utc)
                msg = (f"reason=locked mutex_key={mutex_key} backend=flock_fallback "
                       f"mutex_degraded({degraded_reason})")
                _record_run(task_id, "skipped", started, 0.0, 0, msg,
                            {"tr_ver": TR_VER, "mutex_key": mutex_key,
                             "reason": "locked", "lock_backend": "flock_fallback",
                             "mutex_degraded": degraded_reason})
                print(f"[task_runner] {task_id} skipped (flock_fallback locked)")
                return 0
            lock_obj = fb
            backend = "flock_fallback"
        except Exception as exc2:  # noqa: BLE001 —— 双锁后端都不可用：放行但大声告警
            print(f"[task_runner] ERROR 双锁后端均不可用（PG={degraded_reason}; "
                  f"flock={type(exc2).__name__}: {exc2}），本次无锁执行", file=sys.stderr)
            degraded_reason += f"; fallback_also_failed={type(exc2).__name__}"
            backend = "unlocked_degraded"

    started = datetime.now(timezone.utc)
    t0 = time.monotonic()
    try:
        if args.shell_cmd:
            proc = subprocess.run(["bash", "-c", args.shell_cmd],
                                  stdin=subprocess.DEVNULL)
            rc, out_tail = proc.returncode, ""
        else:
            try:
                proc = subprocess.run(argv, stdin=subprocess.DEVNULL)
                rc, out_tail = proc.returncode, ""
            except FileNotFoundError as e:
                rc, out_tail = 127, f"{type(e).__name__}: {e}"
            except Exception as e:  # noqa: BLE001
                rc, out_tail = -1, f"{type(e).__name__}: {e}"
    finally:
        if lock_obj is not None:
            try:
                lock_obj.close()
            except Exception:  # noqa: BLE001
                pass
    duration = time.monotonic() - t0

    status = "success" if rc == 0 else "failed"
    msg = out_tail or f"exit_code={rc}"
    extra = {"tr_ver": TR_VER, "mutex_key": mutex_key, "lock_backend": backend}
    if backend != "pg_advisory":
        msg = f"mutex_degraded({degraded_reason}) " + msg
        extra["mutex_degraded"] = degraded_reason
    _record_run(task_id, status, started, duration, rc, msg, extra)
    print(f"[task_runner] {task_id} {status} rc={rc} duration={duration:.1f}s "
          f"backend={backend} mutex_key={mutex_key}")
    return rc


if __name__ == "__main__":
    sys.exit(main())

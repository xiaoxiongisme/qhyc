#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""唯一发布通道：本地 → GitHub(cb/dev) → 生产 pull → 按需重启 → 三方同 sha 校验。

为什么要把它做成**唯一**通道
----------------------------
2026-11-07 出过一次典型事故：改了 `app/ingest/synthesizer.py` 后为了「快点生效」
直接 ``scp`` 到生产，随后在生产 ``git pull`` 时因为**那个文件本地已被改过**而
fast-forward 失败，只能 `git checkout --` 丢弃再拉。表面上补救了，实际代价是：

* 生产短暂跑的是「scp 过去的内容」而不是任何提交 —— 排查时按 sha 对不上；
* pull 失败后如果用了 `git merge` 或 `pull --rebase`，会留下没人 review 过的合并；
* scp 过去的内容**不在 GitHub 上**，回滚 / 追溯全部失效。

所以规则不是「不要 scp」，而是**让正确路径成为最省事的那条**。本脚本就是那条路径：

    python scripts/ops/publish.py -m "fix(xxx): ..."        # 提交+推送+生产拉取+校验
    python scripts/ops/publish.py --check                    # 只看状态，不动任何东西

它做的事（顺序固定，任一步失败即中止）
--------------------------------------
  1. 本地：不允许脏工作树（要么先提交，要么显式 --allow-dirty）
  2. 本地：确认 HEAD 的祖先包含 origin/<branch>（保证是 fast-forward，不制造合并）
  3. push origin HEAD:<branch>
  4. 生产：``git status --porcelain -uno`` **必须为空** —— 这是本次事故的直接拦网。
     生产上有已跟踪改动 = 有人绕过了本通道（scp/手工编辑），此时**拒绝 pull**，
     因为 pull 只会有两种结局：失败，或者把改动悄悄带进下一次提交。
  5. 生产：``git pull --ff-only``
  6. 比对两端 ``rev-parse HEAD`` 完全一致
  7. 若本次改动命中 ``app/`` → **双重启**：``qhyc-scheduler``（systemd）+
     ``qhyc-api``（docker 容器）；命中 ``migrations/`` → 提示
     （迁移**不自动执行**：DDL 必须人看一眼再 apply，这是刻意的）
  8. 写部署标记 ``.deployed_sha``（供一致性守卫 C5 校验），并复核容器健康

★ 为什么要双重启（CL-20261107-17，2026-11-08 实证）
--------------------------------------------------
只重启 scheduler 会让 ``qhyc-api`` 常驻服务继续跑**上一次进程加载的旧代码**：
实测容器 11-06 14:32 启动、无 reload，而 11-07 起 ``app/`` 有 13 次提交；
宿主与容器内文件 sha1 完全一致（文件同步了），但进程没重载。这类漂移
``git status`` / 文件哈希都看不见，只有比对「进程启动时间 vs 代码落盘时间」才行。

★ 重启前必须检查 bind mount 源路径（2026-11-08 真实事故）
--------------------------------------------------------
第一次执行 ``docker restart qhyc-api`` 直接失败并把容器留在 Exited：
宿主 ``/Docker/qhyc/conftest.py`` 被误建成**空目录**（11-07 22:26），
而 compose 要求它是文件 → runc ``not a directory``。容器 11-06 启动时
该目录还没出现，所以一直没暴露，直到这次重启才炸。已从镜像
``qhyc:latest:/app/conftest.py`` 取回副本恢复。
因此发布脚本在重启前先做挂载点体检，缺失/类型错就**中止并给出指引**，
绝不在生产留下 Exited 容器。

退出码：0=已一致；1=检查未通过/中止；2=执行失败。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BRANCH = "cb/dev"
PROD_HOST = "qhyc"
PROD_REPO = "/Docker/qhyc"
SCHED_SVC = "qhyc-scheduler"
API_CONTAINER = "qhyc-api"
DB_CONTAINER = "qhyc-timescaledb"
API_IMAGE_FALLBACK = "qhyc:latest"
DEPLOY_MARK = ".deployed_sha"  # 生产仓库根，untracked；守卫 C5 读它
#: CL-20261113-02：fetch cron（宿主 crontab）用 flock -n /tmp/fetch_1min.lock
#: 守护在途采集；重启 qhyc-api 前先抢同一把锁并持锁执行 restart，避免在途 fetch
#: 被 docker restart 误杀成 exit 137（11-13 00:30 实证）。路径与 fetch cron 一致。
FETCH_LOCK = "/tmp/fetch_1min.lock"
#: CL-20261226-25（G-1）：热采集 cron_fetch_contract_hot 用另一把锁
#: （/tmp/fetch_contract_hot.lock），此前重启只抢 FETCH_LOCK，导致 12-26 02:20
#: 发布重启把在途热采集撞成 exit 137。重启 api 必须同时持两把锁。
FETCH_HOT_LOCK = "/tmp/fetch_contract_hot.lock"

#: G-1 预跑门禁 staging 目录：宿主路径在 /app/runtime 的 bind mount 源下，
#: 因此同一个 qhyc-api 容器内可通过 /app/runtime/staging/<name> 直接访问。
STAGE_HOST_ROOT = "/home/ubuntu/qhyc_work/share/runtime/staging"
STAGE_CONTAINER_ROOT = "/app/runtime/staging"
#: -m 自动暂存白名单：只允许已知源码目录 + 源码扩展名，杜绝 git add -A 把杂物入库。
AUTO_ADD_DIRS = ("app/", "scripts/", "tests/", "migrations/", ".github/",
                 "config/", "docs/")
AUTO_ADD_SUFFIXES = {".py", ".sql", ".sh", ".yml", ".yaml", ".toml", ".ini",
                     ".cfg", ".md"}

#: compose 里 bind 到**单个文件**的挂载（源路径 basename 带扩展名）。
#: 这些路径若被误建成目录，docker restart 会直接失败并把容器留在 Exited。
#: 用 docker inspect 动态取全量 bind 源也行，但这里显式列出便于人核对与告警。
FILE_BINDS = [
    "/Docker/qhyc/conftest.py",
    "/Docker/qhyc/pytest.ini",
]


def _run(cmd: list[str], cwd: Path | None = None, check: bool = True,
         timeout: int = 120) -> str:
    # 必须带超时：本仓库 `git fetch origin` 实测会卡住（SSH 侧 early EOF / 挂起），
    # 无超时会让整条发布流程静默吊死，比失败更糟。
    p = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                       capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} 失败：\n{p.stdout}\n{p.stderr}")
    return (p.stdout or "") + (p.stderr or "")


def _ssh(script: str, check: bool = True, timeout: int = 120) -> str:
    return _run(["ssh", PROD_HOST, script], check=check, timeout=timeout)


def _ssh_rc(script: str, timeout: int = 120) -> tuple[int, str]:
    """执行远端脚本并显式带回 returncode（防坑 #9：rc 被吞成假绿）。"""
    p = subprocess.run(["ssh", PROD_HOST, script],
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _is_auto_addable(path: str) -> bool:
    """判断未跟踪路径是否属于 -m 可自动纳入的源码白名单（纯函数）。"""
    if not path or path.startswith("/") or ".." in path.split("/"):
        return False
    if "\\" in path:
        return False
    if path == "conftest.py":
        return True
    if not any(path.startswith(d) for d in AUTO_ADD_DIRS):
        return False
    dot = path.rfind(".")
    if dot < 0:
        return False
    return path[dot:].lower() in AUTO_ADD_SUFFIXES


def _plan_auto_add(untracked: list[str]) -> tuple[list[str], list[str]]:
    """把未跟踪文件清单分成（自动 git add 列表, 拒绝自动提交列表）。"""
    auto = sorted({p for p in untracked if _is_auto_addable(p)})
    refused = sorted({p for p in untracked if not _is_auto_addable(p)})
    return auto, refused


def _build_restart_cmd(container: str = API_CONTAINER) -> str:
    """构造同时持有冷、热采集锁的 api 重启命令（固定加锁顺序，防死锁）。"""
    return (
        f"flock -x -w 600 {FETCH_LOCK} -c "
        f"\"flock -x -w 600 {FETCH_HOT_LOCK} -c 'docker restart {container}'\""
    )


def _cleanup_staging_worktree(host_dir: str) -> None:
    """清理 staging worktree；容器测试残留的 uid=10001 文件用 sudo 兜底。"""
    if (not host_dir.startswith(STAGE_HOST_ROOT + "/pre_")
            or "/" in host_dir[len(STAGE_HOST_ROOT + "/pre_"):]):
        raise ValueError(f"非法 staging 清理路径，拒绝 rm：{host_dir}")
    _ssh(f"git -C {PROD_REPO} worktree remove --force {host_dir}", check=False)
    _ssh(f"if [ -d {host_dir} ]; then sudo rm -rf {host_dir}; fi "
         f"&& git -C {PROD_REPO} worktree prune", check=False, timeout=180)


def _run_staging_pytest_gate(full_sha: str) -> None:
    """在 git pull 之前，于生产宿主的隔离 worktree 中对候选提交全量跑 pytest。

    任一步失败（含 app 导入路径未指向 staging、pytest 非 0、超时）都会抛
    RuntimeError，使调用方在**生产工作树未改动**的状态下中止发布。
    """
    if len(full_sha) != 40 or any(c not in "0123456789abcdefABCDEF" for c in full_sha):
        raise ValueError(f"非法提交 sha：{full_sha!r}")
    sha = full_sha.lower()
    name = f"pre_{sha[:12]}"
    host_dir = f"{STAGE_HOST_ROOT}/{name}"
    cont_dir = f"{STAGE_CONTAINER_ROOT}/{name}"
    _cleanup_staging_worktree(host_dir)
    try:
        rc, out = _ssh_rc(
            f"git -C {PROD_REPO} worktree add --detach {host_dir} {sha}",
            timeout=180)
        if rc != 0:
            raise RuntimeError(f"创建 staging worktree 失败：\n{out[-2000:]}")
        # web/dist 被 gitignore（宿主仓库没有）从运行中容器拷入；
        # config/cloud.yaml 同样被 gitignore，缺它 staging 主连配置会退化成空集（假绿/错 skip）。
        rc, out = _ssh_rc(
            f"docker cp {API_CONTAINER}:/app/web/dist {host_dir}/web/dist "
            f"&& if [ -f {PROD_REPO}/config/cloud.yaml ]; then "
            f"cp {PROD_REPO}/config/cloud.yaml {host_dir}/config/cloud.yaml; fi "
            f"&& chmod -R a+rwX {host_dir}",
            timeout=180)
        if rc != 0:
            raise RuntimeError(f"staging 初始化（web/dist/权限）失败：\n{out[-2000:]}")

        rc, out = _ssh_rc(
            f"docker exec -w {cont_dir} -e PYTHONPATH={cont_dir} "
            f"-e PYTHONDONTWRITEBYTECODE=1 {API_CONTAINER} "
            "python -c 'import app, pathlib, sys; "
            "p=str(pathlib.Path(app.__file__).resolve()); "
            "assert p.startswith(sys.argv[1] + \"/\"), (p, sys.argv[1]); "
            "print(\"STAGE_APP_OK\", p)' " + cont_dir,
            timeout=120)
        if rc != 0:
            raise RuntimeError(f"staging app 导入路径校验失败（未指向 staging）：\n{out[-2000:]}")

        print(f"  开始 staging 全量 pytest（候选 {sha[:7]}）……")
        rc, out = _ssh_rc(
            f"docker exec -w {cont_dir} -e PYTHONPATH={cont_dir} "
            f"-e PYTHONDONTWRITEBYTECODE=1 {API_CONTAINER} "
            "python -m pytest tests -q -p no:cacheprovider --tb=short",
            timeout=1800)
        tail = out[-3500:]
        print("  " + "\n  ".join(tail.strip().splitlines()[-8:]))
        if rc != 0:
            raise RuntimeError(f"staging pytest 失败（rc={rc}），已中止 pull：\n{tail}")
        if " passed" not in out:
            raise RuntimeError(f"staging pytest 输出无 passed 汇总，疑似空跑假绿：\n{tail}")
    finally:
        _cleanup_staging_worktree(host_dir)


def _drain_minute_pipeline(timeout: int = 420) -> bool:
    """重启 scheduler 前等分钟管线 advisory 锁空闲（N17 / CL-20261209-03）。

    2026-12-08 22:52 实证：publish 双重启时 22:50 轮 ``minute_and_bars`` 在途
    被杀 → 合约分钟线缺口 22:48~23:00（12 分钟），直到 23:00 轮才回填。
    api 侧已有 fetch 锁保护，scheduler 侧此前**完全没有排空**。

    复用 ``app.ingest.synthesizer.minute_pipeline_lock`` 的会话级 advisory lock
    （键 ``qhyc_minute_bar_pipeline``）：采集/合成每轮全程持有，锁空闲即无在途
    管线。按秒轮询至多 ``timeout`` 秒；超时只告警不阻断（紧急修复优先），
    但留痕要求人工确认是否有泄漏锁。
    """
    script = (
        f"for i in $(seq 1 {timeout}); do "
        f"n=$(docker exec {DB_CONTAINER} psql -U futures -d futures -t -A "
        "-c \"SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted "
        "AND objid=hashtext('qhyc_minute_bar_pipeline')\"); "
        "if [ \"$n\" = \"0\" ]; then echo DRAINED; exit 0; fi; "
        "sleep 1; done; echo 'DRAIN TIMEOUT'; exit 1"
    )
    try:
        out = _ssh(script, check=True, timeout=timeout + 60).strip()
        print(f"  分钟管线排空：{out}")
        return True
    except Exception as exc:  # noqa: BLE001 —— 紧急通道优先，不让排空卡住发布
        print(f"  ⚠ 分钟管线排空超时/失败（{type(exc).__name__}）：{exc}；"
              f"继续重启，但须人工确认是否残留泄漏锁")
        return False


def _banner(t: str) -> None:
    print(f"\n=== {t} ===")


def _api_preflight() -> list[str]:
    """重启 qhyc-api 之前的体检，返回问题描述列表。

    2026-11-08 事故：宿主 ``conftest.py`` 被误建成空目录，``docker restart``
    直接把容器留在 Exited（runc ``not a directory``）。这类问题在**重启前**
    就能查出来，绝不该等到容器起不来才发现。
    """
    bad: list[str] = []
    state = _ssh(
        f"docker inspect {API_CONTAINER} --format '{{{{.State.Status}}}}'",
        check=False).strip()
    if state != "running":
        bad.append(f"{API_CONTAINER} 状态={state!r}（非 running，先人工恢复再发布）")

    fmt = '{{range .Mounts}}{{if eq .Type "bind"}}{{.Source}}{{println}}{{end}}{{end}}'
    srcs = _ssh(f"docker inspect {API_CONTAINER} --format '{fmt}'",
                check=False).strip().splitlines()
    for p in [s.strip() for s in srcs if s.strip()]:
        kind = _ssh(
            f"if [ -f {p} ]; then echo F; elif [ -d {p} ]; then echo D; "
            f"else echo M; fi", check=False).strip()
        if kind == "M":
            bad.append(f"bind 源缺失：{p}")
        elif "." in Path(p).name and kind != "F":
            bad.append(
                f"bind 源应为普通文件却是目录：{p}（docker restart 会报 "
                f"not a directory；可从 {API_IMAGE_FALLBACK}:/app/<同名> 取回副本）")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-m", "--message",
                    help="提交信息（git add -u + 白名单新源码自动 add 后 commit；白名单外未跟踪文件拒绝）")
    ap.add_argument("--emergency-skip-staging-test", action="store_true",
                    help="紧急故障通道：跳过 staging worktree pytest 门禁（事后须补台账说明）")
    ap.add_argument("--check", action="store_true", help="只检查，不做任何改动")
    ap.add_argument("--allow-dirty", action="store_true",
                    help="允许本地有未提交改动（只推送已有提交；不推荐）")
    ap.add_argument("--no-restart", action="store_true", help="即使改了 app/ 也不重启")
    ap.add_argument("--emergency-skip-api", action="store_true",
                    help="M5 紧急通道：只重启 scheduler，跳过 api（必须 24h 内补台账登记）")
    ap.add_argument("--branch", default=BRANCH)
    a = ap.parse_args()

    # ---- 1) 本地状态 ----
    _banner("1/6 本地状态")
    dirty = _run(["git", "-C", str(REPO), "status", "--porcelain", "-uno"]).strip()
    if a.message:
        if a.check:
            print("--check 与 -m 不能同时用")
            return 1
        # CL-20261226-25：去掉裸 git add -u 之外的 -A；commit 失败必须中止（坑 #9）。
        raw = _run(["git", "-C", str(REPO), "ls-files", "--others",
                    "--exclude-standard", "-z"])
        untracked = [p for p in raw.split("\0") if p]
        auto, refused = _plan_auto_add(untracked)
        if refused:
            print("✗ 存在白名单外的未跟踪文件，拒绝 -m 自动提交（防杂物/产物混入仓库）：")
            for p in refused:
                print(f"   - {p}")
            print("  请移出仓库、加入 .gitignore，或确认后先手工 git add 再跑发布。")
            return 1
        _run(["git", "-C", str(REPO), "add", "-u"])
        if auto:
            _run(["git", "-C", str(REPO), "add", "--", *auto])
            print(f"自动纳入 {len(auto)} 个白名单新文件：{auto[:5]}{'...' if len(auto) > 5 else ''}")
        staged = _run(["git", "-C", str(REPO), "diff", "--cached",
                       "--name-only"]).strip()
        if staged:
            _run(["git", "-C", str(REPO), "commit", "-m", a.message], timeout=180)
        else:
            print("无已暂存改动可提交（只推送已有提交）")
    dirty = _run(["git", "-C", str(REPO), "status", "--porcelain", "-uno"]).strip()
    if dirty and not a.allow_dirty:
        print("⚠ 本地有未提交的已跟踪改动，先提交（或用 -m 自动提交）：")
        print(dirty)
        return 1
    head = _run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"]).strip()
    print(f"本地 HEAD = {head}")

    # ---- 2) 远端状态（**不 fetch**）----
    #
    # 原来这里 `git fetch origin` 判 fast-forward。实测本仓库 fetch 会长时间挂起
    # （`fetch-pack: unexpected disconnect / early EOF`，或干脆不动），无超时会把
    # 整条发布流程吊死。改用 `ls-remote`：只取远端那个 sha，不发包不值钱，
    # 还顺便避免为了「判关系」把几十万对象拉一遍。
    # 「能不能 FF」交给 push 自己判 —— 非 FF 的 push 会被远端拒绝，判据一样硬。
    _banner("2/6 远端状态")
    remote_sha = ""
    try:
        out = _run(["git", "-C", str(REPO), "ls-remote", "origin",
                    f"refs/heads/{a.branch}"], timeout=60)
        remote_sha = out.split()[0][:7] if out.split() else ""
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"⚠ ls-remote 失败（{e}）—— 跳过远端比对，直接尝试 push")
    if remote_sha and remote_sha == head:
        print(f"远端已是 {head}，无新提交")
    else:
        print(f"远端 {remote_sha or '?'} → 本地 {head}")

    if a.check:
        print("\n--check：仅检查，未做任何改动")
        return 0

    # ---- 3) 推送 ----
    _banner("3/6 推送 GitHub")
    out = _run(["git", "-C", str(REPO), "push", "origin", f"HEAD:{a.branch}"],
               check=False, timeout=300)
    print(out.strip() or "(已是最新)")
    if "rejected" in out or "non-fast-forward" in out:
        print("✗ 远端拒绝（非 fast-forward）—— 先 pull/rebase 你的分支再发布")
        return 1

    # ---- 4) 生产工作树必须干净（本次事故的拦网）----
    _banner("4/6 生产工作树")
    _ssh(f"cd {PROD_REPO} && git fetch --quiet")
    prod_dirty = _ssh(f"cd {PROD_REPO} && git status --porcelain -uno").strip()
    if prod_dirty:
        # 文件名用 `git diff --name-only` 取，**不要**去切 porcelain 的前缀：
        # porcelain 的状态位宽度（" M "/"M  "/"MM"）不是固定的，切 3 个字符会把
        # 首字母吃掉（实测把 app/ingest/... 变成 pp/ingest/...）。
        dirty_files = [x for x in _ssh(
            f"cd {PROD_REPO} && git diff --name-only").splitlines() if x.strip()]
        if not dirty_files:
            print("✗ 生产工作树脏，但 diff --name-only 为空（可能有未完成的操作），人工检查")
            print(prod_dirty)
            return 1
        # 只有一种情况可以自动收拾：脏文件的内容**与要拉取的提交相同**。
        # 两次判定：先逐字节；再忽略行尾 CR（本地 core.autocrlf 会把 LF 检出成 CRLF，
        # 一旦用 scp 把「工作副本文本」搬过去，生产看到的就是纯行尾差异）。
        # 忽略 CR 后仍不同 = 内容真的不一样，必须人看。
        flist = " ".join(dirty_files)
        same = _ssh(
            f"cd {PROD_REPO} && git diff --quiet origin/{a.branch} -- {flist} "
            f"&& echo SAME || (git diff --quiet --ignore-cr-at-eol origin/{a.branch} "
            f"-- {flist} && echo SAME_CRLF || echo DIFF)").strip()
        if same.endswith(("SAME", "SAME_CRLF")):
            why = "（差异仅为 CRLF 行尾，scp 工作副本所致）" if "CRLF" in same else ""
            print(f"⚠ 生产有 {len(dirty_files)} 个文件被绕过通道改动，"
                  f"内容与 origin/{a.branch} 一致{why} → 自动 checkout 归位")
            _ssh(f"cd {PROD_REPO} && git checkout -- {flist}")
        else:
            print("✗ 生产存在已跟踪文件的改动，且内容与 origin/%s **不同** —— 拒绝 pull。"
                  % a.branch)
            print(prod_dirty)
            print("\n这说明有人绕过了本通道（scp / 手工编辑）。处置（按顺序选一条）：")
            print("  · 内容已经合进某个提交 → 先确认："
                  f"git -C {PROD_REPO} diff origin/{a.branch} -- <file>，无差异再 checkout --")
            print("  · 内容还没进仓库 → 把它取回本地提交，再重跑本脚本")
            print("  · **不要**用 git merge / pull --rebase 硬拉（会留下没人 review 的合并）")
            return 1
    print("干净")

    # ---- 4.5) 重启前置体检：放在 pull 之前，失败时生产工作树完全没动 ----
    # 2026-11-08 事故：宿主 conftest.py 是空目录 → docker restart 把 api 留在
    # Exited。若等到第 6 步才重启才发现，代码已经 pull 了，生产处于「新代码 +
    # 服务离线」的最差状态。
    _banner("4.5 生产容器可重启性")
    pre = _api_preflight()
    if pre:
        print("✗ qhyc-api 重启前置检查未通过（尚未 pull，生产工作树未改动）：")
        for x in pre:
            print(f"   - {x}")
        print("  修好挂载点后再发布。取回文件副本：")
        print(f"    docker run --rm --entrypoint cat {API_IMAGE_FALLBACK} "
              f"/app/conftest.py > /Docker/qhyc/conftest.py")
        return 1
    print("容器 running，bind 挂载源齐全且类型正确")
    # pull 之前先记下「上一轮部署是否收口」：标记必须对齐**旧** HEAD。
    # ⚠ 不能拿标记跟新 HEAD 比——标记本来就是上一次发布写的，那样每次发布
    # 都会误判成未收口，触发一次完全没必要的 api 重启（2026-11-08 首版踩过）。
    prod_head_before = _ssh(f"cd {PROD_REPO} && git rev-parse --short HEAD").strip()
    mark_before = _ssh(f"cd {PROD_REPO} && head -1 {DEPLOY_MARK} 2>/dev/null",
                       check=False).strip()

    # ---- 4.8) G-1 staging pytest 门禁：pull 前用候选提交隔离预跑，红则不 pull ----
    _banner("4.8 候选提交 staging pytest 预跑门禁")
    prod_head_full = _ssh(f"cd {PROD_REPO} && git rev-parse HEAD").strip()
    cand_full = _ssh(f"cd {PROD_REPO} && git rev-parse origin/{a.branch}").strip().lower()
    local_full = _run(["git", "-C", str(REPO), "rev-parse", "HEAD"]).strip().lower()
    if cand_full != local_full:
        print(f"✗ 生产 fetch 到的 origin/{a.branch}={cand_full[:12]} 与本地 HEAD "
              f"{local_full[:12]} 不一致（可能存在并发推送/分支错位），拒绝 pull")
        return 1
    if prod_head_full == cand_full:
        print(f"生产 HEAD 已是候选 {cand_full[:7]}，无新代码落盘 → 跳过预跑")
    elif a.emergency_skip_staging_test:
        print("⚠ 已显式指定 --emergency-skip-staging-test：本次跳过 staging pytest "
              "（仅应急通道，事后必须补 ops.change_log 登记）")
    else:
        try:
            _run_staging_pytest_gate(cand_full)
        except (RuntimeError, ValueError) as exc:
            print(f"✗ staging pytest 门禁未通过（生产工作树未 pull）：{exc}")
            return 1
        print("  staging 全量 pytest 通过，放行生产 pull")

    # ---- 5) 拉取 + 比对 ----
    _banner("5/6 生产 pull")
    changed = _ssh(f"cd {PROD_REPO} && "
                   f"git diff --name-only HEAD origin/{a.branch}").strip()
    try:
        _ssh(f"cd {PROD_REPO} && git pull --ff-only --quiet")
    except RuntimeError as e:
        # 生产上有**未跟踪**文件挡路时 git 会拒绝 pull（`untracked working tree
        # files would be overwritten`）。这条同样来自「scp 了新文件过去」。
        # 处理原则与已跟踪文件一致：内容相同才动手，不同就中止交给人。
        msg = str(e)
        if "untracked working tree files would be overwritten" not in msg:
            raise
        # ⚠ 必须用**未 strip** 的行判断缩进：git 的清单行是 "\tscripts/..."，
        #   strip 之后就变成 "scripts/..."，条件永远不成立 → blockers 恒空。
        blockers = [ln.strip() for ln in msg.splitlines()
                    if ln.startswith("\t") or ln.startswith("    ")]
        blockers = [b for b in blockers if b]
        if not blockers:
            raise
        for f in blockers:
            same = _ssh(
                f"cd {PROD_REPO} && git show origin/{a.branch}:{f} 2>/dev/null | "
                f"cmp -s - {f} && echo SAME || "
                f"(git show origin/{a.branch}:{f} 2>/dev/null | "
                f"sed 's/\r$//' | cmp -s - <(sed 's/\r$//' {f}) && echo SAME_CRLF || "
                f"echo DIFF)", check=False).strip()
            if same.endswith(("SAME", "SAME_CRLF")):
                print(f"⚠ 生产未跟踪文件 {f} 内容与提交一致 → 删除以便 pull 落地")
                _ssh(f"cd {PROD_REPO} && rm -f {f}")
            else:
                print(f"✗ 生产未跟踪文件 {f} 内容与 origin/{a.branch} **不同**，拒绝覆盖。")
                print("  先把它取回本地提交（或确认可丢后手动 rm），再重跑本脚本。")
                return 1
        _ssh(f"cd {PROD_REPO} && git pull --ff-only --quiet")
    prod_head = _ssh(f"cd {PROD_REPO} && git rev-parse --short HEAD").strip()
    print(f"生产 HEAD = {prod_head}")
    if prod_head != head:
        print(f"✗ 两端 sha 不一致（本地 {head} / 生产 {prod_head}）")
        return 1

    # ---- 6) 按改动范围处理部署动作 ----
    _banner("6/6 部署动作")
    files = [f for f in changed.splitlines() if f.strip()]
    touched_app = [f for f in files if f.startswith("app/")]
    touched_mig = [f for f in files if f.startswith("migrations/")]
    # 上一次发布若在第 6 步中途失败（例如脚本自身抛异常），代码已经 pull 了但
    # 部署标记没写、api 没重启。重跑本脚本时 changed 为空，若无这个条件就会
    # 误判「无需重启」，把半成品留到第二天。标记缺失 = 部署未收口，必须补完。
    mark_pending = not mark_before.startswith(prod_head_before)
    if mark_pending:
        print(f"上次部署未收口（标记 {mark_before!r} 未对齐 pull 前 HEAD "
              f"{prod_head_before}）→ 本轮补完重启")
    need_restart = bool(touched_app) or mark_pending
    if need_restart and not a.no_restart:
        print(f"{'app/ 有 ' + str(len(touched_app)) + ' 个文件变更' if touched_app else '补完上次未收口的部署'}"
              f" → 双重启 {SCHED_SVC} + {API_CONTAINER}")
        # N17 / CL-20261209-03：先等在途 minute_and_bars 收口，再重启 scheduler，
        # 避免把正在写的分钟线拦腰截断（12-08 事故：缺口 12 分钟）。
        _drain_minute_pipeline()
        _ssh(f"sudo systemctl restart {SCHED_SVC} && sleep 6 && "
             f"systemctl is-active {SCHED_SVC}")
        if a.emergency_skip_api:
            # M5：紧急修复通道。不隐式豁免，必须显式带这个 flag，且打印补登记要求。
            print(f"⚠ M5 紧急通道生效：跳过 {API_CONTAINER} 重启 → "
                  "常驻服务仍在跑上一次加载的旧代码")
            print("  必须在 24h 内在 ops.change_log 补登记并安排重启；"
                  "次日 09:00 一致性守卫 C4 会报 DRIFT")
        else:
            # ★ CL-20261113-02 + CL-20261226-25：重启前先抢冷、热两把 fetch 锁。
            # 嵌套 flock -x -w 600 阻塞到两把锁均空闲后，持双锁执行 docker restart，
            # 避免在途冷采集或热采集被误杀成 exit 137（12-26 02:20 热采集实证）。
            out = _ssh(
                _build_restart_cmd(API_CONTAINER),
                timeout=1500,
            ).strip()
            print(f"  {API_CONTAINER} restart（已先等 fetch 锁）-> {out}")
            st = _ssh(f"docker ps --filter name={API_CONTAINER} --format "
                      "'{{.Status}}'", check=False).strip()
            if "Up" not in st:
                print(f"✗ {API_CONTAINER} 重启后未处于 Up：{st!r}（立刻人工恢复）")
                return 2
            print(f"  {API_CONTAINER}: {st}")
    elif need_restart:
        print(f"需要重启但用了 --no-restart：**{API_CONTAINER} 与 {SCHED_SVC} "
              "可能在跑旧代码**，记得手动双重启")
    else:
        print("运行态与部署标记均已收口，无需重启服务")
    if touched_mig:
        print(f"⚠ migrations/ 有 {len(touched_mig)} 个新迁移，**未自动执行**：")
        for f in touched_mig:
            print(f"    docker exec -w /app -e PYTHONPATH=/app qhyc-api "
                  f"python scripts/db_apply_migrations.py --only {Path(f).name} --apply")

    # 部署标记：C5 用它判断「这次发布是否走完整个通道」。untracked，不影响 C3。
    # ★ CL-20261113-02 修订（多行历史）：旧版用 `> ` 覆盖单值，导致后续部署会把
    #   先前部署的时间戳抹掉——而部署窗口降级逻辑需要**历史**部署时间戳（例如
    #   00:30 那次双重启误杀的在途 fetch，若被新部署覆盖就重新被判严重）。
    #   现改为：当前部署写**首行**（C5 守卫读 `read_text().split()[0]` 取首 token
    #   = 首行 sha = 当前 HEAD，兼容不变），旧内容（含更早历史）整体下沉为历史行。
    #   ★ CL-20261209-11 修复边界 bug：旧版 `{ printf 新首行; cat 全部旧行; } | tail -n 41`
    #   在旧文件已满 41 行时 = 新1+旧41=42 行，tail-41 恰好丢掉**新首行**、留下旧首行，
    #   C5 永远漂移（实测 2026-12-09：旧 41 行，手写复现首行仍是 3dca22a）。
    #   正确做法：先把旧内容裁到 40 行（head -n 40），再 prepend 新首行 → 恒 41 行。
    _ssh(f"cd {PROD_REPO} && {{ printf '%s %s\\n' {head} \"$(date -u +%FT%TZ)\"; "
         f"head -n 40 {DEPLOY_MARK} 2>/dev/null; }} > {DEPLOY_MARK}.tmp "
         f"&& mv {DEPLOY_MARK}.tmp {DEPLOY_MARK}")
    print(f"部署标记 {DEPLOY_MARK} = {head}（首行；历史部署已下沉）")
    # CL-20261226-02 机制#1：把当前部署 SHA 同步到容器可读运行时目录，
    # 供回测 API capability_envelope 提供可信 git_sha（容器内无 .git/git 命令）。
    _ssh("printf '%s\\n' " + head +
         " > /home/ubuntu/qhyc_work/share/runtime/deployed.sha", check=False)
    print(f"\n✓ 发布完成：本地 = 生产 = GitHub = {head}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

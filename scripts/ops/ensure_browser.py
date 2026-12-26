#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""CL-20261226-31（细项 4B）：宿主 Chromium/Playwright 可用性自检与 npmmirror 自愈。

运行环境约定（L1 实证 2026-12-26）
--------------------------------
仓单浏览器抓取由宿主 systemd `qhyc-scheduler.service` 触发，解释器为宿主
`/home/ubuntu/qhyc_work/venv/bin/python`，`EnvironmentFile=qhyc.env` 提供
`PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright`；`qhyc-api` 容器内**没有**
playwright/patchright 包也没有 `/opt/ms-playwright`。因此：

* 本脚本在**宿主**运行，直接做二进制可执行位检查与真实浏览器冒烟；
* 结果原子写入 `/home/ubuntu/qhyc_work/share/runtime/browser_health.json`
  （即容器内 `/app/runtime/browser_health.json` 同源 bind mount），供容器内
  `DATA-WR-BROWSER-READY` 守卫读取；
* 探测/自愈后浏览器仍不可用 → **退出码非 0**（坑 #9：绝不让 `task_runner` 记假 success）。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

# 兼容容器/staging（文件在 scripts/ops/ 下）与临时路径试跑：优先按仓库结构向上找，
# 找不到 collect_warehouse_receipt.py 时回落生产仓库路径或 QHYC_REPO_ROOT。
def _find_repo_root() -> Path:
    env_root = os.environ.get("QHYC_REPO_ROOT")
    if env_root:
        return Path(env_root)
    p = Path(__file__).resolve()
    for parent in p.parents:
        if (parent / "scripts" / "collect_warehouse_receipt.py").is_file():
            return parent
    return Path("/Docker/qhyc")


REPO = _find_repo_root()
DEFAULT_OUT = "/home/ubuntu/qhyc_work/share/runtime/browser_health.json"
NPMMIRROR_PW_HOST = "https://cdn.npmmirror.com/binaries/playwright"

_BINARY_PATTERNS = (
    "chromium-*/chrome-linux64/chrome",
    "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
    "chromium-*/chrome-linux/chrome",  # 旧版目录结构兜底
)


def scan_binaries(root: str) -> list[dict]:
    """扫描浏览器目录下的可执行二进制（纯文件系统探测，不 import 浏览器包）。"""
    found: dict[str, dict] = {}
    for pat in _BINARY_PATTERNS:
        for path in sorted(glob.glob(os.path.join(root, pat))):
            rp = os.path.realpath(path)
            if rp in found:
                continue
            try:
                sz = os.path.getsize(path)
                is_exec = os.path.isfile(path) and os.access(path, os.X_OK)
            except OSError:
                sz, is_exec = 0, False
            found[rp] = {"path": rp, "size_bytes": int(sz), "executable": bool(is_exec)}
    return list(found.values())


def smoke_launch_persistent() -> tuple[bool, str]:
    """launch_persistent_context 起空页实测（与用户点名的验收方式一致）。"""
    t0 = time.perf_counter()
    try:
        from patchright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory(prefix="ensure_pw_ctx_") as td:
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(td, headless=True)
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto("about:blank")
                finally:
                    ctx.close()
        return True, f"ok in {time.perf_counter() - t0:.2f}s"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"


def consumer_browser_available(repo: Path) -> tuple[bool, str]:
    """直接调用真实消费方 collect_warehouse_receipt.browser_available()（防两张皮）。"""
    script = repo / "scripts" / "collect_warehouse_receipt.py"
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_wr_probe_mod", str(script))
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        ok = bool(mod.browser_available())
        return ok, f"consumer browser_available={ok}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:200]}"


def run_install(browser_root: str) -> tuple[int, str]:
    """从 npmmirror 镜像安装 patchright chromium（超时 15 分钟，返回真实 rc）。"""
    env = dict(os.environ)
    env["PLAYWRIGHT_BROWSERS_PATH"] = browser_root
    env.setdefault("PLAYWRIGHT_DOWNLOAD_HOST", NPMMIRROR_PW_HOST)
    p = subprocess.run([sys.executable, "-m", "patchright", "install", "chromium"],
                       capture_output=True, text=True, env=env, timeout=900)
    tail = ((p.stdout or "") + "\n" + (p.stderr or ""))[-1200:]
    return p.returncode, tail


def probe_all(repo: Path, browser_root: str) -> dict:
    binaries = scan_binaries(browser_root)
    binary_ok = any(b["executable"] and b["size_bytes"] > 1000000 for b in binaries)
    launch_ok, launch_msg = smoke_launch_persistent()
    cons_ok, cons_msg = consumer_browser_available(repo)
    return {
        "browser_root": browser_root,
        "binaries": binaries,
        "binary_ok": binary_ok,
        "launch_persistent_ok": launch_ok,
        "launch_msg": launch_msg,
        "consumer_browser_available": cons_ok,
        "consumer_msg": cons_msg,
        "ok": bool(binary_ok and launch_ok and cons_ok),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="只检测打印，不写状态文件也不安装")
    ap.add_argument("--no-install", action="store_true", help="写状态文件但不执行自动下载安装")
    ap.add_argument("--out", default=os.getenv("BROWSER_HEALTH_OUT", DEFAULT_OUT))
    args = ap.parse_args()

    browser_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")
    t0 = time.perf_counter()
    state = probe_all(REPO, browser_root)
    install_attempted = False
    install_rc = None
    install_tail = ""

    if not state["ok"] and not args.dry_run and not args.no_install:
        install_attempted = True
        print(f"[ensure_browser] 初次探测未通过({state['launch_msg']} / {state['consumer_msg']})，"
              f"尝试从 npmmirror 安装 chromium ……", flush=True)
        try:
            install_rc, install_tail = run_install(browser_root)
        except Exception as exc:  # noqa: BLE001
            install_rc = -1
            install_tail = f"{type(exc).__name__}: {str(exc)[:300]}"
        print(f"[ensure_browser] install rc={install_rc}", flush=True)
        state = probe_all(REPO, browser_root)  # 自愈后必须复测，严禁装完直接报绿

    state.update({
        "schema_version": 1,
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "checked_at_epoch": time.time(),
        "duration_sec": round(time.perf_counter() - t0, 2),
        "install_attempted": install_attempted,
        "install_rc": install_rc,
        "install_tail": install_tail[-400:],
    })

    if not args.dry_run:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(out.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(out)

    print(f"[ensure_browser] ok={state['ok']} binary_ok={state['binary_ok']} "
          f"launch_persistent_ok={state['launch_persistent_ok']} "
          f"consumer={state['consumer_browser_available']} root={browser_root} "
          f"install_attempted={install_attempted} dur={state['duration_sec']}s")
    return 0 if state["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""CL-20261216-18：OPS-AUTH-FAIL-CLOSED 不得把整改说明注释当密钥打包。

2026-12-16 实证：api.jsx 第 4 行整改说明注释含 ``VITE_API_KEY``，旧守卫用
朴素子串匹配 → block 守卫常驻 FAIL（每日 09:10 必红）。本测试钉死新判据：
只识别非注释代码中对构建环境变量的真实读取。
"""
from __future__ import annotations
from scripts.ops.guards.aggregate import guard_source

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_GUARD = _REPO / "scripts" / "ops" / "guard_invariants.py"
_API = _REPO / "web" / "src" / "api.jsx"


def _helper():
    """从守卫源码中取出纯函数并隔离执行，避免导入整个守卫模块。"""
    tree = ast.parse(guard_source())
    node = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_frontend_bundles_api_key"
    )
    module = ast.Module(body=[node], type_ignores=[])
    ns: dict = {}
    exec(compile(module, str(_GUARD), "exec"), ns)
    return ns["_frontend_bundles_api_key"]


def test_current_api_jsx_is_not_flagged():
    """CL-20261226-20：与守卫 _c_auth_fail_closed 同源环境分支契约（不靠 skip 充数）。

    守卫原注释已声明：web/src 只在镜像构建阶段存在，生产容器内该文件不存在时
    由 Dockerfile 断言兜底。测试同步该真实契约：源码环境断言 api.jsx 不被判违规；
    无源码的容器环境断言 Dockerfile 存在且无 VITE_API_KEY 构建期注入。
    """
    if _API.exists():
        assert not _helper()(_API.read_text(encoding="utf-8"))
    dk = _REPO / "Dockerfile"
    assert dk.exists(), "守卫兜底依赖的 Dockerfile 必须存在"
    dk_txt = dk.read_text(encoding="utf-8")
    assert "ARG VITE_API_KEY" not in dk_txt and "ENV VITE_API_KEY" not in dk_txt


def test_comment_only_mention_is_not_flagged():
    src = (
        "// 历史曾把 INTEGRATION_API_KEY 通过 VITE_API_KEY 构建注入\n"
        "/* import.meta.env.VITE_API_KEY 已移除 */\n"
        "const path = '/auth/login';\n"
    )
    assert not _helper()(src)


def test_real_dotenv_read_is_flagged():
    assert _helper()("const key = import.meta.env.VITE_API_KEY;\n")


def test_real_bracket_read_is_flagged():
    fn = _helper()
    for src in (
        "const k = import.meta.env['VITE_API_KEY'];",
        'const k = process.env["VITE_API_KEY"];',
    ):
        assert fn(src), src


def test_guard_uses_helper_not_substring():
    src = guard_source()
    fn = src.split("def _c_auth_fail_closed", 1)[1].split("\ndef ", 1)[0]
    assert "_frontend_bundles_api_key(wajs)" in fn
    assert '"VITE_API_KEY" in wajs' not in fn

# -*- coding: utf-8 -*-
"""CL-20261216-17：record_finish 必须按关键字传 payload（防记账路径回归）。

2026-12-16 实证：_continuous_gap_backfill_job 把 payload 当第 3 个位置参数，
但 record_finish(run_id, status, *, message, exit_code, payload) 第三参数是
keyword-only → 每次真补到缺口(n>0)就 TypeError，记账失败并留下 running 僵尸。
本测试用 AST 校验全文件所有 record_finish 调用的实参形状。
"""
from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
SCHED = _REPO / "app" / "scheduler.py"
REGISTRY = _REPO / "app" / "ops" / "task_registry.py"


def _fn_def() -> ast.FunctionDef:
    tree = ast.parse(REGISTRY.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "record_finish":
            return node
    raise AssertionError("record_finish 定义缺失")


def test_record_finish_signature_is_keyword_only():
    fn = _fn_def()
    args = fn.args.args
    assert [a.arg for a in args] == ["run_id", "status"], (
        "record_finish 前两个位置参数应固定为 run_id/status"
    )
    kwonly = {a.arg for a in fn.args.kwonlyargs}
    assert {"message", "exit_code", "payload"} <= kwonly


def test_no_record_finish_c_passes_positional_payload():
    """任何 record_finish 调用都不得出现第 3 个位置参数。"""
    tree = ast.parse(__import__("app.jobs.source_tree", fromlist=["read_scheduler_sources"]).read_scheduler_sources(_REPO))
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else (
                f.attr if isinstance(f, ast.Attribute) else "")
            if name == "record_finish" and len(node.args) > 2:
                bad.append(f"line {node.lineno}: {len(node.args)} positional args")
    assert not bad, "record_finish 传了>2个位置参数:\n" + "\n".join(bad)


def test_gap_backfill_job_uses_keyword_payload():
    """AST 校验：不依赖单行字符串/换行格式，且对所有分支调用统一生效（CL-20261226-20）。"""
    tree = ast.parse(__import__("app.jobs.source_tree", fromlist=["read_scheduler_sources"]).read_scheduler_sources(_REPO))
    fn_node = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_continuous_gap_backfill_job"
    )
    statuses: set[str] = set()
    for call in ast.walk(fn_node):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id == "record_finish"):
            continue
        assert len(call.args) <= 2, f"line {call.lineno}: 位置参数 >2"
        assert all(k.arg != "payload" or True for k in call.keywords)
        kw_names = {k.arg for k in call.keywords}
        assert "payload" in kw_names, f"line {call.lineno}: record_finish 未按关键字传 payload"
        for a in call.args[1:2]:
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                statuses.add(a.value)
    assert {"success", "failed"} <= statuses, f"状态分支不完整: {statuses}"

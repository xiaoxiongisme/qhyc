"""统一调度源码 / AST 扫描入口（纯 stdlib，零 DB 依赖）。

覆盖文件：`app/scheduler.py` + `app/jobs/*.py`（排除 `__init__.py` 与本模块自身）。
设计目标（第 3 批 S1）：
1. 守卫/测试不再绑死 `app/scheduler.py` 单文件路径；handler 或 JobDef 搬到任何
   `app/jobs/` 子模块后，读源码与 AST 断言仍然命中真实实现。
2. 统一 `add_job(..., id=...)` 与 `JobDef(..., job_id=...)` 两种声明形态的 AST 匹配，
   拒绝靠注释/字符串字面量伪造 `'id="xxx"'` 的假绿。
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterator

_EXCLUDE_NAMES = {"__init__.py", "source_tree.py"}


def default_root() -> Path:
    return Path(__file__).resolve().parents[2]


def scheduler_source_paths(root: Path | str | None = None) -> list[Path]:
    r = Path(root).resolve() if root is not None else default_root()
    out: list[Path] = []
    sched = r / "app" / "scheduler.py"
    if sched.is_file():
        out.append(sched)
    jobs_dir = r / "app" / "jobs"
    if jobs_dir.is_dir():
        for p in sorted(jobs_dir.glob("*.py")):
            if p.name not in _EXCLUDE_NAMES and p.is_file():
                out.append(p)
    return out


def read_scheduler_sources(root: Path | str | None = None) -> str:
    """拼接完整模块源码（整块拼接，结果仍是合法 Python 可 `ast.parse`）。"""
    return "\n\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in scheduler_source_paths(root)
    )


def iter_scheduler_trees(root: Path | str | None = None) -> Iterator[ast.Module]:
    for p in scheduler_source_paths(root):
        yield ast.parse(p.read_text(encoding="utf-8", errors="replace"), filename=str(p))


def _call_name(call: ast.Call) -> str:
    fn = call.func
    if isinstance(fn, ast.Attribute):
        return fn.attr
    if isinstance(fn, ast.Name):
        return fn.id
    return ""


def iter_job_declarations(root: Path | str | None = None, *, kinds: tuple[str, ...] = ("add_job", "JobDef")) -> list[ast.Call]:
    """返回所有 `add_job(...)` 与 `JobDef(...)` 的 AST Call 节点。"""
    out: list[ast.Call] = []
    for tree in iter_scheduler_trees(root):
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) in kinds:
                out.append(node)
    return out


def job_decl_id(call: ast.Call) -> str | None:
    name = _call_name(call)
    kws = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    key = "id" if name == "add_job" else ("job_id" if name == "JobDef" else None)
    val = kws.get(key) if key else None
    if val is None and name == "JobDef" and call.args:
        val = call.args[0]
    if isinstance(val, ast.Constant) and isinstance(val.value, str):
        return val.value
    return None


def find_job_declaration(root: Path | str | None, job_id: str) -> ast.Call | None:
    for call in iter_job_declarations(root):
        if job_decl_id(call) == job_id:
            return call
    return None


def count_job_declarations(root: Path | str | None, job_id: str, *, kinds: tuple[str, ...] = ("add_job", "JobDef")) -> int:
    return sum(1 for c in iter_job_declarations(root, kinds=kinds) if job_decl_id(c) == job_id)


def has_registered_job(root: Path | str | None, job_id: str) -> bool:
    return find_job_declaration(root, job_id) is not None


def find_function_def(root: Path | str | None, func_name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """在全部调度源文件里找顶层 FunctionDef（优先顶层，找不到再看嵌套）。"""
    trees = list(iter_scheduler_trees(root))
    for tree in trees:
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
                return node
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
                return node
    return None


def find_function_file(root: Path | str | None, func_name: str) -> Path | None:
    r = Path(root).resolve() if root is not None else default_root()
    for p in scheduler_source_paths(r):
        tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"), filename=str(p))
        if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func_name
               for n in tree.body):
            return p
    return None


def get_function_source(root: Path | str | None, func_name: str) -> str:
    """按 AST lineno/end_lineno 精确截取函数源码（含装饰器之外的 def 本体）。"""
    fn = find_function_def(root, func_name)
    if fn is None:
        return ""
    # 找到所属文件以精确按行切片
    for p in scheduler_source_paths(root):
        src = p.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(p))
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func_name \
                    and n.lineno == fn.lineno and getattr(n, "end_lineno", None) == fn.end_lineno:
                lines = src.splitlines()
                return "\n".join(lines[fn.lineno - 1: fn.end_lineno])
    return ""


def add_kwargs_of_decl(call: ast.Call) -> dict[str, ast.expr]:
    return {kw.arg: kw.value for kw in call.keywords if kw.arg}


def trigger_of_decl(call: ast.Call) -> ast.expr | None:
    """取作业触发器 AST：兼容 `add_job(trigger=...)` 关键字与 `JobDef(..., trigger, ...)` 位置参数。"""
    kws = add_kwargs_of_decl(call)
    if "trigger" in kws:
        return kws["trigger"]
    if _call_name(call) == "JobDef" and len(call.args) >= 3:
        return call.args[2]
    return None


def get_job_decl_source(root: Path | str | None, job_id: str) -> str:
    """返回匹配 job_id 的整个声明 Call 源码段（含 `sched.add_job` / `JobDef` 触发器实参）。"""
    r = Path(root).resolve() if root is not None else default_root()
    for p in scheduler_source_paths(r):
        src = p.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) in ("add_job", "JobDef"):
                if job_decl_id(node) == job_id:
                    return ast.get_source_segment(src, node) or ""
    return ""

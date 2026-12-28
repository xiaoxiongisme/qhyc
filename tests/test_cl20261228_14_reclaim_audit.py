# -*- coding: utf-8 -*-
"""CL-20261228-14：审计区分实时裁切与 3 天窗口幂等重采，不放宽实时上限。"""
from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def test_collect_all_tags_full_window_mode():
    src = (_REPO / "app/ingest/minute_collector.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if (isinstance(k, ast.Constant) and k.value == "full_window"
                        and isinstance(v, ast.Call)
                        and isinstance(v.func, ast.Name)
                        and v.func.id == "bool"):
                    found = True
    assert found, "collect_all 未在审计 extra 标记 full_window 模式"


def test_replay_guard_keeps_realtime_limit():
    src = (_REPO / "scripts/ops/guards/ops.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.parse(src).body
              if isinstance(n, ast.FunctionDef)
              and n.name == "_c_l0_replay_bounded")
    seg = ast.get_source_segment(src, fn) or ""
    assert "extra->>'full_window' = 'true'" in seg
    assert "limit + 5" in seg
    assert "1023 + 5" in seg

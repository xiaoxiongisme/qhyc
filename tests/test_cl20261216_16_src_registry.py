"""CL-20261216-16：回补脚本 src 必须在合成器源登记表（防合成链回归）。

2026-12-16 实证：backfill_continuous_gaps.py 写入
src=backfill_continuous_from_main 到 continuous 层，却未登记到 synthesizer 的
终点源白名单，assert_registered_srcs fail-loud 使 cron_fetch_1min 连续 13 次
rc=1，L1/L2 bar 增量合成整体阻断。本测试用 AST 与源码文本双重钉死契约。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYNTH = ROOT / "app" / "ingest" / "synthesizer.py"
BACKFILL = ROOT / "scripts" / "ops" / "backfill_continuous_gaps.py"


def _src_constant():
    import ast
    tree = ast.parse(BACKFILL.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "SRC" and isinstance(node.value, ast.Constant):
                    return str(node.value.value)
    raise AssertionError("backfill_continuous_gaps.py 缺少 SRC 常量")


def test_backfill_src_registered_as_end_labeled():
    src = _src_constant()
    assert src == "backfill_continuous_from_main", src
    synth = SYNTH.read_text(encoding="utf-8")
    start = synth.index("_SESSION_END_LABELED_SRCS")
    end = synth.index("]", start)
    needle = chr(34) + src + chr(34)
    assert needle in synth[start:end], (
        f"{src} 未登记到 _SESSION_END_LABELED_SRCS，合成链会 fail-loud")


def test_backfill_header_declares_end_label():
    txt = BACKFILL.read_text(encoding="utf-8")
    assert "终点" in txt[:1500], "回补脚本头注释必须声明 ts=bar 终点约定"

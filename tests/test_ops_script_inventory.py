"""G-4 `scripts/ops` 四象限可达性清单一致性测试（纯文件检查，不连 DB、不启 Docker）。"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OPS = ROOT / "scripts" / "ops"
README = OPS / "README.md"
_ROW = re.compile(r"^\|\s*`([^`]+\.py|[^`]+\.sh)`\s*\|\s*(Q[1-4])\s*\|(.*)\|$", re.M)


def _parse_manifest():
    text = README.read_text(encoding="utf-8")
    entries = _ROW.findall(text)
    assert entries, "README 未解析到任何象限表行"
    out = {}
    for fn, q, note in entries:
        assert fn not in out, f"清单重复登记: {fn}"
        assert note.strip(), f"清单缺少依据说明: {fn}"
        out[fn] = q
    return out


def test_every_top_level_ops_script_classified_once():
    manifest = _parse_manifest()
    on_disk_top = {p.name for p in OPS.iterdir()
                   if p.is_file() and p.suffix in (".py", ".sh") and p.name != "__init__.py"}
    q3_files = {fn for fn, q in manifest.items() if q == "Q3"}
    assert set(manifest) == on_disk_top | q3_files
    for fn, q in manifest.items():
        if q in ("Q1", "Q2"):
            assert (OPS / fn).is_file(), f"{q} 文件必须在 scripts/ops/ 原位存在: {fn}"
            assert not (OPS / "attic" / fn).exists(), f"{fn} 不应重复出现在 attic"
        elif q == "Q3":
            assert (OPS / "attic" / fn).is_file(), f"Q3 文件必须已移入 attic: {fn}"
            assert not (OPS / fn).exists(), f"Q3 文件不得留在顶层: {fn}"
        else:
            raise AssertionError(f"Q4 条目应直接删除而非留在清单: {fn}")


def test_dr_script_never_moved_to_attic():
    manifest = _parse_manifest()
    assert manifest.get("dr_restore_drill.sh") in ("Q1", "Q2")
    assert (OPS / "dr_restore_drill.sh").is_file()


def test_attic_scripts_syntax_and_repo_root_depth():
    # repair_index_layer.py 原用 parents[2]，移入 scripts/ops/attic/ 后必须为 parents[3]
    rp = OPS / "attic" / "repair_index_layer.py"
    txt = rp.read_text(encoding="utf-8")
    assert "parents[3]" in txt and "./scripts" not in txt
    for p in list(OPS.glob("*.py")) + list((OPS / "attic").glob("*.py")):
        ast.parse(p.read_text(encoding="utf-8"), filename=str(p))

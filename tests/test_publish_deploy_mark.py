# -*- coding: utf-8 -*-
"""CL-20261226-203：publish.py 部署标记误判修复与 OPS-DEPLOY-MARK-HEAD 守卫回归测试。

纯 stdlib unittest（本地无 pytest/sqlalchemy 亦可运行，staging/生产 pytest 同样执行）。
"""
from __future__ import annotations

import ast
import importlib.util
import sys
import types
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "qhyc_publish_dm_test", _REPO / "scripts" / "ops" / "publish.py")
pub = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = pub
_SPEC.loader.exec_module(pub)

H1 = "cb526f2a067ed71ebd9856bf14c5f04be63f03a7"
H2 = "ad494065844353ec4246f0539cbb04756485621b"


def _load_guard_func():
    """在最小包环境中加载真实 ops_alert.py 并返回 _c_deploy_mark_head 函数对象。"""
    pkg_root = "_fake_guards_pkg_dm"
    for name in (pkg_root, f"{pkg_root}.common"):
        sys.modules.pop(name, None)
    pkg = types.ModuleType(pkg_root)
    pkg.__path__ = [str(_REPO / "scripts" / "ops" / "guards")]
    common = types.ModuleType(f"{pkg_root}.common")
    names = [
        "Ctx", "_REPO_ROOT", "_COMPRESS_TARGETS", "_L0_SESSION_DAY_SQL", "_sh_day_utc_bounds",
        "_hkey", "_resolve_repo_path", "_fire_weekdays", "_load_script_module", "_is_mpr_delivery_exit",
        "_load_main_contract_infer", "_l0_session_day", "_5m_switch", "_repo_src", "_5m_fn",
        "_5m_calls", "_5m_src", "_intraday_gap_ok", "_weights_src", "_vetoed_weight_models",
        "_frontend_bundles_api_key", "_plf_clean_state", "_plf_src", "_FIVE_MIN_ROOT",
    ]
    common.__all__ = names  # type: ignore[attr-defined]
    for n in names:
        setattr(common, n, None)
    common.Ctx = type("Ctx", (), {})

    def _load_script_module(name, relpath):
        spec = importlib.util.spec_from_file_location(name, _REPO / relpath)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        return mod

    common._load_script_module = _load_script_module
    sys.modules[pkg_root] = pkg
    sys.modules[f"{pkg_root}.common"] = common

    mod_path = _REPO / "scripts" / "ops" / "guards" / "ops_alert.py"
    spec = importlib.util.spec_from_file_location(
        f"{pkg_root}.ops_alert", mod_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod._c_deploy_mark_head


class TestDeployMarkParsing(unittest.TestCase):
    def test_parse_mark_sha_extracts_first_token_only(self):
        self.assertEqual(pub._parse_mark_sha(f"{H1} 2026-12-26T15:06:43Z\nold 1\n"), H1)
        self.assertEqual(pub._parse_mark_sha(H1 + "\n"), H1)
        self.assertEqual(pub._parse_mark_sha("   \n"), "")
        self.assertEqual(pub._parse_mark_sha(""), "")

    def test_timestamped_mark_line_no_longer_false_pending(self):
        # 原 bug：mark_before='cb526f2 2026-12-26T15:06:43Z' 直接前缀匹配裸 SHA → 恒 True
        self.assertFalse(pub._is_deploy_mark_pending(f"{H1} 2026-12-26T15:06:43Z\n", H1))

    def test_legacy_short_marks_accepted_against_full_head(self):
        # 历史遗留的 7 位本地短 SHA / 7 vs 8 位伸缩，首 token 化后仍视为已收口
        self.assertFalse(pub._is_deploy_mark_pending(f"{H1[:7]} 2026-12-26T15:06:43Z\n", H1))
        self.assertFalse(pub._is_deploy_mark_pending(f"{H2[:7]} ts\n", H2))

    def test_genuine_unclosed_mark_returns_pending(self):
        self.assertTrue(pub._is_deploy_mark_pending(f"{H1} 2026-12-26T15:06:43Z\n", H2))
        self.assertTrue(pub._is_deploy_mark_pending("", H1))
        self.assertTrue(pub._is_deploy_mark_pending(f"{H1}\n", ""))


class TestDeployMarkContractsAndGuard(unittest.TestCase):
    def test_publish_source_ast_writes_head_full_not_short_head(self):
        tree = ast.parse((_REPO / "scripts" / "ops" / "publish.py").read_text(encoding="utf-8"))
        printf_names = set()
        deployed_sha_calls = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                consts = "".join(v.value for v in node.values
                                 if isinstance(v, ast.Constant) and isinstance(v.value, str))
                if "printf" in consts:
                    printf_names |= {v.value.id for v in node.values
                                     if isinstance(v, ast.FormattedValue)
                                     and isinstance(v.value, ast.Name)}
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_ssh":
                call_src = ast.dump(node)
                if "deployed.sha" in call_src:
                    deployed_sha_calls += 1
                    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                    self.assertIn("head_full", names)
                    self.assertNotIn("head", names - {"head_full"})
        self.assertIn("head_full", printf_names)
        self.assertNotIn("head", printf_names)
        self.assertGreaterEqual(deployed_sha_calls, 1)

    def test_real_guard_function_passes_and_checks_behavior(self):
        fn = _load_guard_func()
        ok, label, obs, detail = fn(None)
        self.assertTrue(ok, f"guard failed: {detail} / obs={obs}")
        self.assertIn("behav_ok=True", obs)
        self.assertIn("ast_head_full=True", obs)
        self.assertIn("head -n 40", label)


if __name__ == "__main__":
    unittest.main()

"""policy_tool_diff: unmapped/missing/absent-by-design + suggestions.

Fixture-driven, stdlib unittest only, no Hermes, no network. The
real policy.json is also checked: every Mayo plugin tool must be
mapped (an unmapped Mayo tool would be denied by its own policy).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "policy_tool_diff.py"
_spec = importlib.util.spec_from_file_location("policy_tool_diff", _SCRIPT)
diff_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(diff_mod)

_POLICY = {
    "read_file": "read",
    "terminal": "shell",
    "cronjob_manage": "spin",
    "mcp__ambient_browser__browser_open": "send",
}


class SuggestTierTest(unittest.TestCase):
    def test_conservative_suggestions(self):
        cases = {
            "delete_everything": "delete",
            "pay_invoice": "purchase",
            "send_email_now": "send",
            "run_shell_command": "shell",
            "browser_click_thing": "send",
            "create_schedule": "spin",
            "get_weather": "read",
            "frobnicate": "unknown (keep deny)",
        }
        for name, tier in cases.items():
            self.assertEqual(diff_mod.suggest_tier(name)[0], tier, name)

    def test_read_suggestion_says_verify_first(self):
        _, why = diff_mod.suggest_tier("list_things")
        self.assertIn("verify", why)


class DiffTest(unittest.TestCase):
    def test_unmapped_missing_and_absent_by_design(self):
        inventory = {"read_file", "terminal", "memory", "new_send_tool"}
        report = diff_mod.diff(_POLICY, inventory)
        self.assertEqual([u["tool"] for u in report["unmapped"]], ["new_send_tool"])
        self.assertEqual(report["unmapped"][0]["suggested_tier"], "send")
        self.assertEqual([a["tool"] for a in report["absent_by_design"]], ["memory"])
        self.assertEqual(
            {m["tool"] for m in report["missing_from_inventory"]},
            {"cronjob_manage", "mcp__ambient_browser__browser_open"},
        )

    def test_parse_inventory_formats(self):
        self.assertEqual(
            diff_mod.parse_inventory("a_tool\n# comment\nb_tool\n"),
            {"a_tool", "b_tool"},
        )
        self.assertEqual(
            diff_mod.parse_inventory('["a_tool", "b_tool"]'),
            {"a_tool", "b_tool"},
        )
        self.assertEqual(diff_mod.parse_inventory('{"a_tool": "read"}'), {"a_tool"})

    def test_real_policy_maps_every_mayo_tool(self):
        policy = diff_mod.load_policy(diff_mod.DEFAULT_POLICY)
        mayo_tools = diff_mod.mayo_plugin_tools(diff_mod.ROOT)
        self.assertTrue(mayo_tools)
        self.assertEqual(mayo_tools - set(policy), set())
        # Explicitly mapped in observe 0.3.18, never auto-approved.
        self.assertEqual(policy["send_message"], "send")
        self.assertEqual(policy["cronjob"], policy["cronjob_manage"])
        self.assertEqual(policy["process"], policy["process_manage"])


class ScanHermesSrcTest(unittest.TestCase):
    def test_only_register_calls_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp) / "tools"
            tools.mkdir()
            (tools / "x.py").write_text(
                'registry.register(\n    name="real_tool",\n'
                '    toolset="general",\n)\n'
                'PROFILE = ContextProfile(name="general")\n'
                'other.register(name="second_tool")\n'
            )
            self.assertEqual(
                diff_mod.scan_hermes_src(Path(tmp)),
                {"real_tool", "second_tool"},
            )


class CliTest(unittest.TestCase):
    def _run(self, inventory_text: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(json.dumps({"tools": _POLICY}))
            inv_path = Path(tmp) / "inventory.txt"
            inv_path.write_text(inventory_text)
            return subprocess.run(
                [
                    sys.executable,
                    str(_SCRIPT),
                    "--policy",
                    str(policy_path),
                    "--inventory",
                    str(inv_path),
                    "--no-mayo-tools",
                ],
                capture_output=True,
                text=True,
            )

    def test_exit_2_when_unmapped(self):
        result = self._run("read_file\nbrand_new_tool\n")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("UNMAPPED (1)", result.stdout)
        self.assertIn("brand_new_tool", result.stdout)

    def test_exit_0_when_all_mapped(self):
        result = self._run("read_file\nterminal\ncronjob_manage\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("UNMAPPED: none", result.stdout)


if __name__ == "__main__":
    unittest.main()

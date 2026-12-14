"""Unit tests (mayo-observe 0.3.8) — the tool_describe middle path.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Background (diagnosis from read-only live evidence, the host DB):
287 `tool_describe` denies, 272 sessions, max 2/session (257x exactly
1x, a once-per-session reflex, not a loop); 65x the FIRST call of a
session; 197/287 within the first 3 decisions; 900/931 requested
names were registered tools. Root: `tool_describe` is a Hermes core
bridge tool (core description: 'Required before tool_call if a tool's
parameters are unknown') while `tool_search` only gives a 500-char
truncated description + required arguments — that designed two-step
flow was cut by observe as an 'unknown tool'.

Tested (the middle path, NOT a free allow):
(a) allow ONLY when `names` holds 1-10 tool names already
    registered in policy.json (read tier);
(b) deny fail-closed when: no `names` / empty `names` / not a list /
    >10 names / an unknown name — with a reason pointing at
    `tool_search`;
(c) other unknown tools STILL deny (the guard is not weakened);
(d) the argument map + policy counts + the session-prompt anchor
    carry the new rule.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-r7q1-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
if not _PKG.exists():
    os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mayo_observe import policy as policy_mod  # noqa: E402

POLICY_JSON = _PLUGIN_SRC / "policy.json"
HOME = "/home/user"

# The names the agent MOST OFTEN requested via live tool_describe
# (counter from a backup-API state.db copy, 301 calls):
# memory_recall 73, browser_open 61, mayo_task_checkpoint 60,
# browser_read 58, mayo_gates_check 55, browser_wait 54.
TOP_LIVE_NAMES = [
    "memory_recall",
    "mcp__ambient_browser__browser_open",
    "mayo_task_checkpoint",
    "mcp__ambient_browser__browser_read",
    "mayo_gates_check",
    "mcp__ambient_browser__browser_wait",
]


def _policy():
    return policy_mod.Policy(POLICY_JSON, home=HOME)


class DescribeBoundedAllowTest(unittest.TestCase):
    def setUp(self):
        self.pol = _policy()

    def test_single_known_name_allows(self):
        for name in TOP_LIVE_NAMES:
            with self.subTest(name=name):
                v = self.pol.classify("tool_describe", {"names": [name]})
                self.assertEqual(v["decision"], "allow", v)
                self.assertEqual(v["tier"], "read", v)

    def test_batch_known_names_allows(self):
        v = self.pol.classify("tool_describe", {"names": TOP_LIVE_NAMES})
        self.assertEqual(v["decision"], "allow", v)
        self.assertIn("6 registered names", v["reason"], v)

    def test_ten_names_is_max_and_allows(self):
        tools = sorted(json.loads(POLICY_JSON.read_text())["tools"])[:10]
        v = self.pol.classify("tool_describe", {"names": tools})
        self.assertEqual(v["decision"], "allow", v)

    def test_single_string_name_is_one_name(self):
        # Core accepts one string as one name
        # (bridge schema: 'A single string is accepted').
        v = self.pol.classify("tool_describe", {"names": "read_file"})
        self.assertEqual(v["decision"], "allow", v)

    def test_duplicate_known_names_allow(self):
        v = self.pol.classify("tool_describe", {"names": ["read_file", "read_file"]})
        self.assertEqual(v["decision"], "allow", v)


class DescribeDenyTest(unittest.TestCase):
    def setUp(self):
        self.pol = _policy()

    def test_unknown_name_denies_with_search_redirect(self):
        # A bare `browser_vault`: the name MOST OFTEN correctly refused
        # (9x live) — not a registered tool (only the browser_vault_*
        # family exists).
        for bad in (
            ["browser_vault"],
            ["mcp__ambient_browser__browser_close"],
            ["mayo_executor__mayo_task_checkpoint"],
            ["browser_open"],
        ):
            with self.subTest(bad=bad):
                v = self.pol.classify("tool_describe", {"names": bad})
                self.assertEqual(v["decision"], "deny", v)
                self.assertIn("tool_search", v["reason"], v)
                self.assertIn(bad[0], v["reason"], v)

    def test_mixed_known_and_unknown_denies(self):
        v = self.pol.classify(
            "tool_describe",
            {"names": ["read_file", "memory_recall", "browser_vault"]},
        )
        self.assertEqual(v["decision"], "deny", v)
        self.assertIn("browser_vault", v["reason"], v)
        self.assertNotIn("read_file", v["reason"], v)

    def test_missing_or_empty_names_denies(self):
        for args in ({}, {"names": []}, {"names": None}):
            with self.subTest(args=args):
                v = self.pol.classify("tool_describe", args)
                self.assertEqual(v["decision"], "deny", v)
                self.assertIn("tool_search", v["reason"], v)

    def test_non_list_names_denies(self):
        for args in ({"names": 123}, {"names": {"read_file": True}}):
            with self.subTest(args=args):
                v = self.pol.classify("tool_describe", args)
                self.assertEqual(v["decision"], "deny", v)

    def test_non_string_item_denies(self):
        v = self.pol.classify("tool_describe", {"names": ["read_file", 123]})
        self.assertEqual(v["decision"], "deny", v)

    def test_more_than_ten_names_denies(self):
        tools = sorted(json.loads(POLICY_JSON.read_text())["tools"])[:11]
        self.assertEqual(len(tools), 11)
        v = self.pol.classify("tool_describe", {"names": tools})
        self.assertEqual(v["decision"], "deny", v)
        self.assertIn("10", v["reason"], v)

    def test_deny_reason_names_unknown_tools(self):
        v = self.pol.classify(
            "tool_describe",
            {"names": ["nope_a", "nope_b", "nope_c", "nope_d"]},
        )
        self.assertEqual(v["decision"], "deny", v)
        self.assertIn("nope_a", v["reason"], v)
        self.assertIn("+1 more", v["reason"], v)


class DescribeRegistryTest(unittest.TestCase):
    def test_policy_registers_tool_describe_as_read(self):
        tools = json.loads(POLICY_JSON.read_text())["tools"]
        self.assertEqual(tools.get("tool_describe"), "read")
        # 150 in; 151 since the fold (the mayo_grant_resolve pin,
        # executor 0.1.13, write_local tier); 142 since Tier 1+2
        # (-11 old names + data_status + routing_status).
        self.assertEqual(len(tools), 148)

    def test_known_args_map_has_names_only(self):
        self.assertEqual(
            policy_mod._TOOL_KNOWN_ARGS.get("tool_describe"),
            frozenset({"names"}),
        )

    def test_describe_is_not_in_plugin_tables(self):
        # tool_describe is a Hermes CORE tool (bridge), not a Mayo
        # plugin tool — it must not enter PLUGIN_ALL (the
        # test_no_registered_tool_missing_from_tables pin compares
        # PLUGIN_ALL with plugin.yaml provides_tools).
        from test_r5_a2c_observe_fix import PLUGIN_ALL

        self.assertNotIn("tool_describe", PLUGIN_ALL)

    def test_stray_args_do_not_change_describe_verdict(self):
        # Stray arguments that are not `names` must not change the
        # verdict — classify({}) and classify(stray) both deny.
        pol = _policy()
        base = pol.classify("tool_describe", {})
        stray = pol.classify(
            "tool_describe",
            {
                "path": "/home/user/.hermes/state.db",
                "command": "rm -rf /",
                "code": "rm -rf /",
                "script": "rm -rf /",
            },
        )
        self.assertEqual(base["decision"], stray["decision"])
        self.assertEqual(base["decision"], "deny")


class DescribeAnchorTest(unittest.TestCase):
    def test_anchor_teaches_search_first(self):
        from mayo_observe import _OBSERVE_ANCHOR

        self.assertIn("tool_search", _OBSERVE_ANCHOR)
        self.assertIn("tool_describe", _OBSERVE_ANCHOR)
        self.assertIn("do NOT call tool_describe", _OBSERVE_ANCHOR)
        self.assertIn("max 10", _OBSERVE_ANCHOR)
        self.assertIn("parameter schema", _OBSERVE_ANCHOR)


class UnknownToolStillDenyTest(unittest.TestCase):
    def test_other_unknown_tools_still_deny(self):
        pol = _policy()
        for name in (
            "some_random_tool",
            "social_search",
            "core_phase2",
            "mcp__mayo_social_search__social_list",
        ):
            with self.subTest(name=name):
                v = pol.classify(name, {"query": "x"})
                self.assertEqual(v["decision"], "deny", v)
                self.assertEqual(v["tier"], "unknown", v)


if __name__ == "__main__":
    unittest.main()

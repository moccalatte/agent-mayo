"""Unit tests - (mayo-observe 0.3.5) — stdlib unittest.

Run from the plugin dir:
    python3 -m unittest discover -s tests -v

Background: Phase A X 15:17 WIB — the agent tried
mcp__ambient_browser__browser_cdp_click 1x and was BLOCKED fail-closed
("unknown tool") because that MCP v1.4.1 tool was not registered in
policy.json or _TOOL_KNOWN_ARGS. The same systemic audit found
browser_login_status (v1.3.8) also missing from both maps, plus two
unmapped schema args (browser_type.confirm_not_posted,
browser_human_type.field_hint + confirm_not_posted).

Tested:
(a) cdp_click is allowed (not deny/ask) with full and with minimal
    args, write_local tier;
(b) every audited tool is allowed with the right tier, and the audit
    table of 23 MCP v1.4.1 tools is pinned against BOTH maps (tier +
    arguments exactly matching the MCP cache schema
    ~/.hermes/profiles/mayo/cache/mcp_schema_cache.json, server
    ambient_browser, cross-checked against the live handler
    ~/dev/ambient-browser/ambient-browser-mcp.py v1.4.1
    md5 bc74fda6813349ed05020848fc33ecbf);
(c) unknown tools STILL fail closed (deny), including similar but
    nonexistent MCP names — the guard is not weakened.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-observe-test-"))
_PKG = _TMP / "mayo_observe"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_observe import policy as policy_mod  # noqa: E402

# Audit table of 23 MCP ambient-browser v1.4.1 tools — NAME -> (tier, args).
# Source: the host MCP cache schema +
# the live tool_browser_* handlers in ambient-browser-mcp.py. When MCP
# bumps version and adds a tool/arg, this test FAILS deliberately:
# register the new tool in policy.json + _TOOL_KNOWN_ARGS (with a tier
# proven from its risk), then update this table — never let a new
# tool fail closed silently like cdp_click/login_status did.
MCP_V141 = {
    "mcp__ambient_browser__browser_open": (
        "read",
        frozenset({"url"}),
    ),
    "mcp__ambient_browser__browser_login_status": (
        "read",
        frozenset({"wait_s"}),
    ),
    "mcp__ambient_browser__browser_wait": (
        "read",
        frozenset({"selector", "timeout_s"}),
    ),
    "mcp__ambient_browser__browser_scroll": (
        "read",
        frozenset({"times", "pause_s"}),
    ),
    "mcp__ambient_browser__browser_scroll_to_end": (
        "read",
        frozenset({"max_scrolls", "stall_rounds", "pause_s"}),
    ),
    "mcp__ambient_browser__browser_click_post": (
        "read",
        frozenset({"index"}),
    ),
    "mcp__ambient_browser__browser_read_replies": (
        "read",
        frozenset({"max_replies", "expand_rounds"}),
    ),
    "mcp__ambient_browser__browser_read": (
        "read",
        frozenset({"max_chars"}),
    ),
    "mcp__ambient_browser__browser_safe_collect": (
        "read",
        frozenset({"max_items", "scroll_rounds", "pause_s", "url", "force_expand"}),
    ),
    "mcp__ambient_browser__browser_safe_mode": (
        "read",
        frozenset({"set"}),
    ),
    "mcp__ambient_browser__browser_locate": (
        "read",
        frozenset({"text", "selector"}),
    ),
    "mcp__ambient_browser__browser_screenshot": (
        "read",
        frozenset({"dry_run"}),
    ),
    "mcp__ambient_browser__browser_click": (
        "write_local",
        frozenset({"text"}),
    ),
    "mcp__ambient_browser__browser_cdp_click": (
        "write_local",
        frozenset({"viewport_x", "viewport_y", "clicks", "dry_run"}),
    ),
    "mcp__ambient_browser__browser_type": (
        "write_local",
        frozenset({"text", "selector", "submit", "confirm_not_posted"}),
    ),
    "mcp__ambient_browser__browser_back": ("read", frozenset()),
    "mcp__ambient_browser__browser_point": (
        "read",
        frozenset({"selector"}),
    ),
    "mcp__ambient_browser__browser_human_click": (
        "write_local",
        frozenset({"selector", "x", "y", "dry_run"}),
    ),
    "mcp__ambient_browser__browser_human_scroll": (
        "write_local",
        frozenset({"direction", "n", "dry_run"}),
    ),
    "mcp__ambient_browser__browser_human_type": (
        "write_local",
        frozenset({"text", "submit", "field_hint", "confirm_not_posted", "dry_run"}),
    ),
    "mcp__ambient_browser__browser_key": (
        "write_local",
        frozenset({"key", "dry_run"}),
    ),
    "mcp__ambient_browser__browser_list_tabs": ("read", frozenset()),
    "mcp__ambient_browser__browser_done": ("read", frozenset()),
}

# Dummy value per argument for classify — shape only, not behaviour.
_STR_ARGS = {"url", "text", "selector", "key", "direction", "field_hint"}
_BOOL_ARGS = {"dry_run", "submit", "force_expand", "set", "confirm_not_posted"}


def _sample_args(arg_names):
    out = {}
    for name in arg_names:
        if name in _STR_ARGS:
            out[name] = "x"
        elif name in _BOOL_ARGS:
            out[name] = True
        else:
            out[name] = 1
    return out


class R5A2bCdpClickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mo-r5a2b-"))
        self.home = self.tmp / "home"
        (self.home / ".hermes" / "profiles" / "mayo" / "workspace").mkdir(parents=True)
        self.policy = policy_mod.Policy(_PLUGIN_SRC / "policy.json", home=self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # (a) cdp_click di-allow -------------------------------------------
    def test_cdp_click_allow_full_args(self):
        v = self.policy.classify(
            "mcp__ambient_browser__browser_cdp_click",
            {"viewport_x": 640, "viewport_y": 120, "clicks": 1, "dry_run": False},
        )
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_cdp_click_allow_minimal_args(self):
        # Only the required args (viewport_x + viewport_y, per MCP schema).
        v = self.policy.classify(
            "mcp__ambient_browser__browser_cdp_click",
            {"viewport_x": 640, "viewport_y": 120},
        )
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_cdp_click_allow_dry_run(self):
        v = self.policy.classify(
            "mcp__ambient_browser__browser_cdp_click",
            {"viewport_x": 10, "viewport_y": 10, "dry_run": True},
        )
        self.assertEqual(v["decision"], "allow", v)

    def test_cdp_click_stray_sensitive_arg_ignored(self):
        # An arg that is not a tool argument does not change the verdict.
        base = self.policy.classify(
            "mcp__ambient_browser__browser_cdp_click",
            {"viewport_x": 640, "viewport_y": 120},
        )
        stray = self.policy.classify(
            "mcp__ambient_browser__browser_cdp_click",
            {
                "viewport_x": 640,
                "viewport_y": 120,
                "path": str(self.home / ".hermes" / "state.db"),
            },
        )
        self.assertEqual(base["decision"], stray["decision"])

    # (b) audit 23 tool -------------------------------------------------
    def test_login_status_allow_read(self):
        v = self.policy.classify(
            "mcp__ambient_browser__browser_login_status", {"wait_s": 15}
        )
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "read", v)

    def test_type_confirm_not_posted_allow(self):
        v = self.policy.classify(
            "mcp__ambient_browser__browser_type",
            {"text": "halo", "confirm_not_posted": True},
        )
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_human_type_new_args_allow(self):
        v = self.policy.classify(
            "mcp__ambient_browser__browser_human_type",
            {
                "text": "halo",
                "field_hint": "Tulis balasan",
                "confirm_not_posted": True,
                "dry_run": False,
            },
        )
        self.assertEqual(v["decision"], "allow", v)
        self.assertEqual(v["tier"], "write_local", v)

    def test_audit_table_has_23_mcp_tools(self):
        self.assertEqual(len(MCP_V141), 23)

    def test_audit_table_matches_policy_json_tiers(self):
        tools = json.loads((_PLUGIN_SRC / "policy.json").read_text())["tools"]
        for name, (tier, _args) in MCP_V141.items():
            self.assertIn(name, tools, name)
            self.assertEqual(tools[name], tier, name)

    def test_audit_table_matches_known_args_map(self):
        for name, (_tier, args) in MCP_V141.items():
            mapped = policy_mod._TOOL_KNOWN_ARGS.get(name)
            self.assertIsNotNone(mapped, name)
            self.assertEqual(set(mapped), set(args), name)

    def test_all_23_mcp_tools_allow_with_correct_tier(self):
        for name, (tier, args) in sorted(MCP_V141.items()):
            v = self.policy.classify(name, _sample_args(args))
            self.assertEqual(v["decision"], "allow", f"{name}: {v}")
            self.assertEqual(v["tier"], tier, f"{name}: {v}")

    # (c) unknown tool TETAP fail-closed --------------------------------
    def test_unknown_tool_still_deny(self):
        for name in (
            "mcp__ambient_browser__browser_nonexistent",
            "mcp__ambient_browser__browser_cdp_double_click",
            "browser_cdp_click",
            "some_random_tool",
        ):
            v = self.policy.classify(name, {"viewport_x": 1, "viewport_y": 1})
            self.assertEqual(v["decision"], "deny", f"{name}: {v}")
            self.assertEqual(v["tier"], "unknown", f"{name}: {v}")

    def test_unknown_tool_deny_even_with_sensitive_args(self):
        v = self.policy.classify(
            "mcp__ambient_browser__browser_zzz",
            {"path": str(self.home / ".hermes" / "state.db")},
        )
        self.assertEqual(v["decision"], "deny", v)


if __name__ == "__main__":
    unittest.main()

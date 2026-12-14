"""Unit tests for the Social Search part of mayo-data.

What is tested: registration (9 tools, the anchor, both hooks, and
the modules.social switch disabling only the social part) and that
data_status(subsystem=social) only checks file existence without
reading any DB. The MCP server itself is a separate process and is
not touched here. Run from the plugin directory:
  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN))

# Load plugin package under a synthetic importable name (dir name has
# a hyphen, so plain `import mayo-data` is impossible) — the same
# pattern as the mayo-corpus tests / mayo-data test_integration.
spec = importlib.util.spec_from_file_location(
    "mayo_data",
    _PLUGIN / "__init__.py",
    submodule_search_locations=[str(_PLUGIN)],
)
mayo_data = importlib.util.module_from_spec(spec)
sys.modules["mayo_data"] = mayo_data
spec.loader.exec_module(mayo_data)


class FakeCtx:
    """Ctx Hermes minimal: get_config + register_tool +
    register_system_prompt_section + register_hook."""

    def __init__(self, config=None):
        self.config = config or {}
        self.tools = {}
        self.anchors = {}
        self.hooks = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_tool(self, name, toolset, schema, handler):
        self.tools[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
        }

    def register_system_prompt_section(self, name, text):
        self.anchors[name] = text

    def register_hook(self, name, handler):
        self.hooks[name] = handler


class TestRegister(unittest.TestCase):
    def test_register_on_by_default(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        # 9 tools: 8 data tools plus the combined data_status.
        self.assertEqual(len(ctx.tools), 9)
        self.assertIn("data_status", ctx.tools)
        self.assertEqual(ctx.tools["data_status"]["toolset"], "mayo-data")
        self.assertIn("mayo-social-search", ctx.anchors)
        anchor = ctx.anchors["mayo-social-search"]
        self.assertIn("social_search", anchor)
        self.assertIn("collected_at", anchor)
        # The anchor carries the dual-DB rule (both DBs + v1 path).
        self.assertIn("BOTH DBs", anchor)
        self.assertIn("corpus.db", anchor)
        # The anchor directs "similar post" requests to the
        # get_post -> similar_post procedure, not keyword search.
        self.assertIn("similar", anchor)
        self.assertIn("social_get_post", anchor)
        self.assertIn("social_similar_post", anchor)
        # The anchor names the mechanical limits (search_stop and
        # ambiguous_id), and the pre_tool_call hook is registered.
        self.assertIn("search_stop", anchor)
        self.assertIn("ambiguous_id", anchor)
        self.assertIn("pre_tool_call", ctx.hooks)
        # The older data hook remains (additive, no clash).
        self.assertIn("post_tool_call", ctx.hooks)

    def test_register_off_via_config(self):
        ctx = FakeCtx({"modules.social": False})
        mayo_data.register(ctx)
        self.assertNotIn("social_status", ctx.tools)
        self.assertNotIn("mayo-social-search", ctx.anchors)
        self.assertNotIn("pre_tool_call", ctx.hooks)
        # Only the social part is off: 9 tools stay registered;
        # data_status(subsystem=social) refuses.
        self.assertEqual(len(ctx.tools), 9)
        self.assertIn("data_status", ctx.tools)
        out = json.loads(ctx.tools["data_status"]["handler"]({"subsystem": "social"}))
        self.assertFalse(out["ok"])
        self.assertIn("disabled", out["error"])
        self.assertIn("post_tool_call", ctx.hooks)

    def test_status_tool_is_files_only(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        out = json.loads(ctx.tools["data_status"]["handler"]({"subsystem": "social"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["plugin"], "mayo-data")
        self.assertEqual(out["version"], "0.2.4")
        self.assertEqual(out["mcp_server"], "mayo-social-search")
        # The mcp_server.py repo copy EXISTS in this plugin directory.
        self.assertTrue(out["mcp_repo_copy"]["exists"])
        self.assertGreater(out["mcp_repo_copy"]["bytes"], 10000)
        # Three DB candidates reported (present/absent) — contents unread.
        self.assertEqual(len(out["corpus_dbs"]), 3)
        self.assertEqual(
            [d["path"].split("/")[-1] for d in out["corpus_dbs"]],
            ["corpus-v2.db", "corpus-v2-r42b-profile-scrape.db", "corpus.db"],
        )

    def test_status_never_raises(self):
        ctx = FakeCtx()
        mayo_data.register(ctx)
        # The handler with no subsystem / a bogus subsystem still
        # returns JSON (ok False, no raise).
        for args in (None, {}, {"subsystem": "bogus"}):
            out = json.loads(ctx.tools["data_status"]["handler"](args or {}))
            self.assertFalse(out["ok"])

    def test_file_info_missing(self):
        info = mayo_data._file_info(Path("/tmp/tidak-ada-r5a6.db"))
        self.assertFalse(info["exists"])

    def test_file_info_present(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"abc")
            p = Path(f.name)
        try:
            info = mayo_data._file_info(p)
            self.assertTrue(info["exists"])
            self.assertEqual(info["bytes"], 3)
        finally:
            p.unlink()

    def test_guard_hook_injects_session(self):
        # The registered pre_tool_call hook injects _session_id (guard.py).
        ctx = FakeCtx()
        mayo_data.register(ctx)
        hook = ctx.hooks["pre_tool_call"]
        # (A) the direct mcp__... form
        out = hook(
            tool_name="mcp__mayo_social_search__social_search",
            args={"query": "kopi", "limit": 5},
            session_id="s-1",
        )
        self.assertIsNotNone(out)
        self.assertEqual(out["action"], "modify")
        self.assertEqual(out["args"]["_session_id"], "s-1")
        # (B) the tool_call bridge form (Discord path).
        out = hook(
            tool_name="tool_call",
            args={
                "calls": [
                    {
                        "name": "mcp__mayo_social_search__social_search",
                        "arguments": {"query": "kopi"},
                    }
                ]
            },
            session_id="s-2",
        )
        self.assertIsNotNone(out)
        self.assertEqual(out["args"]["calls"][0]["arguments"]["_session_id"], "s-2")
        # Fail-open: other tools are untouched.
        self.assertIsNone(hook(tool_name="data_status", args={}, session_id="s-3"))


if __name__ == "__main__":
    unittest.main()

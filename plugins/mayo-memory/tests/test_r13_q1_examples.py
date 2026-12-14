"""Unit test: parameter example in the memory_remember description.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (evidence, REPORT): 3 of the 4 tool names in
first-describe calls already carried a JSON example
(core_task 2x, core_phase 1x) — but memory_remember carried NO
example, and it was described 3x (one of them a first-describe).
social_search (MCP) also had no example (4x). Remaining repo gap:
these two tools. Fix: a short JSON example in both descriptions,
pattern ("Example: {...}") — the example sits after the first
sentence so it survives the 500-character tool_search truncation.
Tested here: the example EXISTS, its JSON is valid, it carries the
required parameters, and the total memory_remember description is
<= 500 characters. social_search is tested in its own plugin's
test_r13_q1_examples.py (its description is already 748 characters
— the example must be WITHIN the first 500 characters, not a
total <= 500).

Honest limit (REPORT): this test proves the example EXISTS in the
description, NOT that the live agent stops describing — only live
data can prove that. The Hermes core-description hypothesis is
STRENGTHENED by this evidence, not proven causal.
"""

import importlib
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
os.environ["MAYO_VAULT"] = tempfile.mkdtemp(prefix="r13-vault-")

mem = importlib.import_module("mayo-memory")

TOOL_SEARCH_CAP = 500  # tool_search truncates descriptions at 500 chars


class FakeCtx:
    """Minimal Hermes ctx: capture registered tool schemas."""

    def __init__(self):
        self.tools = {}
        self.hooks = {}

    def register_tool(self, name, toolset, schema, handler=None, **kw):
        self.tools[name] = schema

    def register_hook(self, name, fn, **kw):
        self.hooks[name] = fn

    def register_command(self, *a, **kw):
        pass

    def register_cli_command(self, *a, **kw):
        pass

    def register_system_prompt_section(self, *a, **kw):
        pass

    def get_config(self, k, default=None):
        return default


def _descriptions():
    ctx = FakeCtx()
    mem.register(ctx)
    return {name: schema["description"] for name, schema in ctx.tools.items()}


def _example_json(desc: str) -> dict:
    """Take the first JSON object after the 'Example:' marker; valid."""
    m = re.search(r"Example[^:]*:\s*(\{[^}]*\})", desc)
    assert m, "description carries no JSON example after 'Example:'"
    return json.loads(m.group(1))


class MemoryExampleTest(unittest.TestCase):
    def test_memory_remember_has_example(self):
        desc = _descriptions()["memory_remember"]
        ex = _example_json(desc)
        for required in ("subject", "relation", "object", "evidence"):
            self.assertIn(required, ex)
        self.assertIn(
            ex.get("scope"),
            ("semantic", "episodic", "procedural", "preference", "identity"),
        )
        self.assertLessEqual(len(desc), TOOL_SEARCH_CAP)

    def test_memory_recall_unchanged_shape(self):
        # Control: other descriptions stay example-free (focus:
        # only memory_remember changed in this plugin).
        desc = _descriptions()["memory_recall"]
        self.assertNotIn("Example:", desc)


if __name__ == "__main__":
    unittest.main()

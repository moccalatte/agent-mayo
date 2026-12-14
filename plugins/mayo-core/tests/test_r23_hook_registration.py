"""Unit test (wiring ``transform_tool_result`` that is missing)
mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE maintainer, verification repo-side): Builder
add handler ``on_transform_tool_result`` (hooks.py:429) + entry
``transform_tool_result`` in ``provides_hooks`` (plugin.yaml), BUT
forget ``ctx.register_hook`` in ``register()`` (``__init__.py``).
``provides_hooks`` only metadata catalog — NOT auto-register.
Consequence: ``has_hook("transform_tool_result")`` always False ->
``_apply_transform_tool_result_hook`` (model_tools.py:894) return
result intact -> 0 ``mayo_core_note`` in DB (verified maintainer).
``register()`` only register 7 hook; that to-8 missing.

Fix (one place only): wrapper ``_transform_tool_result``
(pattern ``_transform_llm_output`` in file the same) +
``ctx.register_hook("transform_tool_result", _transform_tool_result)``.
Core stay 0.2.8 (without bump — precedent change behavior without bump).

Under test (TDD — test this Fails before the fix, green afterwards):
1. ``register(ctx-palsu)`` register ``"transform_tool_result"``;
2. callback registered is wrapper that delegate to
   ``hooks_mod.on_transform_tool_result`` (spy, not call handler
   directly) + forward ``plugin_dir`` from ctx;
3. total 8 hook registered (7 old + 1 new) — not 7;
4. end-to-end via callback registered: hint pending + result JSON
   dict -> field ``mayo_core_note`` appear (this is that 0 in live).

All tests only on temporary directories — NEVER on DB/state live.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

# Import package plugin via symlink named valid (dir original "mayo-core"
# contain hyphen, cannot imported directly).
_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

import mayo_core as plugin_mod  # noqa: E402
from mayo_core import core as core_mod  # noqa: E402
from mayo_core import hooks as hooks_mod  # noqa: E402

OWNER_A7_ID = "sesi-a7-melukis"
OWNER_A7_TASK = "Belajar melukis dasar 2 bulan: sketsa, warna, komposisi."
CALLER_ID = "sesi-b4-baru"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r23-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


class _Manifest:
    def __init__(self, path):
        self.path = str(path)


class _Ctx:
    """Ctx fake — surface Hermes without Hermes (pattern test_core.py)."""

    def __init__(self, plugin_dir):
        self.manifest = _Manifest(plugin_dir)
        self.tools = {}
        self.hooks = {}
        self.sections = {}
        self.commands = {}

    def register_tool(self, name, toolset, schema, handler):
        self.tools[name] = (toolset, schema, handler)

    def register_hook(self, name, fn):
        self.hooks[name] = fn

    def register_system_prompt_section(self, section_id, text, **_kw):
        self.sections[section_id] = text

    def register_command(self, name, handler, description=""):
        self.commands[name] = (handler, description)


class RegisterTransformToolResultTest(unittest.TestCase):
    """register(): transform_tool_result registered + wired."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.ctx = _Ctx(self.tmp)
        plugin_mod.register(self.ctx)

    def test_transform_tool_result_registered(self):
        # CASE 1: name hook there is in surface registered.
        self.assertIn("transform_tool_result", self.ctx.hooks)

    def test_eight_hooks_registered(self):
        # CASE 2: 9 hook — 8 old + 1 new W-A/14 (before the fix: 8).
        self.assertEqual(
            set(self.ctx.hooks),
            {
                "pre_llm_call",
                "on_session_start",
                "post_llm_call",
                "on_session_end",
                "post_tool_call",
                "pre_verify",
                "transform_llm_output",  # S3 prose (hold deferred)
                "transform_tool_result",  # send take_* in result tool
                "pre_tool_call",  # W-A/14: gate pre-write (block duplicate)
            },
        )

    def test_callback_delegates_to_handler(self):
        # CASE 3: callback registered = wrapper that call
        # hooks_mod.on_transform_tool_result (spy; handler original NOT
        # called — under test wiring-its, not content handler).
        calls = []
        orig = hooks_mod.on_transform_tool_result

        def _spy(plugin_dir, **kw):
            calls.append((plugin_dir, kw))
            return "SPY-RESULT"

        hooks_mod.on_transform_tool_result = _spy
        self.addCleanup(setattr, hooks_mod, "on_transform_tool_result", orig)
        out = self.ctx.hooks["transform_tool_result"](
            tool_name="read_file",
            args={},
            result='{"content": "isi"}',
            session_id="s1",
        )
        self.assertEqual(out, "SPY-RESULT")
        self.assertEqual(len(calls), 1)
        plugin_dir, kw = calls[0]
        self.assertEqual(str(plugin_dir), str(self.tmp))
        self.assertEqual(kw["tool_name"], "read_file")
        self.assertEqual(kw["result"], '{"content": "isi"}')
        self.assertEqual(kw["session_id"], "s1")

    def test_callback_end_to_end_delivers_note(self):
        # CASE 4: via callback REGISTERED (not handler directly):
        # hint pending + result JSON dict -> mayo_core_note appear.
        core = core_mod.Core(self.tmp, session_id=CALLER_ID)
        core.note_bypass_hint(OWNER_A7_ID, OWNER_A7_TASK, "/x/y.md")
        out = self.ctx.hooks["transform_tool_result"](
            tool_name="read_file",
            args={},
            result='{"content": "isi berkas", "total_lines": 3}',
            session_id=CALLER_ID,
        )
        self.assertIsInstance(out, str)
        assert isinstance(out, str)
        parsed = json.loads(out)
        self.assertEqual(parsed["content"], "isi berkas")
        self.assertIn(OWNER_A7_ID, parsed["mayo_core_note"])
        # Once send: call second -> None (result intact).
        self.assertIsNone(
            self.ctx.hooks["transform_tool_result"](
                tool_name="read_file",
                args={},
                result='{"content": "isi berkas"}',
                session_id=CALLER_ID,
            )
        )


if __name__ == "__main__":
    unittest.main()

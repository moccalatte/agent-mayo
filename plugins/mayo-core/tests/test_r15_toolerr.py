"""Unit test (tool error pattern agent): example ``action`` in
description core_phase / core_task / core_resume MUST safe from
cutting tool_search 500 character.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (data live, log maintainer — 7x malformed-call
in 5 session, all recover own, cost 1 turn error every time):
 2x core_phase (msg 26917) + core_task (msg 26921) without ``action``;
 1x core_resume (msg 26927) without ``action``; 2x core_resume without
``action`` (msg 26964) + core_phase with ``target_phase`` (msg 26970,
parameter name that does not there is in repo where also); 2x call 'memory'
via tool_call + JSON calls not valid (in outside repo — see REPORT).

Diagnosis (measured from code, not from claim): fourth error without
``action`` above tool Mayo made WITHOUT describe previously (0 describe,
 0 describe, first tool = core_resume that error) — agent call
cold from listing tool_search, that cut description in 500 character
(). In point that core_phase (for for example offset 248) and core_task
(offset 292) ALREADY shows ``"action"`` — but core_resume NOT:
word ``action`` first time appear in offset 685 and ``Correct example:``
in 669, from description 957 character. In view tool_search,
core_resume never name parameter its requirement at all.

Fix: example block + warning ``"action" REQUIRED`` in
core_resume MOVED to after first sentence (example end offset
175, without change one word of content — description length stay 957);
core_phase / core_task NOT changed (for example already fulfill pattern).
Under test here — pattern (social_search, description >500): example
THERE IS, Json-its valid, key First-its ``action``, and entire example
(marker + JSON) end BEFORE offset 500; plus name required parameter
``action`` indeed appear in 500 character first. Schema
``required: ["action"]`` pinned as contract that must taught
description — change contract that for core_resume
(``required`` now [] + inference default in handler);
do thing the same for core_phase / core_task (``required``
now [] + inference default in handler).

Limit honest (REPORT): test this prove example VISIBLE in
display tool_search, NOT that agent live stop call without
``action`` — already prove example not remove habit
describe-first, and prove example that visible also not
prevent cold-call without ``action`` above phase/task. That decide
is count malformed-call per session in vs baseline
 (7x/5 session).
"""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import tools as tools_mod  # noqa: E402

TOOL_SEARCH_CAP = 500  # tool_search cut description in 500 character

# Three tool that appear in pattern error — all of it require
# required parameter "action" (schema), and all of it must teach
# via example that safe from cutting.
ACTION_TOOLS = ("core_phase", "core_task", "core_resume")


def _example_match(desc: str) -> re.Match:
    """Match marker 'Example...' + object JSON first; must there is."""
    m = re.search(r"[Ee]xample[^:]*:\s*(\{[^}]*\})", desc)
    assert m, "description has no JSON example after 'Example:'"
    return m


def _example_json(desc: str) -> dict:
    return json.loads(_example_match(desc).group(1))


class ToolErrExampleTest(unittest.TestCase):
    def test_action_example_survives_truncation(self):
        # Core: for THIRD tool, example contain "action" as
        # argument first that visible AND entire example end
        # before cap 500 — become agent that read listing tool_search
        # also see parameter name its requirement.
        for name in ACTION_TOOLS:
            with self.subTest(tool=name):
                desc = tools_mod.TOOL_SCHEMAS[name]["description"]
                m = _example_match(desc)
                ex = json.loads(m.group(1))
                self.assertEqual(
                    list(ex.keys())[0],
                    "action",
                    f"{name}: 'action' must be the first key of the example",
                )
                self.assertLess(
                    m.end(),
                    TOOL_SEARCH_CAP,
                    f"{name}: example ends at offset {m.end()}, "
                    "outside tool_search range",
                )
                self.assertIn(
                    "action",
                    desc[:TOOL_SEARCH_CAP],
                    f"{name}: required parameter name missing from the "
                    "first 500 characters of the description",
                )

    def test_core_phase_example_shape(self):
        desc = tools_mod.TOOL_SCHEMAS["core_phase"]["description"]
        ex = _example_json(desc)
        self.assertEqual(ex.get("action"), "set")
        self.assertIn("phase", ex)

    def test_core_task_example_shape(self):
        desc = tools_mod.TOOL_SCHEMAS["core_task"]["description"]
        ex = _example_json(desc)
        self.assertEqual(ex.get("action"), "set")
        self.assertIn("summary", ex)

    def test_core_resume_example_shape(self):
        # Control content (test_r12_q1_examples) kept: example
        # first stay find + topic; example second (resume with
        # source_session_id) still exists; rule default (without
        # action: source -> resume, topic/latest -> find) now located
        # in 500 character first, not in tail description.
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        ex = _example_json(desc)
        self.assertEqual(ex.get("action"), "find")
        self.assertIn("topic", ex)
        self.assertIn('{"action": "resume"', desc)
        self.assertIn('Without "action"', desc[:TOOL_SEARCH_CAP])
        self.assertIn("source_session_id present -> resume", desc[:TOOL_SEARCH_CAP])

    def test_required_action_schema(self):
        # Contract schema: (core_resume) + (core_phase /
        # core_task) — "action" NO LONGER required; handler
        # inferring it (resume: source -> resume, topic/latest
        # -> find; phase: phase/target_phase/phase -> set; task:
        # summary/task_summary -> set). "action" there is no in
        # required all three.
        for name in ("core_phase", "core_task", "core_resume"):
            with self.subTest(tool=name):
                self.assertNotIn(
                    "action",
                    tools_mod.TOOL_SCHEMAS[name]["parameters"]["required"],
                )

    def test_other_core_descriptions_unchanged_shape(self):
        # Focus: only core_resume that changed; core_status /
        # core_sync / core_proactive stay without example (core_proactive
        # also require action but 0x appear in pattern — recorded
        # as option follow-up in REPORT, not changed here).
        for name in ("core_status", "core_sync", "core_proactive"):
            desc = tools_mod.TOOL_SCHEMAS[name]["description"]
            self.assertNotIn("Contoh:", desc, name)


if __name__ == "__main__":
    unittest.main()

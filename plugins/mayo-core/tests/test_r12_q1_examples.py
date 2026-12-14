"""Unit test (threshold): example parameter in description tool
mayo-core that most often described — core_phase + core_task.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (data live, decisions id > 10791, n=21 session —
script describe):
18 call tool_describe in messages (16 allow + 2 deny first-call),
54 name described. Four tool dominate: mayo_gates_check 10x,
core_phase 9x, mayo_task_checkpoint 9x, core_task 6x = 34/54 name (63%).
All four described as ONE bundle study routine — two
first-call attempt (+ test session) use bundle exactly the same
[core_task, core_phase, mayo_task_checkpoint, mayo_gates_check], rejected,
then repeated with bundle the same. And from 65 description tool MAYO
that audited (45 via AST + 20 inline), ONLY core_resume that carry
example CALL complete — core_resume own only described 1x in.

Fix: fourth description that carry example parameter
JSON short — pattern that has already there is in core_resume ("Example correct:...").
Example placed so that ENTIRE description stay <= 500 character, so that
example safe from cutting tool_search (tool_search cut
description in 500 character) and agent can call directly without
describe previously. Under test here: example THERE IS, Json-its valid, contain
required parameter, and total description <= 500 character. core_resume
pinned as control (for example already exists, not changed).

Limit honest (REPORT): test this prove example THERE IS in
description, NOT that agent live stop describe — that can only
proven data live. Three session (test session)
instead describe REPEAT tool the same in session the same, become example
can only does not change habit; number that decide.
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


def _example_json(desc: str) -> dict:
    """Take object JSON first after marker 'Example:'; must valid."""
    m = re.search(r"[Ee]xample[^:]*:\s*(\{[^}]*\})", desc)
    assert m, "description has no JSON example after 'Example:'"
    return json.loads(m.group(1))


class CoreExampleTest(unittest.TestCase):
    def test_core_phase_has_example(self):
        desc = tools_mod.TOOL_SCHEMAS["core_phase"]["description"]
        ex = _example_json(desc)
        self.assertEqual(ex.get("action"), "set")
        self.assertIn("phase", ex)
        self.assertLessEqual(len(desc), TOOL_SEARCH_CAP)

    def test_core_task_has_example(self):
        desc = tools_mod.TOOL_SCHEMAS["core_task"]["description"]
        ex = _example_json(desc)
        self.assertEqual(ex.get("action"), "set")
        self.assertIn("summary", ex)
        self.assertLessEqual(len(desc), TOOL_SEARCH_CAP)

    def test_core_resume_example_untouched(self):
        # Control: the only description that has already carry example
        # before — not changed here.
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        self.assertIn("Correct example:", desc)
        ex = _example_json(desc)
        self.assertEqual(ex.get("action"), "find")
        self.assertIn("topic", ex)

    def test_no_other_core_description_changed_shape(self):
        # Description other stay without example (focus: only 2 tool
        # core that changed; core_status/sync/proactive not touched).
        for name in ("core_status", "core_sync", "core_proactive"):
            desc = tools_mod.TOOL_SCHEMAS[name]["description"]
            self.assertNotIn("Contoh:", desc, name)


if __name__ == "__main__":
    unittest.main()

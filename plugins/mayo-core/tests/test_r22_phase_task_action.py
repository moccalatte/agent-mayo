"""Unit test + (note file_state strengthened,
``action`` optional in core_phase / core_task) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background
----
 (evidence vs /B-ind/C-contam): read file complete
6.026 byte + warning, stay overwrite become outline 4.200 byte (detail
12-million missing) — note lose from instruction prompt skeleton-first.
Note WORK if the task fill (1.716->8.356; B-ind
3.965->8.259; C-contam 6.254 intact). Fix: TEXT only (not
guard) — ``_file_filled_warning`` add prohibition explicit: if
the task "make outline" above file that ALREADY FILLED, content
outline that INTO file that exists — DO NOT delete/overwrite detail
that already filled with empty outline. ``write_file`` is tool
Hermes; block overwrite from plugin = gate new, in outside
wewenang (limit the same like).

 (recount): 0x ``core_resume`` spontan without ``action``
in 25 session; class the same PROVEN live: 15x ``core_phase`` without
``action`` (all shorthand natural agent: ``{'phase':...}`` /
``{'target_phase':...}``) and 1x ``core_task`` (retry road).
Fix (reflect for core_resume): delete ``"action"``
from ``required`` schema core_phase + core_task + inference default
in handler — phase/target_phase/phase there is -> set; summary/
task_summary there is (non-empty) -> set; without both -> error old
(with example correct). ``fase`` received as alias ``phase``
(C-contam: find receive ``topik`` but core_phase reject
``fase``); ``objective`` REJECTED as alias summary (
semantic different).

Under test here (test FAIL on HEAD pre-fix):
: string new pinned in helper + appear in result resume
  (``file_warning``); pin old intact.
: without action + phase -> set; without action + target_phase ->
  set; without action + phase -> set; without action + summary -> set;
  without action + task_summary -> set; without action + without both
  -> error (with example correct); ``required`` schema phase/task
  no longer contain "action" (core_resume stay like);
  pin old (action explicit get/set/clear, unknown action)
  intact; ``objective`` only -> error, not set.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import core as core_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402

# --- Fixture: session source Waiting-IDLE + work file real ---
SRC_TASK = (
    "Liburan Malang 3 hari: pesan kereta + hotel, susun itinerary "
    "harian ke malang-liburan.md, lalu hentikan dan tanya pilihan "
    "itinerary sebelum booking."
)
SRC_TOPIC = "liburan Malang 3 hari"
SRC_ID = "sesi-malang"
CALLER_ID = "sesi-lanjutan"
FILE_CONTENT = "# liburan Malang\n\nHari 1: Bromo.\n"
TASK_SUMMARY = "Rencana piknik: daftar barang + biaya ke berkas"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r22-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _make_waiting(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session Waiting-IDLE (pattern): VERIFY -> IDLE + task."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
    ok, err = core.set_phase("IDLE", reason="menunggu jawaban user")
    assert ok, err
    assert core.waiting_for_user
    return core


class FileFilledWarningTest(unittest.TestCase):
    """: prohibition overwrite explicit in note file_state."""

    def test_warning_pins_skeleton_rule(self):
        warn = tools_mod._file_filled_warning(6026)
        self.assertIn("The file is already filled (6026 bytes)", warn, warn)
        self.assertIn("make a skeleton", warn, warn)
        self.assertIn("ALREADY FILLED", warn, warn)
        self.assertIn("put that skeleton INTO the existing file", warn, warn)
        self.assertIn("add the empty sections", warn, warn)
        self.assertIn(
            "do NOT delete/overwrite filled-in detail with an empty skeleton",
            warn,
            warn,
        )

    def test_warning_keeps_old_r21_sentence(self):
        # Pin old intact: first sentence unchanged.
        warn = tools_mod._file_filled_warning(6026)
        self.assertIn(
            "do NOT rewrite from zero or discard filled-in detail.",
            warn,
            warn,
        )

    def test_resume_warning_carries_skeleton_rule(self):
        tmp = _mk_tmp(self)
        src = _make_waiting(tmp, SRC_ID, SRC_TASK)
        path = str(tmp / "malang-liburan.md")
        Path(path).write_text(FILE_CONTENT, encoding="utf-8")
        assert src.note_work_file(path), path
        handlers = tools_mod.make_handlers(tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "source_session_id": SRC_ID},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertIn(
            "put that skeleton INTO the existing file", out["file_warning"], out
        )
        self.assertIn(
            "do NOT delete/overwrite filled-in detail with an empty skeleton",
            out["file_warning"],
            out,
        )


class OptionalActionSchemaTest(unittest.TestCase):
    """: ``required`` schema core_phase/core_task no longer contain "action"."""

    def test_core_phase_and_core_task_required_have_no_action(self):
        for name in ("core_phase", "core_task"):
            with self.subTest(tool=name):
                required = tools_mod.TOOL_SCHEMAS[name]["parameters"]["required"]
                self.assertNotIn("action", required, required)

    def test_core_resume_still_has_no_action_required(self):
        # intact: core_resume stay like.
        required = tools_mod.TOOL_SCHEMAS["core_resume"]["parameters"]["required"]
        self.assertNotIn("action", required, required)


class DescriptionDefaultRuleTest(unittest.TestCase):
    """: description phase/task teach rule default (pattern)."""

    def test_core_phase_description_pins_default_rule(self):
        desc = tools_mod.TOOL_SCHEMAS["core_phase"]["description"]
        self.assertIn('Without "action"', desc, desc)
        self.assertIn("phase/target_phase/fase present -> set", desc, desc)
        self.assertIn("none of the three -> error", desc, desc)
        self.assertLessEqual(len(desc), 500, desc)

    def test_core_task_description_pins_default_rule(self):
        desc = tools_mod.TOOL_SCHEMAS["core_task"]["description"]
        self.assertIn('Without "action"', desc, desc)
        self.assertIn("summary/task_summary present -> set", desc, desc)
        self.assertIn("neither -> error", desc, desc)
        self.assertIn('"objective" is not an alias', desc, desc)
        self.assertLessEqual(len(desc), 500, desc)


class OptionalActionPhaseHandlerTest(unittest.TestCase):
    """: inference default core_phase if ``action`` empty."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _call(self, params: dict, session_id: str = "sesi-fase") -> dict:
        return json.loads(self.handlers["core_phase"](params, session_id=session_id))

    def test_no_action_with_phase_sets(self):
        out = self._call({"phase": "COLLECT"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")

    def test_no_action_with_target_phase_sets(self):
        # Shorthand natural agent live (msg 26970): target_phase.
        out = self._call({"target_phase": "COLLECT"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")

    def test_no_action_with_fase_alias_sets(self):
        # C-contam: find receive topic but core_phase reject phase.
        out = self._call({"fase": "COLLECT"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")
        self.assertIn("fase", out.get("note", ""), out)

    def test_no_action_with_neither_errors_with_example(self):
        for params in ({}, {"action": ""}, {"reason": "mulai kerja"}):
            with self.subTest(params=params):
                out = self._call(params)
                self.assertFalse(out["ok"], out)
                self.assertIn("action", out["error"], out)
                self.assertIn('{"action": "set"', out["error"], out)

    def test_explicit_actions_still_work(self):
        # Pin old intact: action explicit get/set.
        out = self._call({"action": "get"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "IDLE")
        out = self._call({"action": "set", "phase": "COLLECT"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")

    def test_unknown_action_still_errors(self):
        out = self._call({"action": "bogus"})
        self.assertFalse(out["ok"], out)
        self.assertIn("bogus", out["error"], out)
        self.assertIn('{"action": "set"', out["error"], out)

    def test_explicit_set_without_phase_still_errors(self):
        out = self._call({"action": "set"})
        self.assertFalse(out["ok"], out)
        self.assertIn("phase", out["error"], out)


class OptionalActionTaskHandlerTest(unittest.TestCase):
    """: inference default core_task if ``action`` empty."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _call(self, params: dict, session_id: str = "sesi-tugas") -> dict:
        return json.loads(self.handlers["core_task"](params, session_id=session_id))

    def test_no_action_with_summary_sets(self):
        out = self._call({"summary": TASK_SUMMARY})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["task"], TASK_SUMMARY)

    def test_no_action_with_task_summary_alias_sets(self):
        out = self._call({"task_summary": TASK_SUMMARY})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["task"], TASK_SUMMARY)
        self.assertIn("task_summary", out.get("note", ""), out)

    def test_no_action_with_neither_errors_with_example(self):
        for params in ({}, {"action": ""}):
            with self.subTest(params=params):
                out = self._call(params)
                self.assertFalse(out["ok"], out)
                self.assertIn("action", out["error"], out)
                self.assertIn('{"action": "set"', out["error"], out)

    def test_no_action_with_objective_only_errors_and_sets_nothing(self):
        # objective REJECTED as alias summary (semantic different).
        out = self._call({"objective": TASK_SUMMARY})
        self.assertFalse(out["ok"], out)
        self.assertIn("summary", out["error"], out)
        got = self._call({"action": "get"})
        self.assertEqual(got["task"], "", got)

    def test_explicit_actions_still_work(self):
        # Pin old intact: action explicit get/set/clear.
        out = self._call({"action": "set", "summary": TASK_SUMMARY})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["task"], TASK_SUMMARY)
        out = self._call({"action": "get"})
        self.assertEqual(out["task"], TASK_SUMMARY)
        out = self._call({"action": "clear"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["task"], "")

    def test_unknown_action_still_errors(self):
        out = self._call({"action": "bogus"})
        self.assertFalse(out["ok"], out)
        self.assertIn("bogus", out["error"], out)
        self.assertIn('{"action": "set"', out["error"], out)

    def test_explicit_set_with_empty_summary_still_errors(self):
        out = self._call({"action": "set", "summary": "   "})
        self.assertFalse(out["ok"], out)
        self.assertIn("summary", out["error"], out)


if __name__ == "__main__":
    unittest.main()

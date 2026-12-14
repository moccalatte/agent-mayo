"""Unit test + + (description object required,
``action`` optional in core_resume, note state file) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background
----
 (evidence B-ind): topic agent "vacation plan 3 day" without
object "Malang" -> query {vacation, 3, day} -> Bandung 3/3 = 1,0 AND
Malang 3/3 = 1,0 -> series disconnected SUBSTRING to Bandung (wrong city).
With object ("vacation Malang 3 day"): Malang 4/4 = 1,0 vs Bandung
3/4 = 0,75 — THERE IS NO series. Fix: description core_resume
assert "object required" + example negative concrete; formula stay
"word work + object + duration".

 (evidence //): call core_resume without
``action`` repeated live — error in level schema Hermes (validation
``required`` BEFORE handler road). Fix: delete ``"action"``
from ``required`` schema core_resume + default inference in handler:
``source_session_id`` there is -> resume; ``topic``/``topik``/``find`` there is
(after normalization alias /) OR ``mode == "latest"`` ->
find; without both -> error old (with example correct). Scope
 ONLY core_resume — core_phase/core_task NOT touched
(expansion that done, see
test_r22_phase_task_action.py).

 (evidence): agent resume then WRITE REPEAT
file that has already complete (5.188 byte) become outline 3.411
byte — whereas already read content complete. Fix: helper together
in tools.py read size each ``work_files`` via ``os.path.getsize``
(fail-soft — file missing -> entry removed, not error) ->
``file_state: [{path, bytes}]`` in result find (found:true) AND resume
(ok:true) + one sentence warning in ``next_step`` (find) / result
resume.

Under test here (test FAIL on HEAD pre-fix):
: pin string new in description + phrase old missing.
: without action + source -> resume; without action + topic/topic/
  find -> find; without action + mode latest -> find; without action +
  without both -> error; ``required`` schema no longer contain
  "action"; pin old (action explicit find/resume/list) intact.
: size correct for file there is; file missing -> removed
  (without error); file empty -> 0 byte; result without ``work_files``
  -> without ``file_state``; sentence warning there is if there is file
  filled (and There is no if all file empty).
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


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r21-"))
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


class DescriptionObjectRequiredTest(unittest.TestCase):
    """: description core_resume assert object required + example negative."""

    def test_description_pins_object_required_and_negative_example(self):
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        self.assertIn("object is REQUIRED", desc, desc)
        self.assertIn('topic "3-day holiday plan" is wrong', desc, desc)
        self.assertIn("DEFECTIVE", desc, desc)
        self.assertIn('topic "Malang holiday 3 days" is correct', desc, desc)

    def test_description_keeps_topic_formula_and_b3_example(self):
        # Pin old intact: formula + example negative.
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        self.assertIn("verb + object + duration", desc, desc)
        self.assertIn('topic "small kitchen renovation" is correct', desc, desc)
        self.assertIn(
            'topic "small kitchen renovation granite table budget 12 million" is wrong',
            desc,
        )

    def test_description_no_longer_claims_action_mandatory(self):
        # Phrase old / ("action REQUIRED — without action tool not
        # road") replaced rule default.
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        self.assertNotIn('"action" REQUIRED', desc, desc)
        self.assertNotIn("without action the tool does not run", desc, desc)


class OptionalActionSchemaTest(unittest.TestCase):
    """: ``required`` schema core_resume no longer contain "action"."""

    def test_core_resume_required_has_no_action(self):
        required = tools_mod.TOOL_SCHEMAS["core_resume"]["parameters"]["required"]
        self.assertNotIn("action", required, required)

    def test_core_phase_and_core_task_no_longer_require_action(self):
        # candidate from — core_phase/core_task now
        # follow core_resume (``required`` without "action" +
        # inference default in handler; see
        # test_r22_phase_task_action).
        for name in ("core_phase", "core_task"):
            with self.subTest(tool=name):
                self.assertNotIn(
                    "action",
                    tools_mod.TOOL_SCHEMAS[name]["parameters"]["required"],
                )


class OptionalActionHandlerTest(unittest.TestCase):
    """: default inference if ``action`` empty."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _call(self, params: dict) -> dict:
        return json.loads(self.handlers["core_resume"](params, session_id=CALLER_ID))

    def test_no_action_with_source_resumes(self):
        out = self._call({"source_session_id": SRC_ID})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["resumed_from"], SRC_ID)
        self.assertEqual(out["task"], SRC_TASK)

    def test_no_action_with_source_wins_over_topic(self):
        # source_session_id there is -> resume, although topic also there is.
        out = self._call({"source_session_id": SRC_ID, "topic": SRC_TOPIC})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["resumed_from"], SRC_ID)

    def test_no_action_with_topic_finds(self):
        out = self._call({"topic": SRC_TOPIC})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], SRC_ID)

    def test_no_action_with_topik_alias_finds(self):
        # Normalization alias run BEFORE inference action.
        out = self._call({"topik": SRC_TOPIC})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], SRC_ID)
        self.assertIn("topik", out.get("note", ""), out)

    def test_no_action_with_find_alias_finds(self):
        # Normalization alias run BEFORE inference action.
        out = self._call({"find": SRC_TOPIC})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], SRC_ID)
        self.assertIn("find", out.get("note", ""), out)

    def test_no_action_with_mode_latest_finds(self):
        out = self._call({"mode": "latest"})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], SRC_ID)
        self.assertEqual(out.get("match_method"), "latest")

    def test_no_action_with_neither_errors_with_example(self):
        for params in ({}, {"action": ""}, {"mode": "topic"}):
            with self.subTest(params=params):
                out = self._call(params)
                self.assertFalse(out["ok"], out)
                self.assertIn("action", out["error"], out)
                self.assertIn('{"action": "find"', out["error"], out)

    def test_explicit_actions_still_work(self):
        # Pin old intact: action explicit find/resume/list.
        found = self._call({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(found["found"], found)
        resumed = self._call({"action": "resume", "source_session_id": SRC_ID})
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(resumed["resumed_from"], SRC_ID)
        listed = self._call({"action": "list"})
        self.assertTrue(listed["ok"], listed)
        # Caller join become candidate after resume (Waiting-IDLE) —
        # that pinned: source stay registered.
        self.assertIn(SRC_ID, [c["source_session_id"] for c in listed["candidates"]])

    def test_unknown_action_still_errors(self):
        out = self._call({"action": "bogus"})
        self.assertFalse(out["ok"], out)
        self.assertIn("bogus", out["error"], out)
        self.assertIn('{"action": "find"', out["error"], out)


class FileStateTest(unittest.TestCase):
    """: ``file_state`` + warning in result find/resume."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        self.src = _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _call(self, params: dict, session_id: str = CALLER_ID) -> dict:
        return json.loads(self.handlers["core_resume"](params, session_id=session_id))

    def _add_file(self, name: str, content: str) -> str:
        path = str(self.tmp / name)
        Path(path).write_text(content, encoding="utf-8")
        assert self.src.note_work_file(path), path
        return path

    def test_find_carries_file_state_with_correct_bytes(self):
        path = self._add_file("malang-liburan.md", FILE_CONTENT)
        out = self._call({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertEqual(
            out["file_state"],
            [{"path": path, "bytes": len(FILE_CONTENT.encode("utf-8"))}],
            out,
        )

    def test_find_warns_in_next_step_when_file_filled(self):
        self._add_file("malang-liburan.md", FILE_CONTENT)
        nbytes = len(FILE_CONTENT.encode("utf-8"))
        out = self._call({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertIn(
            f"The file is already filled ({nbytes} bytes)", out["next_step"], out
        )
        self.assertIn(
            "do NOT rewrite from zero or discard filled-in detail.",
            out["next_step"],
            out,
        )

    def test_missing_file_dropped_from_file_state_without_error(self):
        # File recorded in work_files but missing from disk (fail-soft).
        ghost = str(self.tmp / "hilang.md")
        assert self.src.note_work_file(ghost), ghost
        out = self._call({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertEqual(out["file_state"], [], out)
        self.assertNotIn("The file is already filled", out["next_step"], out)

    def test_empty_file_is_zero_bytes_and_no_warning(self):
        path = self._add_file("kosong.md", "")
        out = self._call({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertEqual(out["file_state"], [{"path": path, "bytes": 0}], out)
        self.assertNotIn("The file is already filled", out["next_step"], out)

    def test_no_work_files_means_no_file_state(self):
        out = self._call({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertEqual(out["work_files"], [], out)
        self.assertNotIn("file_state", out, out)
        self.assertNotIn("The file is already filled", out["next_step"], out)

    def test_resume_carries_file_state_and_warning(self):
        path = self._add_file("malang-liburan.md", FILE_CONTENT)
        nbytes = len(FILE_CONTENT.encode("utf-8"))
        out = self._call({"action": "resume", "source_session_id": SRC_ID})
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            out["file_state"],
            [{"path": path, "bytes": nbytes}],
            out,
        )
        self.assertIn(
            f"The file is already filled ({nbytes} bytes)", out["file_warning"], out
        )
        self.assertIn(
            "do NOT rewrite from zero or discard filled-in detail.",
            out["file_warning"],
            out,
        )

    def test_resume_missing_file_dropped_without_error(self):
        ghost = str(self.tmp / "hilang.md")
        assert self.src.note_work_file(ghost), ghost
        out = self._call({"action": "resume", "source_session_id": SRC_ID})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["file_state"], [], out)
        self.assertNotIn("file_warning", out, out)


if __name__ == "__main__":
    unittest.main()

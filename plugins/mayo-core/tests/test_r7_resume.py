"""Unit test (discovery resume + filling core_task) mayo-core 0.2.1.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (fail live): tool ``core_resume`` there is, but agent
never use — 0x in 3 session A/B/C. Session B instead via
``memory_recall`` + ``read_file`` find schedule run 8-week 5K
from 2 December and state "already finished", temporary schedule
2-week session A (week 2 deferred) not continued; task A stay
ACTIVE. Pattern: task summary empty in,,
-A/B, — resume candidate rely on objective executor that
cannot seen core.

Under test (in outside test_core.py + test_r6_s1s4.py):
- discovery resume: anchor + GUIDANCE COLLECT + description tool
  core_resume carry TRIGGER ('continue'/'forward') + ORDER
  (core_resume PREVIOUSLY, BEFORE memory_recall/read file).
- filling core_task: description tool carry REQUIRED + reason
  visibility; render_context remind if task empty;
  response core_phase set to PLAN+ without task carry note.
- rejection path file stale (mechanical, not behavior agent):
  find_resume distinguish two schedule run that similar (2-week vs
  8-week 5K); candidate without task NOT candidate (evidence dependency
  resume on core_task); topic not match -> None, not candidate wrong.

All tests only on temporary directories — NEVER on DB/state live.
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
from mayo_core import phases as phases_mod  # noqa: E402
from mayo_core import resume as resume_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r7-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _make_source(tmp: Path, sid: str, task: str, *phases: str) -> None:
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, *phases)


class ResumeDiscoveryTest(unittest.TestCase):
    """Discovery: trigger + order there is in three surface that is read agent."""

    def test_anchor_names_resume_trigger_and_order(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertLessEqual(len(anchor), 4000)
        self.assertGreater(len(anchor), 1002)  # grow from
        self.assertIn("core_resume", anchor)
        self.assertIn("lanjutkan", anchor)
        self.assertIn("teruskan", anchor)
        self.assertIn("BEFORE memory_recall", anchor)
        self.assertIn("if not found, say there is none and ask", anchor)

    def test_anchor_names_core_task_mandatory(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertIn("core_task", anchor)
        self.assertIn("required", anchor)
        self.assertIn("without this another session cannot find your task", anchor)

    def test_guidance_collect_names_resume_first(self):
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("core_resume", guidance)
        self.assertIn("BEFORE memory_recall", guidance)
        # Pin old stay: guidance next step still there is.
        self.assertIn("core_phase", guidance)
        self.assertIn("PLAN", guidance)

    def test_tool_descriptions_carry_trigger_and_mandate(self):
        schemas = tools_mod.TOOL_SCHEMAS
        resume_desc = schemas["core_resume"]["description"]
        self.assertIn("lanjutkan", resume_desc)
        self.assertIn("'continue'/'lanjutkan'", resume_desc)
        self.assertIn("BEFORE", resume_desc)
        self.assertIn("memory_recall", resume_desc)
        task_desc = schemas["core_task"]["description"]
        self.assertIn("REQUIRED", task_desc)
        self.assertIn("core_resume", task_desc)


class TaskFillTest(unittest.TestCase):
    """Filling core_task: emptiness made visible, not blocked."""

    def test_render_context_reminds_when_task_empty(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s1")
        core.set_phase("COLLECT")
        text = core.render_context()
        self.assertIsNotNone(text)
        self.assertIn("No task summary yet", text)
        self.assertIn("core_task", text)
        # Pin old: without task, there is no line "Task active".
        self.assertNotIn("Active task", text)

    def test_render_context_no_reminder_when_task_set(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s1")
        core.set_task("jadwal lari 2 minggu")
        core.set_phase("COLLECT")
        text = core.render_context()
        self.assertIn("Active task: jadwal lari 2 minggu", text)
        self.assertNotIn("No task summary yet", text)

    def test_render_context_idle_still_none(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s1")
        self.assertIsNone(core.render_context())

    def test_phase_set_note_when_advancing_without_task(self):
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        out = json.loads(
            handlers["core_phase"](
                {"action": "set", "phase": "COLLECT"}, session_id="t1"
            )
        )
        self.assertTrue(out["ok"])
        self.assertNotIn("note", out)  # COLLECT = initial; reminder via context
        out = json.loads(
            handlers["core_phase"]({"action": "set", "phase": "PLAN"}, session_id="t1")
        )
        self.assertTrue(out["ok"])
        self.assertIn("note", out)
        self.assertIn("core_task", out["note"])

    def test_phase_set_no_note_when_task_set(self):
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        handlers["core_task"](
            {"action": "set", "summary": "jadwal lari 2 minggu"},
            session_id="t1",
        )
        handlers["core_phase"]({"action": "set", "phase": "COLLECT"}, session_id="t1")
        out = json.loads(
            handlers["core_phase"]({"action": "set", "phase": "PLAN"}, session_id="t1")
        )
        self.assertTrue(out["ok"])
        self.assertNotIn("note", out)


class StaleFileRejectionTest(unittest.TestCase):
    """Rejection path file stale — in level mechanical find_resume.

    Reconstruction: two schedule run that similar but different.
    Agent mixing it up because NOT use find;
    test this prove find (if used) distinguish.
    """

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        # Session A: schedule 2-week, week 2 deferred, EXECUTE.
        _make_source(
            self.tmp,
            "sesi-a",
            "jadwal lari 2 minggu: minggu 1 selesai, minggu 2 tertunda",
            "COLLECT",
            "PLAN",
            "EXECUTE",
        )
        # File old 2 December: schedule 8-week 5K, already finished
        # in eye agent B — as candidate core it stay eligible
        # (phase run + task non-empty), but its topic different.
        _make_source(
            self.tmp,
            "sesi-lama",
            "jadwal lari 8 minggu 5K: program 2 Desember",
            "COLLECT",
            "PLAN",
            "EXECUTE",
        )

    def test_find_distinguishes_two_running_schedules(self):
        cand = resume_mod.find_resume(self.base, topic="jadwal lari 2 minggu")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a")
        cand = resume_mod.find_resume(self.base, topic="jadwal lari 8 minggu 5K")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-lama")

    def test_unrelated_topic_returns_none_not_wrong_candidate(self):
        # Analogi: topic cook must not "find" schedule run.
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="daftar masak 3 bahan")
        )
        self.assertIsNone(resume_mod.find_resume(self.base, topic=""))

    def test_session_without_task_is_not_a_candidate(self):
        # Evidence dependency resume on core_task:
        # session with phase run BUT task empty not listed.
        _make_source(self.tmp, "sesi-kosong", "", "COLLECT", "PLAN", "EXECUTE")
        ids = [c["session_id"] for c in resume_mod.list_candidates(self.base)]
        self.assertNotIn("sesi-kosong", ids)
        self.assertIn("sesi-a", ids)
        self.assertIn("sesi-lama", ids)

    def test_resume_restores_the_right_task(self):
        tmp = self.tmp
        handlers = tools_mod.make_handlers(tmp)
        # Session B new: find previously, then resume candidate that found.
        found = json.loads(
            handlers["core_resume"](
                {"action": "find", "topic": "jadwal lari 2 minggu"},
                session_id="sesi-b",
            )
        )
        self.assertTrue(found["found"])
        # result find use source_session_id.
        self.assertEqual(found["source_session_id"], "sesi-a")
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "topic": "jadwal lari 2 minggu"},
                session_id="sesi-b",
            )
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "EXECUTE")
        self.assertIn("minggu 2 tertunda", out["task"])
        self.assertNotIn("8 minggu", out["task"])


if __name__ == "__main__":
    unittest.main()

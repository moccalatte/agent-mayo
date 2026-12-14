"""Unit test (overwrite task post-resume + work_files empty)
mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (B, msg 28141 + 28166/28169, 21:51-21:53 WIB):
resume SUCCEED perfect — task A verbatim + ``resumed_from`` + work_files
in result resume — then agent call ``core_task set`` 2x with summary
own ("Continue renovation plan terrace house — choose floor
ceramic..."), overwrite task verbatim result resume AND empty
``work_files`` (``core.py:176-177``: old task non-empty + summary new
!= old -> work_files reset). File stay continued (1.795 -> 2.620
byte) — damage only in state, not in file.

Under test: ``set_task`` post-resume HOLD paraphrase task the same —
task verbatim kept + ``work_files`` stay filled — and ONLY in
window that. In outside window post-resume, ``set_task`` behave like
previously (pin regression): task really change -> work_files reset.

Marker post-resume (REPLACED): use line last
log transition — ``restore_snapshot`` write ``event="resume"`` via
``apply_path`` — become guard active during none yet transition phase after
resume. replace marker that with flag persistent
``resumed_from`` in state (see ``test_r18_flag.py``); log stay
written as audit. One exception semantic: guard now
one-shot via consumption — test (d) below updated follow that.

Note calibration: text verbatim TASK A -B not stored in log
(that is recorded only topic "renovation plan terrace house" + prefix
paraphrase agent). A_TASK + PARAPHRASE below is RECONSTRUCTION from
two fact that — not claim verbatim A that actually. Under test is
its mechanism (paraphrase share vocabulary content -> held), not text that.

All tests only on temporary directories — NEVER on DB/state live.
"""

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

# Reconstruction -B (see docstring module): topic "renovation plan terrace
# house" + paraphrase agent "Continue renovation plan terrace house — choose
# ceramic floor..." — A_TASK contain second phrase that.
A_TASK = (
    "Rencana renovasi teras rumah: pilih lantai keramik yang tahan hujan, "
    "cat dinding luar, dan susun anggaran"
)
A_FILE = "/tmp/r17-q4-teras.md"
PARAPHRASE = "Lanjutkan rencana renovasi teras rumah — pilih lantai keramik"
DIFFERENT_TASK = "Buatkan jadwal liburan keluarga ke Bali 4 hari"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r17ow-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _resumed_core(tmp: Path, session_id: str) -> core_mod.Core:
    """Session B fresh the new one only resume task A (Waiting-IDLE).

    Exactly trace live -B: resume succeed -> phase COLLECT, task A
    verbatim, work_files carried.
    """
    core = _core_at(tmp, session_id)
    ok, err = core.restore_snapshot(
        "IDLE", A_TASK, "", "q4-a", waiting_for_user=True, work_files=[A_FILE]
    )
    assert ok, err
    assert core.phase == "COLLECT"
    assert core.task == A_TASK
    assert core.work_files == [A_FILE]
    assert core.waiting_for_user is False
    return core


class ResumeOverwriteGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_q4b_paraphrase_after_resume_keeps_task_and_files(self):
        # (a) — REPRODUCTION -B: resume -> set_task paraphrase own ->
        # task verbatim KEPT + work_files STAY filled.
        # Pre-fix: task overwritten + work_files [] (FAIL).
        core = _resumed_core(self.tmp, "b-q4")
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core.work_files, [A_FILE])
        self.assertEqual(core.phase, "COLLECT")
        self.assertIs(core.waiting_for_user, False)
        # Persistence: instance new read state the same.
        core2 = _core_at(self.tmp, "b-q4")
        self.assertEqual(core2.task, A_TASK)
        self.assertEqual(core2.work_files, [A_FILE])

    def test_paraphrase_after_phase_move_goes_through(self):
        # (b) — LIMIT window: so agent move phase after resume,
        # guard release — set_task paraphrase apply normal (task
        # overwritten, work_files reset). This that distinguish guard
        # window-resume from guard global.
        core = _resumed_core(self.tmp, "b-plan")
        ok, err = core.set_phase("PLAN")
        assert ok, err
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, PARAPHRASE)
        self.assertEqual(core.work_files, [])

    def test_genuinely_different_task_after_resume_goes_through(self):
        # (c) — Task that CHANGE substance after resume stay
        # overwritten normal (guard only hold paraphrase/equivalent).
        core = _resumed_core(self.tmp, "b-diff")
        ok, err = core.set_task(DIFFERENT_TASK)
        assert ok, err
        self.assertEqual(core.task, DIFFERENT_TASK)
        self.assertEqual(core.work_files, [])

    def test_second_paraphrase_still_kept_while_no_transition(self):
        # (d) — CHANGED (decision design: one-shot via consumption,
        # path 1): paraphrase FIRST that held CONSUME window
        # — flag clean — become paraphrase second PASS normal (task
        # change, work_files reset). Semantic old ("guard NOT
        # one-shot: paraphrase second also held during none yet
        # transition phase") REVERSED; test this updated follow
        # decision that. See test_r18_flag.py (b) for pin new.
        core = _resumed_core(self.tmp, "b-twice")
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core.work_files, [A_FILE])
        ok, err = core.set_task("Ringkasan renovasi teras rumah dan lantai keramik")
        assert ok, err
        self.assertEqual(core.task, "Ringkasan renovasi teras rumah dan lantai keramik")
        self.assertEqual(core.work_files, [])

    def test_non_resumed_paraphrase_resets_files(self):
        # (e) — PIN REGRESSION MAIN: in outside window post-resume,
        # set_task paraphrase behave like previously — task overwritten
        # + work_files reset. Guard Does not change set_task normal.
        core = _core_at(self.tmp, "normal")
        core.set_phase("COLLECT")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        self.assertTrue(core.note_work_file(A_FILE))
        self.assertEqual(core.work_files, [A_FILE])
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, PARAPHRASE)
        self.assertEqual(core.work_files, [])

    def test_identical_and_clear_after_resume(self):
        # (f) — Summary identical after resume stay kept
        # (behavior old, not guard); clear explicit stay road
        # normal (task emptied, work_files reset).
        core = _resumed_core(self.tmp, "b-same")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core.work_files, [A_FILE])
        ok, err = core.set_task("")
        assert ok, err
        self.assertEqual(core.task, "")
        self.assertEqual(core.work_files, [])

    def test_render_context_names_resume(self):
        # (g) — Context per-turn name result resume so that agent know
        # DO NOT set_task repeat — and note that missing after
        # move phase (window guard already via).
        core = _resumed_core(self.tmp, "b-ctx")
        ctx = core.render_context()
        assert ctx is not None
        self.assertIn("resume", ctx)
        self.assertIn(A_TASK, ctx)
        core.set_phase("PLAN")
        self.assertNotIn("resume", core.render_context() or "")

    def test_status_just_resumed(self):
        # (h) — core_status show window guard (can read
        # maintainer live without open file log).
        core = _resumed_core(self.tmp, "b-status")
        self.assertIs(core.status()["just_resumed"], True)
        core.set_phase("PLAN")
        self.assertIs(core.status()["just_resumed"], False)


class TaskEquivalenceTest(unittest.TestCase):
    def test_same_content_tokens_equivalent(self):
        # Paraphrase -B: all token content new there is in old task.
        self.assertIs(core_mod._tasks_equivalent(A_TASK, PARAPHRASE), True)

    def test_extension_equivalent(self):
        # Task same + new details: token old covered full in new.
        self.assertIs(
            core_mod._tasks_equivalent(
                A_TASK,
                "Lanjutkan rencana renovasi teras rumah — pilih lantai "
                "keramik yang tahan hujan, anggaran 5 juta",
            ),
            True,
        )

    def test_subset_of_three_content_tokens_equivalent(self):
        # Subset short (>= 3 token content) = task the same, narrowed.
        self.assertIs(core_mod._tasks_equivalent(A_TASK, "Pilih lantai keramik"), True)

    def test_different_task_not_equivalent(self):
        self.assertIs(core_mod._tasks_equivalent(A_TASK, DIFFERENT_TASK), False)

    def test_synonym_rewrite_not_equivalent(self):
        # LIMIT honest: rewrite synonym (without vocabulary content together)
        # NOT caught guard — false negative, behavior old.
        self.assertIs(
            core_mod._tasks_equivalent(A_TASK, "Ganti ubin serambi depan"), False
        )

    def test_one_or_two_shared_tokens_not_equivalent(self):
        # Floor >= 3 token match block false positive one word.
        self.assertIs(core_mod._tasks_equivalent(A_TASK, "Beli keramik"), False)
        self.assertIs(core_mod._tasks_equivalent(A_TASK, "Cat dinding"), False)

    def test_empty_or_stopwords_only_not_equivalent(self):
        self.assertIs(core_mod._tasks_equivalent(A_TASK, ""), False)
        self.assertIs(core_mod._tasks_equivalent("", PARAPHRASE), False)
        self.assertIs(core_mod._tasks_equivalent(A_TASK, "lanjutkan tugas ini"), False)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Unit test (gap — set_task when IDLE) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (session local-example-19..., 14:14-14:16 WIB):
agent land IDLE WITHOUT task (``core_task`` set first FAIL —
"need 'summary' non-empty"), then ``core_task`` set OK while IDLE
and say "Already recorded as task active (IDLE waiting for a choice
You)". BUT ``set_task`` clean ``waiting_for_user`` (by design
— "new task not task that currently waiting"), and landing IDLE
earlier NOT set waiting because task still empty. Result: IDLE +
task filled + waiting=False — exemption layer 1a not fire, gate
fail + (1/3), final EXECUTE, waiting=False. Agent trapped
forever in waiting=False — there is no path fix: ``set_task``
clean waiting, and there is no that setting it return.

Under test: ``set_task`` LOWER REPEAT waiting if task FIRST
appear while IDLE ("" -> T when IDLE = waiting —, option (i)
that narrowed). Not (i) naive ("IDLE + new task non-empty ->
True"): replace task when ALREADY waiting stay clean
waiting (pin — "new task not task that currently waiting",
``test_new_task_clears_waiting`` in test_r9_resume.py). That change
only shape: old task empty + new task non-empty + phase IDLE.

Impact contract that deliberate (not regression — see DECISIONS-DRAFT
): session that record task while IDLE now Waiting-IDLE, become
resume candidate (test (g)) — two control negative old (/) that
use shape this as "not candidate" updated to contract new.
``task_start``/``task_resume`` from Waiting-IDLE STAY -> COLLECT
(); ``restore_snapshot`` from source Waiting-IDLE stay
end COLLECT + waiting=False.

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
from mayo_core import resume as resume_mod  # noqa: E402

A2_TASK = (
    "Daftar periksa persiapan pindahan rumah: tanya dulu pilihan mandiri atau jasa"
)


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r14st-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _a2_shape_core(tmp: Path, session_id: str) -> core_mod.Core:
    """Shape: land IDLE WITHOUT task, then content task while IDLE.

    ``core_phase`` -> IDLE from IDLE is no-op (phase already IDLE) —
    exactly trace live (msg 26414: note "task not recorded yet...").
    """
    core = _core_at(tmp, session_id)
    ok, err = core.set_phase("IDLE")
    assert ok, err  # no-op legitimate
    assert core.phase == "IDLE"
    assert core.task == ""
    assert core.waiting_for_user is False
    return core


class SetTaskWhileIdleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_set_task_while_idle_without_task_sets_waiting(self):
        # (a) — GAP: IDLE without task -> set_task task non-empty
        # -> waiting=True (not False forever).
        core = _a2_shape_core(self.tmp, "a2")
        ok, err = core.set_task(A2_TASK)
        assert ok, err
        self.assertEqual(core.phase, "IDLE")
        self.assertEqual(core.task, A2_TASK)
        self.assertIs(core.waiting_for_user, True)
        # Persistence: instance new read marker the same.
        self.assertIs(_core_at(self.tmp, "a2").waiting_for_user, True)

    def test_set_task_outside_idle_keeps_waiting_false(self):
        # (b) — not leak to phase other: COLLECT + EXECUTE + task
        # new -> waiting stay False.
        for steps, sid in ((("COLLECT",), "b1"), (("COLLECT", "PLAN"), "b2")):
            core = _core_at(self.tmp, sid)
            for step in steps:
                ok, err = core.set_phase(step)
                assert ok, err
            ok, err = core.set_task(A2_TASK)
            assert ok, err
            self.assertEqual(core.phase, steps[-1])
            self.assertIs(core.waiting_for_user, False)
        core = _core_at(self.tmp, "b3")
        core.set_phase("COLLECT")
        core.set_phase("PLAN")
        core.set_phase("EXECUTE")
        ok, err = core.set_task(A2_TASK)
        assert ok, err
        self.assertEqual(core.phase, "EXECUTE")
        self.assertIs(core.waiting_for_user, False)

    def test_set_task_empty_while_idle_keeps_waiting_false(self):
        # (c) — IDLE without task + set_task empty / space only ->
        # waiting stay False (IDLE without task = finished, not waiting).
        core = _a2_shape_core(self.tmp, "c1")
        ok, err = core.set_task("")
        assert ok, err
        self.assertEqual(core.task, "")
        self.assertIs(core.waiting_for_user, False)
        core2 = _a2_shape_core(self.tmp, "c2")
        ok, err = core2.set_task("   ")
        assert ok, err
        self.assertIs(core2.waiting_for_user, False)

    def test_task_start_and_resume_from_idle_waiting_still_collect(self):
        # (d) — anti-regression: new task / continue work from
        # Waiting-IDLE (that now built via path) STAY ->
        # COLLECT, waiting cleaned by _persist.
        core = _a2_shape_core(self.tmp, "d1")
        core.set_task(A2_TASK)
        self.assertIs(core.waiting_for_user, True)
        out = core.sync("task_start")
        self.assertTrue(out["changed"])
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(core.phase, "COLLECT")
        self.assertIs(core.waiting_for_user, False)

        core2 = _a2_shape_core(self.tmp, "d2")
        core2.set_task(A2_TASK)
        self.assertIs(core2.waiting_for_user, True)
        out = core2.sync("task_resume")
        self.assertTrue(out["changed"])
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(core2.phase, "COLLECT")
        self.assertIs(core2.waiting_for_user, False)

    def test_replacing_task_while_idle_waiting_clears_waiting(self):
        # (e) — pin kept: new task (replacement) when
        # ALREADY waiting = agent move to work new, not waiting
        # old task — waiting cleaned. This is that distinguish (i)
        # that narrowed from (i) naive.
        core = _core_at(self.tmp, "e1")
        core.set_phase("COLLECT")
        core.set_task("tugas menunggu jawaban")
        core.set_phase("PLAN")
        core.set_phase("EXECUTE")
        ok, err = core.set_phase("IDLE")
        assert ok, err
        self.assertIs(core.waiting_for_user, True)
        ok, err = core.set_task("tugas baru yang berbeda")
        assert ok, err
        self.assertEqual(core.task, "tugas baru yang berbeda")
        self.assertIs(core.waiting_for_user, False)

    def test_restore_snapshot_from_idle_waiting_ends_collect_not_waiting(self):
        # (f) — restore_snapshot call set_task while IDLE (task
        # source enter to slot empty) — True momentary that REQUIRED
        # cleaned apply_path to COLLECT; restore Must not
        # leave new session in state waiting.
        core = _core_at(self.tmp, "f1")
        ok, err = core.restore_snapshot(
            "IDLE", A2_TASK, "", "sumber-a2", waiting_for_user=True
        )
        assert ok, err
        self.assertEqual(core.phase, "COLLECT")
        self.assertEqual(core.task, A2_TASK)
        self.assertIs(core.waiting_for_user, False)

    def test_idle_task_filled_session_is_resume_candidate(self):
        # (g) — fix that real in path resume: session shape
        # now candidate (Waiting-IDLE + task non-empty), become session
        # other can finding it — not again Taskless IDLE that
        # not resumable. This pin contract new (/ old
        # use shape this as control "not candidate").
        core = _a2_shape_core(self.tmp, "g1")
        core.set_task(A2_TASK)
        cands = resume_mod.list_candidates(self.tmp / "data")
        self.assertEqual([c["session_id"] for c in cands], ["g1"])
        self.assertIs(cands[0]["waiting_for_user"], True)
        found = resume_mod.find_resume(self.tmp / "data", "pindahan rumah")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["session_id"], "g1")


if __name__ == "__main__":
    unittest.main(verbosity=2)

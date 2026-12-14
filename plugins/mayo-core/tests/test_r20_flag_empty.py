"""Unit test (caveat flag task-empty) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (reported builder, confirmed maintainer from code):
``restore_snapshot`` (core.py) set flag ``resumed_from`` WITHOUT
condition task — ``if task:`` only wrap ``set_task``, not flag.
``set_task`` task first from empty pass ALL branch guard
(condition ``old.strip()`` in branch guard + branch replace-task), become
flag hanging; paraphrase task first afterwards can held
wrong (old non-empty + flag set + equivalent -> guard fire).

Fix defensive 2 place (decision maintainer, ADOPTION):
(i) ``restore_snapshot`` set flag Only if task that
restored non-empty; (ii) ``set_task`` task FIRST from empty
(``not old.strip() and summary.strip()``) temporary flag set
-> clean flag (window guard without old task not meaningful).

That Unchanged (pinned here): (waiting=True for task
first in IDLE); guard paraphrase task result resume (old non-empty)
stay fire + consume flag (path 1); path consumption flag 2
(transition phase first) and 3 (replace task total) stay;
``set_task("")`` consume flag stay (test).

Jangkauan honest: via tool live, restore task empty NOT
reachable — the only caller restore_snapshot is handler
resume (tools.py) that only forward candidate list_candidates
(task non-empty, ``_resumable_shape``). This hygiene FIRE defensive;
verdict live = "repo-tested only".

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

# Task + paraphrase the same with test_r18_flag.py (B).
A_TASK = (
    "Rencana renovasi teras rumah: pilih lantai keramik yang tahan hujan, "
    "cat dinding luar, dan susun anggaran"
)
A_FILE = "/tmp/r20-q4-teras.md"
PARAPHRASE = "Lanjutkan rencana renovasi teras rumah — pilih lantai keramik"
DIFFERENT_TASK = "Buatkan jadwal liburan keluarga ke Bali 4 hari"
NEW_PARAPHRASE = "Jadwal liburan keluarga ke Bali selama 4 hari"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r20fe-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _resumed_core(tmp: Path, session_id: str) -> core_mod.Core:
    """Session B fresh the new one only resume task A (Waiting-IDLE)."""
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


def _flagged_empty_core(tmp: Path, session_id: str) -> core_mod.Core:
    """Session with flag set BUT task empty.

    Fixture gap pre-: state old (restore task empty before
    fix set flag without condition) that loaded repeat — flag
    "src-old" survive in state temporary task "". Set directly
    in state because, post-fix, restore_snapshot task empty
    no longer can produce state this via FIRE.
    """
    core = _core_at(tmp, session_id)
    assert core.task == ""
    assert core.phase == "IDLE"
    core._state["resumed_from"] = "src-lama"
    return core


class RestoreEmptyTaskFlagTest(unittest.TestCase):
    """(i) — restore_snapshot task empty not set flag."""

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_restore_empty_task_sets_no_flag(self):
        # (a) — CORE (i): restore task "" -> flag "" (pre-fix:
        # flag = source_session_id), phase stay COLLECT (source
        # Waiting-IDLE), task stay "".
        core = _core_at(self.tmp, "b-empty")
        ok, err = core.restore_snapshot(
            "IDLE", "", "", "src-empty", waiting_for_user=True
        )
        assert ok, err
        self.assertEqual(core.phase, "COLLECT")
        self.assertEqual(core.task, "")
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)
        self.assertIs(core.status()["just_resumed"], False)
        # Persistence: instance new also see flag empty.
        self.assertIs(_core_at(self.tmp, "b-empty")._just_resumed(), False)

    def test_restore_whitespace_only_task_sets_no_flag(self):
        # (b) — LIMIT (i): task "space only" also not task
        # non-empty — flag stay "" (``.strip()`` under test,
        # not truth string raw).
        core = _core_at(self.tmp, "b-ws")
        ok, err = core.restore_snapshot(
            "IDLE", "   ", "", "src-ws", waiting_for_user=True
        )
        assert ok, err
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)

    def test_restore_nonempty_task_still_sets_flag(self):
        # (c) — PIN REGRESSION (i): restore task non-empty -> flag
        # set like previously. Without pin this, fix (i)
        # can over-clear and turn off guard resume normal.
        core = _resumed_core(self.tmp, "b-nonempty")
        self.assertEqual(core._state.get("resumed_from"), "q4-a")
        self.assertIs(core._just_resumed(), True)
        self.assertIs(core.status()["just_resumed"], True)
        # Persistence: instance new read flag the same.
        self.assertEqual(
            _core_at(self.tmp, "b-nonempty")._state.get("resumed_from"), "q4-a"
        )


class FirstTaskFromEmptyClearsFlagTest(unittest.TestCase):
    """(ii) — task first from empty clean flag."""

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_first_task_from_empty_clears_flag_and_sets_waiting(self):
        # (a) — CORE (ii): flag set + task empty -> set_task
        # task first -> flag CLEAN + stored, and stay:
        # waiting=True (task first while IDLE = waiting).
        core = _flagged_empty_core(self.tmp, "b-first")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)
        self.assertIs(core.waiting_for_user, True)
        # Persistence consumption: instance new see window close.
        core2 = _core_at(self.tmp, "b-first")
        self.assertEqual(core2._state.get("resumed_from"), "")
        self.assertIs(core2._just_resumed(), False)
        self.assertIs(core2.waiting_for_user, True)

    def test_paraphrase_of_first_task_not_held(self):
        # (b) — SCENARIO DAMAGE: after task first
        # recorded from empty, its paraphrase MUST NOT held.
        # Pre-fix: flag still set -> guard fire -> task
        # first verbatim kept (FAIL) + work_files intact.
        core = _flagged_empty_core(self.tmp, "b-para")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, PARAPHRASE)
        self.assertEqual(core.work_files, [])
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)

    def test_first_task_from_empty_without_flag_unchanged(self):
        # (c) — WITHOUT flag: task first from empty behave
        # like previously — waiting=True, flag stay "".
        core = _core_at(self.tmp, "b-plain")
        self.assertEqual(core._state.get("resumed_from"), "")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertIs(core.waiting_for_user, True)
        self.assertEqual(core._state.get("resumed_from"), "")

    def test_empty_set_task_does_not_clear_flag(self):
        # (d) — LIMIT (ii): set_task("") from empty NOT task
        # first non-empty — branch (ii) not fire; flag stay
        # (that consume flag when task emptied is path
        # 3, that require old non-empty — here old
        # already empty, become there is no that consumed).
        core = _flagged_empty_core(self.tmp, "b-stay")
        ok, err = core.set_task("")
        assert ok, err
        self.assertEqual(core.task, "")
        self.assertEqual(core._state.get("resumed_from"), "src-lama")
        self.assertIs(core._just_resumed(), True)


class ResumeGuardRegressionTest(unittest.TestCase):
    """Pin regression — guard task result resume (old non-empty) intact."""

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_paraphrase_of_resumed_task_still_held(self):
        # (a) — MIRROR test_r18_flag (b): paraphrase task result resume
        # stay HELD (task verbatim + work_files intact) and guard
        # consume flag (path 1). Fix must not
        # weaken guard this — branch (ii) only fire if
        # old EMPTY, here old non-empty.
        core = _resumed_core(self.tmp, "b-guard")
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core.work_files, [A_FILE])
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)
        # Paraphrase second pass normal (one-shot).
        ok, err = core.set_task(DIFFERENT_TASK)
        assert ok, err
        self.assertEqual(core.task, DIFFERENT_TASK)

    def test_replace_resumed_task_still_consumes_flag(self):
        # (b) — MIRROR test (a): replace task result resume with
        # task non-equivalent stay consume flag (path 3).
        core = _resumed_core(self.tmp, "b-replace")
        ok, err = core.set_task(DIFFERENT_TASK)
        assert ok, err
        self.assertEqual(core.task, DIFFERENT_TASK)
        self.assertEqual(core.work_files, [])
        self.assertEqual(core._state.get("resumed_from"), "")
        # Paraphrase new task not held.
        ok, err = core.set_task(NEW_PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, NEW_PARAPHRASE)

    def test_restore_empty_then_first_task_then_paraphrase(self):
        # (c) — FLOW END-TO-END (i)+(ii): restore task empty
        # (flag not set) -> task first -> paraphrase pass.
        # Close loop: without (i) also, (ii) only already enough; with
        # both, there is no path flag hanging that remaining.
        core = _core_at(self.tmp, "b-e2e")
        ok, err = core.restore_snapshot(
            "IDLE", "", "", "src-e2e", waiting_for_user=True
        )
        assert ok, err
        self.assertEqual(core._state.get("resumed_from"), "")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        # Phase already COLLECT after restore (not IDLE), become
        # not set waiting here — that pinned: flag stay "".
        self.assertIs(core.waiting_for_user, False)
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, PARAPHRASE)
        self.assertEqual(core._state.get("resumed_from"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)

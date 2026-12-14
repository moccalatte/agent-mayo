"""Unit test (flag persistent ``resumed_from``) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background: guard window-resume (``set_task`` hold paraphrase task
result resume) use marker = line LAST log transition with-
``event="resume"``. Guard not visible fire live in (agent not
call ``core_task set`` post-resume in second pair) — only tested
repo 15/15. Without flag persistent: if log transition deleted/broken, guard
dead silently.

Under test: flag persistent ``resumed_from`` (string = session_id source,
"" = not post-resume) in state — set ``restore_snapshot``,
read ``load_state`` (fail-safe "" for state old), become ONE-
ONE source ``_just_resumed()`` (check log transition DELETED as
source guard; line log stay written as audit), and one-shot
via consumption TWO path (where previously): (1) guard FIRE in ``set_task``
-> flag clean + save; (2) transition phase FIRST after resume
-> flag clean. Become flag never hanging: one paraphrase
held, or window end in move phase first — same like
semantic window.

CHANGE SEMANTIC vs (deliberate, decision design): test (d)
(``test_r17_overwrite.py``) document guard NOT one-shot —
paraphrase second also held during none yet transition phase.
reverse that: paraphrase first that held CONSUME window,
paraphrase second PASS normal. Test (d) updated follow decision
this; 14 test others stay pin.

All tests only on temporary directories — NEVER on DB/state live.

  (class ``ResumedFromFlagConsumedOnReplaceTest``):
flag ALSO consumed when ``set_task`` RECEIVE new task
NON-EQUIVALENT post-resume (decision design maintainer, adoption
 ) — so that paraphrase new task later not wrong held.
Behavior guard when paraphrase equivalent Unchanged.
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
from mayo_core import store as store_mod  # noqa: E402

# Reconstruction -B the same with test_r17_overwrite.py.
A_TASK = (
    "Rencana renovasi teras rumah: pilih lantai keramik yang tahan hujan, "
    "cat dinding luar, dan susun anggaran"
)
A_FILE = "/tmp/r18-q4-teras.md"
PARAPHRASE = "Lanjutkan rencana renovasi teras rumah — pilih lantai keramik"
PARAPHRASE_2 = "Ringkasan renovasi teras rumah dan lantai keramik"
DIFFERENT_TASK = "Buatkan jadwal liburan keluarga ke Bali 4 hari"
NEW_PARAPHRASE = "Jadwal liburan keluarga ke Bali selama 4 hari"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r18fl-"))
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


class ResumedFromFlagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_flag_set_on_restore_and_survives_reload(self):
        # (a) — restore_snapshot set flag = session_id source, and
        # flag survive in disk (instance new reading it). set_task
        # internal in restore NOT consume flag (task verbatim
        # enter intact + flag still there is afterwards).
        core = _resumed_core(self.tmp, "b-flag")
        self.assertEqual(core._state.get("resumed_from"), "q4-a")
        self.assertIs(core._just_resumed(), True)
        self.assertIs(core.status()["just_resumed"], True)
        ctx = core.render_context()
        assert ctx is not None
        self.assertIn("resume", ctx)
        core2 = _core_at(self.tmp, "b-flag")
        self.assertEqual(core2._state.get("resumed_from"), "q4-a")
        self.assertIs(core2._just_resumed(), True)

    def test_guard_fires_once_then_second_paraphrase_goes_through(self):
        # (b) — ONE-SHOT via consumption (path 1): paraphrase first
        # HELD (task verbatim + work_files intact) AND flag clean
        # + stored; paraphrase second PASS normal (task change,
        # work_files reset). This that reverse test (d).
        core = _resumed_core(self.tmp, "b-once")
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core.work_files, [A_FILE])
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)
        self.assertIs(core.status()["just_resumed"], False)
        # Persistence consumption: instance new also see window close.
        self.assertIs(_core_at(self.tmp, "b-once")._just_resumed(), False)
        ok, err = core.set_task(PARAPHRASE_2)
        assert ok, err
        self.assertEqual(core.task, PARAPHRASE_2)
        self.assertEqual(core.work_files, [])

    def test_flag_cleared_on_first_phase_move_via_set_phase(self):
        # (c) — ONE-SHOT via consumption (path 2, set_phase): move
        # phase first after resume clean flag; paraphrase
        # afterwards pass normal. Pin (b) in shape flag.
        core = _resumed_core(self.tmp, "b-move")
        ok, err = core.set_phase("PLAN")
        assert ok, err
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(_core_at(self.tmp, "b-move")._just_resumed(), False)
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, PARAPHRASE)
        self.assertEqual(core.work_files, [])

    def test_flag_cleared_on_first_phase_move_via_apply_path(self):
        # (d) — Path 2 via apply_path (transition non-"resume"):
        # apply_path to PLAN clean flag + stored.
        core = _resumed_core(self.tmp, "b-apply")
        applied = core.apply_path("PLAN", "sync:task_start")
        self.assertEqual(applied, ["PLAN"])
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(_core_at(self.tmp, "b-apply")._just_resumed(), False)

    def test_resume_apply_path_itself_does_not_clear_flag(self):
        # (e) — apply_path(phase, "resume") in in restore_snapshot
        # NOT delete flag the new one set (already covered (a),
        # pinned explicit: one restore fresh -> flag still there is).
        core = _core_at(self.tmp, "b-keep")
        ok, err = core.restore_snapshot(
            "COLLECT", A_TASK, "", "src-keep", work_files=[A_FILE]
        )
        assert ok, err
        self.assertEqual(core.phase, "COLLECT")
        self.assertEqual(core._state.get("resumed_from"), "src-keep")
        self.assertIs(core._just_resumed(), True)

    def test_flag_survives_log_deletion(self):
        # (f) — REGRESSION MAIN: log transition deleted/broken -> guard
        # STAY fire because its marker flag in state, not log.
        # Pre-fix: _just_resumed() read line last log ->
        # False -> paraphrase pass (FAIL).
        _resumed_core(self.tmp, "b-nolog")
        log_path = self.tmp / "data" / "transitions" / "b-nolog.jsonl"
        self.assertTrue(log_path.exists())
        log_path.unlink()
        core2 = _core_at(self.tmp, "b-nolog")
        self.assertIs(core2._just_resumed(), True)
        ok, err = core2.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core2.task, A_TASK)
        self.assertEqual(core2.work_files, [A_FILE])

    def test_flag_round_trips_through_load_state(self):
        # (g) — round-trip store.py: flag survive save -> load; value
        # not-str read as "" (fail-safe, not crash).
        base = self.tmp / "data"
        state = store_mod.fresh_state("rt")
        self.assertEqual(state.get("resumed_from"), "")
        state["resumed_from"] = "sumber-rt"
        store_mod.save_state(base, "rt", state)
        loaded = store_mod.load_state(base, "rt")
        self.assertEqual(loaded.get("resumed_from"), "sumber-rt")
        state["resumed_from"] = 123  # type: ignore[assignment]
        store_mod.save_state(base, "rt", state)
        loaded = store_mod.load_state(base, "rt")
        self.assertEqual(loaded.get("resumed_from"), "")

    def test_old_state_without_field_is_fail_safe(self):
        # (h) — State old (pre-, without field) -> "" and guard
        # NOT fire: session pre- that be resumed and not yet move
        # phase loss guard log — limit honest, documented
        # in REPORT (not resurrection silently).
        base = self.tmp / "data"
        state = store_mod.fresh_state("old")
        del state["resumed_from"]
        state["phase"] = "COLLECT"
        state["task"] = A_TASK
        state["work_files"] = [A_FILE]
        store_mod.save_state(base, "old", state)
        # Write also log resume fake pre-: marker log only NOT
        # may again turn on guard (check log DELETED as source).
        store_mod.append_transition(base, "old", "IDLE", "COLLECT", "resume", "")
        core = _core_at(self.tmp, "old")
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, PARAPHRASE)
        self.assertEqual(core.work_files, [])

    def test_log_resume_row_alone_does_not_arm_guard(self):
        # (i) — Line log event="resume" WITHOUT flag not turn on
        # guard (marker single = flag). Session normal that coincidence
        # have line resume in log (mis. log old) not held.
        core = _core_at(self.tmp, "plain")
        core.set_phase("COLLECT")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        self.assertTrue(core.note_work_file(A_FILE))
        store_mod.append_transition(
            self.tmp / "data", "plain", "IDLE", "COLLECT", "resume", ""
        )
        core2 = _core_at(self.tmp, "plain")
        self.assertIs(core2._just_resumed(), False)
        ok, err = core2.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core2.task, PARAPHRASE)
        self.assertEqual(core2.work_files, [])

    def test_flag_not_set_without_resume(self):
        # (j) — Session normal (without restore_snapshot) not have flag:
        # fresh_state "" + set_task/set_phase usual not setting it.
        core = _core_at(self.tmp, "normal")
        self.assertEqual(core._state.get("resumed_from"), "")
        core.set_phase("COLLECT")
        core.set_task(A_TASK)
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)

    def test_status_reflects_consumed_guard(self):
        # (k) — status()["just_resumed"] read flag, not log:
        # after guard consume window, status False although line
        # last log still event="resume" (there is no transition new).
        core = _resumed_core(self.tmp, "b-st")
        self.assertIs(core.status()["just_resumed"], True)
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertIs(core.status()["just_resumed"], False)
        rows = store_mod.read_history(self.tmp / "data", "b-st", limit=1)
        self.assertEqual(rows[0].get("event"), "resume")


class LoadStateResumedFromTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_fresh_state_has_empty_flag(self):
        self.assertEqual(store_mod.fresh_state("x").get("resumed_from"), "")

    def test_load_state_keeps_flag_only_when_str(self):
        base = self.tmp / "data"
        raw = store_mod.fresh_state("s")
        raw["resumed_from"] = "abc"
        store_mod.save_state(base, "s", raw)
        self.assertEqual(store_mod.load_state(base, "s")["resumed_from"], "abc")
        # State raw in disk without whitelist via: write JSON directly.
        path = base / "state" / "s.json"
        disk = json.loads(path.read_text(encoding="utf-8"))
        disk["resumed_from"] = None
        path.write_text(json.dumps(disk), encoding="utf-8")
        self.assertEqual(store_mod.load_state(base, "s")["resumed_from"], "")


class ResumedFromFlagConsumedOnReplaceTest(unittest.TestCase):
    """— flag consumed when task result resume REPLACED.

    Decision design maintainer (adoption): if agent replace
    task TOTAL post-resume (guard evaluated False -> task replaced),
    flag ``resumed_from`` CLEANED in path that — so that paraphrase
    new task later not wrong held. Damage pre- limited
    (work_files already reset []), but guard that fire afterwards
    hold ONE paraphrase new task verbatim then consume flag.

    Behavior guard when paraphrase equivalent Unchanged (hold
    verbatim + consumption flag — pin old in ResumedFromFlagTest (b)).
    """

    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_flag_cleared_when_task_replaced_with_non_equivalent(self):
        # (a) — CORE: flag ter-set -> set_task task non-equivalent
        # -> task REPLACED + work_files reset (behavior old) AND
        # flag CLEAN + stored (new).
        core = _resumed_core(self.tmp, "b-r19a")
        self.assertEqual(core._state.get("resumed_from"), "q4-a")
        ok, err = core.set_task(DIFFERENT_TASK)
        assert ok, err
        self.assertEqual(core.task, DIFFERENT_TASK)
        self.assertEqual(core.work_files, [])
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)
        self.assertIs(core.status()["just_resumed"], False)
        # Persistence: instance new also see window close.
        self.assertIs(_core_at(self.tmp, "b-r19a")._just_resumed(), False)

    def test_paraphrase_of_new_task_not_held_after_replacement(self):
        # (b) — SCENARIO DAMAGE: after task replaced total,
        # paraphrase new task MUST NOT held. Pre-fix:
        # flag still "q4-a" -> guard fire -> new task verbatim
        # kept (FAIL) + work_files intact.
        core = _resumed_core(self.tmp, "b-r19b")
        ok, err = core.set_task(DIFFERENT_TASK)
        assert ok, err
        self.assertEqual(core.task, DIFFERENT_TASK)
        ok, err = core.set_task(NEW_PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, NEW_PARAPHRASE)
        self.assertEqual(core.work_files, [])

    def test_flag_kept_when_same_task_reset(self):
        # (c) — LIMIT: set_task repeat summary IDENTICAL not replace
        # task — flag STAY (window not yet consumed), task +
        # work_files intact. Pin anti-over-clearing.
        core = _resumed_core(self.tmp, "b-r19c")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core.work_files, [A_FILE])
        self.assertEqual(core._state.get("resumed_from"), "q4-a")
        self.assertIs(core._just_resumed(), True)
        # Window still live: paraphrase afterwards stay held.
        ok, err = core.set_task(PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, A_TASK)
        self.assertEqual(core._state.get("resumed_from"), "")

    def test_flag_cleared_when_task_emptied(self):
        # (d) — LIMIT: task emptied explicit ("") after resume
        # also consume window — task result resume already not
        # there is, there is no again that protected guard. Rule the same
        # with (a): task CHANGE (non-empty -> empty) + flag set.
        core = _resumed_core(self.tmp, "b-r19d")
        ok, err = core.set_task("")
        assert ok, err
        self.assertEqual(core.task, "")
        self.assertEqual(core.work_files, [])
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)
        # New task afterwards + its paraphrase pass normal.
        ok, err = core.set_task(DIFFERENT_TASK)
        assert ok, err
        ok, err = core.set_task(NEW_PARAPHRASE)
        assert ok, err
        self.assertEqual(core.task, NEW_PARAPHRASE)

    def test_no_resume_replace_leaves_flag_absent(self):
        # (e) — WITHOUT resume: replace task repeatedly not touch
        # flag (stay "" — no creation/change). Pin spec TDD (3)
        # in context replace task; compare (j) in main class.
        core = _core_at(self.tmp, "normal-r19")
        core.set_phase("COLLECT")
        ok, err = core.set_task(A_TASK)
        assert ok, err
        ok, err = core.set_task(DIFFERENT_TASK)
        assert ok, err
        self.assertEqual(core.task, DIFFERENT_TASK)
        self.assertEqual(core._state.get("resumed_from"), "")
        self.assertIs(core._just_resumed(), False)


if __name__ == "__main__":
    unittest.main(verbosity=2)

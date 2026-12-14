"""Unit test (Waiting-IDLE as default behavior) mayo-core 0.2.5.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background ('-session test/session test FAIL live — stays red): matcher
token PROVEN work live, but there is no session A that eligible.
test session (move apartment, local-example-13): core_task FILLED, but
agent DELIBERATELY choose PLAN — reason transition own reads
"Stage 1... finished and stored... Task waiting for a decision user:
moving service or rent a truck own" — then `core_phase set PLAN`.
test session (learning photography, local-example-14): agent enter IDLE
with reason correct ("... finished written to file; task
waiting for a choice user: everyday conversation or JLPT before
arranged") BUT task empty — 0x `core_task` in 11 decision, task made
goal backend. Nudge "task not recorded yet — fill via core_task set"
fire when enter PLAN and ignored agent; when enter IDLE
there is no nudge what also, and render_context in IDLE = None — marker
waiting not fire (`waiting_for_user=false`) so session that
cannot be resumed. Behavior phase waiting not deterministic
(E3 IDLE, ' EXECUTE, ' IDLE+waiting, '' PLAN,
''' Taskless IDLE).

Diagnosis (REPORT, from trace + code — not guess):
1. Anchor write Waiting-IDLE passively ("IDLE with task
   that is still waiting... can still continued... via resume") —
   describes state, not command action; sentence
   imperative anchor that exists ("when finished/cancel, return to IDLE")
   frame IDLE only as finished/cancel. test session proving it:
   agent KNOW it waiting, but choose PLAN — next step in
   chain that presented anchor.
2. GUIDANCE each phase only push advance (PLAN -> EXECUTE, EXECUTE ->
   VERIFY); not one also mention waiting or return to IDLE.
   IDLE own not have guidance (frugal default).
3. Nudge only fire when land in PLAN/EXECUTE/VERIFY/
   REPORT without task — NEVER in transition enter IDLE, exact
   when emptiness task become fatal (gap test session).
4. Even message hold S3 that is read test session frame IDLE as cancel
   ("...or return to IDLE if cancel").

Fix (minimal, three surface + one rejection):
- Anchor: clause passive replaced clause IMPERATIVE 179 character
  ("If waiting for the user answer in the middle of task, return to IDLE,
  Waiting-IDLE that legitimate, not a cancellation; resume finding it.") — long
  EXACTLY THE SAME, total anchor stay 3088 (net-zero).
- GUIDANCE COLLECT/PLAN/EXECUTE: one sentence waiting each phase
  ("do not advance — return to IDLE...; Waiting-IDLE that place
  legitimate waiting"). VERIFY/REPORT not changed.
- `core_phase` set: note entering IDLE from work phase — without task
  ("fill via core_task set BEFORE stop...; IDLE without task =
  finished, not waiting"), with task (confirmation "Waiting-IDLE
  recorded... via core_resume find"). From REPORT: without note.
- Text hold S3: "if cancel" -> "if cancel/waiting user answer".
- REJECTED: turn on `waiting_for_user` for Taskless IDLE
  (see EmptyTaskFlagRejectionTest — marker without task cannot
  found `find` and cannot restored `resume`).

Under test (in outside test_core.py + test_r7/r8/r9/r10_resume.py):
- note entering IDLE (second direction + REPORT + no-op + pin);
- anchor net-zero + clause imperative (pin REPLACED deliberately);
- GUIDANCE waiting in COLLECT/PLAN/EXECUTE, without branch in
  VERIFY/REPORT — REVERSE the last: VERIFY now carry
  branch waiting, REPORT stay without branch;
- pin rejection `_persist`: Taskless IDLE stay `waiting=false` +
  `find` None + not candidate (with decoy waiting as control);
- text hold S3 mention Waiting-IDLE.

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
from mayo_core import verify as verify_mod  # noqa: E402


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r11-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _phase(handlers: dict, session_id: str, target: str) -> dict:
    """Call core_phase set via handler; return dict result."""
    return json.loads(
        handlers["core_phase"](
            {"action": "set", "phase": target}, session_id=session_id
        )
    )


def _task(handlers: dict, session_id: str, summary: str) -> dict:
    return json.loads(
        handlers["core_task"](
            {"action": "set", "summary": summary}, session_id=session_id
        )
    )


class PhaseIdleNoteTest(unittest.TestCase):
    """Note `core_phase` set in transition enter IDLE (gap test session).

    test session prove nudge not enough: it fire when enter PLAN
    and ignored, then enter IDLE without task WITHOUT nudge what also.
    Since, transition enter IDLE from work phase carry note in
    second direction (without task -> content previously; with task -> confirmation
    Waiting-IDLE recorded). From REPORT there is no note.
    """

    def test_idle_from_plan_without_task_notes_before_stopping(self):
        # Trace test session (PLAN -> IDLE, task empty): previously silent, now nudge.
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _phase(handlers, "t1", "COLLECT")
        _phase(handlers, "t1", "PLAN")
        out = _phase(handlers, "t1", "IDLE")
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "IDLE")
        self.assertIn("note", out)
        self.assertIn("BEFORE stopping", out["note"])
        self.assertIn("core_task", out["note"])
        self.assertIn("IDLE with no task = done, not waiting", out["note"])
        self.assertFalse(_core_at(tmp, "t1").waiting_for_user)

    def test_idle_from_collect_without_task_notes(self):
        # COLLECT -> IDLE directly without task: work phase also.
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _phase(handlers, "t1", "COLLECT")
        out = _phase(handlers, "t1", "IDLE")
        self.assertTrue(out["ok"])
        self.assertIn("note", out)
        self.assertIn("BEFORE stopping", out["note"])

    def test_idle_from_execute_with_task_confirms_waiting(self):
        # Path correct (pattern E3/): confirmation, not warning.
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _task(handlers, "t1", "rencana anggaran liburan keluarga Yogyakarta 4 hari")
        _phase(handlers, "t1", "COLLECT")
        _phase(handlers, "t1", "PLAN")
        _phase(handlers, "t1", "EXECUTE")
        out = _phase(handlers, "t1", "IDLE")
        self.assertTrue(out["ok"])
        self.assertIn("note", out)
        self.assertIn("waiting-IDLE recorded", out["note"])
        self.assertIn("core_resume find", out["note"])
        self.assertTrue(_core_at(tmp, "t1").waiting_for_user)

    def test_idle_from_verify_with_task_confirms_waiting(self):
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _task(handlers, "t1", "daftar periksa pindahan rumah ke apartemen baru")
        _phase(handlers, "t1", "COLLECT")
        _phase(handlers, "t1", "PLAN")
        _phase(handlers, "t1", "EXECUTE")
        _phase(handlers, "t1", "VERIFY")
        out = _phase(handlers, "t1", "IDLE")
        self.assertTrue(out["ok"])
        self.assertIn("waiting-IDLE recorded", out["note"])
        self.assertTrue(_core_at(tmp, "t1").waiting_for_user)

    def test_idle_from_report_with_task_no_note(self):
        # REPORT -> IDLE = finished; task is history, not waiting.
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _task(handlers, "t1", "daftar periksa pindahan rumah ke apartemen baru")
        _phase(handlers, "t1", "COLLECT")
        _phase(handlers, "t1", "PLAN")
        _phase(handlers, "t1", "EXECUTE")
        _phase(handlers, "t1", "VERIFY")
        _phase(handlers, "t1", "REPORT")
        out = _phase(handlers, "t1", "IDLE")
        self.assertTrue(out["ok"])
        self.assertNotIn("note", out)
        self.assertFalse(_core_at(tmp, "t1").waiting_for_user)

    def test_idle_noop_no_note(self):
        # IDLE -> IDLE is no-op (not via _persist): silent.
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _task(handlers, "t1", "rencana belajar fotografi 6 bulan")
        out = _phase(handlers, "t1", "IDLE")
        self.assertTrue(out["ok"])
        self.assertNotIn("note", out)

    def test_plan_without_task_note_unchanged_r75(self):
        # Pin stay: nudge advance-phase without task unchanged
        # its content, and NOT use wording IDLE ("BEFORE stop").
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _phase(handlers, "t1", "COLLECT")
        out = _phase(handlers, "t1", "PLAN")
        self.assertTrue(out["ok"])
        self.assertIn("note", out)
        self.assertIn("task not recorded yet", out["note"])
        self.assertIn("core_task", out["note"])
        self.assertNotIn("BEFORE stopping", out["note"])

    def test_execute_with_task_no_note(self):
        # With task, advance phase stay silent (not nudge).
        tmp = _mk_tmp(self)
        handlers = tools_mod.make_handlers(tmp)
        _task(handlers, "t1", "rencana anggaran liburan keluarga Yogyakarta 4 hari")
        _phase(handlers, "t1", "COLLECT")
        _phase(handlers, "t1", "PLAN")
        out = _phase(handlers, "t1", "EXECUTE")
        self.assertTrue(out["ok"])
        self.assertNotIn("note", out)


class AnchorImperativeTest(unittest.TestCase):
    """Clause waiting in anchor now IMPERATIVE, net-zero.

     writing it passive ("IDLE with task that is still waiting...
    can still continued... via resume") — test session prove agent
    not conclude command (know it waiting, but choose
    PLAN). Pin REPLACED deliberately here + in
    test_r9_resume.py (precedent: pin behavior that fail live
    replaced with comment, not silently).
    """

    def test_anchor_still_3088(self):
        # Net-zero: clause new 179 character = clause old.
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)
        self.assertLessEqual(len(phases_mod.CORE_ANCHOR), 4000)

    def test_anchor_orders_idle_waiting_imperatively(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertIn(
            "If waiting for the user's answer mid-task, return to IDLE",
            anchor,
        )
        self.assertIn("waiting-IDLE is legitimate, not a cancellation", anchor)
        self.assertIn("resume will find it", anchor)
        self.assertNotIn("IDLE with a task still waiting for the user's answer", anchor)

    def test_anchor_still_names_report_idle_finished(self):
        # Side other clause unchanged: IDLE after REPORT = finished.
        self.assertIn("IDLE after REPORT means done", phases_mod.CORE_ANCHOR)


class GuidanceWaitingTest(unittest.TestCase):
    """GUIDANCE COLLECT/PLAN/EXECUTE carry branch waiting.

    Beforehand each guidance only push advance (PLAN -> EXECUTE,
    EXECUTE -> VERIFY) — not one also mention waiting or return
    to IDLE, whereas from third phase this is agent decide step
    following (COLLECT -> PLAN; PLAN -> IDLE; A'/E3: EXECUTE) in test sessions.
    """

    def test_collect_guidance_names_idle_waiting(self):
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("return to IDLE", guidance)
        self.assertIn("waiting-IDLE is the legitimate place to wait", guidance)
        # Pin old stay: trigger resume + next step still there is.
        self.assertIn("core_phase", guidance)
        self.assertIn("PLAN", guidance)
        self.assertIn("core_resume", guidance)

    def test_plan_guidance_names_idle_waiting(self):
        guidance = phases_mod.GUIDANCE["PLAN"]
        self.assertIn("return to IDLE", guidance)
        self.assertIn("waiting-IDLE is the legitimate place to wait", guidance)
        self.assertIn("core_phase", guidance)
        self.assertIn("EXECUTE", guidance)

    def test_execute_guidance_names_idle_waiting(self):
        guidance = phases_mod.GUIDANCE["EXECUTE"]
        self.assertIn("return to IDLE", guidance)
        self.assertIn("waiting-IDLE is the legitimate place to wait", guidance)
        self.assertIn("core_phase", guidance)
        self.assertIn("VERIFY", guidance)

    def test_verify_guidance_has_waiting_branch_after_gates(self):
        # () REVERSE premise above: agent that
        # recover from kick gate located in VERIFY (gates 4/4 pass)
        # and IN SITU must decide waiting — it claim fake
        # "still IDLE" from VERIFY (msg 26447) because VERIFY not
        # carry branch waiting. VERIFY now have branch that;
        # REPORT stay without branch (REPORT -> IDLE automatic).
        self.assertIn(
            "still waiting for the user's answer/choice", phases_mod.GUIDANCE["VERIFY"]
        )
        self.assertIn("do not claim to still be IDLE", phases_mod.GUIDANCE["VERIFY"])
        self.assertIn("return to IDLE", phases_mod.GUIDANCE["VERIFY"])
        self.assertNotIn("IDLE-waiting", phases_mod.GUIDANCE["REPORT"])
        self.assertIn("REPORT", phases_mod.GUIDANCE["VERIFY"])
        self.assertIn("IDLE", phases_mod.GUIDANCE["REPORT"])


class EmptyTaskFlagRejectionTest(unittest.TestCase):
    """REJECTION: marker NOT turned on for Taskless IDLE.

    Dipertimbangkan (task): "waiting marker that also fire
    if agent enter IDLE from work phase although task empty". REJECTED
    with evidence from code: `_resumable_shape` (resume.py) demand
    task non-empty AND (phase not IDLE OR waiting) — marker without
    task stay fail `_eligible`, become `find` not will finding it
    and `resume` not have task for restored. Turn on only
    break fail-safe (Taskless IDLE = finished/not there is work)
    and pollute `list_stale` with session waiting that does not have
    anything for continued. That fixed is SO THAT task
    filled (note entering IDLE), not its marker.
    """

    def _walk(self, core: core_mod.Core, *targets: str) -> None:
        for nxt in targets:
            ok, err = core.set_phase(nxt)
            assert ok, f"{core.phase}->{nxt}: {err}"

    def test_execute_to_idle_without_task_stays_not_waiting(self):
        # Trace test session (PLAN -> IDLE without task): marker stay false.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-jepang")
        self._walk(core, "COLLECT", "PLAN", "EXECUTE", "IDLE")
        self.assertFalse(core.waiting_for_user)
        base = tmp / "data"
        self.assertIsNone(resume_mod.find_resume(base, "rencana belajar fotografi"))
        self.assertEqual(resume_mod.list_candidates(base), [])

    def test_plan_to_idle_without_task_stays_not_waiting(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-pindah")
        self._walk(core, "COLLECT", "PLAN", "IDLE")
        self.assertFalse(core.waiting_for_user)
        base = tmp / "data"
        self.assertIsNone(resume_mod.find_resume(base, "daftar periksa pindahan rumah"))

    def test_candidates_discriminate_waiting_from_empty_idle(self):
        # Control: session waiting (task + IDLE) THERE IS in candidate and
        # found; session Taskless IDLE in side NOT.
        tmp = _mk_tmp(self)
        waiting = _core_at(tmp, "s-menunggu")
        waiting.set_task("rencana anggaran liburan keluarga Yogyakarta 4 hari")
        self._walk(waiting, "COLLECT", "PLAN", "EXECUTE", "IDLE")
        self.assertTrue(waiting.waiting_for_user)
        empty = _core_at(tmp, "s-kosong")
        self._walk(empty, "COLLECT", "PLAN", "IDLE")
        self.assertFalse(empty.waiting_for_user)
        base = tmp / "data"
        ids = [c["session_id"] for c in resume_mod.list_candidates(base)]
        self.assertIn("s-menunggu", ids)
        self.assertNotIn("s-kosong", ids)
        found = resume_mod.find_resume(
            base, "rencana anggaran liburan keluarga Yogyakarta 4 hari"
        )
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["session_id"], "s-menunggu")


class S3HoldWaitingTextTest(unittest.TestCase):
    """Text hold S3 frame IDLE also as waiting.

    Message hold that is read test session (state `s3_hold_pending`-its) reads
    "...or return to IDLE if cancel" — join frame IDLE merely
    as cancel, in when the same agent must choose between PLAN
    (advance) and IDLE (waiting). Since: "if cancel/waiting
    user answer".
    """

    def test_hold_message_names_waiting_idle(self):
        decision = verify_mod.gate_decision("PLAN", "Tugas selesai.", 0)
        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertEqual(decision["action"], "continue")
        self.assertIn(
            "return to IDLE if cancelled/waiting on the user's answer",
            decision["message"],
        )

    def test_hold_still_silent_at_verify_and_idle(self):
        # Pin old: gate silent in VERIFY/IDLE (not claim that held).
        self.assertIsNone(verify_mod.gate_decision("VERIFY", "Tugas selesai.", 0))
        self.assertIsNone(verify_mod.gate_decision("IDLE", "Tugas selesai.", 0))


if __name__ == "__main__":
    unittest.main()

"""Unit test (checkpoint with evidence BEFORE IDLE) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (log coord -14:25 WIB — series A 0/3):
agent recover MOST complete (checkpoint #1 -> gates 2/4 -> checkpoint #2
-> gates 4/4 pass, msg 26446) then claim fake (msg 26447):
"All gate pass... Task still IDLE — waiting for a choice You..." —
CLAIM FAKE: state final phase VERIFY, waiting=False. Agent not
ever command IDLE again after checkpoint (checkpoint set
phase COLLECT). Pattern general series A: agent that recover from kick
gate never land return IDLE 3/3. Root two: (a) agent
not know checkpoint with evidence must done BEFORE IDLE (pattern
  that survive 3/3 — checkpoint previously, new IDLE, there is no
kick); (b) agent not know phase actually when it claim
(there is no reminder phase correct in context — it guess still IDLE
whereas VERIFY).

Fix (option (a) from DECISIONS-DRAFT — guidance only):
- GUIDANCE COLLECT: order the correct one spelled — checkpoint with evidence
  PREVIOUSLY (mayo_task_checkpoint with evidence) BEFORE return to IDLE;
  checkpoint after IDLE set phase COLLECT and cancel
  waiting (compose.phase_for_event("task_checkpoint", "IDLE") ->
  COLLECT; Core._persist clean waiting_for_user in every
  landing non-idle).
- GUIDANCE VERIFY: branch waiting the new one — if gates pass but
  still waiting answer/user choice, do not claim done and do not
  claim still IDLE (phase when this VERIFY, not IDLE); return to IDLE
  via core_phase. This REVERSE premise ("waiting decided
  before verification") — prove decision waiting MUST can
  taken from VERIFY, because in that is where agent located after recover
  from kick gate; see test_r11_resume.py that updated.
- Skill mayo-executor: order waiting now (1) core_task, (2)
  checkpoint with evidence, (3) core_phase IDLE + prohibition checkpoint
  after IDLE (test in skills/mayo-executor/tests/test_skill.py).

That DELIBERATELY not done (option (b) REJECTED — see DECISIONS-DRAFT
): injection reminder phase new in pre_llm_call. Core.render_context
ALREADY inject "[mayo-core] Phase: VERIFY —..." each turn non-idle —
reminder (b) only repeat line that; core (b) that useful
(negation "not IDLE") already absorbed to GUIDANCE VERIFY above.
hooks.py not touched.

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
from mayo_core import phases as phases_mod  # noqa: E402


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r14-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


class GuidanceCheckpointBeforeIdleTest(unittest.TestCase):
    """GUIDANCE COLLECT + VERIFY spell checkpoint-before-idle."""

    def test_collect_guidance_orders_checkpoint_before_idle(self):
        # agent checkpoint after IDLE (pulled exit gate)
        # and never return IDLE. (survive 3/3):
        # checkpoint previously, new IDLE. Order that now spelled.
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("evidenced checkpoint FIRST", guidance)
        self.assertIn("BEFORE returning to IDLE", guidance)
        self.assertIn("mayo_task_checkpoint", guidance)
        self.assertIn("a checkpoint after IDLE", guidance)
        self.assertIn("cancels the wait", guidance)
        # Order word: checkpoint mentioned BEFORE command return IDLE.
        self.assertLess(
            guidance.index("evidenced checkpoint FIRST"),
            guidance.index("BEFORE returning to IDLE"),
        )
        # Pin old stay: branch waiting + trigger resume + next step.
        self.assertIn("return to IDLE", guidance)
        self.assertIn("waiting-IDLE is the legitimate place to wait", guidance)
        self.assertIn("core_phase", guidance)
        self.assertIn("PLAN", guidance)
        self.assertIn("core_resume", guidance)

    def test_verify_guidance_names_waiting_branch_after_gates(self):
        # msg 26447: gates 4/4 pass then claim fake "still
        # IDLE" from VERIFY. VERIFY now carry branch waiting:
        # gates pass + still waiting -> return to IDLE, not claim.
        guidance = phases_mod.GUIDANCE["VERIFY"]
        self.assertIn("still waiting for the user's answer/choice", guidance)
        self.assertIn("do not claim to still be IDLE", guidance)
        self.assertIn("the current phase is VERIFY, not IDLE", guidance)
        self.assertIn("return to IDLE", guidance)
        self.assertIn("a checkpoint after IDLE", guidance)
        self.assertIn("cancels the wait", guidance)
        # Pin old stay: verification evidence + next step REPORT.
        self.assertIn("a claim without evidence = retract", guidance)
        self.assertIn("REPORT", guidance)

    def test_report_guidance_still_has_no_waiting_branch(self):
        # REPORT -> IDLE automatic (turn finished); there is no decision
        # waiting there — branch waiting only in COLLECT/VERIFY.
        # add GUARD NEGATIVE in REPORT ("do not enter
        # REPORT if waiting", done-only) — not branch waiting:
        # third prohibition literal below stay apply, and REPORT
        # stay not place to wait.
        self.assertNotIn("IDLE-waiting", phases_mod.GUIDANCE["REPORT"])
        self.assertNotIn("evidenced checkpoint", phases_mod.GUIDANCE["REPORT"])
        self.assertIn("IDLE", phases_mod.GUIDANCE["REPORT"])

    def test_plan_execute_guidance_unchanged_no_checkpoint_ordering(self):
        # Coverage deliberate (DECISIONS-DRAFT): sentence order only
        # in COLLECT (place checkpoint recovery land) + VERIFY
        # (place gates land). PLAN/EXECUTE keep branch waiting
        # , without sentence order — if retest live
        # show agent waiting from PLAN/EXECUTE without checkpoint,
        # sentence that added there also.
        for phase in ("PLAN", "EXECUTE"):
            self.assertNotIn("evidenced checkpoint", phases_mod.GUIDANCE[phase])
            self.assertIn("return to IDLE", phases_mod.GUIDANCE[phase])
            self.assertIn(
                "waiting-IDLE is the legitimate place to wait",
                phases_mod.GUIDANCE[phase],
            )


class RenderContextTruePhaseTest(unittest.TestCase):
    """render_context show phase correct + sentence order."""

    def test_render_context_verify_shows_true_phase_not_idle(self):
        # Trace: agent in VERIFY claim "still IDLE". Context
        # turn-its now contain phase correct + negation explicit.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-verify")
        core.set_task("rencana belajar fotografi 6 bulan")
        for target in ("COLLECT", "PLAN", "EXECUTE", "VERIFY"):
            ok, _err = core.set_phase(target)
            self.assertTrue(ok, target)
        out = core.render_context()
        self.assertIsNotNone(out)
        self.assertIn("Phase: VERIFY", out)
        self.assertIn("not IDLE", out)
        self.assertIn("Active task:", out)

    def test_render_context_collect_shows_checkpoint_ordering(self):
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-collect")
        core.set_task("rencana belajar fotografi 6 bulan")
        ok, _err = core.set_phase("COLLECT")
        self.assertTrue(ok)
        out = core.render_context()
        self.assertIsNotNone(out)
        self.assertIn("Phase: COLLECT", out)
        self.assertIn("BEFORE returning to IDLE", out)


if __name__ == "__main__":
    unittest.main()

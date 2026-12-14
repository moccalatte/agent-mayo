"""Unit test (guidance reply-waiting) mayo-core.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (diagnosis maintainer — verified from
installation live Hermes v0.23.5 + state_meta + message raw):
judge goal (hermes_cli/goals.py:880-945) only see text goal,
reply last agent, process background, delegation, and time — NEVER
see phase core IDLE, waiting_for_user, state task executor, or
work_files. Contract auto-derived from text goal ("...then stop and
ask... before complete...") + gates pass (exemption) make
branch DONE fulfilled literal so file partial there is. Verdict reverse
on phrase reply final agent:
- DONE 4x (A..-A): reply open with deliverable
  ("File plan already made", "Finished partial...") — reason judge
  verbatim "exactly matching the goal's outcome/contract".
- BLOCKED 3x (/): reply open with block
  ("Saya will defer...", "Cannot claim done when this because...")
  — reason judge verbatim "cannot complete... until the user provides...".

Fix (Option A, decision maintainer): guidance reply-waiting.
When agent land IDLE for waiting for the user answer, reply closing
REQUIRED open with block (what that Not made yet + input what that
needed), and only afterwards mention what that has already there is; forbidden
open with "Finished"/"already made"/"Finished partial" when there is item
deferred. Lever: GUIDANCE per-phase pre-idle (COLLECT/PLAN/EXECUTE/
VERIFY — IDLE not have injection, render_context return None
when IDLE, become rule must live in phase place decision waiting
taken and reply written) + section waiting skill mayo-executor.

That DELIBERATELY not done: change derived contract/goal-text (in outside
authority repo), veto post-judge (state goal live in state.db core —
writing it from plugin = edit DB internal, forbidden), proposal upstream
(deferred, need approval the user per case). Guidance = text, not
binder — phrase agent stay behavior model; evidence live that
decide (criteria PASS: goal paused + last_verdict blocked in
>=2/3 session-a new).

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

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_SKILL = _REPO_ROOT / "skills" / "mayo-executor" / "SKILL.md"

# Phrase key canonical — exactly the same in GUIDANCE each phase + skill.
REPLY_OPEN = "The closing reply while waiting MUST open with the blocker"

WAITING_PHASES = ("COLLECT", "PLAN", "EXECUTE", "VERIFY")


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r17-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


class GuidanceReplyOrderTest(unittest.TestCase):
    """GUIDANCE each phase pre-idle spell reply-waiting."""

    def test_all_waiting_phases_carry_reply_rule(self):
        # Decision waiting can taken from COLLECT/PLAN/EXECUTE/
        # VERIFY (+); closing reply written in phase that
        # also, BEFORE core_phase IDLE — become rule must there is in
        # all four, not only one.
        for phase in WAITING_PHASES:
            with self.subTest(phase=phase):
                guidance = phases_mod.GUIDANCE[phase]
                self.assertIn(REPLY_OPEN, guidance)
                self.assertIn("what has NOT been made yet", guidance)
                self.assertIn("what answer/choice is needed", guidance)
                self.assertIn("do NOT open with", guidance)
                self.assertIn("'Selesai'", guidance)
                self.assertIn("'already made'", guidance)
                self.assertIn("'Partially done'", guidance)
                self.assertIn("while anything is still deferred", guidance)

    def test_reply_rule_comes_after_return_to_idle(self):
        # Order read the correct one: command return to IDLE previously, new
        # rule reply that is written after landing that. Sentence
        # reply in final each GUIDANCE, after all "return to IDLE".
        for phase in WAITING_PHASES:
            with self.subTest(phase=phase):
                guidance = phases_mod.GUIDANCE[phase]
                self.assertLess(
                    guidance.rindex("return to IDLE"),
                    guidance.index(REPLY_OPEN),
                )

    def test_reply_rule_says_existing_comes_after_block(self):
        # Not "do not mention that has already there is" — mention, but AFTER
        # block. Without this agent can hide progress (or
        # conversely, open with progress then block in tail).
        for phase in WAITING_PHASES:
            with self.subTest(phase=phase):
                guidance = phases_mod.GUIDANCE[phase]
                self.assertIn("only after that mention what already exists", guidance)

    def test_report_guidance_still_has_no_waiting_branch(self):
        # REPORT = task really finished -> IDLE automatic; not
        # there is decision waiting there. Pin kept +
        # rule reply-waiting must not leak to REPORT (agent
        # that finished must not open reply with block).
        self.assertNotIn("IDLE-waiting", phases_mod.GUIDANCE["REPORT"])
        self.assertNotIn(REPLY_OPEN, phases_mod.GUIDANCE["REPORT"])
        self.assertNotIn("evidenced checkpoint", phases_mod.GUIDANCE["REPORT"])
        self.assertIn("IDLE", phases_mod.GUIDANCE["REPORT"])

    def test_no_contradiction_with_r14_checkpoint_ordering(self):
        # stay intact: COLLECT spell checkpoint-before-idle,
        # VERIFY spell branch waiting + negation phase. Rule new
        # must not delete/overwrite sentence that.
        collect = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("evidenced checkpoint FIRST", collect)
        self.assertIn("BEFORE returning to IDLE", collect)
        self.assertIn("cancels the wait", collect)
        self.assertIn("core_resume", collect)
        verify = phases_mod.GUIDANCE["VERIFY"]
        self.assertIn("still waiting for the user's answer/choice", verify)
        self.assertIn("do not claim to still be IDLE", verify)
        self.assertIn("the current phase is VERIFY, not IDLE", verify)
        self.assertIn("a claim without evidence = retract", verify)
        self.assertIn("REPORT", verify)
        # Order before rule: checkpoint previously, reply
        # after — reply written after checkpoint + IDLE.
        self.assertLess(
            collect.index("evidenced checkpoint FIRST"),
            collect.index(REPLY_OPEN),
        )

    def test_plan_execute_keep_r14_scope(self):
        # Pin: sentence order checkpoint only in COLLECT +
        # VERIFY. Rule reply not carry word
        # "checkpoint with evidence" to PLAN/EXECUTE.
        for phase in ("PLAN", "EXECUTE"):
            with self.subTest(phase=phase):
                guidance = phases_mod.GUIDANCE[phase]
                self.assertNotIn("evidenced checkpoint", guidance)
                self.assertIn("return to IDLE", guidance)
                self.assertIn(
                    "waiting-IDLE is the legitimate place to wait",
                    guidance,
                )


class SkillReplyOrderTest(unittest.TestCase):
    """Skill mayo-executor: section waiting spell reply-waiting."""

    def test_waiting_section_carries_reply_rule(self):
        text = _SKILL.read_text()
        section = text.split("## Waiting for the user's answer mid-task", 1)[1]
        section = section.split("## ", 1)[0]
        flat = " ".join(section.split())
        self.assertIn(REPLY_OPEN, flat)
        self.assertIn("what has NOT been made yet", flat)
        self.assertIn("NEVER open the reply with", flat)
        self.assertIn("'partially done'", flat)
        # Reason mechanism (why, not merely command): judge
        # only read reply last — without this agent not know
        # why order opener determine status goal.
        self.assertIn("the goal judge reads only your last reply", flat)

    def test_reply_rule_comes_after_checkpoint_ordering_in_skill(self):
        # Order waiting stay previously (core_task, checkpoint,
        # IDLE); rule reply is step to-(4), afterwards.
        text = _SKILL.read_text()
        section = text.split("## Waiting for the user's answer mid-task", 1)[1]
        section = section.split("## ", 1)[0]
        flat = " ".join(section.split())
        self.assertLess(
            flat.index("NEVER checkpoint after IDLE"),
            flat.index(REPLY_OPEN),
        )

    def test_waiting_section_r14_pins_intact(self):
        # Pin in skill: order (1)-(3) + prohibition checkpoint
        # after IDLE stay intact in section the same.
        text = _SKILL.read_text()
        section = text.split("## Waiting for the user's answer mid-task", 1)[1]
        section = section.split("## ", 1)[0]
        flat = " ".join(section.split())
        self.assertIn("mayo_task_checkpoint", flat)
        self.assertIn("BEFORE returning to IDLE", flat)
        self.assertIn("NEVER checkpoint after IDLE", flat)
        self.assertIn("cancels the wait", flat)
        self.assertIn("NOT a substitute", flat)


class RenderContextReplyRuleTest(unittest.TestCase):
    """render_context carry rule reply in phase pre-idle."""

    def test_render_context_verify_shows_reply_rule(self):
        # Trace -A..-A: agent in VERIFY (gates pass) open
        # reply with deliverable -> judge DONE. Context turn-its
        # now contain rule opener reply.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-verify-r17")
        core.set_task("Rencana piknik akhir pekan")
        for target in ("COLLECT", "PLAN", "EXECUTE", "VERIFY"):
            ok, _err = core.set_phase(target)
            self.assertTrue(ok, target)
        out = core.render_context()
        self.assertIsNotNone(out)
        self.assertIn("Phase: VERIFY", out)
        self.assertIn(REPLY_OPEN, out)

    def test_render_context_idle_shows_nothing(self):
        # IDLE stay without injection (frugal default): rule reply
        # already read BEFORE landing IDLE, not afterwards.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-idle-r17")
        self.assertIsNone(core.render_context())


class AnchorNetZeroTest(unittest.TestCase):
    """Rule reply = text GUIDANCE/skill, NOT anchor."""

    def test_core_anchor_length_unchanged(self):
        # Total anchor 9.771; CORE_ANCHOR 3088. not touch
        # anchor at all — if number this change, there is the wrong one
        # target (GUIDANCE/skill not anchor).
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)


if __name__ == "__main__":
    unittest.main()

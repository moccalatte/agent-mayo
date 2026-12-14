#!/usr/bin/env python3
"""Content tests for skills/mayo-executor/SKILL.md.

The skill is prose, but its load-bearing parts are checkable. A live
resume failure traced back to nothing telling the agent WHEN to use
core_resume — and one paragraph pushed the other way ("do NOT adopt
another session's task", handoff + token as the only legitimate path).
These tests pin the reconciliation: an explicit resume path exists, and
handoff + token is no longer claimed as the only way. Stdlib only:
    python3 skills/mayo-executor/tests/test_skill.py
"""

import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent / "SKILL.md"


class ResumeSectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SKILL.read_text(encoding="utf-8")

    def test_resume_section_exists(self):
        self.assertIn("## Continuing an old task (cross-session)", self.text)

    def test_resume_section_names_trigger_and_order(self):
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]  # up to the next subsection
        self.assertIn("core_resume", section)
        self.assertIn("lanjutkan", section)
        self.assertIn("BEFORE `memory_recall`", section)
        self.assertIn("reading files", section)

    def test_resume_section_warns_against_stale_file(self):
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("8-week", section)
        self.assertIn("2-week", section)
        self.assertIn("'already done'", section)

    def test_resume_section_names_honest_no_candidate_path(self):
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("no old task matches", section)
        self.assertIn("ask which task is meant", section)

    def test_resume_section_names_workspace_file_not_a_substitute(self):
        # An agent once read the task's WORK file in the workspace
        # instead of resuming — the old ban only named session state,
        # so its letter did not forbid that path. Work files are now
        # named explicitly.
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("work files", section)
        self.assertIn("NOT a substitute for resume", section)

    def test_resume_section_names_what_resume_binds(self):
        # Reason for the ban: resume is what binds task + phase +
        # ownership — a file only carries content.
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("binds the task", section)
        self.assertIn("ownership", section)

    def test_resume_section_names_vault_mayo_as_work_file_location(self):
        # A work file lived in vault/mayo, NOT the workspace, and an
        # agent failed to find it after 20 file operations. The skill
        # now names both locations.
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("vault/mayo", section)
        self.assertIn("profile workspace", section)

    def test_resume_section_names_work_files_to_continue(self):
        # the find/resume result carries work_files (the source
        # session's work-file paths) — session B continues the SAME
        # files, never writes new ones.
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("work_files", section)
        self.assertIn("SAME files", section)

    def test_resume_section_names_two_step_recovery_after_refusal(self):
        # Recovery from a COLLECT-phase refusal:
        # a resume REFUSED because this session is in a work phase
        # recovers in 2 steps — core_phase to IDLE first, then repeat
        # core_resume resume — never read the source session's files.
        # Phrases are checked on whitespace-normalised text
        # (SKILL.md wraps lines; phrase content is tested, not wrap).
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        flat = " ".join(section.split())
        self.assertIn("REFUSED because this session is in a work phase", flat)
        self.assertIn("call `core_phase` to IDLE first", flat)
        self.assertIn("then repeat `core_resume` resume", flat)
        self.assertIn("do not read the source session's files", flat)
        self.assertLess(
            flat.index("call `core_phase` to IDLE first"),
            flat.index("then repeat `core_resume` resume"),
        )

    def test_c8_paragraph_no_longer_claims_only_two_paths(self):
        # Reconciliation: "only legitimate ways" (handoff + token)
        # became "legitimate ways" + core_resume as a third path.
        self.assertNotIn("The only legitimate ways", self.text)
        self.assertIn("core_resume", self.text)
        # The core C8 rule stands: never adopt silently.
        self.assertIn("do NOT adopt", self.text)
        self.assertIn("do NOT pick up another session's open task", self.text)

    def test_core_task_still_mandated_at_task_start(self):
        self.assertIn("core_task", self.text)
        self.assertIn("also record the summary via", self.text)

    def test_waiting_section_exists(self):
        # The skill names IDLE-waiting as a legitimate waiting
        # place — not only the phase chain.
        self.assertIn("## Waiting for the user's answer mid-task", self.text)

    def test_waiting_section_orders_task_then_idle(self):
        # Ordered sequence: core_task first, then core_phase IDLE;
        # never continue to PLAN/EXECUTE for 'phase discipline'.
        section = self.text.split("## Waiting for the user's answer mid-task", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("core_task", section)
        self.assertIn("core_phase", section)
        self.assertIn("IDLE-waiting", section)
        self.assertIn("not a cancellation", section)
        self.assertIn("core_resume", section)
        self.assertIn("continue to PLAN/EXECUTE", section)

    def test_waiting_section_orders_checkpoint_before_idle(self):
        # Waiting order: (1) core_task, (2) evidenced checkpoint,
        # (3) core_phase IDLE — a checkpoint after IDLE sets the phase
        # to COLLECT and cancels the wait. Phrases are checked on
        # whitespace-normalised text (SKILL.md wraps lines).
        section = self.text.split("## Waiting for the user's answer mid-task", 1)[1]
        section = section.split("## ", 1)[0]
        flat = " ".join(section.split())
        self.assertIn("mayo_task_checkpoint", flat)
        self.assertIn("BEFORE returning to IDLE", flat)
        self.assertIn("NEVER checkpoint after IDLE", flat)
        self.assertIn("cancels the wait", flat)
        self.assertLess(
            flat.index("mayo_task_checkpoint"),
            flat.index("move to IDLE"),
        )

    def test_while_working_bullet_names_checkpoint_before_idle(self):
        # the "After each phase, call mayo_task_checkpoint" bullet
        # now names checkpoint-BEFORE-IDLE at the work site.
        section = self.text.split("## While working", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("mayo_task_checkpoint", section)
        self.assertIn("BEFORE returning to", section)
        self.assertIn("checkpoint after IDLE", section)

    def test_waiting_section_pause_is_not_a_substitute(self):
        # Pause freezes the executor task, but is not a substitute
        # for core_task + IDLE (A' R9: pause alone, stayed in EXECUTE).
        section = self.text.split("## Waiting for the user's answer mid-task", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("mayo_task_pause", section)
        self.assertIn("NOT a substitute", section)

    def test_phase_intro_points_at_waiting_section(self):
        # The "mayo-core phase follows this task" paragraph points at
        # the waiting subsection (an agent reading only the top is
        # still caught).
        intro = self.text.split("The mayo-core phase follows this task", 1)[1]
        intro = intro.split("## ", 1)[0]
        self.assertIn("IDLE-waiting", intro)
        self.assertIn("Waiting for the user's answer", intro)

    def test_resume_section_find_is_not_resume(self):
        # Find alone is not resume — resume must be called; session
        # files must not be read as a substitute.
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("Find alone is not resume", section)
        self.assertIn("NEVER read session files directly", section)
        self.assertIn("session files directly", section)
        self.assertIn("NEVER create a new task", section)

    def test_resume_section_match_objective_before_adopt_close_abandon(self):
        # Match the objective + check status in the ledger before
        # adopt/close/abandon; a file is not proof of status.
        section = self.text.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("Match the objective first", section)
        self.assertIn("mayo_task_status", section)
        self.assertIn("a file is NOT proof of status", section)
        self.assertIn("do NOT adopt", section)
        self.assertIn("do NOT close", section)
        self.assertIn("abandon — ask the user", section)
        self.assertIn("mayo-router-live-test.md", section)
        self.assertIn("abandoned is not verified", section)


if __name__ == "__main__":
    unittest.main()

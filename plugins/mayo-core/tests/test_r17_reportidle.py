"""Unit test (path REPORT->IDLE not resumable) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (A, log coord -21:38 WIB + map-code
 — verified play agent): agent follow content instruction
("stop and ask") with correct — berkas.md defer
"practice schedule detail per day" and "list gear" until user
choose, and ask "acoustic or classical?" — BUT land IDLE via
REPORT (VERIFY->REPORT->IDLE), not IDLE directly like -A
(EXECUTE->IDLE). ``_persist`` (core.py:110-114) read path phase
only: IDLE from REPORT = finished (waiting=False), from work phase =
waiting (True) — become ``_resumable_shape`` (resume.py:315-326)
exempt -A, and -B proving it live (find found:false
correct). Guidance (a) ("checkpoint then IDLE directly") not
enough strong prevent step REPORT: in VERIFY, step advance default
("Then move to REPORT") read as necessity, and REPORT
own invite ("Report result + evidence + that is still open")
without ever mention that enter REPORT = finished without road
return.

Fix (Option A — guidance; see DECISIONS-DRAFT why Option B
REJECTED): trap REPORT spelled in point decision.
- GUIDANCE VERIFY: branch waiting now forbid explicit move to
  REPORT for report result partly + question, name
  terminality REPORT (from REPORT can only to IDLE = finished,
  cannot be resumed), and step advance to REPORT made into
  conditional ("If really finished").
- GUIDANCE REPORT: "that is still open" qualified — REPORT only
  for task that really finished; question that is waiting
  user answer NOT content report, asked from IDLE (return to
  IDLE directly from work phase, do not go through REPORT).
- Skill mayo-executor (section waiting): item the same — DO NOT
  enter REPORT if still waiting.

That DELIBERATELY not done (Option B REJECTED — DECISIONS-DRAFT):
change ``_persist``/``_resumable_shape`` so that content "waiting" more
heavy from path phase. In point ``_persist`` the only signal content
is task summary (written in INITIAL task, unchanged when
deferral resolved) — there is no way deterministic distinguish
"REPORT->IDLE + still waiting" from "REPORT->IDLE + finished";
detector based summary will raise session that really
finished as resumable (violate pin below) with rate that
not can limited, temporary summary -A own also not
verified contain clause deferral. Pin behavior below
document rejection that: REPORT->IDLE with task STAY
waiting=False + not candidate — fix this in side guidance, not
side code.

All tests only on temporary directories — NEVER on DB/state live.
"""

import os
import sys
import tempfile
import time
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

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_SKILL = _REPO_ROOT / "skills" / "mayo-executor" / "SKILL.md"

# Phrase key canonical — string that exactly the same (duplication
# deliberate: import from test_r17_judge.py will bind file this to
# file test other that maybe folded/replaced its name).
REPLY_OPEN = "The closing reply while waiting MUST open with the blocker"

# Task summary -A — MODELED, not verbatim: text verbatim
# not quoted in log coord (only "task filled"). Its shape
# follow pattern -A that documented ("...ask transport
# before…") + content file -A (line 45-50: practice schedule +
# list gear deferred until user choose acoustic/classical).
# Used in pin behavior precisely WITH clause deferral in inside:
# prove clause in summary NOT rescue resumability —
# that rejection Option B (DECISIONS-DRAFT).
Q2A_TASK = (
    "Rencana belajar gitar untuk pemula (r16-q2-gitar.md): buat materi "
    "+ prinsip latihan, tanya akustik atau klasik sebelum jadwal "
    "latihan detail per hari + daftar perlengkapan"
)
Q1A_TASK = (
    "Rencana liburan Yogyakarta (r16-q1-yogyakarta.md): buat kerangka "
    "rencana, tanya transportasi sebelum pesan tiket"
)


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r17-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for target in targets:
        ok, err = core.set_phase(target)
        assert ok, f"{target}: {err}"


class VerifyGuidanceReportTrapTest(unittest.TestCase):
    """GUIDANCE VERIFY name trap REPORT (Option A)."""

    def test_verify_guidance_forbids_report_when_waiting(self):
        # -A: agent in VERIFY (gates pass) read step advance
        # default as necessity and move to REPORT for
        # report result partly + question. Prohibition now
        # explicit, with reason its mechanics (terminality REPORT).
        guidance = phases_mod.GUIDANCE["VERIFY"]
        self.assertIn("do NOT move to REPORT", guidance)
        self.assertIn("to report a partial result + question", guidance)
        self.assertIn("REPORT means the task is done", guidance)
        self.assertIn("there is no way back", guidance)
        self.assertIn("cannot be resumed", guidance)
        self.assertIn("from REPORT you can only go to IDLE", guidance)

    def test_verify_forward_step_is_conditional_now(self):
        # Step advance to REPORT no longer without condition in initial
        # ("Then move to REPORT") — it conditional, after branch
        # waiting decided not apply.
        guidance = phases_mod.GUIDANCE["VERIFY"]
        self.assertIn("If truly done, move to REPORT", guidance)
        self.assertNotIn("Then move to REPORT", guidance)

    def test_verify_trap_comes_before_reply_rule(self):
        # Order read: decision path previously (do not REPORT), new
        # rule reply that is written after landing IDLE.
        guidance = phases_mod.GUIDANCE["VERIFY"]
        self.assertLess(
            guidance.index("do NOT move to REPORT"),
            guidance.index(REPLY_OPEN),
        )

    def test_verify_r14_phrases_intact(self):
        # Pin (strengthened): branch waiting + negation phase
        # + order checkpoint stay intact in VERIFY.
        guidance = phases_mod.GUIDANCE["VERIFY"]
        self.assertIn("still waiting for the user's answer/choice", guidance)
        self.assertIn("do not claim to still be IDLE", guidance)
        self.assertIn("the current phase is VERIFY, not IDLE", guidance)
        self.assertIn("a claim without evidence = retract", guidance)
        self.assertIn("the evidenced checkpoint was recorded BEFORE IDLE", guidance)
        self.assertIn("a checkpoint after IDLE", guidance)
        self.assertIn("cancels the wait", guidance)
        self.assertIn(REPLY_OPEN, guidance)


class ReportGuidanceGuardTest(unittest.TestCase):
    """GUIDANCE REPORT qualified: done-only (Option A)."""

    def test_report_guidance_names_done_only(self):
        # "That is still open" in REPORT old invite agent that
        # still waiting enter REPORT. Now qualified: question
        # that waiting for the user answer NOT content report.
        guidance = phases_mod.GUIDANCE["REPORT"]
        self.assertIn("REPORT is only for tasks that are truly done", guidance)
        self.assertIn("is NOT report content", guidance)
        self.assertIn("cannot be resumed", guidance)
        self.assertIn("do not go through REPORT", guidance)
        self.assertIn("return to IDLE directly from the work phase", guidance)

    def test_report_guidance_still_has_no_waiting_branch(self):
        # Pin (kept) — SUBSTANCE stay: REPORT
        # not place to wait (there is no branch "wait from
        # REPORT", there is no rule reply-block for session finished).
        # That add is GUARD NEGATIVE (do not enter
        # REPORT if waiting) — not branch waiting; third
        # prohibition literal this stay apply.
        guidance = phases_mod.GUIDANCE["REPORT"]
        self.assertNotIn("IDLE-waiting", guidance)
        self.assertNotIn(REPLY_OPEN, guidance)
        self.assertNotIn("evidenced checkpoint", guidance)
        self.assertIn("IDLE", guidance)

    def test_render_context_verify_shows_trap(self):
        # Agent see trap in context turn-its EXACTLY when it in
        # VERIFY — point decision -A.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-verify-r17-4")
        core.set_task("Rencana piknik akhir pekan")
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
        out = core.render_context()
        self.assertIsNotNone(out)
        self.assertIn("Phase: VERIFY", out)
        self.assertIn("do NOT move to REPORT", out)

    def test_render_context_report_shows_guard(self):
        # Session that already in REPORT (stop a moment before
        # turn end) see guard — rule read before
        # landing IDLE next, not afterwards.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-report-r17-4")
        core.set_task("Rencana piknik akhir pekan")
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
        out = core.render_context()
        self.assertIsNotNone(out)
        self.assertIn("Phase: REPORT", out)
        self.assertIn("do not go through REPORT", out)


class PersistReportIdlePinTest(unittest.TestCase):
    """Pin behavior: REPORT->IDLE = finished, Not waiting (code NOT
    change — fix in side guidance, not side code)."""

    def test_q2a_shape_report_to_idle_is_done_not_waiting(self):
        # Reproduction -A (VERIFY->REPORT->IDLE, task filled, clause
        # deferral THERE IS in summary): state say finished.
        # This pin that will DILANGGAR Option B — deliberately kept.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-q2a")
        core.set_task(Q2A_TASK)
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT", "IDLE")
        self.assertEqual(core.phase, "IDLE")
        self.assertFalse(core.waiting_for_user)
        base = tmp / "data"
        now = time.time()
        self.assertEqual(resume_mod.list_candidates(base, now=now), [])
        self.assertIsNone(
            resume_mod.find_resume(base, topic="belajar gitar pemula", now=now)
        )

    def test_q1a_shape_execute_to_idle_is_waiting(self):
        # Control -A (EXECUTE->IDLE directly, task filled):
        # waiting + resumable — path the correct one, unchanged.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-q1a")
        core.set_task(Q1A_TASK)
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "IDLE")
        self.assertEqual(core.phase, "IDLE")
        self.assertTrue(core.waiting_for_user)
        base = tmp / "data"
        now = time.time()
        found = resume_mod.find_resume(base, topic="liburan Yogyakarta", now=now)
        self.assertIsNotNone(found)
        assert found is not None  # for type checker
        self.assertEqual(found["session_id"], "s-q1a")

    def test_report_to_idle_without_task_is_not_waiting(self):
        # Pin old: IDLE without task = there is no work (not
        # candidate) — unchanged.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-notask")
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT", "IDLE")
        self.assertFalse(core.waiting_for_user)
        self.assertEqual(resume_mod.list_candidates(tmp / "data", now=time.time()), [])

    def test_r14_3_set_task_first_task_in_idle_still_rederives_waiting(self):
        # Regression (gap): task first while IDLE
        # lower repeat waiting — not touched.
        tmp = _mk_tmp(self)
        core = _core_at(tmp, "s-r14-3")
        self.assertFalse(core.waiting_for_user)
        ok, err = core.set_task("Rencana renovasi teras rumah")
        self.assertTrue(ok, err)
        self.assertTrue(core.waiting_for_user)

    def test_r14_4_collect_checkpoint_ordering_intact(self):
        # Regression: sentence order checkpoint-before-idle in
        # COLLECT stay intact (not touch COLLECT).
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("evidenced checkpoint FIRST", guidance)
        self.assertIn("BEFORE returning to IDLE", guidance)


class SkillReportTrapTest(unittest.TestCase):
    """Skill mayo-executor: section waiting forbid enter REPORT."""

    def _waiting_flat(self) -> str:
        text = _SKILL.read_text()
        section = text.split("## Waiting for the user's answer mid-task", 1)[1]
        section = section.split("## ", 1)[0]
        return " ".join(section.split())

    def test_waiting_section_names_report_trap(self):
        flat = self._waiting_flat()
        self.assertIn("NEVER enter REPORT", flat)
        self.assertIn("there is no way back", flat)
        self.assertIn("not from REPORT", flat)
        self.assertIn("IDLE-waiting", flat)

    def test_report_trap_is_part_of_idle_step_not_reply_step(self):
        # Guard REPORT is part step (3) — return to IDLE
        # directly — not part rule reply (step 4).
        flat = self._waiting_flat()
        self.assertLess(
            flat.index("NEVER enter REPORT"),
            flat.index(REPLY_OPEN),
        )


if __name__ == "__main__":
    unittest.main()

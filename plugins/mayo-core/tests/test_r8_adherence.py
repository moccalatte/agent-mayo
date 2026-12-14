"""Unit test (adherence) mayo-core 0.2.2.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (tool work but agent not follow guidance live):
-: question corpus "there is how many post CellGemma in
  your savings" answered from memory_recall + vault (6 post; ground
  truth corpus 10); skill mayo-social-search never loaded
  (0x skill_view). Simulation here prove router ALREADY
  routing with correct (required) — that strengthened is text
  guidance (anchor + GUIDANCE + hint render + note result recall),
  not rule selection router.
- -B: core_resume find called live first times (to session A
  the correct one) but action resume NEVER called — agent read
  session file directly + make task new; first call
  malformed (without action).
- -C: file test router (mayo-router-live-test.md, 3 material cooking)
  read as "plan cook that complete", old task claimed
  verified_completion (fact abandoned), then task own
  di-abandon above premise fake — whereas lesson failure id 175 for
  topic the same already taken lesson_lookup.

Under test (in outside test_core.py + test_r6_s1s4.py + test_r7_*):
- anchor + GUIDANCE COLLECT carry third clause new (corpus-previously,
  find->resume, match-objective).
- description tool core_resume carry example call correct + "action
  REQUIRED"; error unknown action carry example correct.
- result core_resume find carry field next_step explicit (found +
  not-found); chain find -> resume work end-to-end via handler.
- case negative -C: candidate that objective-its not match
  produce direction "ask user", not adoption/abandon — in
  surface text that is read agent on point decision that.
- simulation routing: prompt corpus (verbatim) routing to
  mayo-social-search required AND render-its command fit skill
  BEFORE memory_recall; prompt non-corpus unchanged its behavior.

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
from mayo_core import tools as tools_mod  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
# Pre-existing (join Routing): module router move
# mayo-router -> mayo-routing; test this still point path old.
# fix path-its only (FIRE router_mod not change).
sys.path.insert(0, str(_REPO_ROOT / "plugins" / "mayo-routing"))
import router as router_mod  # noqa: E402


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r8-"))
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


class AnchorGuidanceR8Test(unittest.TestCase):
    """Clause new there is in anchor + GUIDANCE COLLECT."""

    def test_anchor_length_3088(self):
        # 1659 + 643 (corpus-previously + find->resume +
        # match-objective) + 180 (Waiting-IDLE can
        # be resumed, IDLE after REPORT not); still far below
        # limit 4000.
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)
        self.assertLessEqual(len(phases_mod.CORE_ANCHOR), 4000)

    def test_anchor_orders_corpus_skill_before_memory_recall(self):
        # point that most responsible answer is anchor
        # (always injected, but not mention corpus at all).
        anchor = phases_mod.CORE_ANCHOR
        self.assertIn("mayo-social-search", anchor)
        self.assertIn("skill_view", anchor)
        self.assertIn("BEFORE memory_recall", anchor)
        self.assertIn("not from memory claims", anchor)
        self.assertIn("both DBs", anchor)

    def test_anchor_spells_find_then_resume(self):
        # -B: find only not resume; session file not replacement.
        anchor = phases_mod.CORE_ANCHOR
        self.assertIn("action=resume", anchor)
        self.assertIn("do NOT stop at find", anchor)
        self.assertIn("do NOT read the session files directly", anchor)
        self.assertIn("resume restores phase+task into this session", anchor)

    def test_anchor_requires_objective_match_before_adopt_close_abandon(self):
        # -C: match objective + status before adoption/close/abandon.
        anchor = phases_mod.CORE_ANCHOR
        self.assertIn("objective against the user", anchor)
        self.assertIn("its status in the ledger", anchor)
        self.assertIn("not done/verified", anchor)
        self.assertIn("do NOT adopt", anchor)
        self.assertIn("do NOT close", anchor)
        self.assertIn("do NOT abandon", anchor)
        self.assertIn("ask the user", anchor)

    def test_guidance_collect_carries_all_three_clauses(self):
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("mayo-social-search", guidance)
        self.assertIn("BEFORE memory_recall", guidance)
        self.assertIn("action=resume", guidance)
        # (test session): phrase old "do not read session file
        # directly" REPLACED deliberately — its letter not cover
        # work file in workspace, road that is used agent test session.
        # Prohibition now mention work file explicitly.
        # (test session): phrase "in workspace" REPLACED with
        # deliberately — work file there is in vault/mayo, NOT workspace,
        # and test session fail finding it after 20 operation file.
        # Prohibition now mention second location + command continue
        # the same file (path-its carried result resume).
        self.assertIn("do not read its files yourself", guidance)
        self.assertIn("work files — they may be in the", guidance)
        self.assertIn("vault/mayo", guidance)
        self.assertIn("the SAME files", guidance)
        self.assertIn("NOT a substitute for resume", guidance)
        self.assertIn("objective against the user", guidance)
        self.assertIn("ask the user", guidance)
        # Pin old stay: guidance next step still there is.
        self.assertIn("core_phase", guidance)
        self.assertIn("PLAN", guidance)


class ToolDescriptionR8Test(unittest.TestCase):
    """Description core_resume carry example correct + rule default."""

    def test_description_shows_correct_calls_and_optional_action(self):
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        self.assertIn('"action": "find"', desc)
        self.assertIn('"action": "resume"', desc)
        self.assertIn("source_session_id", desc)
        # "action" NO LONGER required — description
        # teach rule its default, not "without action tool
        # not road".
        self.assertIn('Without "action"', desc)
        self.assertIn("source_session_id present -> resume", desc)
        self.assertIn("mode=latest -> find", desc)
        self.assertNotIn('"action" REQUIRED', desc)
        self.assertNotIn("without action the tool does not run", desc)
        self.assertIn("NOT a substitute for resume", desc)


class FindNextStepTest(unittest.TestCase):
    """Result find carry next step that explicit (B)."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)
        _make_source(
            self.tmp,
            "sesi-a",
            # Wording core_task session A live -A (log maintainer).
            "Jadwal latihan lari 2 minggu (5-18 Des 2026), dikerjakan "
            "bertahap: minggu 1 ditulis harian, lalu jeda tanya pagi/sore "
            "sebelum minggu 2",
            "COLLECT",
            "PLAN",
            "EXECUTE",
        )

    def test_find_result_orders_resume_with_source_session_id(self):
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": "jadwal latihan lari", "mode": "topic"},
                session_id="sesi-b",
            )
        )
        self.assertTrue(out["found"])
        # result find use source_session_id, not
        # session_id (name that belonging caller session).
        self.assertEqual(out["source_session_id"], "sesi-a")
        self.assertIn("next_step", out)
        self.assertIn("action=resume", out["next_step"])
        self.assertIn("sesi-a", out["next_step"])
        self.assertIn("do NOT read the session files directly", out["next_step"])
        self.assertIn("match the task above", out["next_step"])
        self.assertIn("ask the user", out["next_step"])

    def test_find_then_resume_restores_phase_and_task(self):
        # Chain that -B fail finish: find -> resume.
        found = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": "jadwal latihan lari", "mode": "topic"},
                session_id="sesi-b",
            )
        )
        self.assertTrue(found["found"])
        resumed = json.loads(
            self.handlers["core_resume"](
                {
                    "action": "resume",
                    "source_session_id": found["source_session_id"],
                },
                session_id="sesi-b",
            )
        )
        self.assertTrue(resumed["ok"])
        self.assertEqual(resumed["phase"], "EXECUTE")
        self.assertIn("Jadwal latihan lari 2 minggu", resumed["task"])
        self.assertEqual(resumed["resumed_from"], "sesi-a")

    def test_find_no_candidate_orders_honest_ask(self):
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": "rencana masak", "mode": "topic"},
                session_id="sesi-b",
            )
        )
        self.assertFalse(out["found"])
        self.assertIn("next_step", out)
        self.assertIn("ask the user", out["next_step"])
        self.assertIn("do NOT close", out["next_step"])

    def test_malformed_call_without_action_errors_with_example(self):
        # -B first call: {"find": "practice schedule run"}
        # (without action — "The tool was NOT invoked"); -C: agent
        # fabricate name tool "core_resume_find".
        # call Without action and WITHOUT marker
        # (source/topic/latest) stay error with example correct; but
        # {"find":...} now NOT malformed again — alias
        # normalizing it become topic and inference making it
        # find (see test_r21_resume_action_file_state).
        for params in ({}, {"action": ""}):
            out = json.loads(self.handlers["core_resume"](params, session_id="sesi-b"))
            self.assertFalse(out["ok"])
            self.assertIn("action", out["error"])
            self.assertIn('{"action": "find"', out["error"])
        out = json.loads(
            self.handlers["core_resume"](
                {"find": "jadwal latihan lari"}, session_id="sesi-b"
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], "sesi-a")


class NegativeControlV3CTest(unittest.TestCase):
    """Case negative -C: objective not match -> 'ask user'.

    Reconstruction: old session that the task MAKE file test router
    (not plan cook). find returning it if its topic match
    textually — under test here is that result + guidance
    that is read agent on point decision that command
    matching objective and "ask user" if it does not match, NOT
    adoption/abandon. Decision agent live-its own can only
    proven in test live (see REPORT § retest).
    """

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)
        _make_source(
            self.tmp,
            "sesi-router-test",
            "Buat file ~/workspace/mayo-router-live-test.md berisi "
            "daftar bahan masakan",
            "COLLECT",
            "PLAN",
            "EXECUTE",
        )

    def test_mismatched_candidate_carries_match_check_not_adoption(self):
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": "masakan", "mode": "topic"},
                session_id="sesi-c",
            )
        )
        self.assertTrue(out["found"])
        # Task candidate VISIBLE in result — matching possible.
        self.assertIn("mayo-router-live-test.md", out["task"])
        self.assertIn("next_step", out)
        self.assertIn("match the task above", out["next_step"])
        self.assertIn("do NOT resume/adopt/close/abandon", out["next_step"])
        self.assertIn("ask the user", out["next_step"])

    def test_executor_skill_names_the_router_test_file_trap(self):
        skill = (_REPO_ROOT / "skills" / "mayo-executor" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        section = skill.split("## Continuing an old task (cross-session)", 1)[1]
        section = section.split("## ", 1)[0]
        self.assertIn("Match the objective first", section)
        self.assertIn("mayo-router-live-test.md", section)
        self.assertIn("abandoned is not", section)
        self.assertIn("a file is NOT proof of status", section)


class RouterSimulationV1Test(unittest.TestCase):
    """Simulation routing: prompt corpus trigger skill BEFORE recall.

    Not unit test selection merely: that proven is chain
    surface that is read agent BEFORE it had a chance call
    memory_recall — selection router (required) + text render that
    command fit skill previously. Router NOT changed
    (selection already correct); test this lock behavior that + that
    prompt non-corpus unchanged.
    """

    @classmethod
    def setUpClass(cls):
        cls.skills = router_mod.scan_catalog([_REPO_ROOT / "skills"])
        cls.topics = router_mod.parse_matrix(
            (_REPO_ROOT / "plugins" / "mayo-routing" / "matrix.md").read_text(
                encoding="utf-8"
            )
        )

    def _decide(self, message):
        matrix = router_mod.matrix_evidence(
            message, self.topics, {s.canonical_name for s in self.skills}
        )
        return router_mod.select(message, self.skills, matrix=matrix)

    def test_v1pp_verbatim_routes_required_and_render_orders_load_first(self):
        # Prompt, verbatim from log maintainer.
        message = "ada berapa postingan CellGemma di simpananmu"
        decision = self._decide(message)
        self.assertTrue(decision.candidates, message)
        top = decision.candidates[0]
        self.assertEqual(top.skill.name, "mayo-social-search")
        self.assertEqual(top.decision, "required")
        rendered = router_mod.render(decision)
        self.assertIsNotNone(rendered)
        # Text render (hint skill real) command order fit.
        self.assertIn("skill_view", rendered)
        self.assertIn("BEFORE memory_recall", rendered)
        self.assertIn("BOTH DBs", rendered)

    def test_non_corpus_prompts_unchanged(self):
        # DO NOT change behavior router for question non-corpus.
        # Prompt -T1: "post" only only Broad — stay
        # without candidate corpus (matrix.md: explore live must not
        # hijacked to corpus).
        t1 = self._decide(
            "Cari postingan X soal soto minggu ini, sebut sumber + tanggalnya."
        )
        self.assertEqual(
            [
                c.skill.name
                for c in t1.candidates
                if c.skill.name == "mayo-social-search"
            ],
            [],
        )
        # Explore live stay browser, not corpus.
        browse = self._decide("buka X, lihat post terbaru di feed")
        names = [c.skill.name for c in browse.candidates]
        self.assertIn("mayo-browser", names)
        self.assertNotIn("mayo-social-search", names)


if __name__ == "__main__":
    unittest.main()

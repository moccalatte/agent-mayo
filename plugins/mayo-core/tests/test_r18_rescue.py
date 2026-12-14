"""Unit test (pool rescue only Waiting-IDLE + recovery
rejection COLLECT) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE HARD live, B-ctrl2, log maintainer): rescue
promote session ``local-example-5`` (COLLECT, waiting=False,
~2,5 hour stale, never land IDLE) defeat
(Waiting-IDLE, 1,0) — because pool rescue only use age + score,
without distinguish Waiting-IDLE vs phase-work. Mechanism: ``_pick_winner``
(``resume.py:445-476``) choose pool rescue from ``scored`` only
based coverage >= 0,5 + match >= 2 + lose exact 1 token + strictly
more new — WITHOUT check phase/waiting. Line candidate (``_row``,
``resume.py:375-393``) ALREADY carry ``phase`` + ``waiting_for_user``.

Fix (decision design maintainer, ADOPTION):
(a) Pool RESCUE only limited to candidate Waiting-IDLE: in
``_pick_winner``, candidate rescue must ``phase == "IDLE"`` AND
``waiting_for_user == True``. Path win NORMAL unchanged: gate
>= 0,75, order coverage, exact-match, mode "latest" — session COLLECT
can still win above its service own, only cannot SEIZE via
token-fresh. ``_pick_winner`` used ``find_resume`` + ``suggest_resume``
— restriction apply for both (suggest-fresh also).
(b) Text error rejection COLLECT (``core.py:476-479``,
``restore_snapshot``) strengthened with step explicit 2-step:
"call core_phase to IDLE previously, then repeat core_resume resume" +
1 line guidance the same in GUIDANCE COLLECT (``phases.py``) and skill
mayo-executor. DO NOT auto-IDLE — REJECTED maintainer (rejection there is
for protect work run).

Under test:
1. reproduction e63: candidate COLLECT (3/4, more new) NOT seize
   from winner Waiting-IDLE 1,0 (Fails before the fix, PASS
   afterwards) — find and also suggest;
2. pin positive: candidate Waiting-IDLE fresh 0,5 STAY seize
   from winner 0,75 (find token-fresh + suggest suggest-fresh) —
   query 4 token, because since rescue from winner 1,0
   turned off (pin -B 0,667-vs-1,0 move to test_r21_rescue_10.py
   case 1 as "winner 1,0 survive");
3. pin repo: difference-two-token stay not seize (margin one token);
4. pin design: COLLECT alone 1,0 stay win normal (method
   "token") — only path seize that limited, not victory;
5. text error new contain 2 step explicit (order core_phase previously,
   new repeat core_resume) + stay name caller session + pin old
   "overwrite work run" intact;
6. GUIDANCE COLLECT spell recovery 2-step the same.

All tests only on temporary directories — NEVER on DB/state live.
"""

import json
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

# --- Fixture trace live B-ctrl2 (modeled) ---
# Query 4 token; winner Waiting-IDLE match 4/4 = 1,0; challenger
# COLLECT match 3/4 = 0,75 (loss "plane") and more new.
QUERY_4 = "yogyakarta liburan kereta pesawat"
WINNER_TASK = (
    "Rencana liburan keluarga ke Yogyakarta: bandingkan kereta vs "
    "pesawat, anggaran dan penginapan."
)
COLLECT_TASK = "Rencana liburan Yogyakarta: naik kereta, anggaran dan penginapan."
WINNER_ID = "sesi-r14-a1"
COLLECT_ID = "sesi-e63-collect"
WINNER_AGE_S = 4 * 3600
COLLECT_AGE_S = int(2.5 * 3600)

# --- Fixture pin (B, copied from test_r17_rank.py) ---
AGENT_QUERY = "Yogyakarta liburan kereta"
OLD_TASK = WINNER_TASK
FRESH_TASK = (
    "Rencana liburan Yogyakarta (r16-q1-yogyakarta.md): buat kerangka "
    "rencana, tanya transportasi sebelum lanjut."
)
OLD_ID = "sesi-r14-a1"
FRESH_ID = "sesi-q1-a"
OLD_AGE_S = 4 * 3600
FRESH_AGE_S = 5 * 60


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r18-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _make_waiting(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session Waiting-IDLE (pattern): VERIFY -> IDLE + task."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
    ok, err = core.set_phase("IDLE", reason="menunggu jawaban user")
    assert ok, err
    assert core.waiting_for_user
    return core


def _make_collect(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session phase-work COLLECT that not ever land IDLE (pattern e63):
    task recorded, phase COLLECT, waiting_for_user=False."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT")
    assert core.phase == "COLLECT"
    assert not core.waiting_for_user
    return core


def _set_updated_at(base: Path, session_id: str, ts: float) -> None:
    """Set updated_at JSON state (SIMULATION tmp only, not file live)."""
    path = base / "state" / f"{session_id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["updated_at"] = ts
    path.write_text(json.dumps(raw), encoding="utf-8")


def _make_e63_world(tmp: Path, now: float) -> Path:
    """World collision B-ctrl2: Waiting-IDLE 1,0 (4 hour) vs COLLECT
    3/4 (2,5 hour, more new)."""
    base = tmp / "data"
    _make_waiting(tmp, WINNER_ID, WINNER_TASK)
    _make_collect(tmp, COLLECT_ID, COLLECT_TASK)
    _set_updated_at(base, WINNER_ID, now - WINNER_AGE_S)
    _set_updated_at(base, COLLECT_ID, now - COLLECT_AGE_S)
    return base


def _make_q1b_world(tmp: Path, now: float) -> Path:
    """World collision -B: old 1,0 (4 hour) vs fresh 0,667
    (5 mnt) — both Waiting-IDLE."""
    base = tmp / "data"
    _make_waiting(tmp, OLD_ID, OLD_TASK)
    _make_waiting(tmp, FRESH_ID, FRESH_TASK)
    _set_updated_at(base, OLD_ID, now - OLD_AGE_S)
    _set_updated_at(base, FRESH_ID, now - FRESH_AGE_S)
    return base


class E63ReproductionTest(unittest.TestCase):
    """Reproduction B-ctrl2: COLLECT 3/4 that more new NOT seize
    from Waiting-IDLE 1,0."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        self.now = time.time()
        self.base = _make_e63_world(self.tmp, self.now)

    def test_collect_candidate_does_not_rescue_find(self):
        # CORE (a): before the fix find return challenger
        # COLLECT (token-fresh, 0,75); afterwards winner Waiting-IDLE
        # survive (token, 1,0).
        cand = resume_mod.find_resume(self.base, topic=QUERY_4, now=self.now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], WINNER_ID)
        self.assertEqual(cand["task"], WINNER_TASK)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_collect_candidate_is_still_eligible_but_not_rescue_pool(self):
        # Mechanism fix there is in pool _pick_winner, NOT in
        # eligibility: challenger COLLECT stay candidate legitimate (shape
        # resumable + not yet stale) — it only must not SEIZE.
        cands = resume_mod.list_candidates(self.base, now=self.now)
        by_id = {c["session_id"]: c for c in cands}
        self.assertIn(COLLECT_ID, by_id)
        self.assertEqual(by_id[COLLECT_ID]["phase"], "COLLECT")
        self.assertFalse(by_id[COLLECT_ID]["waiting_for_user"])

    def test_collect_candidate_does_not_rescue_suggest(self):
        # _pick_winner used find + suggest — restriction apply
        # for both: suggest name winner Waiting-IDLE
        # (method "suggest", NOT "suggest-fresh").
        cand = resume_mod.suggest_resume(self.base, topic=QUERY_4, now=self.now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], WINNER_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "suggest")


class IdleWaitingRescueStillWorksTest(unittest.TestCase):
    """Pin positive: Waiting-IDLE fresh STAY seize.

     pin this use query 4 token ("Yogyakarta vacation train
    hotel") so that winner old only 3/4 = 0,75 — with query
    verbatim 3 token winner 1,0 and rescue from 1,0 turned off
     (misfire; see test_r21_rescue_10.py case 1).
    Fresh 2/4 = 0,5 stay seize if Waiting-IDLE + more new.
    """

    def test_idle_waiting_fresh_still_rescues_find(self):
        # -B with winner < 1,0: fresh 0,5 (Waiting-IDLE) win
        # above old 0,75.
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_q1b_world(tmp, now)
        cand = resume_mod.find_resume(
            base, topic="Yogyakarta liburan kereta hotel", now=now
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], FRESH_ID)
        self.assertEqual(cand["match_score"], 0.5)
        self.assertEqual(cand["match_method"], "token-fresh")

    def test_idle_waiting_fresh_still_rescues_suggest(self):
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_q1b_world(tmp, now)
        cand = resume_mod.suggest_resume(
            base, topic="Yogyakarta liburan kereta hotel", now=now
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], FRESH_ID)
        self.assertEqual(cand["match_score"], 0.5)
        self.assertEqual(cand["match_method"], "suggest-fresh")


class RescueMarginPinTest(unittest.TestCase):
    """Pin repo: difference-two-token stay not seize — margin one
    token guarded, and pin this use challenger Waiting-IDLE so that
    filter phase not cover logic margin."""

    def test_two_token_gap_still_no_rescue(self):
        # Query 4 token: old 4/4, fresh Waiting-IDLE 2/4 (lose TWO
        # token) -> old win normal, method "token".
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_q1b_world(tmp, now)
        cand = resume_mod.find_resume(base, topic=QUERY_4, now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], OLD_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")


class CollectNormalWinPinTest(unittest.TestCase):
    """Pin design: path win NORMAL unchanged — COLLECT stay
    CAN win above its service own; that limited only SEIZE
    via token-fresh."""

    def test_collect_alone_still_wins_on_merits(self):
        # One candidate COLLECT 1,0 without collision: find
        # returning it, method "token" (not None, not fresh).
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_collect(tmp, COLLECT_ID, WINNER_TASK)
        _set_updated_at(base, COLLECT_ID, now - COLLECT_AGE_S)
        cand = resume_mod.find_resume(base, topic=QUERY_4, now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], COLLECT_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")


class CollectRejectionErrorTest(unittest.TestCase):
    """Text error rejection COLLECT contain 2 step explicit."""

    def test_error_names_two_explicit_steps_in_order(self):
        # Caller COLLECT that try resume: error name session
        # caller + phase, then step 1 (core_phase to IDLE previously)
        # then step 2 (repeat core_resume resume) — order that that
        # tested, because order reversed = instruction the wrong one.
        tmp = _mk_tmp(self)
        caller = _core_at(tmp, "sesi-pemanggil")
        caller.set_task("tugas lain yang sedang jalan")
        _walk(caller, "COLLECT")
        ok, err = caller.restore_snapshot(
            phase="COLLECT",
            task="tugas lama",
            lessons="",
            source_session_id="sesi-sumber",
        )
        self.assertFalse(ok)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("sesi-pemanggil", err)
        self.assertIn("COLLECT", err)
        # Pin old (test_r9_resume.py): phrase rejection still exists.
        self.assertIn("overwrite running work", err)
        self.assertIn("call core_phase to IDLE", err)
        self.assertIn("then repeat core_resume resume", err)
        self.assertLess(
            err.index("call core_phase to IDLE"),
            err.index("then repeat core_resume resume"),
        )

    def test_idle_caller_still_resumes(self):
        # Control: caller IDLE can still resume (error 2-step
        # only for caller phase-work, not gate new).
        tmp = _mk_tmp(self)
        caller = _core_at(tmp, "sesi-pemanggil")
        ok, err = caller.restore_snapshot(
            phase="COLLECT",
            task="tugas lama",
            lessons="",
            source_session_id="sesi-sumber",
        )
        self.assertTrue(ok, err)
        self.assertIsNone(err)
        self.assertEqual(caller.phase, "COLLECT")
        self.assertEqual(caller.task, "tugas lama")


class CollectGuidanceRecoveryTest(unittest.TestCase):
    """GUIDANCE COLLECT spell recovery 2-step the same."""

    def test_collect_guidance_names_two_step_recovery(self):
        guidance = phases_mod.GUIDANCE["COLLECT"]
        self.assertIn("core_phase", guidance)
        self.assertIn("call `core_phase` to IDLE first", guidance)
        self.assertIn("repeat the `core_resume` resume", guidance)
        self.assertIn("REJECTED", guidance)
        self.assertIn("do not read the source session", guidance)
        self.assertLess(
            guidance.index("call `core_phase` to IDLE first"),
            guidance.index("repeat the `core_resume` resume"),
        )
        # Pin old stay: order checkpoint-before-idle intact.
        self.assertIn("evidenced checkpoint FIRST", guidance)
        self.assertIn("BEFORE returning to IDLE", guidance)


if __name__ == "__main__":
    unittest.main()

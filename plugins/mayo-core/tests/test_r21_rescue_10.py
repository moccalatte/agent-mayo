"""Unit test (rescue NEVER seize from winner
1,0) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE HARD live,, verified repeat maintainer
from log + code): query 7 token "Make plan outline study piano
basic 2 month" ("plan" = stopword) —piano match 7/7 = 1,0;
-paint match 6/7 = 0,857 (only loss "piano", token DISTINGUISHER
task). Rescue seize because strictly more new + lose
EXACT 1 token + >= 0,5/>= 2 + Waiting-IDLE
(``resume.py:453-500`` ``_pick_winner``, pool ``s[1] >= best[1]-1``
and ``s[1] < best[1]``). Agent recover with correct via ``list`` ->
resume explicit.

Fix (decision design maintainer, ADOPTION (a)): in
``_pick_winner``, if ``best[0] >= 1.0`` -> return ``(best,
False)`` immediately, BEFORE build pool rescue. Reasoning: if
one candidate match with ALL token query, query already answered
full — there is no near-miss that need rescued. Path win
normal (1,0 stay win above its service own, method "token") and
series 1,0-vs-1,0 (stay disconnected substring) Unchanged.
Case trigger original (B: 0,667 seize from 1,0 because
summary -A paraphrase "train" -> "transport") with aware
NOT WILL happen again — pin-pin old that mention behavior that
(``test_r17_rank.py`` -B, ``test_r18_rescue.py`` pin positive)
updated; pin positive rescue that remaining use
winner < 1,0 (case 2-3 below). Option (b) maintainer — "token
missing unique in task winner cancel rescue" — REJECTED: not
distinguish second case (in -B, "train" ALSO there is in task winner
and there is no in summary challenger — exactly like "piano" in).

Under test (task SINTETIS, score asserted):
1. replica: winner 7/7 (1,0) vs challenger fresh 6/7
   Waiting-IDLE -> winner STAY, rescued=False, method "token"
   (Fails before the fix, Passes afterwards);
2. pin positive: winner 0,75 (3/4) vs challenger fresh 0,5
   (2/4) -> STAY seize, method "token-fresh";
3. pin live: 0,5/token-fresh (winner < 1,0) stay seize —
   find "token-fresh" + suggest "suggest-fresh";
4. series 1,0-vs-1,0 stay disconnected substring (not seized);
5. without ``passed`` -> None (unchanged).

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
from mayo_core import resume as resume_mod  # noqa: E402

# --- Fixture replica ---
# Query 7 token content ("plan" = stopword, verified via
# tokenize_topic: make, outline, study, piano, basic, 2, month).
QUERY_B2 = "Buat kerangka rencana belajar piano dasar 2 bulan"
PIANO_TASK = (
    "Buat kerangka rencana belajar piano dasar 2 bulan: minggu 1-4, "
    "latihan tangga nada."
)
MELUKIS_TASK = (
    "Buat kerangka rencana belajar melukis dasar 2 bulan: minggu 1-4, latihan cat air."
)
PIANO_ID = "sesi-a2-piano"
MELUKIS_ID = "sesi-a7-melukis"
PIANO_AGE_S = 4 * 3600
MELUKIS_AGE_S = 30 * 60

# --- Fixture pin positive (winner < 1,0) ---
# Query 4 token: winner 3/4 = 0,75, challenger fresh 2/4 = 0,5.
QUERY_4 = "jadwal lari pagi 5K"
WINNER_TASK = "jadwal lari pagi: program 4 minggu."  # 3/4 — "5K" THERE IS NO
FRESH_TASK = "jadwal lari sore: program 4 minggu, pemulihan."  # 2/4
WINNER_ID = "sesi-lama"
FRESH_ID = "sesi-segar"
WINNER_AGE_S = 4 * 3600
FRESH_AGE_S = 5 * 60

# --- Fixture pin live (B-col2/B-col3 0,5/token-fresh to) ---
# Query 4 token other: winner 3/4 = 0,75, challenger fresh 2/4 = 0,5.
QUERY_LIVE = "rencana masak sehat 4 minggu"
LIVE_WINNER_TASK = "masak sehat 4 hari: menu mingguan, belanja hemat."
LIVE_FRESH_TASK = "masak sehat tiap hari: menu mingguan."
LIVE_WINNER_ID = "sesi-a5"
LIVE_FRESH_ID = "sesi-b-col2"
LIVE_WINNER_AGE_S = 3 * 3600
LIVE_FRESH_AGE_S = 10 * 60


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r21-"))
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


def _set_updated_at(base: Path, session_id: str, ts: float) -> None:
    """Set updated_at JSON state (SIMULATION tmp only, not file live)."""
    path = base / "state" / f"{session_id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["updated_at"] = ts
    path.write_text(json.dumps(raw), encoding="utf-8")


def _make_b2_world(tmp: Path, now: float) -> Path:
    """World collision: -piano 1,0 (4 hour) vs -paint 6/7
    (30 mnt, more new) — both Waiting-IDLE."""
    base = tmp / "data"
    _make_waiting(tmp, PIANO_ID, PIANO_TASK)
    _make_waiting(tmp, MELUKIS_ID, MELUKIS_TASK)
    _set_updated_at(base, PIANO_ID, now - PIANO_AGE_S)
    _set_updated_at(base, MELUKIS_ID, now - MELUKIS_AGE_S)
    return base


def _make_075_world(tmp: Path, now: float) -> Path:
    """World pin positive: old 0,75 (4 hour) vs fresh 0,5 (5 mnt) —
    both Waiting-IDLE."""
    base = tmp / "data"
    _make_waiting(tmp, WINNER_ID, WINNER_TASK)
    _make_waiting(tmp, FRESH_ID, FRESH_TASK)
    _set_updated_at(base, WINNER_ID, now - WINNER_AGE_S)
    _set_updated_at(base, FRESH_ID, now - FRESH_AGE_S)
    return base


def _make_live_world(tmp: Path, now: float) -> Path:
    """World pin live: 0,75 (3 hour) vs B-col2 0,5 (10 mnt) —
    both Waiting-IDLE."""
    base = tmp / "data"
    _make_waiting(tmp, LIVE_WINNER_ID, LIVE_WINNER_TASK)
    _make_waiting(tmp, LIVE_FRESH_ID, LIVE_FRESH_TASK)
    _set_updated_at(base, LIVE_WINNER_ID, now - LIVE_WINNER_AGE_S)
    _set_updated_at(base, LIVE_FRESH_ID, now - LIVE_FRESH_AGE_S)
    return base


class B2ReplicaTest(unittest.TestCase):
    """Replica: winner 1,0 NEVER seized rescue."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        self.now = time.time()
        self.base = _make_b2_world(self.tmp, self.now)

    def test_perfect_winner_stands_find(self):
        # CORE: before the fix find return -paint
        # (0,857, token-fresh); afterwards -piano survive
        # (1,0, token) — token "piano" that is missing is distinguisher.
        cand = resume_mod.find_resume(self.base, topic=QUERY_B2, now=self.now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], PIANO_ID)
        self.assertEqual(cand["task"], PIANO_TASK)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_perfect_winner_stands_suggest(self):
        # _pick_winner used find + suggest — restriction apply
        # for both: suggest name -piano (method "suggest",
        # NOT "suggest-fresh").
        cand = resume_mod.suggest_resume(self.base, topic=QUERY_B2, now=self.now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], PIANO_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "suggest")

    def test_b2_scores_are_as_modeled(self):
        # Guard number: if tokenization change, test above can pass
        # for reason the wrong one — score that asserted here
        # bind fixture to 7/7 vs 6/7.
        toks = resume_mod.tokenize_topic(QUERY_B2)
        self.assertEqual(len(toks), 7)
        m_win, _t, c_win = resume_mod.token_match(
            toks, resume_mod.tokenize_topic(PIANO_TASK)
        )
        m_fresh, _t, c_fresh = resume_mod.token_match(
            toks, resume_mod.tokenize_topic(MELUKIS_TASK)
        )
        self.assertEqual((m_win, c_win), (7, 1.0))
        self.assertEqual(m_fresh, 6)
        self.assertAlmostEqual(c_fresh, 0.857, places=3)


class RescueBelowPerfectStillWorksTest(unittest.TestCase):
    """Pin positive: winner < 1,0 Can still seized."""

    def test_fresh_half_still_rescues_find(self):
        # Winner 0,75 (3/4) vs challenger fresh 0,5 (2/4) — difference
        # exact one token, challenger Waiting-IDLE + more new ->
        # seize, method "token-fresh".
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_075_world(tmp, now)
        cand = resume_mod.find_resume(base, topic=QUERY_4, now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], FRESH_ID)
        self.assertEqual(cand["match_score"], 0.5)
        self.assertEqual(cand["match_method"], "token-fresh")

    def test_r17_live_half_rescue_find_and_suggest(self):
        # Pin live (B-col2/B-col3 0,5/token-fresh to): winner
        # 0,75, challenger fresh 0,5 -> find "token-fresh" + suggest
        # "suggest-fresh" (ranking SAME, docstring module).
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_live_world(tmp, now)
        cand = resume_mod.find_resume(base, topic=QUERY_LIVE, now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], LIVE_FRESH_ID)
        self.assertEqual(cand["match_score"], 0.5)
        self.assertEqual(cand["match_method"], "token-fresh")
        sugg = resume_mod.suggest_resume(base, topic=QUERY_LIVE, now=now)
        self.assertIsNotNone(sugg)
        assert sugg is not None
        self.assertEqual(sugg["session_id"], LIVE_FRESH_ID)
        self.assertEqual(sugg["match_score"], 0.5)
        self.assertEqual(sugg["match_method"], "suggest-fresh")


class PerfectTieSubstringTest(unittest.TestCase):
    """Series 1,0-vs-1,0 stay disconnected substring, not seized."""

    def test_substring_tiebreak_unchanged(self):
        # Pin / (copied from test_r17_rank.py): two schedule
        # run same-same 1,0 (4/4) — phrase intact only in session-a.
        # Session-old made MORE NEW, but rescue Must not fire
        # (its match SAME, not lose one token) — and since
        # winner 1,0 indeed never seized.
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_waiting(
            tmp, "sesi-a", "jadwal lari 2 minggu: minggu 1 selesai, minggu 2 tertunda"
        )
        _make_waiting(tmp, "sesi-lama", "jadwal lari 8 minggu 5K: program 2 Desember")
        _set_updated_at(base, "sesi-a", now - 4 * 3600)
        _set_updated_at(base, "sesi-lama", now - 5 * 60)
        cand = resume_mod.find_resume(base, topic="jadwal lari 2 minggu", now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a")
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")


class NoPassedReturnsNoneTest(unittest.TestCase):
    """Without ``passed`` -> None (unchanged by)."""

    def test_only_sub_gate_fresh_returns_none(self):
        # ONLY session fresh 0,5 (2/4), without one also candidate >= 0,75
        # -> None. Rescue Only when collide; without winner
        # threshold, agent ask, not wrong resume (fail-safe).
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_waiting(tmp, FRESH_ID, FRESH_TASK)
        _set_updated_at(base, FRESH_ID, now - FRESH_AGE_S)
        self.assertIsNone(resume_mod.find_resume(base, topic=QUERY_4, now=now))

    def test_empty_base_returns_none(self):
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        self.assertIsNone(resume_mod.find_resume(base, topic=QUERY_4, now=now))


if __name__ == "__main__":
    unittest.main()

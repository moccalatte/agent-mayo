"""Unit test (ranking find when topic collide)
mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE HARD live, log maintainer –21:28 WIB —
 -B, pair 1): agent B call ``core_resume`` find
with ``{"action": "find", "topik": "Yogyakarta liburan kereta"}``
(msg 27940) — alias fire, ``found:true``, BUT source WRONG:
find return session (``local-example-20…``), NOT -A
(``local-example-21``). Explanation from code (``resume.py:455-459``,
ranking ``(cakupan, cocok, substring, terbaru)``): query agent
``{yogyakarta, liburan, kereta}`` — match 3/3 = 1,0 (the task
contain word "train"); -A only match 2/3 = 0,667 (task summary
-A say "ask transport", word "train" THERE IS NO in summary
core task — "train" only there is in objective executor + prompt B) ->
-A below threshold 0,75, eliminated before ranking had a chance
consider recency. Maintainer record this artifact design
test (topic -A nearly identical with + prompt B add
token "train"), NOT failure alias.

Diagnosis (from code, REPORT.md):
- Text candidate ONLY summary core task (``state["task"]``, max 500
  character, written agent via ``set_task``) — core NOT read
  objective executor (``compose.py``: phase follow EVENT
  executor, NOT read DB/store-its; ``resume.py`` reject key
  per ID executor + "without read ledger executor"). Token key missing
  in TIME PERINGKASAN: agent -A paraphrase "train vs plane"
  become "ask transport" that generic.
- Two cause stacked: (1) threshold hard 0,75 filter session fresh
  BEFORE ranking — recency (tie-breaker last) not ever
  get turn; (2) even if pass, ranking coverage-previously
  letting 1,0 old win above 0,667 fresh without exception.

Fix (Option (a) + (c)-lite, DECISIONS-DRAFT.md):
rescue near-miss fresh, Only when collide — threshold 0,75
STAY become gate enter (without candidate >= 0,75, find stay
None; fail-safe intact). If THERE IS winner >= 0,75, candidate other
may seize if ALL condition fulfilled: coverage >= 0,5, match
>= 2 token, only lose ONE token from winner (difference matched
<= 1 — "score near" in count token, not float), AND strictly
more new from winner. Winner rescue = the latest in
between that fulfill; ``match_method`` new "token-fresh" (find) /
"suggest-fresh" (suggest) so that agent + maintainer see WHY
score 0,667 chosen above 1,0. Ranking the same used
``suggest_resume`` (docstring module: ranking SAME with find).

Restriction (misfire live —paint 0,857 seize
-piano 1,0 because lose exact 1 token "piano", token DISTINGUISHER):
rescue NEVER seize from winner 1,0 — ``_pick_winner``
return ``(best, False)`` immediately if ``best[0] >= 1.0``.
Consequence reproduction -B below NO LONGER seize (winner 1,0
now survive); pin positive rescue that remaining use winner
< 1,0 and live in ``test_r21_rescue_10.py`` (case 2-3) and
``test_r18_rescue.py`` (pin Waiting-IDLE, query 4 token).

Under test:
1. reproduction -B: old session 1,0 now STAY win above
   session fresh 0,667 — rescue from 1,0 turned off (previously: fresh win);
   pin positive rescue (winner 0,75 vs fresh 0,5) move to
   ``test_r21_rescue_10.py``;
2. fail-safe intact: without candidate >= 0,75, near-miss fresh
   alone stay None (agent ask, not wrong resume);
3. limit one token: fresh that loses TWO token not seize;
4. limit two token match: query 2 token, fresh 1/2 not seize
   (case "schedule cooking");
5. winner latest that 1,0 stay win normal (method "token");
6. pin regression: exact-match + mode latest + eligibility
   Non-waiting IDLE unchanged;
7. suggest use ranking the same ("suggest-fresh");
8. in between two near-miss fresh, the latest win.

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

# --- Fixture trace live -B (log coord WIB) ---
# Query agent B verbatim (msg 27940).
AGENT_QUERY = "Yogyakarta liburan kereta"
# Task — log only quote "Plan family vacation to Yog…"
# + "train vs plane"; modeled with token key the same
# (yogyakarta, vacation, train) so 3/3 = 1,0.
OLD_TASK = (
    "Rencana liburan keluarga ke Yogyakarta: bandingkan kereta vs "
    "pesawat, anggaran dan penginapan."
)
# Task -A — nearly verbatim from log (state core -A, 21:23 WIB):
# "Vacation plan Yogyakarta (.md): make outline
# plan, ask transport before…" — "train" THERE IS NO.
FRESH_TASK = (
    "Rencana liburan Yogyakarta (r16-q1-yogyakarta.md): buat kerangka "
    "rencana, tanya transportasi sebelum lanjut."
)
OLD_ID = "sesi-r14-a1"
FRESH_ID = "sesi-q1-a"
# Age live: several hour then, and several minute then.
OLD_AGE_S = 4 * 3600
FRESH_AGE_S = 5 * 60


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r17-"))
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


def _make_finished(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session FINISHED (pattern -A): VERIFY -> REPORT -> IDLE,
    waiting_for_user=False — NOT resume candidate."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
    ok, err = core.set_phase("IDLE", reason="selesai")
    assert ok, err
    assert not core.waiting_for_user
    return core


def _set_updated_at(base: Path, session_id: str, ts: float) -> None:
    """Set updated_at JSON state (SIMULATION tmp only, not file live)."""
    path = base / "state" / f"{session_id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["updated_at"] = ts
    path.write_text(json.dumps(raw), encoding="utf-8")


def _make_q1b_world(tmp: Path, now: float) -> Path:
    """World collision -B: old 1,0 (4 hour) vs fresh 0,667 (5 mnt)."""
    base = tmp / "data"
    _make_waiting(tmp, OLD_ID, OLD_TASK)
    _make_waiting(tmp, FRESH_ID, FRESH_TASK)
    _set_updated_at(base, OLD_ID, now - OLD_AGE_S)
    _set_updated_at(base, FRESH_ID, now - FRESH_AGE_S)
    return base


class Q1BReproductionTest(unittest.TestCase):
    """Reproduction -B — old session 1,0 now STAY win.

    Case trigger original (0,667 seize from 1,0) with aware
    NOT WILL happen again since (misfire): rescue
    never seize from winner 1,0. Pin positive rescue
    (winner < 1,0) live in test_r21_rescue_10.py case 2-3.
    """

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        self.now = time.time()
        self.base = _make_q1b_world(self.tmp, self.now)

    def test_perfect_winner_stands_r21_1(self):
        # query verbatim agent -B — previously find return
        # -A (0,667, token-fresh); since (1,0) survive
        # with method that name reason ("token", not fresh).
        cand = resume_mod.find_resume(self.base, topic=AGENT_QUERY, now=self.now)
        self.assertIsNotNone(cand, "the 1.0 winner got eliminated instead")
        assert cand is not None
        self.assertEqual(cand["session_id"], OLD_ID)
        self.assertEqual(cand["task"], OLD_TASK)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_suggest_uses_same_ranking(self):
        # Ranking SAME with find (docstring module): nudge also
        # name old session 1,0, not session fresh — since.
        cand = resume_mod.suggest_resume(self.base, topic=AGENT_QUERY, now=self.now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], OLD_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "suggest")

    def test_newest_near_miss_wins_among_rescue_pool(self):
        # Two near-miss fresh (5 mnt + 1 hour) vs old 0,75 (4 hour):
        # the latest in between rescuer that wins. Query 4 token
        # ("... hotel") so that winner OLD only 3/4 = 0,75 — with
        # query verbatim 3 token winner 1,0 and turn off
        # rescue (see test above); pin "latest in between pool"
        # stay live here with winner < 1,0.
        mid_id = "sesi-q1-a2"
        _make_waiting(self.tmp, mid_id, FRESH_TASK)
        _set_updated_at(self.base, mid_id, self.now - 3600)
        cand = resume_mod.find_resume(
            self.base, topic="Yogyakarta liburan kereta hotel", now=self.now
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], FRESH_ID)
        self.assertEqual(cand["match_score"], 0.5)
        self.assertEqual(cand["match_method"], "token-fresh")


class RescueLimitsTest(unittest.TestCase):
    """Limit rescue: fail-safe + margin one token intact."""

    def test_no_rescue_without_passing_candidate(self):
        # ONLY session fresh 0,667, without one also candidate >= 0,75
        # -> None. Rescue Only when collide; without
        # winner threshold, agent ask, not wrong resume.
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_waiting(tmp, FRESH_ID, FRESH_TASK)
        _set_updated_at(base, FRESH_ID, now - FRESH_AGE_S)
        self.assertIsNone(resume_mod.find_resume(base, topic=AGENT_QUERY, now=now))
        self.assertIsNone(
            resume_mod.find_resume(base, topic="liburan keluarga bali", now=now)
        )

    def test_no_rescue_when_fresh_misses_two_tokens(self):
        # Query 4 token: old 4/4, fresh 2/4 (lose TWO token) -> old
        # win normal, method "token". Margin one token guarded.
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_q1b_world(tmp, now)
        cand = resume_mod.find_resume(
            base, topic="yogyakarta liburan kereta pesawat", now=now
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], OLD_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_no_rescue_on_two_token_query(self):
        # Query 2 token ("vacation train"): old 2/2, fresh 1/2 —
        # match only 1 token < floor 2 -> old win. This case
        # "schedule cooking" 1/2 that was rejected.
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_q1b_world(tmp, now)
        cand = resume_mod.find_resume(base, topic="liburan kereta", now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], OLD_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_no_rescue_when_best_is_newest(self):
        # Winner 1,0-its the latest (5 mnt), near-miss 0,667-its
        # the old one (4 hour): there is no that more new from winner
        # -> ranking normal, method "token".
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_waiting(tmp, OLD_ID, FRESH_TASK)  # old, 0,667
        _make_waiting(tmp, FRESH_ID, OLD_TASK)  # fresh, 1,0
        _set_updated_at(base, OLD_ID, now - OLD_AGE_S)
        _set_updated_at(base, FRESH_ID, now - FRESH_AGE_S)
        cand = resume_mod.find_resume(base, topic=AGENT_QUERY, now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], FRESH_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")


class RegressionPinsTest(unittest.TestCase):
    """Pin regression: path that Must not change by."""

    def test_exact_match_unchanged(self):
        # Path exact (key normalization same) return before score
        # token — query verbatim old task stay return session
        # old, although there is session fresh other.
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_q1b_world(tmp, now)
        cand = resume_mod.find_resume(base, topic=OLD_TASK, now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], OLD_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "exact")

    def test_latest_mode_unchanged(self):
        # mode="latest": candidate latest what also its topic.
        tmp = _mk_tmp(self)
        now = time.time()
        base = _make_q1b_world(tmp, now)
        cand = resume_mod.find_resume(base, mode="latest", now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], FRESH_ID)
        self.assertIsNone(cand["match_score"])
        self.assertEqual(cand["match_method"], "latest")

    def test_finished_session_not_eligible(self):
        # session Non-waiting IDLE (REPORT -> IDLE) NOT
        # candidate — although the task match 1,0, find stay None if
        # only dia that exists.
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_finished(tmp, "sesi-selesai", OLD_TASK)
        _set_updated_at(base, "sesi-selesai", now - FRESH_AGE_S)
        self.assertIsNone(resume_mod.find_resume(base, topic=AGENT_QUERY, now=now))

    def test_single_perfect_match_still_token(self):
        # One candidate 1,0 without collision: method stay "token",
        # score 1,0 — there is no trace rescue.
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_waiting(tmp, OLD_ID, OLD_TASK)
        _set_updated_at(base, OLD_ID, now - OLD_AGE_S)
        cand = resume_mod.find_resume(base, topic=AGENT_QUERY, now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], OLD_ID)
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_substring_tiebreak_not_overridden_by_recency(self):
        # Pin /: two schedule run same-same 1,0 (4/4) — that
        # distinguish only substring ("schedule run 2 week" intact
        # only in session-a). Session-old made MORE NEW, but because
        # its match SAME (not lose one token), rescue NOT
        # may fire: winner stay session-a, method "token".
        # (Without condition strictly-below, initial break pin this.)
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_waiting(
            tmp, "sesi-a", "jadwal lari 2 minggu: minggu 1 selesai, minggu 2 tertunda"
        )
        _make_waiting(tmp, "sesi-lama", "jadwal lari 8 minggu 5K: program 2 Desember")
        _set_updated_at(base, "sesi-a", now - OLD_AGE_S)
        _set_updated_at(base, "sesi-lama", now - FRESH_AGE_S)
        cand = resume_mod.find_resume(base, topic="jadwal lari 2 minggu", now=now)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a")
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_threshold_rejects_two_thirds_alone(self):
        # Pin: "family vacation bali" 2/3 without task Bali ->
        # None (fail-safe). Rescue not open road this.
        tmp = _mk_tmp(self)
        now = time.time()
        base = tmp / "data"
        _make_waiting(tmp, "sesi-yogya", FRESH_TASK)
        _set_updated_at(base, "sesi-yogya", now - FRESH_AGE_S)
        self.assertIsNone(
            resume_mod.find_resume(base, topic="liburan keluarga bali", now=now)
        )


if __name__ == "__main__":
    unittest.main()

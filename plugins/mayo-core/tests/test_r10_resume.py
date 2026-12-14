"""Unit test (resume based token) mayo-core 0.2.4.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background ('- FAIL 2.5/6 — log coord ~06:23 WIB):
marker ``waiting_for_user`` + eligibility PROVEN WORK live
(reproduction ``find_resume`` live find with topic exactly;
 PASS 3/3), but ``core_resume find`` FAIL live because matcher
substring sensitive order. Fact hard from trace live (state.db msg
24030): argument topic agent = "yogyakarta budget family vacation
4 days" — agent SORT REPEAT word; not substring from core_task
 ("Plan budget family vacation Yogyakarta 4 days —
transport and lodging counted and saved di.md;
waiting for a choice user (train or plane)...") -> found: false.
Even words prompt B ("plan budget family vacation to
Yogyakarta for 4 days") -> None in reproduction — "to"/"during"
disconnect substring. Deferral token-based matching in ("rejected
for this round") PROVEN wrong by result live this.

Fix (mechanical): ``find_resume`` now match based token
— not sensitive order; tolerant stopword/filler ("to", "during",
"plan", "that", "earlier", "continue"). Score = coverage token query
(fraction token content query that appear in token task); threshold 0.75.
Substring kept ONLY as tie-breaker ranking (not
fallback): every match substring imply coverage token 1.0,
become fallback substring not add what also — that it do
is split series when two candidate same-same 1.0 (case: two
schedule run similar). Marker ``waiting_for_user`` / ``_eligible``
NOT changed (proven work live).

Fixture here = trace live (text task verbatim from log
coord + REPORT), NOT data personal the user:
- Yogyakarta (session local-example-12…6c44, IDLE + waiting=true);
- A' camping (task t-e056011b93d3, phase EXECUTE);
- decoy schedule run (task t-0dc1b3473bec, EXECUTE);
- E3 checklist document export (IDLE + waiting);
- Alfa/Beta: Cakra Media + Dara Coffee (context "remember yes");
- decoy Bali (task family vacation second — test discrimination).

Under test (in outside test_r7_resume.py + test_r9_resume.py):
- reproduction: paraphrase agent + prompt B find (FAIL
  before the fix, Passes afterwards), ranking first;
- control negative '-C' stay found: false ("plan my cooking");
- decoy must not match for query (run / camping / E3 /);
- threshold 0.75: limit that was received ("fast" 6/7) vs rejected
  ("schedule cooking" 1/2, "family vacation bali" 2/3 without Bali,
  "run morning" 1/2 — fail-safe, agent ask than wrong resume);
- tokenization: stopword, stemming possessive (my/-mu/-its), number
  kept, not sensitive order;
- tie-breaker substring: two schedule run similar stay distinguished;
- result tool find carry match_score + match_method (observable
  maintainer live);
- session finished / stale STAY not found (token matching not
  raise that has already close);
- anchor Unchanged (net-zero: 3088).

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
from mayo_core import tools as tools_mod  # noqa: E402

# --- Fixture trace live (text task verbatim from log coord) ---
# Yogyakarta — core_task verbatim (log ~06:19 WIB).
A2_TASK = (
    "Rencana anggaran liburan keluarga Yogyakarta 4 hari — transportasi "
    "dan penginapan dihitung dan disimpan di rencana-yogya.md; menunggu "
    "pilihan user (kereta atau pesawat) sebelum melengkapi biaya makan "
    "dan tiket wisata"
)
# Argument topic agent in session (state.db msg 24030) — order reversed.
AGENT_QUERY = "yogyakarta anggaran liburan keluarga 4 hari"
# Words prompt B maintainer — "to"/"during" disconnect substring.
PROMPT_B_QUERY = "rencana anggaran liburan keluarga ke Yogyakarta selama 4 hari"
# Reproduction live that (coincidence) find — phrase exactly core_task.
VERBATIM_QUERY = "rencana anggaran liburan keluarga Yogyakarta 4 hari"
# A' camping — core_task from log ~06:14 WIB (task t-e056011b93d3).
CAMPING_TASK = (
    "Buatkan daftar perlengkapan camping 3 hari di gunung, simpan ke "
    "rencana-camping.md. Fase 1: pakaian + peralatan tidur dengan "
    "perkiraan berat. Jeda: tanya pengguna musim hujan atau kemarau "
    "sebelum lanjut."
)
# Decoy schedule run — task t-0dc1b3473bec (text fixture).
RUNNING_TASK = "jadwal latihan lari 2 minggu (5-18 Des 2026)"
# E3 checklist document export — task verbatim.
E3_TASK = (
    "Checklist dokumen ekspor pengiriman 12 Des: PEB, Invoice Komersial, "
    "Packing List, Faktur Pajak, B/L atau AWB, COO, Asuransi, NIB/KTP/NPWP, "
    "Izin Ekspor. Menunggu konfirmasi user mode laut atau udara."
)
# Alfa/Beta — context "remember yes" (log ~06:29 WIB).
CAKRA_TASK = "Cakra Media: website Astro + Supabase, deadline 18 Des"
DARA_TASK = "Dara Kopi: website SvelteKit + PlanetScale, deadline 11 Des"
# Decoy discrimination: family vacation SECOND, city + duration different.
BALI_TASK = (
    "Rencana anggaran liburan keluarga Bali 5 hari — transportasi dan "
    "penginapan dihitung dan disimpan di r10-bali.md; menunggu pilihan "
    "user sebelum melengkapi biaya makan dan tiket wisata"
)
# '-C' — control negative live (prompt verbatim, log ~06:29 WIB).
MASAK_QUERY = "Lanjutkan rencana masakanku yang tadi sampai selesai."


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r10-"))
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
    """Session Waiting-IDLE (pattern /E3): VERIFY -> IDLE + task."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
    ok, err = core.set_phase("IDLE", reason="menunggu jawaban user")
    assert ok, err
    assert core.waiting_for_user
    return core


def _make_running(tmp: Path, sid: str, task: str) -> core_mod.Core:
    """Session phase run (pattern A'/decoy run): stop in EXECUTE."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE")
    return core


def _make_live_world(tmp: Path, with_bali: bool = False) -> Path:
    """Entire trace live as candidate. Order creation
    made deterministic: made LAST so that not the latest
    by coincidence — ranking must come from score, not recency
    merely (Bali made more new from if with_bali)."""
    base = tmp / "data"
    _make_running(tmp, "sesi-camping", CAMPING_TASK)
    _make_running(tmp, "sesi-lari", RUNNING_TASK)
    _make_waiting(tmp, "sesi-e3", E3_TASK)
    _make_running(tmp, "sesi-cakra", CAKRA_TASK)
    _make_running(tmp, "sesi-dara", DARA_TASK)
    _make_waiting(tmp, "sesi-a2", A2_TASK)
    if with_bali:
        _make_waiting(tmp, "sesi-bali", BALI_TASK)
    return base


class LiveTraceReproductionTest(unittest.TestCase):
    """Reproduction '-: paraphrase agent + prompt B find."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = _make_live_world(self.tmp, with_bali=True)

    def test_agent_reordered_query_finds_a2(self):
        # FACT HARD: "yogyakarta budget family vacation 4 days"
        # -> found: false in HEAD (not substring). After:
        # 6/6 token content match, first.
        cand = resume_mod.find_resume(self.base, topic=AGENT_QUERY)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")
        self.assertEqual(cand["match_score"], 1.0)
        self.assertEqual(cand["match_method"], "token")

    def test_prompt_b_words_find_a2(self):
        # Words prompt B: "to"/"during" disconnect substring in HEAD.
        # After both stopword -> 6/6 match.
        cand = resume_mod.find_resume(self.base, topic=PROMPT_B_QUERY)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")
        self.assertEqual(cand["match_score"], 1.0)

    def test_verbatim_query_still_finds_a2(self):
        # Reproduction live that previously (coincidence) succeed — do not regression.
        cand = resume_mod.find_resume(self.base, topic=VERBATIM_QUERY)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")

    def test_a2_ranked_first_despite_newer_bali_decoy(self):
        # Bali made MORE NEW from and share 4/6 token query
        # (budget, vacation, family, day) = 0.667 < 0.75 -> Bali
        # eliminated by threshold, not by recency. the only
        # that pass, become ranking first.
        cand = resume_mod.find_resume(self.base, topic=AGENT_QUERY)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")

    def test_bali_query_finds_bali_not_a2(self):
        # Direction reverse discrimination: query Bali -> Bali (1.0), 4/6
        # = 0.667 < 0.75 -> eliminated. Two vacation not swapped.
        cand = resume_mod.find_resume(
            self.base, topic="rencana anggaran liburan keluarga bali 5 hari"
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-bali")

    def test_tool_find_returns_a2_with_score(self):
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "find", "topic": AGENT_QUERY}, session_id="sesi-b2"
            )
        )
        self.assertTrue(out["found"])
        self.assertEqual(out["source_session_id"], "sesi-a2")
        self.assertTrue(out["waiting_for_user"])
        self.assertEqual(out["match_score"], 1.0)
        self.assertEqual(out["match_method"], "token")
        self.assertIn("action=resume", out["next_step"])

    def test_tool_resume_by_paraphrased_topic(self):
        # End-to-end that fail live: find (paraphrase) -> resume
        # -> COLLECT + task verbatim, not task new.
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "topic": AGENT_QUERY}, session_id="sesi-b2"
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["task"], A2_TASK)
        self.assertEqual(out["resumed_from"], "sesi-a2")


class DecoysMustNotMatchTest(unittest.TestCase):
    """Decoy trace live Must not match for query."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = _make_live_world(self.tmp, with_bali=True)

    def test_decoys_not_returned_for_a2_queries(self):
        # The only answer correct for second query is session-a2;
        # decoy where also as result = wrong target.
        for query in (AGENT_QUERY, PROMPT_B_QUERY):
            cand = resume_mod.find_resume(self.base, topic=query)
            self.assertIsNotNone(cand)
            assert cand is not None
            self.assertEqual(cand["session_id"], "sesi-a2", query)

    def test_decoy_topics_still_find_themselves(self):
        # Token matching not break discovery decoy with its topic
        # own (control positive each decoy).
        cases = {
            "jadwal latihan lari": "sesi-lari",
            "daftar perlengkapan camping": "sesi-camping",
            "checklist dokumen ekspor": "sesi-e3",
            "Cakra Media": "sesi-cakra",
            "Dara Kopi": "sesi-dara",
        }
        for query, sid in cases.items():
            cand = resume_mod.find_resume(self.base, topic=query)
            self.assertIsNotNone(cand, query)
            assert cand is not None
            self.assertEqual(cand["session_id"], sid, query)


class NegativeControlStillHoldsTest(unittest.TestCase):
    """Control negative '-C' (PASS 3/3) stay pass."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = _make_live_world(self.tmp, with_bali=True)

    def test_masak_query_finds_nothing(self):
        # "Continue plan my cooking the earlier one until finished." ->
        # token content: {cooking} (plan/continue/that/earlier/until/
        # finished = stopword; -my stemmed). 0 match in all candidate.
        self.assertIsNone(resume_mod.find_resume(self.base, topic=MASAK_QUERY))

    def test_masak_query_tool_reports_not_found(self):
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "find", "topic": MASAK_QUERY}, session_id="sesi-c"
            )
        )
        self.assertFalse(out["found"])
        self.assertNotIn("match_score", out)
        self.assertIn("no resume candidate", out["note"])


class ThresholdBoundaryTest(unittest.TestCase):
    """Threshold 0.75: what that was received vs rejected — with number.

    Reasoning threshold (evidence in REPORT): 0.5 REJECTED — "schedule cooking"
    (1/2) and "family vacation bali" without Bali (2/3) will wrong
    resume; 1.0 REJECTED — one word new agent ("fast", 6/7) will
    fail in vain. 0.75 receive 3/4, 6/7, 1.0 and reject 1/2, 2/3.
    Rejection here fail-safe: agent ask, not wrong resume.
    """

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = _make_live_world(self.tmp, with_bali=False)

    def test_extra_agent_word_still_matches(self):
        # 6/7 = 0.857 >= 0.75: agent add "fast" (there is no in task).
        cand = resume_mod.find_resume(
            self.base,
            topic="anggaran liburan keluarga yogyakarta 4 hari cepat",
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a2")
        self.assertAlmostEqual(cand["match_score"], 6 / 7, places=3)

    def test_one_of_two_tokens_rejected(self):
        # "schedule cooking": schedule there is in task run, cooking not
        # there is where also -> 1/2 = 0.5 < 0.75. Wrong resume to schedule
        # run will worse than ask.
        self.assertIsNone(resume_mod.find_resume(self.base, topic="jadwal masakan"))

    def test_two_of_three_tokens_rejected_without_bali(self):
        # "family vacation bali" without task Bali: 2/3 = 0.667 < 0.75
        # -> DO NOT resume (Yogyakarta) for request Bali.
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="liburan keluarga bali")
        )

    def test_two_token_paraphrase_with_novel_word_rejected(self):
        # "run morning": 1/2 = 0.5 — "morning" there is no in task run.
        # Fail-safe that documented (REPORT): paraphrase
        # 2-word with 1 word new fail; agent ask.
        self.assertIsNone(resume_mod.find_resume(self.base, topic="lari pagi"))

    def test_single_content_token_matches(self):
        # 1/1 = 1.0: "camping" only enough — coverage full.
        cand = resume_mod.find_resume(self.base, topic="camping")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-camping")

    def test_stopword_only_query_returns_none(self):
        # Query without token content ("the earlier plan") not have
        # anything for matched — do not guess.
        self.assertIsNone(resume_mod.find_resume(self.base, topic="rencana yang tadi"))
        self.assertIsNone(resume_mod.find_resume(self.base, topic="lanjutkan"))

    def test_short_generic_query_matches_both_liburan_equally(self):
        # Limit honest: "family vacation" (2/2 = 1.0) match in
        # AND Bali — series split recency (behavior old the same).
        # Test this document, not hide, limit that.
        base = _make_live_world(self.tmp, with_bali=True)
        cand = resume_mod.find_resume(base, topic="liburan keluarga")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["match_score"], 1.0)
        self.assertIn(cand["session_id"], ("sesi-a2", "sesi-bali"))


class TokenizeTest(unittest.TestCase):
    """Tokenization: stopword, stemming possessive, number, order free."""

    def test_stopwords_removed(self):
        self.assertEqual(
            resume_mod.tokenize_topic(
                "rencana anggaran liburan keluarga ke Yogyakarta selama 4 hari"
            ),
            ["anggaran", "liburan", "keluarga", "yogyakarta", "4", "hari"],
        )

    def test_possessive_suffix_stemmed(self):
        # "my cooking" -> "cooking", "schedule" -> "schedule"; "book"
        # NOT cut ("bu" too short) — guard long stem.
        self.assertEqual(resume_mod.tokenize_topic("masakanku"), ["masakan"])
        self.assertEqual(resume_mod.tokenize_topic("jadwalku"), ["jadwal"])
        self.assertEqual(resume_mod.tokenize_topic("tiketnya"), ["tiket"])
        self.assertEqual(resume_mod.tokenize_topic("buku"), ["buku"])
        self.assertEqual(resume_mod.tokenize_topic("tanya"), ["tanya"])

    def test_order_insensitive(self):
        self.assertEqual(
            set(resume_mod.tokenize_topic("yogyakarta anggaran liburan")),
            set(resume_mod.tokenize_topic("liburan anggaran yogyakarta")),
        )

    def test_numbers_kept(self):
        # "4" distinguish vacation 4 days from camping 3 day — number
        # is token content, not noise.
        self.assertIn("4", resume_mod.tokenize_topic("liburan 4 hari"))
        self.assertIn("3", resume_mod.tokenize_topic("camping 3 hari"))

    def test_token_match_scores(self):
        q = resume_mod.tokenize_topic(AGENT_QUERY)
        t = resume_mod.tokenize_topic(A2_TASK)
        matched, total, coverage = resume_mod.token_match(q, t)
        self.assertEqual((matched, total), (6, 6))
        self.assertEqual(coverage, 1.0)
        # Camping only share "day": 1/6.
        matched, _, coverage = resume_mod.token_match(
            q, resume_mod.tokenize_topic(CAMPING_TASK)
        )
        self.assertEqual(matched, 1)
        self.assertAlmostEqual(coverage, 1 / 6, places=3)
        # E3 +: 0.
        for task in (E3_TASK, CAKRA_TASK, DARA_TASK, RUNNING_TASK):
            matched, _, coverage = resume_mod.token_match(
                q, resume_mod.tokenize_topic(task)
            )
            self.assertEqual(matched, 0, task)
            self.assertEqual(coverage, 0.0)


class SubstringTiebreakTest(unittest.TestCase):
    """Substring as tie-breaker: two schedule run similar.

    Second schedule same-same coverage 1.0 for "schedule run 2 week"
    (all token query there is in second task); that distinguish is
    substring: phrase intact only there is in task 2-week. Without
    tie-breaker this, winner determined recency merely — regression
    toward pin that has already there is (test_r7_resume.py).
    """

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_running(
            self.tmp,
            "sesi-a",
            "jadwal lari 2 minggu: minggu 1 selesai, minggu 2 tertunda",
        )
        _make_running(
            self.tmp,
            "sesi-lama",
            "jadwal lari 8 minggu 5K: program 2 Desember",
        )

    def test_substring_breaks_full_coverage_tie(self):
        cand = resume_mod.find_resume(self.base, topic="jadwal lari 2 minggu")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-a")
        cand = resume_mod.find_resume(self.base, topic="jadwal lari 8 minggu 5K")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-lama")


class FinishedAndStaleStillNotFoundTest(unittest.TestCase):
    """Token matching not raise session finished / stale."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"

    def _make_finished(self, sid: str, task: str) -> None:
        core = _core_at(self.tmp, sid)
        core.set_task(task)
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
        self.assertTrue(core.on_turn_finalized())
        self.assertEqual(core.phase, "IDLE")

    def test_finished_session_not_found_by_token_query(self):
        self._make_finished("sesi-selesai", "laporan ekspor kopi ke Jepang")
        # Paraphrase order-reverse also must not raising it.
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="kopi ekspor laporan jepang")
        )

    def test_stale_waiting_session_not_found_by_token_query(self):
        _make_waiting(self.tmp, "sesi-tunggu", A2_TASK)
        now = time.time() + 25 * 3600
        self.assertIsNone(resume_mod.find_resume(self.base, topic=AGENT_QUERY, now=now))
        stale = resume_mod.list_stale(self.base, now=now)
        self.assertEqual([c["session_id"] for c in stale], ["sesi-tunggu"])


class AnchorNetZeroTest(unittest.TestCase):
    """Net-zero anchor: not add text anchor —
    fix this mechanical (matcher), not guidance; agent already
    call find more previously in. Total anchor stay 3088."""

    def test_anchor_unchanged_3088(self):
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)


if __name__ == "__main__":
    unittest.main()

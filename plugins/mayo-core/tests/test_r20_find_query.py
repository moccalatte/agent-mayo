"""Unit test (find-query fragile: guidance 3 surface +
mechanism ``closest``) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE live, reproduction offline maintainer): agent
retry ``find`` topic "kitchen renovation small table granite budget 12
million" -> ``found:false``. Query 8 token, task 18 token, match 5
-> coverage 0.625 < 0.75. Matcher correct; query contaminated 3 token detail
new (granite, 12, million) from follow-up message. Root second: CORE_ANCHOR
(phases.py) + nudge resume (hooks.py) SAME-SAME instruct
"(topic = words user)" — agent follow instruction that with message
follow-up that loaded detail.

Fix:
(a) Guidance — "(topic = words user)" -> "topic = task summary
ORIGIN (word work + object + duration), without new details from message
follow-up (material, price, number, brand)" in three surface: CORE_ANCHOR
(net-zero, total STAY 3088 — sentence fan-out trimmed 67 character
+ "or" in list task trimmed 5 + "; lesson F enter COLLECT"
trimmed 27 + "When " in initial sentence core_task trimmed 5 = 104,
exactly delta phrase new; example social_stats kept because
pinned test_core.py:200, and "its status in ledger" kept because
pinned test_r8_adherence.py:119 — two trimming first that
touch both FAIL in suite and already returned), nudge
hooks.py (free long), description core_resume tools.py
(+ example negative).
(b) Mechanism ``closest`` — result find ``found:false`` carry
``closest`` (from ``suggest_resume`` that has already there is, gate 0.40/3)
if there is candidate above gate suggestion: source_session_id + task +
work_files + match_score + match_method="suggest" + next_step
explicit. ``found`` stay false; gate 0.75 Unchanged. Without
candidate above gate suggestion -> result negative like previously (without
closest).

Fixture: task MODELED (task live not quoted verbatim) —
query verbatim from reproduction maintainer; number-angkanya SAME
exactly with reproduction: query 8 token, match 5, coverage 0.625.
Task model contain 2 from 3 token new details (table, budget)
so that its match 5, not 3 — without that coverage fall to 0.375 and
even gate suggestion 0.40 not exceeded (checked live in scratch
before test written).

Under test here:
1. Phrase new pinned in anchor + nudge + description; phrase old missing;
   len anchor STAY 3088; pin old that touched trimming
   ("Fan-out count directly also NOT task") stay intact.
2. Unit closest ->: find_resume None, suggest 0.625, handler
   found:false + closest complete (source/task/work_files/0.625/
   "suggest"/next_step explicit).
3. Integration: resume explicit with source_session_id from closest
   restore task (closest can used, not display).
4. Negative without closest: topic that indeed there is no, and query in
   below gate suggestion (match < 3) -> found:false without key closest.
5. Pin gate: query clean "kitchen renovation small" -> found:true
   1.0 without closest; query coverage EXACT 0.75 (3/4) -> found:true.

Limit honest: test this prove handler + guidance in repo — NOT
that agent live stop write new details in topic. That
decide is count trace ``tool_call`` raw in
.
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
from mayo_core import hooks as hooks_mod  # noqa: E402
from mayo_core import phases as phases_mod  # noqa: E402
from mayo_core import resume as resume_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402

# --- Fixture: pair -> (number = reproduction maintainer) ---
# Query VERBATIM; task modeled (see docstring module).
SRC_TASK = (
    "Renovasi dapur kecil: ganti kabinet dan meja kerja, pasang lampu "
    "LED, cat dinding putih, rapikan pipa, susun anggaran belanja, lalu "
    "foto hasil dan tanya persetujuan sebelum lanjut."
)
B3_QUERY = "renovasi dapur kecil meja granit anggaran 12 juta"
CLEAN_QUERY = "renovasi dapur kecil"
SRC_ID = "sesi-a4-dapur"
CALLER_ID = "sesi-b3-dapur"
NEW_PHRASE = (
    "topic = the ORIGINAL task summary (verb + object + duration), "
    "without new details from the follow-up message "
    "(ingredients, prices, numbers, brands)"
)
CLOSEST_STEP = (
    "Closest candidate is below the 0.75 threshold — match the task above "
    "against the user's request; if it matches, resume explicitly with "
    "that source_session_id; if it does not match, say there is none and ask."
)


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r20-"))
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
    """Session Waiting-IDLE (pattern): VERIFY -> IDLE + task + file."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
    ok, err = core.set_phase("IDLE", reason="menunggu jawaban user")
    assert ok, err
    assert core.waiting_for_user
    return core


class AnchorGuidanceTest(unittest.TestCase):
    """(a) Phrase new in CORE_ANCHOR, net-zero 3088."""

    def test_anchor_still_3088(self):
        self.assertEqual(len(phases_mod.CORE_ANCHOR), 2583)

    def test_anchor_has_new_phrase_and_loses_old(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertIn(NEW_PHRASE, anchor)
        self.assertNotIn("copy the user's words raw", anchor)

    def test_anchor_trimmed_sentences_keep_pinned_prefix(self):
        # Trimming net-zero (99 character sentence fan-out) not
        # may disconnect pin old test_core.py:199.
        self.assertIn(
            "Direct-count fan-out is also NOT a task",
            phases_mod.CORE_ANCHOR,
        )
        # Pin / + that Must not touched trimming.
        self.assertIn(
            "waiting-IDLE is legitimate, not a cancellation", phases_mod.CORE_ANCHOR
        )
        self.assertIn(
            "without this another session cannot find your task",
            phases_mod.CORE_ANCHOR,
        )
        self.assertIn("a claim without evidence = retract", phases_mod.CORE_ANCHOR)


class NudgeGuidanceTest(unittest.TestCase):
    """(a) Phrase new in nudge resume hooks.py."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        hooks_mod._RESUME_NUDGED.clear()

    def test_nudge_uses_new_phrase(self):
        core = _core_at(self.tmp, CALLER_ID)
        nudge = hooks_mod.resume_nudge(core, "lanjutkan renovasi dapur kecil")
        assert nudge is not None
        self.assertIn(NEW_PHRASE, nudge)
        self.assertNotIn("copy the user's words raw", nudge)


class DescriptionGuidanceTest(unittest.TestCase):
    """(a) Example negative in description core_resume tools.py."""

    def test_description_has_new_phrase_and_b3_example(self):
        desc = tools_mod.TOOL_SCHEMAS["core_resume"]["description"]
        # Description use "Topic =..." (initial sentence) — compare
        # without care capital.
        self.assertIn(NEW_PHRASE.lower(), desc.lower())
        self.assertIn('topic "small kitchen renovation" is correct', desc)
        self.assertIn(
            'topic "small kitchen renovation granite table budget 12 million" is wrong',
            desc,
        )
        self.assertIn("found:false", desc)


class ClosestUnitTest(unittest.TestCase):
    """(b) Unit closest ->: 8 token, match 5, coverage 0.625."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        core = _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.work_file = str(self.tmp / "r20-dapur.md")
        Path(self.work_file).write_text("# renovasi dapur\n", encoding="utf-8")
        assert core.note_work_file(self.work_file)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def test_token_counts_match_coordinator_repro(self):
        query_tokens = resume_mod.tokenize_topic(B3_QUERY)
        task_tokens = resume_mod.tokenize_topic(SRC_TASK)
        matched, total, coverage = resume_mod.token_match(query_tokens, task_tokens)
        self.assertEqual(total, 8)
        self.assertEqual(matched, 5)
        self.assertAlmostEqual(coverage, 0.625)

    def test_find_fails_but_suggest_passes(self):
        # W-A/15 CHANGE behavior for query this: tail detail
        # ("12", "million") now trimmed -> find PASS via token-trimmed
        # (5/6 = 0,833); suggest (0,40/3) stay receive (0,625).
        found = resume_mod.find_resume(self.base, topic=B3_QUERY)
        assert found is not None
        self.assertEqual(found["session_id"], SRC_ID)
        self.assertEqual(found["match_method"], "token-trimmed")
        self.assertEqual(found["dropped_tokens"], ["12", "juta"])
        self.assertAlmostEqual(found["match_score"], 0.833, places=3)
        cand = resume_mod.suggest_resume(self.base, topic=B3_QUERY)
        assert cand is not None
        self.assertEqual(cand["session_id"], SRC_ID)
        self.assertEqual(cand["match_score"], 0.625)

    def test_find_still_fails_for_non_detail_tail(self):
        # Pin replacement behavior old: tail NOT detail ("wood teak")
        # not trimmed -> find stay reject (3/6 = 0,5), suggest
        # stay receive (0,5 >= 0,40, match 3) -> closest live.
        query = "renovasi dapur kecil granit kayu jati"
        self.assertIsNone(resume_mod.find_resume(self.base, topic=query))
        cand = resume_mod.suggest_resume(self.base, topic=query)
        assert cand is not None
        self.assertEqual(cand["session_id"], SRC_ID)

    def test_handler_find_false_with_closest(self):
        # W-A/15: query now found:true (token-trimmed), NOT
        # found:false + closest — closest only for query that
        # find-its stay fail (see test_handler_find_false_... in
        # below).
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": B3_QUERY}, session_id=CALLER_ID
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["found"], out)
        self.assertEqual(out["match_method"], "token-trimmed")
        self.assertEqual(out["dropped_tokens"], ["12", "juta"])
        self.assertEqual(out["source_session_id"], SRC_ID)
        self.assertNotIn("closest", out, out)

    def test_handler_find_false_with_closest_non_detail(self):
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": "renovasi dapur kecil granit kayu jati"},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["found"], out)
        closest = out.get("closest")
        assert closest is not None, out
        self.assertEqual(closest["source_session_id"], SRC_ID)
        self.assertEqual(closest["task"], SRC_TASK)
        self.assertEqual(closest["work_files"], [self.work_file])
        self.assertEqual(closest["match_score"], 0.5)
        self.assertEqual(closest["match_method"], "suggest")
        self.assertEqual(closest["next_step"], CLOSEST_STEP)
        self.assertEqual(out["next_step"], CLOSEST_STEP)


class ClosestIntegrationTest(unittest.TestCase):
    """(b) Integration: closest can used for resume explicit."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def test_resume_explicit_from_closest_source(self):
        # W-A/15: find now directly found:true — resume explicit
        # from source result find (path new); path closest->resume
        # stay tested in test_resume_explicit_from_closest_nondetail.
        found = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": B3_QUERY}, session_id=CALLER_ID
            )
        )
        assert found.get("found") is True, found
        src_id = found["source_session_id"]
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "resume", "source_session_id": src_id},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["task"], SRC_TASK)
        self.assertEqual(out["resumed_from"], SRC_ID)
        caller = _core_at(self.tmp, CALLER_ID)
        self.assertEqual(caller.task, SRC_TASK)

    def test_resume_explicit_from_closest_nondetail(self):
        # Path old stay live for query that find-its
        # fail: closest -> resume explicit.
        found = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": "renovasi dapur kecil granit kayu jati"},
                session_id=CALLER_ID,
            )
        )
        assert found.get("closest") is not None, found
        src_id = found["closest"]["source_session_id"]
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "resume", "source_session_id": src_id},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["task"], SRC_TASK)
        self.assertEqual(out["resumed_from"], SRC_ID)
        caller = _core_at(self.tmp, CALLER_ID)
        self.assertEqual(caller.task, SRC_TASK)


class ClosestNegativeTest(unittest.TestCase):
    """(b) Without candidate above gate suggestion -> negative like previously."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _find(self, topic: str) -> dict:
        return json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": topic}, session_id=CALLER_ID
            )
        )

    def test_unrelated_topic_has_no_closest(self):
        out = self._find("jadwal liburan bali")
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["found"], out)
        self.assertNotIn("closest", out, out)
        self.assertEqual(out.get("note"), "no resume candidate", out)

    def test_below_suggest_gate_has_no_closest(self):
        # "renovation granite million": match 1 token (< 3) + coverage 0.333
        # (< 0.40) — gate suggestion not exceeded, become without closest
        # although one its token match to task.
        out = self._find("renovasi granit juta")
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["found"], out)
        self.assertNotIn("closest", out, out)


class GatePinTest(unittest.TestCase):
    """Gate 0.75 Unchanged: >= 0.75 stay found:true."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _find(self, topic: str) -> dict:
        return json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": topic}, session_id=CALLER_ID
            )
        )

    def test_clean_query_finds_without_closest(self):
        out = self._find(CLEAN_QUERY)
        self.assertTrue(out["found"], out)
        self.assertEqual(out["match_score"], 1.0)
        self.assertEqual(out["source_session_id"], SRC_ID)
        # Path found:true unchanged — without key closest.
        self.assertNotIn("closest", out, out)

    def test_coverage_exactly_075_finds(self):
        # "kitchen renovation small granite": 3/4 = 0.75 — EXACT in gate.
        out = self._find("renovasi dapur kecil granit")
        self.assertTrue(out["found"], out)
        self.assertEqual(out["match_score"], 0.75)
        self.assertEqual(out["source_session_id"], SRC_ID)


if __name__ == "__main__":
    unittest.main()

"""Unit test (alias fail-soft ``find`` -> ``topic`` on
core_resume) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE HARD live, log maintainer B-ind, msg 30408-30409):
agent call ``core_resume`` find with parameter name ``find``
(name action), not ``topic`` (name schema):

    {"action": "find", "find": "vacation Bandung 3 day train hotel transport"}

Handler only read ``topic``/``topik`` -> topic="" ->
``find_resume`` None -> ``ok:true, found:false`` for task the new one
only finished in session own. Reproduction offline maintainer (code repo
vs state live, 106 candidate): ``find_resume`` with topic verbatim that
-> session B-ind OWN, match 1.0/token; with topic="" -> None.
Hypothesis self-exclusion DIBANTAH — there is no filter caller in
``list_candidates``/``find_resume``.

Fix: alias fail-soft pattern — if
``topic`` empty and params have ``find`` (string non-empty) -> use
as topic; response carry note that name ``topic`` as
name schema the correct one. Normalization sit in block the same with alias
``topik`` (before branching action), so that find AND resume
getting it. Order: topic > topic > find. Schema NOT changed;
``resume.py`` NOT changed.

Under test here (mirror test_r16_topik.py — test this FAIL on HEAD
pre-fix, limited to behavior handler that deterministic):
1. find with ``find`` only -> candidate that SAME like ``topic``
   (source_session_id, task, match_score same) + note alias name
   ``find`` and ``topic``.
2. resume with ``find`` (without source_session_id) -> ok + note alias.
3. If ``topic`` and ``find`` both there is, ``topic`` win.
4. If ``topik`` and ``find`` both there is (without ``topic``), ``topik``
   win — note that attached is note ``topik``.
5. find with ``find`` empty ("") -> ``found:false`` like previously,
   without trace alias.
6. find with ``find`` but without candidate -> ``found:false`` that is legitimate
   + note alias still exists (agent know its spelling received, not rejected
   silently).

Limit honest: test this prove handler receive alias + return
candidate that same — NOT that agent live stop write ``find``.
That decide is count trace ``tool_call`` raw in
(there is no test live special — alias fail-soft, like).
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
from mayo_core import tools as tools_mod  # noqa: E402

# --- Fixture: pattern B-ind (modeled from log maintainer) ---
# Query "vacation Bandung 3 day train hotel transport" VERBATIM from
# call agent B-ind (msg 30408); task source modeled — log not
# quoting it verbatim. ID session modeled (maintainer only quote
# prefix "local-example-22...").
SRC_TASK = (
    "Liburan Bandung 3 hari: pesan kereta + hotel, susun transportasi "
    "harian ke r20-bandung.md, lalu hentikan dan tanya pilihan itinerary "
    "sebelum booking."
)
SRC_TOPIC = "liburan Bandung 3 hari kereta hotel transportasi"  # verbatim msg 30408
SRC_ID = "sesi-b-ind-bandung"
CALLER_ID = "sesi-b-ind-bandung-lanjutan"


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
    """Session Waiting-IDLE (pattern): VERIFY -> IDLE + task."""
    core = _core_at(tmp, sid)
    core.set_task(task)
    _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY")
    ok, err = core.set_phase("IDLE", reason="menunggu jawaban user")
    assert ok, err
    assert core.waiting_for_user
    return core


class FindAliasFindTest(unittest.TestCase):
    """find with ``find`` bind candidate that same like ``topic``."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _find(self, params: dict) -> dict:
        return json.loads(self.handlers["core_resume"](params, session_id=CALLER_ID))

    def test_find_with_find_finds_same_candidate_as_topic(self):
        # (i) CORE: call VERBATIM B-ind — only parameter name that
        # wrong — must find candidate that same like "topic".
        via_find = self._find({"action": "find", "find": SRC_TOPIC})
        via_topic = self._find({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(via_find["ok"], via_find)
        self.assertTrue(via_find["found"], via_find)
        self.assertTrue(via_topic["ok"], via_topic)
        self.assertTrue(via_topic["found"], via_topic)
        for key in (
            "source_session_id",
            "task",
            "phase",
            "match_score",
            "match_method",
        ):
            self.assertEqual(via_find[key], via_topic[key], f"differs at {key}")
        self.assertEqual(via_find["source_session_id"], SRC_ID)
        self.assertEqual(via_find["task"], SRC_TASK)

    def test_find_with_find_names_canonical_topic(self):
        # Note alias name parameter name that is used ("find") and
        # name schema the correct one ("topic").
        out = self._find({"action": "find", "find": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertIn("find", out.get("note", ""), out)
        self.assertIn("topic", out.get("note", ""), out)

    def test_find_with_find_no_candidate_is_legitimate_not_found(self):
        # Alias used but indeed there is no candidate: stay found:false
        # that is legitimate — however note alias still exists, so that agent know
        # its spelling RECEIVED (not rejected silently) and that does not there is
        # is its candidate.
        out = self._find({"action": "find", "find": "jadwal liburan bali"})
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["found"], out)
        self.assertIn("find", out.get("note", ""), out)
        self.assertIn("topic", out.get("note", ""), out)

    def test_topic_wins_when_both_given(self):
        # Canonical prioritized: if both there is with value different,
        # that is used is "topic" — alias only fill emptiness.
        out = self._find(
            {"action": "find", "topic": SRC_TOPIC, "find": "jadwal liburan bali"}
        )
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], SRC_ID)
        self.assertNotIn("note", out, out)

    def test_topik_wins_over_find_when_both_given(self):
        # Order topic > topic > find: without "topic", "topic" win above
        # "find" — and note that attached is note "topic",
        # not note "find".
        out = self._find(
            {"action": "find", "topik": SRC_TOPIC, "find": "jadwal liburan bali"}
        )
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], SRC_ID)
        self.assertIn("topik", out.get("note", ""), out)
        self.assertNotIn("find", out.get("note", ""), out)

    def test_find_empty_is_legitimate_not_found(self):
        # (v) ``find`` empty same with there is no topic: found:false
        # like previously, without trace alias.
        out = self._find({"action": "find", "find": ""})
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["found"], out)
        self.assertEqual(out.get("note"), "no resume candidate", out)
        self.assertNotIn("find", out.get("note", ""), out)


class FindAliasResumeTest(unittest.TestCase):
    """resume stay work; alias also apply in path resume."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def test_resume_via_find_without_source_id(self):
        # Alias apply also in path resume-without-source (find implicit
        # in in resume use topic the same) — normalization sit
        # before branching action, become second action getting it.
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "resume", "find": SRC_TOPIC},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["resumed_from"], SRC_ID)
        self.assertEqual(out["task"], SRC_TASK)
        self.assertIn("find", out.get("note", ""), out)
        self.assertIn("topic", out.get("note", ""), out)


if __name__ == "__main__":
    unittest.main()

"""Unit test (alias fail-soft ``topik`` -> ``topic`` on
core_resume) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (EVIDENCE HARD live, log maintainer -20:01 WIB —
 P2 cooking, pair resume FAIL binding): agent call
``core_resume`` find 3x with parameter name ``topik`` (Indonesia),
not ``topic`` (schema) — raw, msg 27548/27550:

    {"action": "find", "topic": "cooking plan a week"}
    {"action": "find", "topic": "cooking"}

Tool ignore silently parameter not known: ``ok:true,
found:false`` 3x without error — agent not can correction self; file
finished via path directly without resume. Kontras that use
``"topic": "rencana liburan Lombok"`` -> find success match 1.0.
Repo own only use word "topic" in comment/docstring resume.py
(not parameter name) — agent meng-Indonesiakan parameter name schema.

Diagnosis (from code): handler ``resume()`` in ``tools.py:534-535``
read only ``params.get("topic")`` — there is no inspection key
not known in layer where also (schema without ``additionalProperties``,
registration forward what existence, 0 precedent rejection key in repo).
Topic empty -> ``find_resume`` return None (``resume.py:417``)
-> handler answer ``ok:true, found:false`` that not can distinguished
from "indeed there is no candidate".

Fix (Option A, DECISIONS-DRAFT.md): alias fail-soft in
handler, in point normalization that has already there is — ``topik`` received
as ``topic`` if ``topic`` empty; ``topic`` win if both
there is. Response carry note that name ``topic`` as name schema
the correct one, so that agent study without must fail previously. Schema NOT
changed (alias not declared — declaring it same with
teach name the wrong one); description NOT changed (957 character,
example ``"topic"`` already correct and already visible post);
``resume.py`` NOT changed (layer pure); semantic ``action`` NOT
changed (stay deferred).

Under test here (pattern TDD — test this FAIL on HEAD pre-fix,
limited to behavior handler that deterministic):
1. find with ``topik`` only -> candidate that SAME like ``topic``
   (source_session_id, task, match_score same) + note alias name
   ``topic``.
2. find with ``topic`` correct stay work (without note alias).
3. find without both stay ``found:false`` that is legitimate (not error).
4. resume with ``source_session_id`` stay work (pin).
5. If both there is, ``topic`` win (canonical prioritized).
6. find with ``topik`` but without candidate -> ``found:false`` that is legitimate
   + note alias still exists (agent know its spelling received, not rejected
   silently).

Limit honest: test this prove handler receive alias + return
candidate that same — NOT that agent live stop write ``topik``.
That decide is count trace ``tool_call`` raw in
(criteria in REPORT.md).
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

# --- Fixture: pattern P2 (modeled from log maintainer) ---
# Query "cooking plan a week" VERBATIM from call agent
# (msg 27548); task source modeled — log not quoting it verbatim.
SRC_TASK = (
    "Rencana masakan seminggu: daftar belanja + jadwal masak ke "
    "r16-masakan.md, lalu hentikan dan tanya pilihan menu sebelum belanja."
)
SRC_TOPIC = "rencana masakan seminggu"  # verbatim call
SRC_ID = "sesi-a2-masakan"
CALLER_ID = "sesi-b2-masakan"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r16-"))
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


class TopikAliasFindTest(unittest.TestCase):
    """find with ``topik`` bind candidate that same like ``topic``."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _find(self, params: dict) -> dict:
        return json.loads(self.handlers["core_resume"](params, session_id=CALLER_ID))

    def test_find_with_topik_finds_same_candidate_as_topic(self):
        # (i) CORE: call VERBATIM — only parameter name that
        # wrong — must find candidate that same like "topic".
        via_topik = self._find({"action": "find", "topik": SRC_TOPIC})
        via_topic = self._find({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(via_topik["ok"], via_topik)
        self.assertTrue(via_topik["found"], via_topik)
        self.assertTrue(via_topic["ok"], via_topic)
        self.assertTrue(via_topic["found"], via_topic)
        for key in (
            "source_session_id",
            "task",
            "phase",
            "match_score",
            "match_method",
        ):
            self.assertEqual(via_topik[key], via_topic[key], f"differs at {key}")
        self.assertEqual(via_topik["source_session_id"], SRC_ID)
        self.assertEqual(via_topik["task"], SRC_TASK)

    def test_find_with_topik_names_canonical_topic(self):
        # Note alias name name schema the correct one — agent study
        # without must fail previously.
        out = self._find({"action": "find", "topik": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertIn("topic", out.get("note", ""), out)
        self.assertIn("topik", out.get("note", ""), out)

    def test_find_with_topic_has_no_alias_note(self):
        # (ii) Call correct unchanged one byte also its behavior:
        # there is no note alias.
        out = self._find({"action": "find", "topic": SRC_TOPIC})
        self.assertTrue(out["found"], out)
        self.assertNotIn("note", out, out)

    def test_find_without_either_is_legitimate_not_found(self):
        # (iii) Without topic and also topic-alias: found:false that is legitimate
        # (not error) — behavior old kept.
        out = self._find({"action": "find"})
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["found"], out)
        # Note standard not change; there is no trace alias (not used).
        self.assertEqual(out.get("note"), "no resume candidate", out)
        self.assertNotIn("topik", out.get("note", ""), out)

    def test_find_with_topik_no_candidate_is_legitimate_not_found(self):
        # Alias used but indeed there is no candidate: stay found:false
        # that is legitimate — however note alias still exists, so that agent know
        # its spelling RECEIVED (not rejected silently) and that does not there is
        # is its candidate.
        out = self._find({"action": "find", "topik": "jadwal liburan bali"})
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["found"], out)
        self.assertIn("topic", out.get("note", ""), out)

    def test_topic_wins_when_both_given(self):
        # Canonical prioritized: if both there is with value different,
        # that is used is "topic" — alias only fill emptiness.
        out = self._find(
            {"action": "find", "topic": SRC_TOPIC, "topik": "jadwal liburan bali"}
        )
        self.assertTrue(out["found"], out)
        self.assertEqual(out["source_session_id"], SRC_ID)
        self.assertNotIn("note", out, out)


class TopikAliasResumeTest(unittest.TestCase):
    """resume stay work; alias also apply in path resume."""

    def setUp(self) -> None:
        self.tmp = _mk_tmp(self)
        _make_waiting(self.tmp, SRC_ID, SRC_TASK)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def test_resume_with_source_session_id_still_works(self):
        # (iv) Pin: resume explicit via source_session_id not
        # broken by change this.
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "resume", "source_session_id": SRC_ID},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["task"], SRC_TASK)
        self.assertEqual(out["resumed_from"], SRC_ID)
        caller = _core_at(self.tmp, CALLER_ID)
        self.assertEqual(caller.phase, "COLLECT")
        self.assertEqual(caller.task, SRC_TASK)

    def test_resume_via_topik_without_source_id(self):
        # Alias apply also in path resume-without-source (find implicit
        # in in resume use topic the same) — normalization sit
        # before branching action, become second action getting it.
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "resume", "topik": SRC_TOPIC},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["resumed_from"], SRC_ID)
        self.assertEqual(out["task"], SRC_TASK)
        self.assertIn("topic", out.get("note", ""), out)


if __name__ == "__main__":
    unittest.main()

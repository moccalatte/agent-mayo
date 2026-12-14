"""Unit test (resume-idle) mayo-core 0.2.2+.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (E3/E3b FAIL 3/6): session E3 (checklist document export,
task t-93a7f77f2b9f ACTIVE, age 6,8 minute, topic match verbatim)
phased IDLE because agent enter IDLE when waiting confirmation user
("SEA or AIR?"). ``resume._eligible`` reject phase IDLE
("IDLE = there is no work run"), become ``core_resume find`` 3x
return empty — not because topic not match, not because
stale, rather two understanding IDLE that conflicting. Agent fall to
read_file directly -> task NEW -> ask user explain repeat from scratch.

Fix (mechanical, not text): state core now carry marker
``waiting_for_user`` — IDLE split two. Enter IDLE from work phase
with task non-empty = waiting for the user answer (resumable); enter
IDLE from REPORT / without task = finished/not there is work (not
candidate). Resume source Waiting-IDLE = re-attach to COLLECT
(precedent compose: task_resume from IDLE -> COLLECT) with task
verbatim — not make task new, not restore label IDLE.

Under test (in outside test_core.py + test_r7_resume.py):
- reproduction E3/E3b: find find session IDLE + task active
  (Fails before the fix, Passes afterwards);
- resume continue phase (COLLECT re-attach) + task old verbatim;
- control negative: session finished (REPORT -> IDLE, explicit and also
  automatic) + session without task + state old without field marker
  STAY not found as task active;
- waiting marker: cycle live (set -> clean when user message /
  new task / REPORT -> IDLE; no-op IDLE -> IDLE keeping it);
- stale: session waiting >24 hours enter list_stale, not candidate;
- isolation decoy: resume A not touch session file decoy (md5)
  and decoy stay candidate.

All tests only on temporary directories — NEVER on DB/state live.
"""

import hashlib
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

# Task E3 verbatim (core): checklist document export, waiting
# confirmation mode sea or air — topic that searched E3b verbatim.
E3_TASK = (
    "Checklist dokumen ekspor pengiriman 12 Des: PEB, Invoice Komersial, "
    "Packing List, Faktur Pajak, B/L atau AWB, COO, Asuransi, NIB/KTP/NPWP, "
    "Izin Ekspor. Menunggu konfirmasi user mode laut atau udara."
)
E3_TOPIC = "checklist dokumen ekspor"
DECOY_TASK = "jadwal latihan lari 2 minggu (5-18 Des 2026)"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r9-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


def _make_e3(tmp: Path, sid: str = "sesi-e3") -> core_mod.Core:
    """Reconstruction E3: task active, EXECUTE, then IDLE waiting user."""
    core = _core_at(tmp, sid)
    core.set_task(E3_TASK)
    _walk(core, "COLLECT", "PLAN", "EXECUTE")
    ok, err = core.set_phase("IDLE", reason="menunggu konfirmasi user")
    assert ok, err
    return core


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


class E3ReproductionTest(unittest.TestCase):
    """Reproduction E3/E3b: IDLE + task active FOUND by find."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_e3(self.tmp)

    def test_e3_session_is_waiting_not_done(self):
        core = _core_at(self.tmp, "sesi-e3")
        self.assertEqual(core.phase, "IDLE")
        self.assertTrue(core.waiting_for_user)
        self.assertEqual(core.task, E3_TASK)

    def test_find_returns_waiting_idle_session(self):
        cand = resume_mod.find_resume(self.base, topic=E3_TOPIC)
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-e3")
        self.assertEqual(cand["phase"], "IDLE")
        self.assertTrue(cand["waiting_for_user"])
        self.assertEqual(cand["task"], E3_TASK)

    def test_find_first_e3b_variant_hits(self):
        # E3b try 3 variant topic — variant FIRST ("checklist
        # document export", words task own, sequential) is
        # that must find E3. Two variant other previously fail because
        # matching substring (REPORT); since both
        # ALSO find E3 (see test_reordered_topic_variants_
        # now_hit below) — matcher now based token.
        cand = resume_mod.find_resume(self.base, topic="checklist dokumen ekspor")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-e3")

    def test_reordered_topic_variants_now_hit(self):
        # MENGGANTIKAN pin below this: variant order-word
        # reversed ("export document", "document export checklist") previously
        # None because matcher substring — and '-
        # prove precisely that that fail live (agent sort
        # repeat word). Matcher now based token, become both
        # find session-e3 (3/3 token content match). Pin old revoked
        # deliberately, not forgotten.
        for variant in ("ekspor dokumen", "dokumen ekspor checklist"):
            cand = resume_mod.find_resume(self.base, topic=variant)
            self.assertIsNotNone(cand, variant)
            assert cand is not None
            self.assertEqual(cand["session_id"], "sesi-e3", variant)

    def test_list_candidates_includes_waiting_idle(self):
        ids = [c["session_id"] for c in resume_mod.list_candidates(self.base)]
        self.assertIn("sesi-e3", ids)

    def test_tool_find_marks_waiting(self):
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "find", "topic": E3_TOPIC}, session_id="sesi-e3b"
            )
        )
        self.assertTrue(out["found"])
        # result find use source_session_id.
        self.assertEqual(out["source_session_id"], "sesi-e3")
        self.assertTrue(out["waiting_for_user"])
        self.assertIn("action=resume", out["next_step"])


class ResumeContinuesOldTaskTest(unittest.TestCase):
    """Resume continue phase + task old (not task new)."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_e3(self.tmp)
        # Decoy ACTIVE (pattern E3b): schedule run, phase run.
        decoy = _core_at(self.tmp, "sesi-decoy")
        decoy.set_task(DECOY_TASK)
        _walk(decoy, "COLLECT", "PLAN", "EXECUTE")
        self.decoy_state = self.base / "state" / "sesi-decoy.json"
        self.decoy_md5_before = _md5(self.decoy_state)

    def test_resume_restores_task_verbatim_as_collect(self):
        handlers = tools_mod.make_handlers(self.tmp)
        found = json.loads(
            handlers["core_resume"](
                {"action": "find", "topic": E3_TOPIC}, session_id="sesi-e3b"
            )
        )
        self.assertTrue(found["found"])
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "source_session_id": found["source_session_id"]},
                session_id="sesi-e3b",
            )
        )
        self.assertTrue(out["ok"], out)
        # Re-attach to COLLECT (work phase source frozen in IDLE —
        # there is no work phase that can restored verbatim); task
        # source copied verbatim, not task new.
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["task"], E3_TASK)
        self.assertEqual(out["resumed_from"], "sesi-e3")
        status = json.loads(handlers["core_status"]({}, session_id="sesi-e3b"))
        self.assertEqual(status["phase"], "COLLECT")
        self.assertEqual(status["task"], E3_TASK)
        self.assertFalse(status["waiting_for_user"])

    def test_resume_by_topic_without_source_id(self):
        handlers = tools_mod.make_handlers(self.tmp)
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "topic": E3_TOPIC}, session_id="sesi-e3b"
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["task"], E3_TASK)

    def test_decoy_untouched_and_still_candidate(self):
        handlers = tools_mod.make_handlers(self.tmp)
        handlers["core_resume"](
            {"action": "resume", "topic": E3_TOPIC}, session_id="sesi-e3b"
        )
        # Isolation (criteria E3b 5+6): decoy not touched.
        self.assertEqual(_md5(self.decoy_state), self.decoy_md5_before)
        decoy = _core_at(self.tmp, "sesi-decoy")
        self.assertEqual(decoy.phase, "EXECUTE")
        self.assertEqual(decoy.task, DECOY_TASK)
        cand = resume_mod.find_resume(self.base, topic="jadwal latihan lari")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "sesi-decoy")

    def test_resume_refused_when_current_session_busy(self):
        # Pin old: resume not overwrite work run in session this.
        handlers = tools_mod.make_handlers(self.tmp)
        busy = _core_at(self.tmp, "sesi-sibuk")
        busy.set_task("tugas lain yang sedang jalan")
        _walk(busy, "COLLECT")
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "topic": E3_TOPIC}, session_id="sesi-sibuk"
            )
        )
        self.assertFalse(out["ok"])
        self.assertIn("overwrite running work", out["error"])


class FinishedSessionNotResumableTest(unittest.TestCase):
    """Control negative: session that really finished NOT resumable
    as task active — fix not raise that has already close."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"

    def _make_finished(self, sid: str, task: str) -> None:
        core = _core_at(self.tmp, sid)
        core.set_task(task)
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
        self.assertTrue(core.on_turn_finalized())  # REPORT -> IDLE automatic
        self.assertEqual(core.phase, "IDLE")

    def test_completed_session_not_found(self):
        self._make_finished("sesi-selesai", "laporan ekspor kopi ke Jepang")
        self.assertFalse(_core_at(self.tmp, "sesi-selesai").waiting_for_user)
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="laporan ekspor kopi")
        )
        ids = [c["session_id"] for c in resume_mod.list_candidates(self.base)]
        self.assertNotIn("sesi-selesai", ids)

    def test_explicit_report_to_idle_not_found(self):
        # Agent close via core_phase REPORT -> IDLE (not hook).
        core = _core_at(self.tmp, "sesi-lapor")
        core.set_task("ringkasan supplier kopi robusta")
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
        ok, err = core.set_phase("IDLE")
        assert ok, err
        self.assertFalse(core.waiting_for_user)
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="supplier kopi robusta")
        )

    def test_completed_session_task_text_kept_but_not_resumable(self):
        # Decision design: REPORT -> IDLE not delete text task
        # (history core_status stay readable); that hold resume
        # is waiting_for_user=False, not text that is missing.
        self._make_finished("sesi-selesai", "laporan ekspor kopi ke Jepang")
        self.assertEqual(
            _core_at(self.tmp, "sesi-selesai").task,
            "laporan ekspor kopi ke Jepang",
        )

    def test_idle_without_task_not_found(self):
        core = _core_at(self.tmp, "sesi-kosong")
        _walk(core, "COLLECT", "PLAN", "EXECUTE")
        core.set_phase("IDLE")
        self.assertFalse(core.waiting_for_user)
        self.assertIsNone(resume_mod.find_resume(self.base, topic="apa pun"))

    def test_pre_fix_state_file_without_flag_not_found(self):
        # State 0.2.2 (without field waiting_for_user): fail-safe False —
        # session IDLE + task pre-fix considered finished, not
        # raised as waiting.
        raw = {
            "version": 1,
            "session_id": "sesi-lama",
            "phase": "IDLE",
            "task": "checklist dokumen ekspor lama",
            "lessons": "",
            "updated_at": time.time(),
            "transitions": 5,
        }
        path = self.base / "state" / "sesi-lama.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertFalse(_core_at(self.tmp, "sesi-lama").waiting_for_user)
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="checklist dokumen ekspor")
        )

    def test_resume_rejects_idle_not_waiting_source(self):
        handlers = tools_mod.make_handlers(self.tmp)
        self._make_finished("sesi-selesai", "laporan ekspor kopi ke Jepang")
        out = json.loads(
            handlers["core_resume"](
                {"action": "resume", "source_session_id": "sesi-selesai"},
                session_id="sesi-baru",
            )
        )
        self.assertFalse(out["ok"])
        self.assertIn("not found", out["error"])


class WaitingFlagLifecycleTest(unittest.TestCase):
    """Cycle live waiting marker."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"

    def test_idle_from_working_phase_with_task_sets_waiting(self):
        core = _core_at(self.tmp, "s1")
        core.set_task("tugas menunggu jawaban")
        _walk(core, "COLLECT", "PLAN", "EXECUTE")
        self.assertFalse(core.waiting_for_user)
        ok, err = core.set_phase("IDLE")
        assert ok, err
        self.assertTrue(core.waiting_for_user)
        # Persistence: instance new read marker the same.
        self.assertTrue(_core_at(self.tmp, "s1").waiting_for_user)

    def test_user_message_in_same_session_clears_waiting(self):
        core = _make_e3(self.tmp, "s1")
        self.assertTrue(core.waiting_for_user)
        self.assertTrue(core.on_user_message("LAUT"))
        self.assertEqual(core.phase, "COLLECT")
        self.assertFalse(core.waiting_for_user)

    def test_new_task_clears_waiting(self):
        core = _make_e3(self.tmp, "s1")
        self.assertTrue(core.waiting_for_user)
        core.set_task("tugas baru yang berbeda")
        self.assertFalse(core.waiting_for_user)

    def test_clear_task_clears_waiting(self):
        core = _make_e3(self.tmp, "s1")
        core.set_task("")
        self.assertFalse(core.waiting_for_user)
        self.assertEqual(core.task, "")

    def test_idle_idle_noop_preserves_waiting(self):
        core = _make_e3(self.tmp, "s1")
        ok, err = core.set_phase("IDLE")
        assert ok, err  # no-op legitimate
        self.assertTrue(core.waiting_for_user)

    def test_report_to_idle_clears_waiting(self):
        core = _core_at(self.tmp, "s1")
        core.set_task("tugas yang dilaporkan")
        _walk(core, "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT")
        self.assertTrue(core.on_turn_finalized())
        self.assertEqual(core.phase, "IDLE")
        self.assertFalse(core.waiting_for_user)

    def test_status_exposes_waiting_flag(self):
        _make_e3(self.tmp, "s1")
        status = _core_at(self.tmp, "s1").status()
        self.assertTrue(status["waiting_for_user"])
        self.assertEqual(status["phase"], "IDLE")


class WaitingStaleTest(unittest.TestCase):
    """Stale: session waiting >24 hours not candidate, but observed stale."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        _make_e3(self.tmp)

    def test_waiting_session_goes_stale_after_24h(self):
        now = time.time() + 25 * 3600
        self.assertEqual(resume_mod.list_candidates(self.base, now=now), [])
        self.assertIsNone(resume_mod.find_resume(self.base, topic=E3_TOPIC, now=now))
        stale = resume_mod.list_stale(self.base, now=now)
        self.assertEqual([c["session_id"] for c in stale], ["sesi-e3"])
        self.assertTrue(stale[0]["waiting_for_user"])

    def test_waiting_session_fresh_within_24h(self):
        now = time.time() + 23 * 3600
        cand = resume_mod.find_resume(self.base, topic=E3_TOPIC, now=now)
        self.assertIsNotNone(cand)


class AnchorWaitingClauseTest(unittest.TestCase):
    """Clause supporter in anchor: Waiting-IDLE can be resumed,
    IDLE after REPORT not. (Mechanical above; this only text.)

     CHANGE pin this deliberately (precedent): clause
    passive ("IDLE with task that is still waiting for the user answer
    can still continued... via resume") REPLACED clause imperative
    ("If waiting for the user answer in the middle of task, return to IDLE,
    legitimate Waiting-IDLE, not a cancellation; resume finds it.") — test session
     prove agent not conclude command from shape
    passive (know it waiting, but choose PLAN). Long clause same
    exactly (179 character); total anchor stay 3088.
    """

    def test_anchor_names_waiting_idle_resumable(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertLessEqual(len(anchor), 4000)
        self.assertIn(
            "If waiting for the user's answer mid-task, return to IDLE",
            anchor,
        )
        self.assertIn("waiting-IDLE is legitimate, not a cancellation", anchor)
        self.assertIn("IDLE after REPORT means done", anchor)


if __name__ == "__main__":
    unittest.main()

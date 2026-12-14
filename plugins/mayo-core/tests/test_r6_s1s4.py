"""Unit test (–) mayo-core 0.2.2 — stdlib unittest only, without Hermes.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Under test (in outside test_core.py 0.1.x):
- phases.plan_path: road legal shortest, IDLE->REPORT, EXECUTE->COLLECT
  via IDLE, same -> [], not known -> None.
- compose: mapping event -> phase (forward-only, frozen pause,
  re-attach IDLE, fail = no-op), mapping status fallback, limit lesson.
- Core.sync: road multi-step recorded, lesson only appear when
  COLLECT, sync fail = no-op, event not known rejected.
- resume: normalization topic, candidate (phase run + task +
  not yet stale), mode topic (exactly/then contain) vs latest, stale
  24 hours exempted, restore reject overwrite phase active.
- verify (S3): heuristic claim (+ guard negation), gate silent in
  VERIFY/REPORT/IDLE / not-claim / attempt>0, hold in phase other.
- proactive: record + reply welcomed/rejected, without pending ->
  None, stale -> expired, hit rate = welcomed/decided, pending not enter
  denominator.
- hooks: pre_verify + post_tool_call (mapping tool executor, result
  fail = silent, tool other = silent), pre_llm_call attribute reply
  proactive.
- tools: core_sync / core_resume / core_proactive (including rejection:
  resume when phase active, lesson >1000, unknown action).
- cli: validate OK (in-process) + proactive as script (subprocess).
- register: 6 tool + 6 hook + anchor contain sentence //S3.

All tests only on temporary directories — NEVER on DB/state live.
"""

import json
import os
import subprocess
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

from mayo_core import compose as compose_mod  # noqa: E402
from mayo_core import core as core_mod  # noqa: E402
from mayo_core import hooks as hooks_mod  # noqa: E402
from mayo_core import phases as phases_mod  # noqa: E402
from mayo_core import proactive as proactive_mod  # noqa: E402
from mayo_core import resume as resume_mod  # noqa: E402
from mayo_core import store as store_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402
from mayo_core import verify as verify_mod  # noqa: E402


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r6-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    """Core with data dir tmp/data (base the same used hook)."""
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for nxt in targets:
        ok, err = core.set_phase(nxt)
        assert ok, f"{core.phase}->{nxt}: {err}"


class PlanPathTest(unittest.TestCase):
    def test_full_walk_idle_to_report(self):
        self.assertEqual(
            phases_mod.plan_path("IDLE", "REPORT"),
            ["COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT"],
        )

    def test_execute_to_collect_direct(self):
        # EXECUTE -> COLLECT is transition directly in table ALLOWED.
        self.assertEqual(phases_mod.plan_path("EXECUTE", "COLLECT"), ["COLLECT"])

    def test_report_to_collect_via_idle(self):
        # REPORT can only to IDLE, become road this via IDLE.
        self.assertEqual(phases_mod.plan_path("REPORT", "COLLECT"), ["IDLE", "COLLECT"])

    def test_same_phase_empty(self):
        self.assertEqual(phases_mod.plan_path("VERIFY", "VERIFY"), [])

    def test_unknown_none(self):
        self.assertIsNone(phases_mod.plan_path("IDLE", "BOGUS"))
        self.assertIsNone(phases_mod.plan_path("BOGUS", "IDLE"))


class ComposeTest(unittest.TestCase):
    def test_event_targets(self):
        self.assertEqual(compose_mod.phase_for_event("task_start", "IDLE"), "COLLECT")
        self.assertEqual(compose_mod.phase_for_event("task_start", "REPORT"), "COLLECT")
        self.assertEqual(
            compose_mod.phase_for_event("task_checkpoint", "COLLECT"), "EXECUTE"
        )
        self.assertEqual(
            compose_mod.phase_for_event("task_checkpoint", "PLAN"), "EXECUTE"
        )
        self.assertEqual(
            compose_mod.phase_for_event("gates_check", "EXECUTE"), "VERIFY"
        )
        self.assertEqual(
            compose_mod.phase_for_event("task_complete", "VERIFY"), "REPORT"
        )
        self.assertEqual(
            compose_mod.phase_for_event("task_complete", "EXECUTE"), "REPORT"
        )
        self.assertEqual(
            compose_mod.phase_for_event("task_abandon", "EXECUTE"), "REPORT"
        )

    def test_forward_only_no_regression(self):
        # Checkpoint when VERIFY/REPORT: stay, do not back to EXECUTE.
        self.assertIsNone(compose_mod.phase_for_event("task_checkpoint", "VERIFY"))
        self.assertIsNone(compose_mod.phase_for_event("task_checkpoint", "REPORT"))
        self.assertIsNone(compose_mod.phase_for_event("task_checkpoint", "EXECUTE"))
        # Gates check when REPORT: stay.
        self.assertIsNone(compose_mod.phase_for_event("gates_check", "REPORT"))
        # Complete/abandon when REPORT: already in REPORT.
        self.assertIsNone(compose_mod.phase_for_event("task_complete", "REPORT"))
        self.assertIsNone(compose_mod.phase_for_event("task_abandon", "REPORT"))

    def test_pause_resume_freeze(self):
        self.assertIsNone(compose_mod.phase_for_event("task_pause", "EXECUTE"))
        self.assertIsNone(compose_mod.phase_for_event("task_resume", "EXECUTE"))
        # Resume from IDLE = re-attach to COLLECT.
        self.assertEqual(compose_mod.phase_for_event("task_resume", "IDLE"), "COLLECT")

    def test_idle_reattach_rules(self):
        # Checkpoint without trace start -> COLLECT (not EXECUTE).
        self.assertEqual(
            compose_mod.phase_for_event("task_checkpoint", "IDLE"), "COLLECT"
        )
        # Complete/abandon/gates_check from IDLE -> None (there is no that
        # reported/verified in core).
        self.assertIsNone(compose_mod.phase_for_event("task_complete", "IDLE"))
        self.assertIsNone(compose_mod.phase_for_event("task_abandon", "IDLE"))
        self.assertIsNone(compose_mod.phase_for_event("gates_check", "IDLE"))

    def test_unknown_event_none(self):
        self.assertIsNone(compose_mod.phase_for_event("task_bogus", "IDLE"))
        self.assertIsNone(compose_mod.phase_for_event("", "COLLECT"))

    def test_status_fallback(self):
        self.assertEqual(compose_mod.phase_for_status("done", 3, "EXECUTE"), "REPORT")
        self.assertEqual(compose_mod.phase_for_status("abandoned", 1, "PLAN"), "REPORT")
        self.assertIsNone(compose_mod.phase_for_status("done", 3, "IDLE"))
        self.assertIsNone(compose_mod.phase_for_status("done", 3, "REPORT"))
        self.assertEqual(compose_mod.phase_for_status("active", 0, "IDLE"), "COLLECT")
        self.assertEqual(
            compose_mod.phase_for_status("active", 2, "COLLECT"), "EXECUTE"
        )
        self.assertIsNone(compose_mod.phase_for_status("active", 2, "VERIFY"))
        self.assertIsNone(compose_mod.phase_for_status("paused", 2, "EXECUTE"))
        self.assertIsNone(compose_mod.phase_for_status("blocked", 0, "COLLECT"))
        self.assertIsNone(compose_mod.phase_for_status("bogus", 0, "IDLE"))

    def test_lessons_cap(self):
        self.assertEqual(len(compose_mod.truncate_lessons("x" * 1500)), 1000)
        self.assertEqual(compose_mod.truncate_lessons("abc"), "abc")

    def test_tool_event_map_covers_all_events(self):
        # mayo_task_pause No longer in map — event
        # (task_pause/task_resume) chosen from argument `action` in
        # hooks._observe_tool_call. Map + second event that stay
        # close all KNOWN_EVENTS.
        self.assertEqual(
            set(compose_mod.EXECUTOR_TOOL_EVENTS.values())
            | {"task_pause", "task_resume"},
            set(compose_mod.KNOWN_EVENTS),
        )


class CoreSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_sync_full_lifecycle(self):
        core = _core_at(self.tmp, "sync1")
        out = core.sync("task_start", lessons="jangan ulang K2")
        self.assertTrue(out["ok"])
        self.assertTrue(out["changed"])
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["steps"], ["COLLECT"])
        self.assertIn("jangan ulang K2", core.render_context() or "")
        out = core.sync("task_checkpoint")
        self.assertEqual(out["phase"], "EXECUTE")
        self.assertEqual(out["steps"], ["PLAN", "EXECUTE"])
        # Lesson not appear again after COLLECT.
        self.assertNotIn("jangan ulang K2", core.render_context() or "")
        out = core.sync("gates_check")
        self.assertEqual(out["phase"], "VERIFY")
        out = core.sync("task_complete")
        self.assertEqual(out["phase"], "REPORT")
        self.assertEqual(out["steps"], ["REPORT"])

    def test_sync_failed_event_noop(self):
        core = _core_at(self.tmp, "sync2")
        core.sync("task_start")
        before = core.phase
        out = core.sync("task_checkpoint", ok=False)
        self.assertTrue(out["ok"])
        self.assertFalse(out["changed"])
        self.assertEqual(core.phase, before)

    def test_sync_unknown_event_rejected(self):
        core = _core_at(self.tmp, "sync3")
        out = core.sync("task_bogus")
        self.assertFalse(out["ok"])
        self.assertIn("unknown", out["error"])
        self.assertEqual(core.phase, "IDLE")

    def test_sync_pause_freezes(self):
        core = _core_at(self.tmp, "sync4")
        core.sync("task_start")
        core.sync("task_checkpoint")
        out = core.sync("task_pause")
        self.assertTrue(out["ok"])
        self.assertFalse(out["changed"])
        self.assertEqual(core.phase, "EXECUTE")
        out = core.sync("task_resume")
        self.assertFalse(out["changed"])
        self.assertEqual(core.phase, "EXECUTE")

    def test_sync_status_fallback(self):
        core = _core_at(self.tmp, "sync5")
        out = core.sync(task_status="active", checkpoints=0)
        self.assertEqual(out["phase"], "COLLECT")
        out = core.sync(task_status="done", checkpoints=2)
        self.assertEqual(out["phase"], "REPORT")

    def test_sync_needs_event_or_status(self):
        core = _core_at(self.tmp, "sync6")
        out = core.sync()
        self.assertFalse(out["ok"])

    def test_apply_path_steps_logged(self):
        core = _core_at(self.tmp, "sync7")
        steps = core.apply_path("VERIFY", "sync:test", "uji")
        self.assertEqual(steps, ["COLLECT", "PLAN", "EXECUTE", "VERIFY"])
        history = store_mod.read_history(self.tmp / "data", "sync7", limit=10)
        self.assertEqual(len(history), 4)
        self.assertEqual([h["to"] for h in history], steps)

    def test_lessons_persist_across_instances(self):
        core = _core_at(self.tmp, "sync8")
        core.sync("task_start", lessons="pelajaran A")
        fresh = _core_at(self.tmp, "sync8")
        self.assertEqual(fresh.lessons, "pelajaran A")
        self.assertTrue(fresh.status()["has_lessons"])


class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"

    def _make_source(self, sid: str, task: str, *phases: str) -> None:
        core = _core_at(self.tmp, sid)
        core.set_task(task)
        _walk(core, *phases)

    def test_normalize_topic(self):
        self.assertEqual(resume_mod.normalize_topic("  Riset  X! "), "riset x")
        self.assertEqual(
            resume_mod.normalize_topic("Riset X"), resume_mod.normalize_topic("riset-x")
        )

    def test_find_by_topic_exact(self):
        self._make_source("old1", "Riset topik X", "COLLECT", "PLAN", "EXECUTE")
        cand = resume_mod.find_resume(self.base, topic="riset topik x")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "old1")
        self.assertEqual(cand["phase"], "EXECUTE")

    def test_find_by_topic_contains(self):
        self._make_source("old2", "Riset topik X mendalam", "COLLECT", "PLAN")
        cand = resume_mod.find_resume(self.base, topic="topik X")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "old2")

    def test_find_latest_explicit_only(self):
        self._make_source("old3", "Topik A", "COLLECT")
        self._make_source("old4", "Topik B", "COLLECT", "PLAN")
        # Without topic, mode topic -> None (do not guess).
        self.assertIsNone(resume_mod.find_resume(self.base, topic=""))
        self.assertIsNone(resume_mod.find_resume(self.base, topic="topik Z"))
        cand = resume_mod.find_resume(self.base, mode="latest")
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand["session_id"], "old4")

    def test_stale_excluded(self):
        self._make_source("old5", "Topik basi", "COLLECT", "PLAN")
        path = self.base / "state" / "old5.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["updated_at"] = time.time() - 25 * 3600  # 25 hour > limit 24 hours
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertIsNone(resume_mod.find_resume(self.base, topic="topik basi"))
        self.assertEqual(resume_mod.list_candidates(self.base), [])

    def test_empty_task_not_candidate_but_idle_filled_task_is(self):
        # (gap) — contract CHANGE: session IDLE that
        # the task recorded while IDLE now Waiting-IDLE, become
        # resume candidate. That stay NOT candidate: task empty
        # (old6 — topic cannot matched).
        self._make_source("old6", "", "COLLECT")  # task empty
        idle = _core_at(self.tmp, "old7")
        idle.set_task("Topik idle")  # phase stay IDLE, task filled
        cands = resume_mod.list_candidates(self.base)
        self.assertEqual([c["session_id"] for c in cands], ["old7"])
        self.assertIs(cands[0]["waiting_for_user"], True)

    def test_restore_snapshot_ok(self):
        self._make_source("old8", "Lanjut riset Y", "COLLECT", "PLAN", "EXECUTE")
        core = _core_at(self.tmp, "new8")
        ok, err = core.restore_snapshot("EXECUTE", "Lanjut riset Y", "", "old8")
        self.assertTrue(ok, err)
        self.assertEqual(core.phase, "EXECUTE")
        self.assertEqual(core.task, "Lanjut riset Y")

    def test_restore_refuses_non_idle(self):
        self._make_source("old9", "Topik Q", "COLLECT", "PLAN")
        core = _core_at(self.tmp, "new9")
        core.set_phase("COLLECT")
        ok, err = core.restore_snapshot("PLAN", "Topik Q", "", "old9")
        self.assertFalse(ok)
        self.assertIn("overwrite", err or "")
        self.assertEqual(core.phase, "COLLECT")

    def test_restore_refuses_idle_source(self):
        core = _core_at(self.tmp, "new10")
        ok, err = core.restore_snapshot("IDLE", "Topik", "", "old10")
        self.assertFalse(ok)
        self.assertIsNotNone(err)


class VerifyTest(unittest.TestCase):
    def test_claims_completion(self):
        self.assertTrue(verify_mod.claims_completion("Tugas selesai, semua beres."))
        self.assertTrue(verify_mod.claims_completion("The task is completed."))
        self.assertTrue(verify_mod.claims_completion("Sudah selesai dikerjakan."))
        self.assertTrue(verify_mod.claims_completion("Berhasil diselesaikan ya."))
        self.assertFalse(verify_mod.claims_completion("Halo, apa kabar?"))
        self.assertFalse(
            verify_mod.claims_completion("Sedang dikerjakan, belum selesai.")
        )
        self.assertFalse(verify_mod.claims_completion("belum selesai, masih jalan"))
        self.assertFalse(verify_mod.claims_completion(""))

    def test_gate_holds_in_early_phases(self):
        for phase in ("COLLECT", "PLAN", "EXECUTE"):
            dec = verify_mod.gate_decision(phase, "Tugas selesai.", attempt=0)
            self.assertIsNotNone(dec, phase)
            assert dec is not None
            self.assertEqual(dec["action"], "continue")
            self.assertIn("VERIFY", dec["message"])
            self.assertIn(phase, dec["message"])

    def test_gate_silent_where_allowed(self):
        for phase in ("VERIFY", "REPORT", "IDLE"):
            self.assertIsNone(
                verify_mod.gate_decision(phase, "Tugas selesai.", attempt=0),
                phase,
            )

    def test_gate_silent_without_claim_or_retry(self):
        self.assertIsNone(verify_mod.gate_decision("EXECUTE", "Masih jalan.", 0))
        self.assertIsNone(verify_mod.gate_decision("EXECUTE", "", 0))
        self.assertIsNone(verify_mod.gate_decision("EXECUTE", "Tugas selesai.", 1))
        self.assertIsNone(verify_mod.gate_decision("EXECUTE", "Tugas selesai.", 2))


class ProactiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        self.now = time.time()

    def test_record_and_welcomed(self):
        row = proactive_mod.record_sent(
            self.base, "s1", topic="coba", summary_text="hai", now=self.now
        )
        self.assertEqual(row["status"], "pending")
        out = proactive_mod.note_user_reply(
            self.base, "s1", "wah menarik, lanjut", now=self.now + 60
        )
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "welcomed")
        summ = proactive_mod.summary(self.base, days=30, now=self.now + 60)
        self.assertEqual(summ["sent"], 1)
        self.assertEqual(summ["welcomed"], 1)
        self.assertEqual(summ["hit_rate"], 1.0)

    def test_dismissal_phrases(self):
        self.assertTrue(proactive_mod.is_dismissal("jangan ganggu lagi ya"))
        self.assertTrue(proactive_mod.is_dismissal("STOP"))
        self.assertTrue(proactive_mod.is_dismissal("berhenti kirim ini"))
        self.assertFalse(proactive_mod.is_dismissal("menarik, lanjut"))
        self.assertFalse(proactive_mod.is_dismissal("ok"))
        proactive_mod.record_sent(self.base, "s2", now=self.now)
        out = proactive_mod.note_user_reply(
            self.base, "s2", "jangan ganggu", now=self.now + 10
        )
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "dismissed")

    def test_no_pending_returns_none(self):
        self.assertIsNone(
            proactive_mod.note_user_reply(self.base, "s3", "halo", now=self.now)
        )

    def test_other_session_not_attributed(self):
        proactive_mod.record_sent(self.base, "s4", now=self.now)
        self.assertIsNone(
            proactive_mod.note_user_reply(self.base, "s5", "halo", now=self.now + 5)
        )
        summ = proactive_mod.summary(self.base, days=30, now=self.now + 5)
        self.assertEqual(summ["pending"], 1)
        self.assertIsNone(summ["hit_rate"])  # none yet that was decided

    def test_expired_counts_as_not_welcomed(self):
        proactive_mod.record_sent(self.base, "s6", now=self.now)
        # Reply after 25 hour: already via window -> not close.
        self.assertIsNone(
            proactive_mod.note_user_reply(
                self.base, "s6", "halo", now=self.now + 25 * 3600
            )
        )
        summ = proactive_mod.summary(self.base, days=30, now=self.now + 25 * 3600)
        self.assertEqual(summ["expired"], 1)
        self.assertEqual(summ["decided"], 1)
        self.assertEqual(summ["hit_rate"], 0.0)

    def test_hit_rate_math(self):
        t = self.now
        proactive_mod.record_sent(self.base, "a", now=t)
        proactive_mod.record_sent(self.base, "b", now=t)
        proactive_mod.record_sent(self.base, "c", now=t)
        proactive_mod.note_user_reply(self.base, "a", "lanjut", now=t + 10)
        proactive_mod.note_user_reply(self.base, "b", "stop", now=t + 10)
        # c left via window -> expired
        summ = proactive_mod.summary(self.base, days=30, now=t + 25 * 3600)
        self.assertEqual(
            (summ["welcomed"], summ["dismissed"], summ["expired"]), (1, 1, 1)
        )
        self.assertAlmostEqual(summ["hit_rate"], 1 / 3)

    def test_summary_window(self):
        proactive_mod.record_sent(self.base, "old", now=self.now - 40 * 86400)
        summ = proactive_mod.summary(self.base, days=30, now=self.now)
        self.assertEqual(summ["sent"], 0)


class HooksR6Test(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_pre_verify_holds_and_releases(self):
        core = _core_at(self.tmp, "v1")
        core.set_phase("COLLECT")
        dec = hooks_mod.on_pre_verify(
            self.tmp, session_id="v1", final_response="Tugas selesai.", attempt=0
        )
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertEqual(dec["action"], "continue")
        _walk(core, "PLAN", "EXECUTE", "VERIFY")
        dec = hooks_mod.on_pre_verify(
            self.tmp, session_id="v1", final_response="Tugas selesai.", attempt=0
        )
        self.assertIsNone(dec)
        # One-shot: attempt>0 silent although phase initial.
        core2 = _core_at(self.tmp, "v2")
        core2.set_phase("COLLECT")
        self.assertIsNone(
            hooks_mod.on_pre_verify(
                self.tmp, session_id="v2", final_response="Tugas selesai.", attempt=1
            )
        )

    def test_post_tool_call_syncs_executor_events(self):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_start",
            result='{"ok": true}',
            session_id="h1",
        )
        self.assertEqual(_core_at(self.tmp, "h1").phase, "COLLECT")
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_checkpoint",
            result='{"ok": true, "phase": "x"}',
            session_id="h1",
        )
        self.assertEqual(_core_at(self.tmp, "h1").phase, "EXECUTE")
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_gates_check",
            result='{"ok": true}',
            session_id="h1",
        )
        self.assertEqual(_core_at(self.tmp, "h1").phase, "VERIFY")
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_complete",
            result='{"ok": true}',
            session_id="h1",
        )
        self.assertEqual(_core_at(self.tmp, "h1").phase, "REPORT")

    def test_post_tool_call_pause_resume_by_action(self):
        # mayo_task_resume combined to mayo_task_pause —
        # event chosen from argument `action` (dict and also string JSON).
        # Resume from IDLE -> COLLECT (re-attach); pause -> stay.
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_pause",
            args={"action": "resume"},
            result='{"ok": true}',
            session_id="h3",
        )
        self.assertEqual(_core_at(self.tmp, "h3").phase, "COLLECT")
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_pause",
            args='{"action": "pause"}',
            result='{"ok": true}',
            session_id="h3",
        )
        self.assertEqual(_core_at(self.tmp, "h3").phase, "COLLECT")
        # Without action -> task_pause (fail-soft to behavior old).
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_pause",
            args={},
            result='{"ok": true}',
            session_id="h3",
        )
        self.assertEqual(_core_at(self.tmp, "h3").phase, "COLLECT")
        # Name tool mayo_task_resume No longer recognized (silent).
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_resume",
            args={},
            result='{"ok": true}',
            session_id="h4",
        )
        self.assertEqual(_core_at(self.tmp, "h4").phase, "IDLE")

    def test_post_tool_call_failed_and_unknown_silent(self):
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_start",
            result='{"ok": true}',
            session_id="h2",
        )
        # Result fail -> silent.
        hooks_mod.on_post_tool_call(
            self.tmp,
            tool_name="mayo_task_checkpoint",
            result='{"ok": false, "error": "paused"}',
            session_id="h2",
        )
        self.assertEqual(_core_at(self.tmp, "h2").phase, "COLLECT")
        # Tool other -> silent, not raise.
        hooks_mod.on_post_tool_call(
            self.tmp, tool_name="memory", result="{}", session_id="h2"
        )
        self.assertEqual(_core_at(self.tmp, "h2").phase, "COLLECT")

    def test_pre_llm_attributes_proactive_reply(self):
        base = self.tmp / "data"
        proactive_mod.record_sent(base, "h3", topic="sapa")
        out = hooks_mod.on_pre_llm_call(
            self.tmp, session_id="h3", user_message="wah menarik"
        )
        self.assertIsNotNone(out)  # IDLE->COLLECT + context
        summ = proactive_mod.summary(base, days=30)
        self.assertEqual(summ["welcomed"], 1)

    def test_result_ok_parsing(self):
        self.assertTrue(hooks_mod._result_ok('{"ok": true}'))
        self.assertTrue(hooks_mod._result_ok("teks bebas"))
        self.assertTrue(hooks_mod._result_ok({"ok": True}))
        self.assertFalse(hooks_mod._result_ok('{"ok": false}'))
        self.assertFalse(hooks_mod._result_ok('{"error": "x"}'))
        self.assertFalse(hooks_mod._result_ok({"action": "block"}))


class ToolsR6Test(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _call(self, name, params, **kwargs):
        return json.loads(self.handlers[name](params, **kwargs))

    def test_core_sync_tool(self):
        out = self._call("core_sync", {"event": "task_start"}, session_id="ts1")
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "COLLECT")
        out = self._call("core_sync", {"event": "task_checkpoint"}, session_id="ts1")
        self.assertEqual(out["phase"], "EXECUTE")
        out = self._call("core_sync", {"event": "task_bogus"}, session_id="ts1")
        self.assertFalse(out["ok"])
        out = self._call(
            "core_sync", {"event": "task_checkpoint", "ok": False}, session_id="ts1"
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "EXECUTE")  # fail = unchanged
        out = self._call(
            "core_sync",
            {"event": "task_start", "lessons": "x" * 1001},
            session_id="ts1",
        )
        self.assertFalse(out["ok"])

    def test_core_resume_tool(self):
        src = _core_at(self.tmp, "rs-src")
        src.set_task("Riset topik R")
        _walk(src, "COLLECT", "PLAN")
        out = self._call(
            "core_resume",
            {"action": "find", "topic": "riset topik r"},
            session_id="rs-new",
        )
        self.assertTrue(out["found"])
        # result find use source_session_id.
        self.assertEqual(out["source_session_id"], "rs-src")
        self.assertEqual(out["phase"], "PLAN")
        out = self._call(
            "core_resume",
            {"action": "find", "topic": "topik lain"},
            session_id="rs-new",
        )
        self.assertFalse(out["found"])
        out = self._call(
            "core_resume",
            {"action": "resume", "topic": "riset topik r"},
            session_id="rs-new",
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "PLAN")
        self.assertEqual(out["resumed_from"], "rs-src")
        # Resume second rejected: session this already exists phase active.
        out = self._call(
            "core_resume",
            {"action": "resume", "topic": "riset topik r"},
            session_id="rs-new",
        )
        self.assertFalse(out["ok"])
        out = self._call("core_resume", {"action": "bogus"}, session_id="rs-new")
        self.assertFalse(out["ok"])

    def test_core_resume_memory_only_rejected(self):
        out = self._call("core_resume", {"action": "find", "topic": "x"})
        self.assertFalse(out["ok"])

    def test_core_proactive_tool(self):
        out = self._call(
            "core_proactive",
            {"action": "sent", "topic": "sapa", "summary": "hai"},
            session_id="tp1",
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "pending")
        out = self._call("core_proactive", {"action": "status"}, session_id="tp1")
        self.assertTrue(out["ok"])
        self.assertEqual(out["sent"], 1)
        self.assertIsNone(out["hit_rate"])  # pending not yet decided
        out = self._call("core_proactive", {"action": "list"}, session_id="tp1")
        self.assertEqual(len(out["pending"]), 1)
        out = self._call("core_proactive", {"action": "bogus"}, session_id="tp1")
        self.assertFalse(out["ok"])

    def test_core_status_includes_proactive(self):
        self._call("core_proactive", {"action": "sent", "topic": "s"}, session_id="tp2")
        out = self._call("core_status", {}, session_id="tp2")
        self.assertIn("proactive", out)
        self.assertEqual(out["proactive"]["sent"], 1)


class RegisterR6Test(unittest.TestCase):
    """register() 0.2.2: 6 tool + 6 hook + anchor //S3."""

    class _Manifest:
        def __init__(self, path):
            self.path = str(path)

    class _Ctx:
        def __init__(self, plugin_dir):
            self.manifest = RegisterR6Test._Manifest(plugin_dir)
            self.tools = {}
            self.hooks = {}
            self.sections = {}
            self.commands = {}

        def register_tool(self, name, toolset, schema, handler):
            self.tools[name] = (toolset, schema, handler)

        def register_hook(self, name, fn):
            self.hooks[name] = fn

        def register_system_prompt_section(self, section_id, text, **_kw):
            self.sections[section_id] = text

        def register_command(self, name, handler, description=""):
            self.commands[name] = (handler, description)

    def setUp(self):
        self.tmp = _mk_tmp(self)
        import mayo_core as plugin_mod

        self.plugin_mod = plugin_mod
        self.ctx = self._Ctx(self.tmp)
        plugin_mod.register(self.ctx)

    def test_registered_surface_020(self):
        self.assertEqual(
            set(self.ctx.tools),
            {
                "core_phase",
                "core_task",
                "core_status",
                "core_sync",
                "core_resume",
                "core_proactive",
            },
        )
        self.assertEqual(
            set(self.ctx.hooks),
            {
                "pre_llm_call",
                "on_session_start",
                "post_llm_call",
                "on_session_end",
                "post_tool_call",
                "pre_verify",
                "transform_llm_output",  # S3 prose (hold deferred)
                "transform_tool_result",  # delivery take_* in result tool
                "pre_tool_call",  # W-A/14: gate pre-write (block duplicate)
            },
        )
        anchor = self.ctx.sections["mayo-core-phase"]
        self.assertEqual(anchor, phases_mod.CORE_ANCHOR)
        self.assertIn("core_sync", anchor)
        self.assertIn("core_resume", anchor)
        self.assertIn("VERIFY/REPORT", anchor)

    def test_pre_verify_hook_registered_end_to_end(self):
        _toolset, _schema, handler = self.ctx.tools["core_phase"]
        json.loads(handler({"action": "set", "phase": "COLLECT"}, session_id="rr1"))
        dec = self.ctx.hooks["pre_verify"](
            session_id="rr1", final_response="Tugas selesai.", attempt=0
        )
        self.assertIsNotNone(dec)
        self.assertEqual(dec["action"], "continue")


class CliR6Test(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_validate_ok_in_process(self):
        sys.path.insert(0, str(_PLUGIN_SRC))
        import cli as cli_mod

        self.assertEqual(cli_mod.main(["validate"]), 0)

    def test_cli_proactive_as_script(self):
        base = self.tmp / "data"
        proactive_mod.record_sent(base, "c9", topic="sapa")
        out = subprocess.run(
            [
                sys.executable,
                str(_PLUGIN_SRC / "cli.py"),
                "proactive",
                "--data-dir",
                str(base),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(out.stdout)
        self.assertEqual(data["sent"], 1)
        self.assertIsNone(data["hit_rate"])


if __name__ == "__main__":
    unittest.main()

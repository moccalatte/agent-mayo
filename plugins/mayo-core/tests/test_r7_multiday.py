"""Unit test (multi-day + (a) stale) mayo-core 0.2.0.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v
    (or: python3 -m unittest tests.test_r7_multiday -v)

Under test — all of it simulation hour fake (parameter ``now`` explicit)
in temporary directory; NEVER on DB/state live, NEVER
send message, NEVER change mtime file live:

- resume.list_stale (new): candidate stale observed separate from
  candidate eligible; limit 24 hours inclusive (age == 24 hours still eligible,
  24 hours + 1 second stale); ``find`` return None for topic stale
  temporary ``list`` still showing it in ``stale``.
- tools core_resume action=list (new): read-only, without topic/
  mode; unknown action stay rejected.
- tools core_proactive sent + session_id explicit: recording use
  session GOAL (session place the user will reply), not session turn sender
  (cron/heartbeat); reply in session goal closing it, reply in session
  sender not.
- proactive: one reply only close pending LATEST in session that
  (that more old stay pending then expired); reply exact in limit
  24 hours still close, 24 hours + 1 second not.
- proactive: scenario complete (runbook): message 1 replied
  (welcomed), message 2 silenced >24 hours (expired, hit_rate 0.5),
  message 3 replied "do not disturb" (dismissed, hit_rate final 1/3).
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
from mayo_core import proactive as proactive_mod  # noqa: E402
from mayo_core import resume as resume_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r7-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _walk(core: core_mod.Core, *targets: str) -> None:
    for target in targets:
        ok, err = core.set_phase(target)
        assert ok, (target, err)


def _set_updated_at(base: Path, session_id: str, ts: float) -> None:
    """Set updated_at JSON state (SIMULATION tmp only, not file live)."""
    path = base / "state" / f"{session_id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["updated_at"] = ts
    path.write_text(json.dumps(raw), encoding="utf-8")


class ResumeStaleListTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"

    def _make_source(self, sid: str, task: str, *phases: str) -> None:
        core = _core_at(self.tmp, sid)
        core.set_task(task)
        _walk(core, *phases)

    def test_list_separates_eligible_and_stale(self):
        self._make_source("fresh", "Topik segar", "COLLECT", "PLAN")
        self._make_source("old", "Topik basi", "COLLECT", "PLAN", "EXECUTE")
        # Hour "now" frozen AFTER state written: age = now -
        # updated_at must >= 0 (if now from setUp, state that
        # written afterwards aged negative and not ever eligible).
        now = time.time()
        _set_updated_at(self.base, "old", now - 25 * 3600)
        idle = _core_at(self.tmp, "idle")
        # shape IDLE + task filled while IDLE now
        # Waiting-IDLE (candidate in shape) — here it stay
        # not appear because updated_at-its AFTER `now` that
        # frozen (age negative -> not eligible), not because
        # its shape. Do not read line this as "IDLE not candidate".
        idle.set_task("Topik idle")
        cands = resume_mod.list_candidates(self.base, now=now)
        stale = resume_mod.list_stale(self.base, now=now)
        self.assertEqual([c["session_id"] for c in cands], ["fresh"])
        self.assertEqual([s["session_id"] for s in stale], ["old"])
        self.assertEqual(stale[0]["phase"], "EXECUTE")
        self.assertAlmostEqual(stale[0]["age_s"], 25 * 3600, delta=5)

    def test_boundary_24h_inclusive(self):
        self._make_source("edge", "Topik batas", "COLLECT")
        now = time.time()
        # Age exact 24 hours: still eligible (condition <= limit).
        _set_updated_at(self.base, "edge", now - 24 * 3600)
        self.assertEqual(len(resume_mod.list_candidates(self.base, now=now)), 1)
        self.assertEqual(resume_mod.list_stale(self.base, now=now), [])
        # Age 24 hours + 1 second: stale.
        _set_updated_at(self.base, "edge", now - 24 * 3600 - 1)
        self.assertEqual(resume_mod.list_candidates(self.base, now=now), [])
        self.assertEqual(len(resume_mod.list_stale(self.base, now=now)), 1)

    def test_find_none_for_stale_but_list_shows_it(self):
        # Core (a): find silent (None) for topic stale, but list
        # prove its candidate EVER THERE IS (observed in stale).
        self._make_source("v4a", "Riset jadwal lari", "COLLECT", "PLAN")
        now = time.time()
        self.assertIsNotNone(
            resume_mod.find_resume(self.base, topic="jadwal lari", now=now)
        )
        _set_updated_at(self.base, "v4a", now - 25 * 3600)
        self.assertIsNone(
            resume_mod.find_resume(self.base, topic="jadwal lari", now=now)
        )
        self.assertIsNone(resume_mod.find_resume(self.base, mode="latest", now=now))
        stale = resume_mod.list_stale(self.base, now=now)
        self.assertEqual([s["session_id"] for s in stale], ["v4a"])


class ResumeListToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)
        self.now = time.time()

    def _call(self, name, params, **kwargs):
        return json.loads(self.handlers[name](params, **kwargs))

    def test_list_action_read_only(self):
        src = _core_at(self.tmp, "ls-src")
        src.set_task("Topik list")
        _walk(src, "COLLECT", "PLAN")
        src2 = _core_at(self.tmp, "ls-old")
        src2.set_task("Topik list basi")
        _walk(src2, "COLLECT")
        _set_updated_at(self.tmp / "data", "ls-old", self.now - 30 * 3600)
        out = self._call("core_resume", {"action": "list"}, session_id="ls-new")
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            [c["source_session_id"] for c in out["candidates"]], ["ls-src"]
        )
        self.assertEqual([s["source_session_id"] for s in out["stale"]], ["ls-old"])
        # List does not change phase caller session (read-only).
        self.assertEqual(_core_at(self.tmp, "ls-new").phase, "IDLE")

    def test_list_empty_when_nothing(self):
        out = self._call("core_resume", {"action": "list"}, session_id="ls-e")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["stale"], [])


class ProactiveTargetSessionTest(unittest.TestCase):
    """sent + session_id explicit: session goal, not session sender."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)
        self.base = self.tmp / "data"
        self.now = time.time()

    def _call(self, name, params, **kwargs):
        return json.loads(self.handlers[name](params, **kwargs))

    def test_sent_records_target_session_not_sender_session(self):
        # Sender = turn cron (session_id kwargs "cron-1"); message
        # sent to session chat the user ("chat-user", via params).
        out = self._call(
            "core_proactive",
            {"action": "sent", "topic": "sapa", "session_id": "chat-user"},
            session_id="cron-1",
        )
        self.assertTrue(out["ok"], out)
        rows = proactive_mod._read_rows(self.base)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_id"], "chat-user")
        # Reply the user in session chat closing it...
        closed = proactive_mod.note_user_reply(
            self.base, "chat-user", "halo, lanjut", now=self.now + 60
        )
        self.assertIsNotNone(closed)
        assert closed is not None
        self.assertEqual(closed["status"], "welcomed")

    def test_reply_in_sender_session_does_not_close(self):
        self._call(
            "core_proactive",
            {"action": "sent", "topic": "sapa", "session_id": "chat-user"},
            session_id="cron-1",
        )
        # Message what also in session cron NOT reply the user in session chat.
        self.assertIsNone(
            proactive_mod.note_user_reply(
                self.base, "cron-1", "halo", now=self.now + 60
            )
        )
        summ = proactive_mod.summary(self.base, days=30, now=self.now + 60)
        self.assertEqual(summ["pending"], 1)
        self.assertIsNone(summ["hit_rate"])

    def test_sent_without_session_id_uses_caller_session(self):
        out = self._call(
            "core_proactive", {"action": "sent", "topic": "sapa"}, session_id="sama"
        )
        self.assertTrue(out["ok"], out)
        rows = proactive_mod._read_rows(self.base)
        self.assertEqual(rows[0]["session_id"], "sama")


class ProactiveAttributionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        self.now = time.time()

    def test_one_reply_closes_only_newest_pending(self):
        proactive_mod.record_sent(self.base, "s1", topic="pesan-1", now=self.now)
        proactive_mod.record_sent(self.base, "s1", topic="pesan-2", now=self.now + 3600)
        out = proactive_mod.note_user_reply(
            self.base, "s1", "menarik", now=self.now + 3700
        )
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "welcomed")
        self.assertEqual(out["topic"], "pesan-2")  # latest that closed
        summ = proactive_mod.summary(self.base, days=30, now=self.now + 3700)
        self.assertEqual((summ["welcomed"], summ["pending"]), (1, 1))
        # That more old not ever replied -> expired after 24 hours.
        summ = proactive_mod.summary(self.base, days=30, now=self.now + 25 * 3600)
        self.assertEqual((summ["welcomed"], summ["expired"]), (1, 1))
        self.assertAlmostEqual(summ["hit_rate"], 0.5)

    def test_reply_exactly_at_24h_still_closes(self):
        proactive_mod.record_sent(self.base, "s2", now=self.now)
        out = proactive_mod.note_user_reply(
            self.base, "s2", "oke", now=self.now + 24 * 3600
        )
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["status"], "welcomed")

    def test_reply_one_second_past_24h_does_not_close(self):
        proactive_mod.record_sent(self.base, "s3", now=self.now)
        out = proactive_mod.note_user_reply(
            self.base, "s3", "oke", now=self.now + 24 * 3600 + 1
        )
        self.assertIsNone(out)
        summ = proactive_mod.summary(self.base, days=30, now=self.now + 24 * 3600 + 1)
        self.assertEqual(summ["expired"], 1)
        self.assertEqual(summ["hit_rate"], 0.0)


class ProactiveV7ScenarioTest(unittest.TestCase):
    """Scenario complete (runbook) as simulation hour fake.

    Day 1 09:00 message 1 -> the user reply 09:05 ("pull") = welcomed.
    Day 2 09:00 message 2 -> silent 24 hours = expired (hit_rate 0.5).
    Day 3 09:00 message 3 -> the user reply "do not disturb" = dismissed
    (hit_rate final 1/3). One pending per session in one time.
    """

    def test_v7_full_scenario(self):
        base = Path(tempfile.mkdtemp(prefix="mc-r7-v7-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        t0 = time.time()
        day = 86400
        sid = "chat-user"
        # Message 1: replied -> welcomed.
        proactive_mod.record_sent(base, sid, topic="pesan-1", now=t0)
        out = proactive_mod.note_user_reply(base, sid, "menarik, lanjut", now=t0 + 300)
        self.assertEqual(out["status"], "welcomed")
        # Message 2 (day 2): silenced -> expired AFTER 24 hours via
        # (exact in 24 hours still pending: expired need age > 24 hours).
        proactive_mod.record_sent(base, sid, topic="pesan-2", now=t0 + day)
        summ = proactive_mod.summary(base, days=30, now=t0 + 2 * day + 3600)
        self.assertEqual(
            (summ["sent"], summ["welcomed"], summ["expired"], summ["pending"]),
            (2, 1, 1, 0),
        )
        self.assertAlmostEqual(summ["hit_rate"], 0.5)
        # Message 3 (day 3): replied rejection explicit -> dismissed.
        proactive_mod.record_sent(base, sid, topic="pesan-3", now=t0 + 2 * day)
        out = proactive_mod.note_user_reply(
            base, sid, "jangan ganggu", now=t0 + 2 * day + 600
        )
        self.assertEqual(out["status"], "dismissed")
        summ = proactive_mod.summary(base, days=30, now=t0 + 2 * day + 600)
        self.assertEqual(
            (
                summ["sent"],
                summ["welcomed"],
                summ["dismissed"],
                summ["expired"],
            ),
            (3, 1, 1, 1),
        )
        self.assertAlmostEqual(summ["hit_rate"], 1 / 3)


if __name__ == "__main__":
    unittest.main()

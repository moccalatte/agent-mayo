"""Unit test (collision session_id on core_resume) mayo-core 0.2.8.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (log coord ~14:30 WIB — EVIDENCE HARD, not
guess): result ``find`` return ``"session_id": <id SUMBER>``
temporary schema ``core_resume`` use field ``session_id`` for
"ID session goal (session this)" — NAME SAME, RUJUKAN DIFFERENT. ``_session_id``
prioritize ``params`` (agent) above ``kwargs`` (harness). Agent test session
copy ``session_id`` result find to call resume -> handler
build Core() -> ``restore_snapshot`` run ON SOURCE: event
"resume" there is in file transitions (reason name own, ts
1796447961.83), THERE IS NO in session file test; state final test session = task
summary prompt own. Verdict test session (3) REVERSED 5/6 -> 4/6.
Resume NOT broken systematic (4x correct + test session' correct) — interface
+ verification that fragile.

Fix (specification, all four):
1. ``_session_id``: prioritize ``kwargs`` (identity caller from
   harness) above ``params`` — ``params.session_id`` must not
   redirect tool modifier state to other session.
2. Result ``find`` (and ``list`` — entry its candidate session source also):
   field ``session_id`` -> ``source_session_id`` (text ``next_step``
   already use name that).
3. Message guard ``restore_snapshot`` name session place it run
   (so that failure guard can distinguished caller vs source — problem
    : "session this currently in phase COLLECT" exactly the same for source
    and also caller).
4. Test regression: call resume with ``params.session_id``=<source>
   stay bind to caller session (kwargs) — event "resume"
   WRITTEN in file transitions CALLER, task verbatim in state
   CALLER, state SOURCE unchanged.

Fixture here = trace live /13 (modeled from log coord),
NOT data personal the user. Task -car MODELED (log not quote
core_task verbatim); pattern test session (copy session_id result find to
call resume) VERBATIM from mechanism that proven log.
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
from mayo_core import store as store_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402

# --- Fixture: pattern test session (modeled, see docstring) ---
A2_TASK = (
    "Jadwal perawatan mobil bulanan: daftar cek + perkiraan biaya ke "
    "rencana-mobil.md, lalu hentikan dan tanya pilihan bengkel (resmi vs "
    "umum) sebelum jadwal servis dan estimasi biaya tahunan."
)
MOBIL_TOPIC = "jadwal perawatan mobil bulanan"
SRC_ID = "sesi-a2-mobil"
CALLER_ID = "sesi-b3-mobil"


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r14-"))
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


def _read_history(tmp: Path, sid: str) -> list[dict]:
    """Line transitions session (raw, from JSONL — NOT result tool)."""
    path = tmp / "data" / "transitions" / f"{sid}.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _state_snapshot(tmp: Path, sid: str) -> dict:
    return store_mod.load_state(tmp / "data", sid)


class ResumeBindsCallerTest(unittest.TestCase):
    """(4) REGRESSION MAIN: resume with params.session_id=<source>
    stay bind to caller session (kwargs) — reproduction test session."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)
        # Source: Waiting-IDLE + task verbatim (pattern live).
        self.src = _make_waiting(self.tmp, SRC_ID, A2_TASK)
        # Caller test session: IDLE, without task (new session).
        self.caller = _core_at(self.tmp, CALLER_ID)
        self.assertEqual(self.caller.phase, "IDLE")
        self.assertEqual(self.caller.task, "")
        self.src_before = _state_snapshot(self.tmp, SRC_ID)
        self.src_hist_before = _read_history(self.tmp, SRC_ID)

    def test_resume_with_source_session_id_in_params_binds_caller(self):
        # Call EXACTLY pattern test session: agent copy session_id result
        # find (= id SOURCE) to call resume — kwargs harness stay
        # name CALLER.
        out = json.loads(
            self.handlers["core_resume"](
                {
                    "action": "resume",
                    "source_session_id": SRC_ID,
                    "session_id": SRC_ID,
                },
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["task"], A2_TASK)
        self.assertEqual(out["resumed_from"], SRC_ID)
        # Verdict READ FROM state/transitions CALLER (rule
        # verification), NOT from result tool.
        caller = _core_at(self.tmp, CALLER_ID)
        self.assertEqual(caller.phase, "COLLECT")
        self.assertEqual(caller.task, A2_TASK)
        caller_hist = _read_history(self.tmp, CALLER_ID)
        resume_events = [r for r in caller_hist if r.get("event") == "resume"]
        self.assertEqual(len(resume_events), 1)
        self.assertEqual(resume_events[0]["from"], "IDLE")
        self.assertEqual(resume_events[0]["to"], "COLLECT")
        self.assertIn(SRC_ID, resume_events[0]["reason"])
        # SOURCE unchanged: stay Waiting-IDLE, without event resume.
        src_after = _state_snapshot(self.tmp, SRC_ID)
        self.assertEqual(src_after["phase"], "IDLE")
        self.assertTrue(src_after["waiting_for_user"])
        self.assertEqual(src_after["task"], A2_TASK)
        src_hist_after = _read_history(self.tmp, SRC_ID)
        self.assertEqual(src_hist_after, self.src_hist_before)
        self.assertFalse([r for r in src_hist_after if r.get("event") == "resume"])

    def test_find_then_resume_via_new_field_binds_caller(self):
        # Chain agent the correct one AFTER rename: find -> copy
        # source_session_id -> resume (without session_id in params).
        found = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": MOBIL_TOPIC, "mode": "topic"},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(found["found"])
        out = json.loads(
            self.handlers["core_resume"](
                {
                    "action": "resume",
                    "source_session_id": found["source_session_id"],
                },
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(_core_at(self.tmp, CALLER_ID).task, A2_TASK)
        self.assertTrue(
            [
                r
                for r in _read_history(self.tmp, CALLER_ID)
                if r.get("event") == "resume"
            ]
        )


class FindFieldRenameTest(unittest.TestCase):
    """(2) Result find: field session_id -> source_session_id."""

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)
        _make_waiting(self.tmp, SRC_ID, A2_TASK)

    def test_find_returns_source_session_id_not_session_id(self):
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "find", "topic": MOBIL_TOPIC, "mode": "topic"},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["found"])
        self.assertEqual(out["source_session_id"], SRC_ID)
        # Name old MISSING from result find — there is no again field that
        # can copied agent to params.session_id.
        self.assertNotIn("session_id", out)
        self.assertIn("source_session_id", out["next_step"])
        self.assertIn(SRC_ID, out["next_step"])

    def test_list_entries_use_source_session_id(self):
        # Entry candidate list is session source also — name the same
        # its danger (agent can copying it to params.session_id).
        out = json.loads(
            self.handlers["core_resume"](
                {"action": "list"},
                session_id=CALLER_ID,
            )
        )
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["candidates"]), 1)
        entry = out["candidates"][0]
        self.assertEqual(entry["source_session_id"], SRC_ID)
        self.assertNotIn("session_id", entry)


class GuardNamesSessionTest(unittest.TestCase):
    """(3) Message guard restore_snapshot name session place it run."""

    def test_guard_names_running_session(self):
        tmp = _mk_tmp(self)
        # Caller in COLLECT (not IDLE) -> guard reject; message
        # must name CALLER, not source.
        caller = _core_at(tmp, CALLER_ID)
        _walk(caller, "COLLECT")
        ok, err = caller.restore_snapshot(
            "EXECUTE", A2_TASK, "", SRC_ID, waiting_for_user=False
        )
        self.assertFalse(ok)
        assert err is not None
        self.assertIn(CALLER_ID, err)
        self.assertNotIn(SRC_ID, err)
        self.assertIn("COLLECT", err)


class SessionIdPrecedenceTest(unittest.TestCase):
    """(1) kwargs (harness) win above params (agent) — all tool.

    Audit usage params.session_id: THERE IS NO tool
    that is legitimate target other session via params.session_id — sixth tool
    work above "session this"; target across session core_resume is
    ``source_session_id``, not ``session_id``; action list read
    directory data (all session) without care session_id. Become kwargs
    win in ALL tool, uniform. ONE exception, in outside
    ``_session_id``: ``core_proactive`` action ``sent`` record above
    session GOAL (params.session_id — session place message proactive
    sent, caller cron scheduler); pin-its
    ``test_r7_multiday.ProactiveTargetSessionTest``. params only
    fallback if harness not give kwargs (call
    directly/test).
    """

    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _call(self, name, params, **kwargs):
        return json.loads(self.handlers[name](params, **kwargs))

    def test_kwargs_wins_for_state_changing_tools(self):
        # core_phase: params point other session, kwargs caller.
        out = self._call(
            "core_phase",
            {"action": "set", "phase": "COLLECT", "session_id": "sesi-lain"},
            session_id="sesi-pemanggil",
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(_core_at(self.tmp, "sesi-pemanggil").phase, "COLLECT")
        self.assertEqual(_core_at(self.tmp, "sesi-lain").phase, "IDLE")
        # core_task: same.
        out = self._call(
            "core_task",
            {"action": "set", "summary": "tugas P", "session_id": "sesi-lain"},
            session_id="sesi-pemanggil",
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(_core_at(self.tmp, "sesi-pemanggil").task, "tugas P")
        self.assertEqual(_core_at(self.tmp, "sesi-lain").task, "")

    def test_kwargs_wins_for_read_only_status(self):
        # core_status read-only: stay read CALLER, not params.
        self._call(
            "core_task",
            {"action": "set", "summary": "tugas P"},
            session_id="sesi-pemanggil",
        )
        out = self._call(
            "core_status",
            {"session_id": "sesi-lain"},
            session_id="sesi-pemanggil",
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["task"], "tugas P")

    def test_proactive_sent_records_target_session_not_sender(self):
        # Exception LEGITIMATE (see docstring class): core_proactive sent
        # record above session GOAL (params), not caller (kwargs
        # = cron scheduler). Pin this guard exception stay live
        # in side pin test_r7_multiday.ProactiveTargetSessionTest.
        from mayo_core import proactive as proactive_mod

        out = self._call(
            "core_proactive",
            {"action": "sent", "topic": "sapa", "session_id": "chat-user"},
            session_id="cron-1",
        )
        self.assertTrue(out["ok"], out)
        rows = proactive_mod._read_rows(self.tmp / "data")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_id"], "chat-user")

    def test_params_fallback_when_no_kwargs(self):
        # Fallback kept: without kwargs harness, params stay
        # bind (call directly/test — pin test_core
        # test_phase_session_id_from_params).
        out = self._call(
            "core_phase",
            {"action": "set", "phase": "COLLECT", "session_id": "p1"},
        )
        self.assertTrue(out["ok"], out)
        out = self._call("core_phase", {"action": "get", "session_id": "p1"})
        self.assertEqual(out["phase"], "COLLECT")


if __name__ == "__main__":
    unittest.main()

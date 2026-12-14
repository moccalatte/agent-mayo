"""Unit test (gate-vs-IDLE, layer sync) mayo-core 0.2.7.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Background (session local-example-18..., 12:07-12:11 WIB): agent
land Waiting-IDLE Twice with correct, then pulled exit TWO
times. Pull FIRST: 3 second after landing 1, event
``sync:task_checkpoint`` IDLE->COLLECT — agent own call
``mayo_task_checkpoint`` (decision 11174) after land IDLE
(order "checkpoint then IDLE" swapped because attempt first fail
without task_id), and hook ``post_tool_call`` observe checkpoint ok
then ``Core.sync`` apply rule re-attach
``compose.phase_for_event("task_checkpoint", "IDLE") -> "COLLECT"``.
Rule that assume core loss trace — assumption the wrong one when
``waiting_for_user=True`` (core know exactly session that waiting task
that known).

Under test: ``Core.sync`` HOLD re-attach to COLLECT when IDLE +
waiting (event ``task_checkpoint`` + fallback status ``active``) —
checkpoint executor STAY recorded (that matter executor, not sync
this), that held only shift phase core. Re-attach STAY apply
when not waiting (case "core loss start" that is original), and
``task_start`` from Waiting-IDLE STAY -> COLLECT (new task = legitimate
start work). ``compose.phase_for_event`` pure NOT changed — test
 § above stay apply what existence.

All tests only on temporary directories — NEVER on DB/state live.
"""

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


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-r13gi-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


def _core_at(tmp: Path, session_id: str) -> core_mod.Core:
    return core_mod.Core(tmp, session_id=session_id, data_dir=tmp / "data")


def _waiting_core(tmp: Path, session_id: str) -> core_mod.Core:
    """Core that land Waiting-IDLE: COLLECT + task, then IDLE."""
    core = _core_at(tmp, session_id)
    core.set_phase("COLLECT")
    core.set_task("Rencana kebun sayur: layout + biaya, lalu tanya pilihan user")
    ok, err = core.set_phase("IDLE")
    assert ok, err
    assert core.phase == "IDLE"
    assert core.waiting_for_user is True
    return core


class SyncHoldWhileWaitingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_checkpoint_sync_holds_while_waiting(self):
        # (pull a): checkpoint after land Waiting-IDLE
        # MUST NOT pull session to COLLECT.
        core = _waiting_core(self.tmp, "w1")
        out = core.sync("task_checkpoint")
        self.assertTrue(out["ok"])
        self.assertFalse(out["changed"])
        self.assertEqual(out["phase"], "IDLE")
        self.assertEqual(core.phase, "IDLE")
        self.assertIs(core.waiting_for_user, True)
        self.assertEqual(out["steps"], [])

    def test_checkpoint_sync_reattaches_when_not_waiting(self):
        # Re-attach original stay apply: IDLE without task + checkpoint ->
        # COLLECT (core loss start — precedent compose).
        core = _core_at(self.tmp, "w2")
        self.assertEqual(core.phase, "IDLE")
        self.assertIs(core.waiting_for_user, False)
        out = core.sync("task_checkpoint")
        self.assertTrue(out["changed"])
        self.assertEqual(out["phase"], "COLLECT")

    def test_checkpoint_sync_executes_from_collect(self):
        # From work phase, checkpoint stay -> EXECUTE (not change).
        core = _core_at(self.tmp, "w3")
        core.sync("task_start")
        out = core.sync("task_checkpoint")
        self.assertEqual(out["phase"], "EXECUTE")
        self.assertEqual(out["steps"], ["PLAN", "EXECUTE"])

    def test_task_start_still_reattaches_while_waiting(self):
        # New task when waiting = legitimate start work: task_start from
        # Waiting-IDLE STAY -> COLLECT (not held).
        core = _waiting_core(self.tmp, "w4")
        out = core.sync("task_start")
        self.assertTrue(out["changed"])
        self.assertEqual(out["phase"], "COLLECT")
        self.assertIs(core.waiting_for_user, False)

    def test_status_sync_holds_while_waiting(self):
        # Fallback status the same: task active from Waiting-IDLE
        # MUST NOT pull to COLLECT.
        core = _waiting_core(self.tmp, "w5")
        out = core.sync(task_status="active", checkpoints=2)
        self.assertTrue(out["ok"])
        self.assertFalse(out["changed"])
        self.assertEqual(core.phase, "IDLE")
        self.assertIs(core.waiting_for_user, True)

    def test_status_sync_reattaches_when_not_waiting(self):
        # Without waiting, fallback status stay re-attach (precedent).
        core = _core_at(self.tmp, "w6")
        out = core.sync(task_status="active", checkpoints=0)
        self.assertEqual(out["phase"], "COLLECT")

    def test_gates_check_from_idle_waiting_is_noop(self):
        # gates_check from IDLE already None (compose) — stay silent when
        # waiting; not exit path to COLLECT.
        core = _waiting_core(self.tmp, "w7")
        out = core.sync("gates_check")
        self.assertFalse(out["changed"])
        self.assertEqual(core.phase, "IDLE")
        self.assertIs(core.waiting_for_user, True)

    def test_failed_checkpoint_still_noop_while_waiting(self):
        # Event fail = no-op (rule old) — also when waiting.
        core = _waiting_core(self.tmp, "w8")
        out = core.sync("task_checkpoint", ok=False)
        self.assertFalse(out["changed"])
        self.assertEqual(core.phase, "IDLE")
        self.assertIs(core.waiting_for_user, True)

    def test_waiting_flag_persists_across_instances(self):
        # Waiting marker stored in disk; instance new seeing it,
        # and sync-its also hold (not only instance first).
        core = _waiting_core(self.tmp, "w9")
        core.sync("task_checkpoint")
        fresh = _core_at(self.tmp, "w9")
        self.assertEqual(fresh.phase, "IDLE")
        self.assertIs(fresh.waiting_for_user, True)
        out = fresh.sync("task_checkpoint")
        self.assertFalse(out["changed"])
        self.assertEqual(fresh.phase, "IDLE")


if __name__ == "__main__":
    unittest.main(verbosity=2)

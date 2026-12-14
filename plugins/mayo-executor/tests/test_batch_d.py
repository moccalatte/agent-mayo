#!/usr/bin/env python3
"""Batch D executor: completion labels (C3), handoff packet + adopt
by id (C8), open-task triage (C9), structured ask/deny code (M3),
grant-hash contract executor<->observe byte-identical (M3).
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_batchd"
_ns = types.ModuleType(_PKG)
_ns.__path__ = [str(_PARENT)]
sys.modules[_PKG] = _ns


def _load(mod_name):
    spec = importlib.util.spec_from_file_location(
        f"{_PKG}.{mod_name}", _PARENT / f"{mod_name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{_PKG}.{mod_name}"] = mod
    spec.loader.exec_module(mod)
    return mod


_config = _load("config")
_store_m = _load("store")
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_hooks_m = _load("hooks")
_tools_m = _load("tools")
_tokens_m = _load("confirm_tokens")
_loopbreak_m = _load("loopbreak")


def _new_env(tmp):
    store = _store_m.Store(db_path=str(tmp / "test.db"))
    settings = _config.Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
        }
    )
    ex = _executor_m.Executor(settings=settings, store=store, ctx=None)
    wd = _watchdog_m.Watchdog(settings, store=store, executor=ex)
    handlers = _tools_m.make_handlers(ex, wd)
    return ex, handlers, store


class CompletionLabelTest(unittest.TestCase):
    def test_labels_distinguish_verified_from_reconciled(self):
        v = _store_m.completion_label(
            {
                "status": "done",
                "terminal_state": "verified_completion",
                "updated_at": time.time(),
            }
        )
        self.assertEqual(v["completion_label"], "done_verified")
        self.assertTrue(v["verified"])
        r = _store_m.completion_label(
            {
                "status": "done",
                "terminal_state": "reconciled_completion",
                "updated_at": time.time(),
            }
        )
        self.assertEqual(r["completion_label"], "done_reconciled")
        self.assertFalse(r["verified"])
        self.assertIn("WITHOUT independent verification", r["completion_note"])
        o = _store_m.completion_label({"status": "active"})
        self.assertEqual(o["completion_label"], "open")

    def test_historic_verified_annotated_not_rewritten(self):
        old = _store_m.completion_label(
            {
                "status": "done",
                "terminal_state": "verified_completion",
                "updated_at": _store_m.VERIFIED_POSTCHECK_ERA_START - 86400,
            }
        )
        self.assertEqual(old["completion_label"], "done_verified")
        self.assertIn("pre-2026-12-12 looser gate", old["completion_note"])
        self.assertIn("history not rewritten", old["completion_note"])


class HandoffAdoptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ex, self.handlers, self.store = _new_env(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _start(self, objective="Build the report", session="sess-a"):
        r = self.ex.start_task(
            objective, session_id=session, phases=["draft", "verify"]
        )
        self.assertTrue(r.get("ok"), r)
        return r["task_id"]

    def test_handoff_packet_and_ack_returns_it(self):
        tid = self._start()
        r = self.ex.handoff(
            tid,
            "mayo",
            "draft done, verify left",
            caller_session_id="sess-a",
            next_steps="run verify phase",
            artifacts=["/tmp/report.md"],
        )
        self.assertTrue(r["ok"], r)
        packet = r["packet"]
        self.assertEqual(packet["mayo_handoff_packet"], 1)
        self.assertEqual(packet["next_steps"], "run verify phase")
        self.assertEqual(packet["artifacts"], ["/tmp/report.md"])
        self.assertEqual([p["name"] for p in packet["phases"]], ["draft", "verify"])
        ack = self.ex.handoff_ack(r["handoff_id"], ack_session_id="sess-b")
        self.assertTrue(ack["ok"], ack)
        self.assertEqual(ack["packet"]["task_id"], tid)
        self.assertEqual(self.store.get_task(tid)["session_id"], "sess-b")

    def test_adopt_own_and_operator(self):
        tid = self._start()
        r = self.ex.adopt(tid, caller_session_id="sess-a")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["packet"]["objective"], "Build the report")

    def test_adopt_foreign_needs_token_then_moves(self):
        tid = self._start()
        refused = self.ex.adopt(tid, caller_session_id="sess-b")
        self.assertFalse(refused["ok"], refused)
        flag_only = self.ex.adopt(
            tid, caller_session_id="sess-b", confirm_other_session=True
        )
        self.assertFalse(flag_only["ok"], flag_only)
        token, _ = _tokens_m.mint_for_task(self.store, tid)
        ok = self.ex.adopt(
            tid,
            caller_session_id="sess-b",
            confirm_other_session=True,
            confirm_token=token,
        )
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(self.store.get_task(tid)["session_id"], "sess-b")
        # token is single-use
        tid2 = self._start("Second task", session="sess-a")
        replay = self.ex.adopt(
            tid2,
            caller_session_id="sess-b",
            confirm_other_session=True,
            confirm_token=token,
        )
        self.assertFalse(replay["ok"], replay)

    def test_adopt_unknown_and_closed(self):
        self.assertFalse(self.ex.adopt("t-nope", caller_session_id="s")["ok"])
        tid = self._start()
        self.store.update_task(
            tid, status="done", terminal_state="reconciled_completion"
        )
        r = self.ex.adopt(tid, caller_session_id="sess-a")
        self.assertFalse(r["ok"], r)
        self.assertIn("done_reconciled", r["error"])

    def test_status_surface_carries_label(self):
        tid = self._start()
        self.store.update_task(
            tid, status="done", terminal_state="reconciled_completion"
        )
        st = self.ex.status(task_id=tid)
        self.assertEqual(st["completion_label"], "done_reconciled")
        self.assertFalse(st["verified"])

    def test_adopt_tool_registered(self):
        self.assertIn("mayo_task_adopt", _tools_m.SCHEMAS)
        self.assertIn("mayo_task_adopt", self.handlers)
        out = json.loads(
            self.handlers["mayo_task_adopt"]({"task_id": "t-nope"}, session_id="sess-a")
        )
        self.assertFalse(out["ok"])


class TriageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ex, self.handlers, self.store = _new_env(Path(self.tmp.name))
        now = time.time()
        self.old = now - 30 * 86400
        for objective, updated in [
            ("stand-in smoke test task for probe", self.old),
            ("Real company report for the client", self.old),
            ("Fresh real work", now),
        ]:
            r = self.ex.start_task(objective, session_id="sess-a")
            self.store.conn.execute(
                "UPDATE tasks SET updated_at=? WHERE id=?", (updated, r["task_id"])
            )
        self.store.conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def test_triage_splits_residue_from_real_stale(self):
        rep = self.store.triage_open_tasks(stale_days=7)
        self.assertEqual(rep["counts"]["test_residue_candidate"], 1)
        self.assertEqual(rep["counts"]["stale_open"], 1)
        self.assertEqual(rep["counts"]["open"], 1)

    def test_archive_dry_run_default_then_apply(self):
        dry = self.store.archive_test_residue(stale_days=7)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["archived"], [])
        self.assertEqual(dry["open_total"], 3)
        applied = self.store.archive_test_residue(stale_days=7, dry_run=False)
        self.assertEqual(len(applied["archived"]), 1)
        rep = self.store.triage_open_tasks(stale_days=7)
        self.assertEqual(rep["open_total"], 2)  # real stale untouched
        self.assertEqual(rep["counts"]["stale_open"], 1)


class AskDenyCodeTest(unittest.TestCase):
    def test_structured_code_wins_over_wording(self):
        f = _hooks_m.is_ask_block_text
        self.assertTrue(f("BLOCKED [mayo-policy:ask]: anything"))
        self.assertFalse(f("BLOCKED [mayo-policy:deny]: needs a grant"))
        self.assertFalse(f(""))
        # legacy fallback during deploy window
        self.assertTrue(f("tier shell -> ask (tool 'terminal')"))
        self.assertTrue(f("ask\u2192block: reason"))
        self.assertFalse(f("unknown tool (fail-closed)"))


class GrantHashContractTest(unittest.TestCase):
    def test_executor_hash_byte_identical_to_observe(self):
        obs_policy = _PARENT.parent / "mayo-observe" / "policy.py"
        spec = importlib.util.spec_from_file_location(
            "mayo_observe_policy_contract", obs_policy
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cases = [
            ("terminal", {"command": "ls -la /tmp"}),
            ("write_file", {"path": "/tmp/x.md", "content": "héllo\nworld"}),
            ("browser_exec", {"calls": [{"name": "x", "arguments": {}}]}),
            ("mayo_task_adopt", {"task_id": "t-1", "confirm_other_session": True}),
            ("tool", {}),
            ("tool", {"n": 1, "f": 1.5, "b": True, "z": None}),
        ]
        for tool, args in cases:
            self.assertEqual(
                _loopbreak_m.observe_call_hash(tool, args),
                mod.call_hash(tool, args),
                f"hash drift for {tool} {args}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)

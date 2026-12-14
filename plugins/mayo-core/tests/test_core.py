"""Unit test mayo-core 0.2.2 — stdlib unittest only, without Hermes.

Run from the plugin directory:
    python3 -m unittest discover -s tests -v

Under test:
- phases: transition table (legal/illegal/no-op), reachability from IDLE,
  exit path to IDLE, automatic transitions, GUIDANCE + anchor.
- store: round-trip, missing/broken -> fresh IDLE (file broken not
  deleted), sanitization session_id (reject path traversal), log transition.
- Core: full walk IDLE..REPORT..IDLE, illegal rejection (phase stay),
  task (max 500), render_context (None when IDLE), persistence between
  instance, isolation between session, memory-only mode.
- hooks: pre_llm_call (IDLE+message -> COLLECT + context; IDLE empty ->
  None), post_llm_call (REPORT -> IDLE), session start/end, fail-soft
  (dir plugin broken -> None, not raise).
- tools: core_phase/task/status incl. session_id via kwargs, action
  not known, task too long.
- cli: validate OK (in-process) + status as script (subprocess).

All tests only on temporary directories — NEVER on DB/state live.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Import package plugin via symlink named valid (dir original "mayo-core"
# contain hyphen, cannot imported directly).
_TMP = Path(tempfile.mkdtemp(prefix="mayo-core-test-"))
_PKG = _TMP / "mayo_core"
_PLUGIN_SRC = Path(__file__).resolve().parent.parent
os.symlink(_PLUGIN_SRC, _PKG)
sys.path.insert(0, str(_TMP))

from mayo_core import core as core_mod  # noqa: E402
from mayo_core import hooks as hooks_mod  # noqa: E402
from mayo_core import phases as phases_mod  # noqa: E402
from mayo_core import store as store_mod  # noqa: E402
from mayo_core import tools as tools_mod  # noqa: E402
from mayo_core import verify as verify_mod  # noqa: E402


def _mk_tmp(testcase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mc-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    return tmp


class PhasesTest(unittest.TestCase):
    def test_all_phases_known(self):
        self.assertEqual(
            phases_mod.PHASES,
            ("IDLE", "COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT"),
        )

    def test_full_walk_legal(self):
        walk = ["COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT", "IDLE"]
        cur = "IDLE"
        for nxt in walk:
            self.assertIsNone(phases_mod.validate_transition(cur, nxt), cur)
            cur = nxt

    def test_illegal_rejected_with_allowed_list(self):
        for frm, to in [
            ("IDLE", "PLAN"),
            ("IDLE", "EXECUTE"),
            ("COLLECT", "EXECUTE"),
            ("PLAN", "VERIFY"),
            ("EXECUTE", "REPORT"),
            ("VERIFY", "COLLECT"),
            ("REPORT", "PLAN"),
            ("REPORT", "COLLECT"),
        ]:
            err = phases_mod.validate_transition(frm, to)
            self.assertIsNotNone(err, f"{frm}->{to}")
            self.assertIn("is not allowed", err)
            for allowed in phases_mod.allowed_next(frm):
                self.assertIn(allowed, err)

    def test_unknown_phase_rejected(self):
        self.assertIn("unknown", phases_mod.validate_transition("IDLE", "BOGUS"))
        self.assertIn("unknown", phases_mod.validate_transition("BOGUS", "IDLE"))

    def test_idle_idle_noop_ok(self):
        self.assertIsNone(phases_mod.validate_transition("IDLE", "IDLE"))

    def test_same_phase_non_idle_rejected(self):
        for phase in ("COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT"):
            err = phases_mod.validate_transition(phase, phase)
            self.assertIsNotNone(err)
            self.assertIn("changes nothing", err)

    def test_every_phase_reachable_from_idle(self):
        seen = {"IDLE"}
        frontier = ["IDLE"]
        while frontier:
            cur = frontier.pop()
            for nxt in phases_mod.allowed_next(cur):
                if nxt not in seen:
                    seen.add(nxt)
                    frontier.append(nxt)
        self.assertEqual(seen, set(phases_mod.PHASES))

    def test_every_phase_can_exit_to_idle(self):
        for phase in phases_mod.PHASES:
            if phase != "IDLE":
                self.assertIn("IDLE", phases_mod.allowed_next(phase))

    def test_auto_user_message(self):
        self.assertEqual(phases_mod.auto_on_user_message("IDLE", "halo"), "COLLECT")
        self.assertIsNone(phases_mod.auto_on_user_message("IDLE", "   "))
        self.assertIsNone(phases_mod.auto_on_user_message("IDLE", ""))
        self.assertIsNone(phases_mod.auto_on_user_message("COLLECT", "halo"))

    def test_auto_turn_finalized(self):
        self.assertEqual(phases_mod.auto_on_turn_finalized("REPORT"), "IDLE")
        for phase in ("IDLE", "COLLECT", "PLAN", "EXECUTE", "VERIFY"):
            self.assertIsNone(phases_mod.auto_on_turn_finalized(phase))

    def test_guidance_covers_non_idle(self):
        for phase in phases_mod.PHASES:
            if phase == "IDLE":
                self.assertNotIn(phase, phases_mod.GUIDANCE)
            else:
                self.assertTrue(phases_mod.GUIDANCE[phase].strip())

    def test_anchor_short_and_named(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertLessEqual(len(anchor), 4000)
        self.assertGreater(len(anchor), 100)
        self.assertIn("mayo-core", anchor)
        self.assertIn("VERIFY", anchor)
        self.assertIn("retract", anchor)


class PhasedGuidanceTest(unittest.TestCase):
    """: guidance must define 'task' + name next step.

    Background: / fail live because agent frame lookup as
    answer one-shot and not ever call core_phase (pass
    if used). Anchor old only say 'when start task' without
    definition; GUIDANCE old not mention tool call following.
    """

    def test_anchor_defines_what_counts_as_task(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertIn("more than one tool call", anchor)
        self.assertIn("search-then-read-then-report", anchor)
        self.assertIn("NOT a task", anchor)

    def test_guidance_names_next_core_phase_call(self):
        self.assertIn("core_phase", phases_mod.GUIDANCE["COLLECT"])
        self.assertIn("PLAN", phases_mod.GUIDANCE["COLLECT"])
        self.assertIn("core_phase", phases_mod.GUIDANCE["EXECUTE"])
        self.assertIn("VERIFY", phases_mod.GUIDANCE["EXECUTE"])
        self.assertIn("core_phase", phases_mod.GUIDANCE["VERIFY"])
        self.assertIn("REPORT", phases_mod.GUIDANCE["VERIFY"])

    def test_render_context_in_collect_names_next_step(self):
        tmp = _mk_tmp(self)
        data = tmp / "data"
        core = core_mod.Core(tmp, session_id="s1", data_dir=data)
        core.set_phase("COLLECT")
        ctx = core.render_context()
        self.assertIsNotNone(ctx)
        self.assertIn("core_phase", ctx)
        self.assertIn("PLAN", ctx)


class FanoutLookupTest(unittest.TestCase):
    """: fan-out count directly NOT task (B correct, not fail).

    Background: -B ("how many total post per platform?") stuck COLLECT,
    0 core_phase, answer correct — temporary ("there is post question soto?
    search, read, report") chain full. Perbedaan NOT count
    call (B need 2 stats in 2 DB; N1 need 4 call in 2 DB and
    PASS as lookup directly) rather exists/not step
    reason in outside output tool: B = read number + sum; =
    search + read + claim absence (required VERIFY). Clause
    ">1 tool call / >1 source" count fan-out as task —
    narrowed here: fan-out tool read the same not task.
    Mechanical that recorded test this: (a) anchor mention exception
    fan-out; (b) tool social NOT sync phase (the only trigger
    chain is core_phase agent or event executor — hooks.py
    return early for tool non-executor); (c) answer bentuk-B
    not claim done so gate S3 silent with correct; (d) claim
    finished real in COLLECT stay held (narrowing this not
    blunt gate).
    """

    def test_anchor_excludes_direct_aggregate_fanout(self):
        anchor = phases_mod.CORE_ANCHOR
        self.assertLessEqual(len(anchor), 4000)
        self.assertIn("Direct-count fan-out is also NOT a task", anchor)
        self.assertIn("social_stats", anchor)
        self.assertIn("an absence claim", anchor)
        # Definition task still exists — that change only qualification
        # fan-out, not deletion definition.
        self.assertIn("more than one tool call", anchor)
        self.assertIn("search-then-read-then-report", anchor)

    def test_social_tools_do_not_sync_phase(self):
        tmp = _mk_tmp(self)
        out = hooks_mod.on_pre_llm_call(
            tmp, session_id="f1", user_message="berapa total posting?"
        )
        self.assertIsNotNone(out)
        self.assertIn("COLLECT", out["context"])
        # Two stats (v2 then v1) + one search: all of it tool social,
        # not event executor — phase stay COLLECT, without sync.
        for tool in ("social_stats", "social_stats", "social_search"):
            hooks_mod.on_post_tool_call(
                tmp, tool_name=tool, result='{"ok": true}', session_id="f1"
            )
        core = core_mod.Core(tmp, session_id="f1", data_dir=tmp / "data")
        self.assertEqual(core.phase, "COLLECT")

    def test_b_shaped_answer_is_not_completion_claim(self):
        answer = "Total 43 posting: X 42, FB 1"
        self.assertFalse(verify_mod.claims_completion(answer))
        self.assertIsNone(verify_mod.gate_decision("COLLECT", answer, attempt=0))

    def test_completion_claim_still_held_in_collect(self):
        self.assertTrue(verify_mod.claims_completion("Tugas selesai."))
        dec = verify_mod.gate_decision("COLLECT", "Tugas selesai.", attempt=0)
        self.assertIsNotNone(dec)
        self.assertEqual(dec["action"], "continue")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.base = self.tmp / "data"
        self.base.mkdir()

    def test_round_trip(self):
        state = store_mod.fresh_state("s1")
        state["phase"] = "EXECUTE"
        state["task"] = "uji jalan"
        store_mod.save_state(self.base, "s1", state)
        loaded = store_mod.load_state(self.base, "s1")
        self.assertEqual(loaded["phase"], "EXECUTE")
        self.assertEqual(loaded["task"], "uji jalan")

    def test_missing_is_fresh_idle(self):
        loaded = store_mod.load_state(self.base, "belum-ada")
        self.assertEqual(loaded["phase"], "IDLE")
        self.assertEqual(loaded["task"], "")

    def test_corrupt_is_fresh_and_kept(self):
        path = self.base / "state" / "rusak.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{bukan json", encoding="utf-8")
        loaded = store_mod.load_state(self.base, "rusak")
        self.assertEqual(loaded["phase"], "IDLE")
        self.assertTrue(path.exists())  # not deleted silently

    def test_wrong_version_is_fresh(self):
        path = self.base / "state" / "lama.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"version": 99, "phase": "EXECUTE"}), encoding="utf-8"
        )
        self.assertEqual(store_mod.load_state(self.base, "lama")["phase"], "IDLE")

    def test_sanitize_rejects_traversal(self):
        for bad in ("../x", "a/b", "..", "a b", "x" * 129, "sesi;rm"):
            with self.assertRaises(ValueError, msg=bad):
                store_mod.sanitize_session_id(bad)
        self.assertEqual(store_mod.sanitize_session_id("local-70890b"), "local-70890b")
        self.assertEqual(store_mod.sanitize_session_id(""), "")
        self.assertEqual(store_mod.sanitize_session_id("a.b_c-D9"), "a.b_c-D9")

    def test_history_append_read_limit(self):
        for i in range(5):
            store_mod.append_transition(self.base, "s1", "IDLE", "COLLECT", f"e{i}")
        rows = store_mod.read_history(self.base, "s1", limit=10)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[-1]["event"], "e4")
        self.assertEqual(rows[-1]["from"], "IDLE")
        self.assertEqual(rows[-1]["to"], "COLLECT")
        self.assertEqual(len(store_mod.read_history(self.base, "s1", limit=2)), 2)
        self.assertEqual(store_mod.read_history(self.base, "tidak-ada"), [])

    def test_save_is_atomic_replace(self):
        # Write twice; final content must intact (not half).
        state = store_mod.fresh_state("s1")
        store_mod.save_state(self.base, "s1", state)
        state["phase"] = "PLAN"
        store_mod.save_state(self.base, "s1", state)
        self.assertEqual(store_mod.load_state(self.base, "s1")["phase"], "PLAN")


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.data = self.tmp / "data"

    def _core(self, sid="s1"):
        return core_mod.Core(self.tmp, session_id=sid, data_dir=self.data)

    def test_fresh_is_idle_memory_only_without_session(self):
        core = core_mod.Core(self.tmp, session_id="", data_dir=self.data)
        self.assertEqual(core.phase, "IDLE")
        self.assertTrue(core.memory_only)
        ok, err = core.set_phase("COLLECT")
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(core.phase, "COLLECT")
        # Without session: there is no file that is written.
        self.assertFalse((self.data / "state").exists())

    def test_full_walk_persists(self):
        core = self._core()
        for nxt in ["COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT", "IDLE"]:
            ok, err = core.set_phase(nxt, reason="uji")
            self.assertTrue(ok, err)
            self.assertEqual(core.phase, nxt)
        self.assertEqual(core.transition_count, 6)
        # Instance new restore phase (IDLE) + count.
        core2 = self._core()
        self.assertEqual(core2.phase, "IDLE")
        self.assertEqual(core2.transition_count, 6)
        history = core2.status(limit=10)["history"]
        self.assertEqual(len(history), 6)
        self.assertEqual(history[0]["from"], "IDLE")
        self.assertEqual(history[-1]["to"], "IDLE")

    def test_illegal_set_rejected_phase_unchanged(self):
        core = self._core()
        ok, err = core.set_phase("EXECUTE")
        self.assertFalse(ok)
        self.assertIn("is not allowed", err)
        self.assertEqual(core.phase, "IDLE")
        self.assertEqual(core.transition_count, 0)

    def test_set_task_and_limits(self):
        core = self._core()
        ok, err = core.set_task("ringkas tugas uji")
        self.assertTrue(ok)
        self.assertEqual(core.task, "ringkas tugas uji")
        ok, err = core.set_task("x" * 501)
        self.assertFalse(ok)
        self.assertIn("500", err)
        self.assertEqual(core.task, "ringkas tugas uji")  # unchanged
        ok, _ = core.set_task("")
        self.assertTrue(ok)
        self.assertEqual(core.task, "")

    def test_render_context(self):
        core = self._core()
        self.assertIsNone(core.render_context())  # IDLE: frugal, without line
        core.set_phase("COLLECT")
        text = core.render_context()
        self.assertIn("COLLECT", text)
        self.assertIn("[mayo-core]", text)
        self.assertNotIn("Active task", text)
        core.set_task("cari X")
        self.assertIn("Active task: cari X", core.render_context())
        for nxt in ("PLAN", "EXECUTE", "VERIFY"):
            ok, err = core.set_phase(nxt)
            self.assertTrue(ok, err)
        self.assertIn("retract", core.render_context())

    def test_auto_events(self):
        core = self._core()
        self.assertTrue(core.on_user_message("tolong cari X"))
        self.assertEqual(core.phase, "COLLECT")
        self.assertFalse(core.on_user_message("pesan kedua"))
        core.set_phase("PLAN")
        core.set_phase("EXECUTE")
        core.set_phase("VERIFY")
        core.set_phase("REPORT")
        self.assertTrue(core.on_turn_finalized())
        self.assertEqual(core.phase, "IDLE")
        self.assertFalse(core.on_turn_finalized())

    def test_sessions_isolated(self):
        a = self._core("a")
        b = self._core("b")
        a.set_phase("COLLECT")
        a.set_task("tugas A")
        self.assertEqual(b.phase, "IDLE")
        self.assertEqual(b.task, "")
        self.assertEqual(self._core("a").phase, "COLLECT")

    def test_status_shape(self):
        core = self._core()
        core.set_phase("COLLECT")
        core.set_task("tugas uji")
        status = core.status(limit=3)
        self.assertTrue(status["ok"])
        self.assertEqual(status["version"], core_mod.PLUGIN_VERSION)
        self.assertEqual(status["phase"], "COLLECT")
        self.assertEqual(status["allowed_next"], ["PLAN", "IDLE"])
        self.assertEqual(status["task"], "tugas uji")
        self.assertEqual(status["transitions"], 1)
        self.assertEqual(len(status["history"]), 1)
        self.assertFalse(status["memory_only"])

    def test_bad_session_id_raises(self):
        with self.assertRaises(ValueError):
            core_mod.Core(self.tmp, session_id="../x", data_dir=self.data)


class HooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_pre_llm_idle_message_goes_collect_with_context(self):
        out = hooks_mod.on_pre_llm_call(
            self.tmp, session_id="s1", user_message="tolong riset X"
        )
        self.assertIsNotNone(out)
        self.assertIn("COLLECT", out["context"])
        # Phase stored: next call without message stay COLLECT.
        out2 = hooks_mod.on_pre_llm_call(self.tmp, session_id="s1", user_message="")
        self.assertIsNotNone(out2)
        self.assertIn("COLLECT", out2["context"])

    def test_pre_llm_idle_empty_is_none(self):
        # D10: persona always injected per-turn, become context not
        # ever None; that must absent in Idle-empty is block
        # phase/task.
        out = hooks_mod.on_pre_llm_call(self.tmp, session_id="s2", user_message="  ")
        self.assertIsNotNone(out)
        assert out is not None
        self.assertIn("[mayo-identity]", out["context"])
        self.assertNotIn("COLLECT", out["context"])

    def test_pre_llm_execute_phase_context(self):
        core = core_mod.Core(self.tmp, session_id="s3", data_dir=self.tmp / "data")
        core.set_phase("COLLECT")
        core.set_phase("PLAN")
        core.set_phase("EXECUTE")
        core.set_task("bangun Y")
        out = hooks_mod.on_pre_llm_call(
            self.tmp, session_id="s3", user_message="lanjut"
        )
        self.assertIn("EXECUTE", out["context"])
        self.assertIn("Active task: bangun Y", out["context"])

    def test_post_llm_report_to_idle(self):
        core = core_mod.Core(self.tmp, session_id="s4", data_dir=self.tmp / "data")
        for nxt in ["COLLECT", "PLAN", "EXECUTE", "VERIFY", "REPORT"]:
            core.set_phase(nxt)
        hooks_mod.on_post_llm_call(self.tmp, session_id="s4")
        self.assertEqual(
            core_mod.Core(self.tmp, session_id="s4", data_dir=self.tmp / "data").phase,
            "IDLE",
        )

    def test_session_start_restores_no_raise(self):
        core = core_mod.Core(self.tmp, session_id="s5", data_dir=self.tmp / "data")
        core.set_phase("COLLECT")
        hooks_mod.on_session_start(self.tmp, session_id="s5")  # not raise
        self.assertEqual(
            core_mod.Core(self.tmp, session_id="s5", data_dir=self.tmp / "data").phase,
            "COLLECT",
        )

    def test_session_end_noop(self):
        self.assertIsNone(hooks_mod.on_session_end(self.tmp, session_id="s6"))

    def test_hooks_fail_soft_on_broken_plugin_dir(self):
        broken = self.tmp / "file-bukan-dir"
        broken.write_text("x", encoding="utf-8")
        bad_dir = broken / "sub"  # mkdir below file -> fail
        self.assertIsNone(
            hooks_mod.on_pre_llm_call(bad_dir, session_id="s", user_message="hi")
        )
        hooks_mod.on_session_start(bad_dir, session_id="s")  # not raise
        hooks_mod.on_post_llm_call(bad_dir, session_id="s")  # not raise


class ToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)
        self.handlers = tools_mod.make_handlers(self.tmp)

    def _call(self, name, params, **kwargs):
        return json.loads(self.handlers[name](params, **kwargs))

    def test_phase_get_set(self):
        out = self._call("core_phase", {"action": "get"}, session_id="t1")
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "IDLE")
        out = self._call(
            "core_phase", {"action": "set", "phase": "collect"}, session_id="t1"
        )
        self.assertTrue(out["ok"])  # case-insensitive
        self.assertEqual(out["phase"], "COLLECT")
        out = self._call("core_phase", {"action": "get"}, session_id="t1")
        self.assertEqual(out["phase"], "COLLECT")

    def test_phase_illegal(self):
        out = self._call(
            "core_phase", {"action": "set", "phase": "EXECUTE"}, session_id="t2"
        )
        self.assertFalse(out["ok"])
        self.assertIn("is not allowed", out["error"])
        out = self._call("core_phase", {"action": "set"}, session_id="t2")
        self.assertFalse(out["ok"])
        out = self._call("core_phase", {"action": "bogus"}, session_id="t2")
        self.assertFalse(out["ok"])

    def test_phase_session_id_from_params(self):
        out = self._call(
            "core_phase", {"action": "set", "phase": "COLLECT", "session_id": "p1"}
        )
        self.assertTrue(out["ok"])
        out = self._call("core_phase", {"action": "get", "session_id": "p1"})
        self.assertEqual(out["phase"], "COLLECT")

    def test_task_get_set_clear(self):
        out = self._call(
            "core_task", {"action": "set", "summary": "tugas T"}, session_id="t3"
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["task"], "tugas T")
        out = self._call("core_task", {"action": "get"}, session_id="t3")
        self.assertEqual(out["task"], "tugas T")
        out = self._call("core_task", {"action": "clear"}, session_id="t3")
        self.assertTrue(out["ok"])
        self.assertEqual(out["task"], "")

    def test_task_too_long_and_empty(self):
        out = self._call(
            "core_task", {"action": "set", "summary": "x" * 501}, session_id="t4"
        )
        self.assertFalse(out["ok"])
        out = self._call(
            "core_task", {"action": "set", "summary": "   "}, session_id="t4"
        )
        self.assertFalse(out["ok"])
        out = self._call("core_task", {"action": "bogus"}, session_id="t4")
        self.assertFalse(out["ok"])

    def test_status(self):
        self._call("core_phase", {"action": "set", "phase": "COLLECT"}, session_id="t5")
        out = self._call("core_status", {"limit": 5}, session_id="t5")
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(len(out["history"]), 1)
        out = self._call("core_status", {"limit": 999}, session_id="t5")
        self.assertEqual(len(out["history"]), 1)  # limit clamped to 50

    def test_memory_only_without_session(self):
        out = self._call("core_phase", {"action": "set", "phase": "COLLECT"})
        self.assertTrue(out["ok"])
        out = self._call("core_status", {})
        self.assertTrue(out["memory_only"])


class RegisterSmokeTest(unittest.TestCase):
    """register() with ctx fake — surface Hermes without Hermes."""

    class _Manifest:
        def __init__(self, path):
            self.path = str(path)

    class _Ctx:
        def __init__(self, plugin_dir):
            self.manifest = RegisterSmokeTest._Manifest(plugin_dir)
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

    def test_registered_surface(self):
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
        for name, (toolset, schema, _handler) in self.ctx.tools.items():
            self.assertEqual(toolset, "mayo-core")
            self.assertEqual(schema["name"], name)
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
        self.assertEqual(set(self.ctx.sections), {"mayo-core-phase"})
        anchor = self.ctx.sections["mayo-core-phase"]
        self.assertLessEqual(len(anchor), 4000)
        self.assertEqual(anchor, phases_mod.CORE_ANCHOR)
        self.assertIn("core", self.ctx.commands)

    def test_registered_hook_end_to_end(self):
        out = self.ctx.hooks["pre_llm_call"](
            session_id="r1", user_message="tolong bantu X", turn_id="t1"
        )
        self.assertIsNotNone(out)
        self.assertIn("COLLECT", out["context"])

    def test_registered_tool_end_to_end(self):
        _toolset, _schema, handler = self.ctx.tools["core_phase"]
        out = json.loads(
            handler({"action": "set", "phase": "COLLECT"}, session_id="r2")
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["phase"], "COLLECT")

    def test_registered_slash_core(self):
        handler, _desc = self.ctx.commands["core"]
        text = handler("r3")
        self.assertIn("mayo-core 0.3.1", text)
        self.assertIn("IDLE", text)


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk_tmp(self)

    def test_validate_ok_in_process(self):
        sys.path.insert(0, str(_PLUGIN_SRC))
        import cli as cli_mod

        self.assertEqual(cli_mod.main(["validate"]), 0)

    def test_cli_status_as_script(self):
        data = self.tmp / "data"
        core = core_mod.Core(self.tmp, session_id="c1", data_dir=data)
        core.set_phase("COLLECT")
        core.set_task("tugas CLI")
        proc = subprocess.run(
            [
                sys.executable,
                str(_PLUGIN_SRC / "cli.py"),
                "status",
                "--session-id",
                "c1",
                "--data-dir",
                str(data),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["phase"], "COLLECT")
        self.assertEqual(out["task"], "tugas CLI")

    def test_cli_validate_as_script(self):
        proc = subprocess.run(
            [sys.executable, str(_PLUGIN_SRC / "cli.py"), "validate"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("validate OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()

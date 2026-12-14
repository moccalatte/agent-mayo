"""Standalone tests for mayo-executor logic (no Hermes needed).

Run: python3 tests/test_executor.py
Uses a temp dir for the SQLite DB and GATES.md files. The GoalManager
coupling is expected to report 'unavailable' outside Hermes — the test
asserts the plugin-side behaviour still works (fail-soft).
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import importlib.util
import types

# The plugin is loaded by Hermes as a package (hermes_plugins.<slug>), so
# its modules use relative imports. Mirror that here: build a synthetic
# package and load each module into it.
_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg"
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
_gates_m = _load("gates")
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_hooks_m = _load("hooks")
_tools_m = _load("tools")
_tokens_m = _load("confirm_tokens")  # alur token

Settings = _config.Settings
Store = _store_m.Store
build_gates_md = _gates_m.build_gates_md
check_gates_file = _gates_m.check_gates_file
parse_gates_md = _gates_m.parse_gates_md
Executor = _executor_m.Executor
claims_completion = _executor_m.claims_completion
Watchdog = _watchdog_m.Watchdog
args_signature = _watchdog_m.args_signature
Hooks = _hooks_m.Hooks

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-exec-test-"))
    db = tmp / "test.db"
    store = Store(db_path=str(db))
    settings = Settings(
        overrides={
            "modules.goal": True,
            "modules.watchdog": True,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "watchdog.soft_after_stale": 2,
            "watchdog.hard_after_stale": 4,
            "watchdog.deadman_seconds": 1800,
            "watchdog.breaker_after_identical_failures": 3,
            "handoff.ttl_seconds": 1800,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)

    # Patch task_dir to tmp so tests don't touch the plugin data dir.
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )

    # --- 1. persistence gate: refused without override -------------------
    s_no_override = Settings(
        overrides={"gates.require_f3": True, "gates.f3_test_override": False}
    )
    ex_gated = Executor(settings=s_no_override, store=store, ctx=None)
    r = ex_gated.start_task("should be refused", session_id="sess-gate")
    check(
        "gate refuses persistence without mayo-observe and without override",
        r.get("ok") is False and "gated" in r.get("error", ""),
        json.dumps(r)[:200],
    )
    refused = [
        e for e in store.ledger_tail(limit=5) if e["kind"] == "persistence_refused"
    ]
    check("refusal is recorded in the audit ledger", len(refused) == 1)

    # --- 2. task start (override on) --------------------------------------
    r = ex.start_task(
        "Write a 3-section research note about X",
        session_id="sess-1",
        phases=["research", "draft", "verify"],
        verification="note file exists, non-empty, 3 sections",
        request_id="req-001",
        evidence_paths=[str(tmp / "note.md")],
    )
    check(
        "task_start ok under F3 test override", r.get("ok") is True, json.dumps(r)[:300]
    )
    check(
        "goal backend reported unavailable outside Hermes (fail-soft)",
        r.get("goal_backend", "").startswith("unavailable"),
        r.get("goal_backend", ""),
    )
    task_id = r["task_id"]
    check("GATES.md written", Path(r["gates_path"]).is_file(), r.get("gates_path", ""))
    gates_text = Path(r["gates_path"]).read_text()
    check("GATES.md parses to 1 gate", len(parse_gates_md(gates_text)) == 1)

    # dedup: same request_id resumes, does not duplicate
    r2 = ex.start_task(
        "Write a 3-section research note about X",
        session_id="sess-1",
        request_id="req-001",
    )
    check(
        "dedup request_id resumes existing task",
        r2.get("ok") is True and r2.get("dedup") is True and r2["task_id"] == task_id,
    )

    # --- 3. gates: fail then pass -----------------------------------------
    ok, results = check_gates_file(r["gates_path"])
    check("gate FAILs while evidence file is missing", ok is False)
    # evidence content must be substantive + unique per task.
    (tmp / "note.md").write_text(
        "# Catatan riset X\n\nBagian A: latar belakang. Bagian B: temuan. "
        "Bagian C: kesimpulan.\n"
    )
    ok, results = check_gates_file(r["gates_path"])
    check("gate PASSes once evidence file exists", ok is True)

    # gates_check.py standalone exit codes
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parent.parent / "gates_check.py"),
            r["gates_path"],
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py exits 0 when all gates pass",
        proc.returncode == 0,
        proc.stdout[-200:],
    )
    (tmp / "note.md").unlink()
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parent.parent / "gates_check.py"),
            r["gates_path"],
        ],
        capture_output=True,
        text=True,
    )
    check("gates_check.py exits 1 when a gate fails", proc.returncode == 1)

    # contains: EXPECT
    g2 = build_gates_md(
        "t-x",
        "obj",
        [{"name": "has word", "check": "echo hello world", "expect": "contains:world"}],
    )
    p2 = tmp / "G2.md"
    p2.write_text(g2)
    ok, _ = check_gates_file(p2)
    check("EXPECT contains: works", ok is True)

    # --- 4. checkpoint + complete -----------------------------------------
    # content rewritten DIFFERENTLY from the first write — the same
    # bytes across tasks are refused as a copy.
    (tmp / "note.md").write_text(
        "# Catatan riset X, revisi\n\nBagian A: latar belakang baru. "
        "Bagian B: temuan baru. Bagian C: kesimpulan baru.\n"
    )
    c = ex.checkpoint(
        task_id,
        phase="research",
        note="gathered sources",
        evidence=str(tmp / "note.md"),
    )
    check("checkpoint ok", c.get("ok") is True)
    phases = store.get_phases(task_id)
    check("phase recorded as done", phases and phases[0]["status"] == "done")
    done = ex.complete(task_id, evidence=str(tmp / "note.md"))
    check(
        "complete ok once gates pass",
        done.get("ok") is True and done.get("terminal_state") == "verified_completion",
        json.dumps(done)[:200],
    )

    # complete must refuse while gates fail
    r3 = ex.start_task(
        "Second task",
        session_id="sess-1",
        request_id="req-002",
        evidence_paths=[str(tmp / "missing.md")],
    )
    t3 = r3["task_id"]
    done3 = ex.complete(t3)
    check(
        "complete REFUSES while gates fail",
        done3.get("ok") is False and "gates failing" in done3.get("error", ""),
    )

    # --- 4b. mayo_task_complete tool wrapper --------------------------------
    # Operator regression (test A): Executor.complete existed but was
    # not exposed as a tool, so a finished task could not be closed.
    _handlers = _tools_m.make_handlers(ex, wd)
    check(
        "mayo_task_complete tool registered",
        "mayo_task_complete" in _tools_m.SCHEMAS and "mayo_task_complete" in _handlers,
    )
    _r4 = ex.start_task(
        "Tool-complete task",
        session_id="sess-1",
        request_id="req-101",
        evidence_paths=[str(tmp / "note.md")],
    )
    _t4 = _r4["task_id"]
    (tmp / "note.md").write_text(
        "# Catatan tool-complete\n\nTiga bagian sudah ditulis dan "
        "diverifikasi untuk tugas ini.\n"
    )
    _done4 = json.loads(
        _handlers["mayo_task_complete"](
            {"task_id": _t4, "evidence": "note.md exists, 3 sections"},
            # a tool call WITHOUT session_id is now
            # refused as an unknown agent session — the handler must
            # pass the owner session like a real agent call.
            session_id="sess-1",
        )
    )
    check(
        "mayo_task_complete tool closes task once gates pass",
        _done4.get("ok") is True
        and _done4.get("terminal_state") == "verified_completion",
        json.dumps(_done4)[:200],
    )
    check(
        "store status done after tool complete", store.get_task(_t4)["status"] == "done"
    )
    _r5 = ex.start_task(
        "Tool-complete refuse task",
        session_id="sess-1",
        request_id="req-102",
        evidence_paths=[str(tmp / "missing2.md")],
    )
    _done5 = json.loads(_handlers["mayo_task_complete"]({"task_id": _r5["task_id"]}))
    check(
        "mayo_task_complete tool REFUSES while gates fail",
        _done5.get("ok") is False,
        json.dumps(_done5)[:200],
    )

    # --- 4c. hardening: complete without a checkpoint is refused
    # when the only gate is the default "task recorded a checkpoint".
    r_nc = ex.start_task("No-evidence task", session_id="sess-1", request_id="req-103")
    t_nc = r_nc["task_id"]
    done_nc = ex.complete(t_nc)
    check(
        "complete REFUSES a no-evidence task with zero checkpoints",
        done_nc.get("ok") is False and "checkpoint" in done_nc.get("error", ""),
        json.dumps(done_nc)[:200],
    )
    ex.checkpoint(t_nc, phase="only", note="satu langkah kerja", evidence="chat")
    done_nc2 = ex.complete(t_nc, evidence="satu checkpoint berbukti")
    check(
        "complete ok once a checkpoint is recorded (reconciled)",
        done_nc2.get("ok") is True
        and done_nc2.get("terminal_state") == "reconciled_completion",
        json.dumps(done_nc2)[:200],
    )

    # --- 5. abandon (honest) ----------------------------------------------
    ab = ex.abandon(
        t3,
        reason="source site blocks all access; need credentials",
        gate="evidence exists",
    )
    check(
        "abandon ends as partial_execution",
        ab.get("ok") is True and ab.get("terminal_state") == "partial_execution",
    )
    t3row = store.get_task(t3)
    check("abandoned task status stored", t3row["status"] == "abandoned")

    # --- 5b. hardening: complete on a terminal task refused.
    done_ab = ex.complete(t3)
    check(
        "complete REFUSES an abandoned task",
        done_ab.get("ok") is False and "already abandoned" in done_ab.get("error", ""),
        json.dumps(done_ab)[:200],
    )
    done_again = ex.complete(task_id)
    check(
        "complete REFUSES an already-done task",
        done_again.get("ok") is False and "already done" in done_again.get("error", ""),
        json.dumps(done_again)[:200],
    )
    check(
        "abandoned task still abandoned after refused complete",
        store.get_task(t3)["status"] == "abandoned"
        and store.get_task(t3)["terminal_state"] == "partial_execution",
    )

    # --- 5c. (the user's decision opsi (a)): complete
    # marks the built-in goal done. Fake hermes_cli.goals injected into
    # sys.modules — the executor imports it lazily inside the methods,
    # so the fake drives the real _set/_mark paths without Hermes.
    _fake_goals_state = {}

    class _FakeGoalState:
        def __init__(self):
            self.status = "active"
            self.gates = []
            self.last_reason = None

    class _FakeGoalContract:
        def __init__(
            self,
            outcome="",
            verification="",
            constraints="",
            boundaries="",
            stop_when="",
        ):
            self.outcome = outcome
            self.verification = verification
            self.constraints = constraints
            self.boundaries = boundaries
            self.stop_when = stop_when

    class _FakeGoalManager:
        instances = {}

        def __init__(self, session_id):
            self.session_id = session_id
            _FakeGoalManager.instances[session_id] = self
            self.mark_done_calls = []

        @property
        def state(self):
            return _fake_goals_state.get(self.session_id)

        def has_goal(self):
            # Mirror the real GoalManager: a done goal no longer
            # counts as a standing goal (status in active/paused only).
            st = _fake_goals_state.get(self.session_id)
            return st is not None and st.status in {"active", "paused"}

        def set(self, objective, max_turns=20, contract=None):
            st = _FakeGoalState()
            _fake_goals_state[self.session_id] = st
            return st

        def add_gate(self, command, timeout_seconds=None, max_retries=None):
            _fake_goals_state[self.session_id].gates.append(command)

        def pause(self, reason=""):
            _fake_goals_state[self.session_id].status = "paused"

        def resume(self, reset_budget=True):
            _fake_goals_state[self.session_id].status = "active"

        def mark_done(self, reason):
            _fake_goals_state[self.session_id].status = "done"
            _fake_goals_state[self.session_id].last_reason = reason
            self.mark_done_calls.append(reason)

    _fake_goals_mod = types.ModuleType("hermes_cli.goals")
    _fake_goals_mod.GoalContract = _FakeGoalContract
    _fake_goals_mod.GoalManager = _FakeGoalManager
    _fake_hermes_pkg = types.ModuleType("hermes_cli")
    _fake_hermes_pkg.__path__ = []
    _fake_hermes_pkg.goals = _fake_goals_mod
    sys.modules["hermes_cli"] = _fake_hermes_pkg
    sys.modules["hermes_cli.goals"] = _fake_goals_mod

    # (a) goal di-mark done saat complete lolos gates.
    (tmp / "r24.md").write_text("# Bukti\n\nTiga kalimat bukti kerja.\n")
    r24 = ex.start_task(
        "task",
        session_id="sess-r24",
        request_id="req-r24-1",
        evidence_paths=[str(tmp / "r24.md")],
    )
    t24 = r24["task_id"]
    check(
        "start_task sets the (fake) goal backend",
        r24.get("goal_backend") == "set",
        json.dumps(r24)[:200],
    )
    ex.checkpoint(t24, phase="only", note="kerja r24", evidence=str(tmp / "r24.md"))
    done24 = ex.complete(t24, evidence="gates lolos; r24.md terverifikasi")
    check(
        "complete ok + goal_backend done",
        done24.get("ok") is True
        and done24.get("terminal_state") == "verified_completion"
        and done24.get("goal_backend") == "done",
        json.dumps(done24)[:200],
    )
    _gm24 = _FakeGoalManager.instances["sess-r24"]
    check(
        "fake GoalManager.mark_done called once with the task id",
        len(_gm24.mark_done_calls) == 1 and t24 in _gm24.mark_done_calls[0],
        json.dumps(_gm24.mark_done_calls),
    )
    check(
        "fake goal status done after complete",
        _fake_goals_state["sess-r24"].status == "done",
    )
    check(
        "store keeps goal_backend=done on the task row",
        store.get_task(t24)["goal_backend"] == "done",
    )

    # (b) the seal stands: gates fail -> complete refused AND
    # mark_done NOT called (the goal must not finish first).
    r24b = ex.start_task(
        "failing task",
        session_id="sess-r24b",
        request_id="req-r24-2",
        evidence_paths=[str(tmp / "r24-missing.md")],
    )
    t24b = r24b["task_id"]
    _calls_before = len(_FakeGoalManager.instances["sess-r24b"].mark_done_calls)
    done24b = ex.complete(t24b, evidence="coba complete padahal gates gagal")
    check(
        "complete REFUSES while gates fail (seal intact)",
        done24b.get("ok") is False,
        json.dumps(done24b)[:200],
    )
    check(
        "mark_done NOT called when gates fail",
        len(_FakeGoalManager.instances["sess-r24b"].mark_done_calls) == _calls_before,
    )

    # (c) goal hilang di tengah jalan (mis. /goal clear eksternal) ->
    # complete still ok, fail-soft.
    (tmp / "r24c.md").write_text("# Bukti C\n\nTiga kalimat bukti kerja.\n")
    r24c = ex.start_task(
        "no-goal task",
        session_id="sess-r24c",
        request_id="req-r24-3",
        evidence_paths=[str(tmp / "r24c.md")],
    )
    t24c = r24c["task_id"]
    ex.checkpoint(t24c, phase="only", note="kerja r24c", evidence=str(tmp / "r24c.md"))
    _fake_goals_state.pop("sess-r24c")  # goal gone before complete
    done24c = ex.complete(t24c, evidence="gates lolos; r24c.md terverifikasi")
    check(
        "complete ok with no goal (fail-soft)",
        done24c.get("ok") is True
        and done24c.get("goal_backend") == "no goal to mark done",
        json.dumps(done24c)[:200],
    )

    # (d) hermes_cli absent entirely -> complete still ok,
    # fail-soft like pause/resume outside Hermes.
    del sys.modules["hermes_cli"]
    del sys.modules["hermes_cli.goals"]
    (tmp / "r24d.md").write_text("# Bukti D\n\nTiga kalimat bukti kerja.\n")
    r24d = ex.start_task(
        "no-import task",
        session_id="sess-r24d",
        request_id="req-r24-4",
        evidence_paths=[str(tmp / "r24d.md")],
    )
    t24d = r24d["task_id"]
    check(
        "start_task fail-soft without hermes_cli",
        r24d.get("goal_backend", "").startswith("unavailable"),
        r24d.get("goal_backend", ""),
    )
    ex.checkpoint(t24d, phase="only", note="kerja r24d", evidence=str(tmp / "r24d.md"))
    done24d = ex.complete(t24d, evidence="gates lolos; r24d.md terverifikasi")
    check(
        "complete ok without hermes_cli (fail-soft)",
        done24d.get("ok") is True
        and done24d.get("goal_backend", "").startswith("unavailable"),
        json.dumps(done24d)[:200],
    )

    # --- 6. handoff ack -----------------------------------------------------
    r4 = ex.start_task("Handoff task", session_id="sess-1", request_id="req-003")
    t4 = r4["task_id"]
    h = ex.handoff(t4, "mayo-memory", "research done, draft remains; state in ledger")
    check("handoff created pending", h.get("ok") is True and h.get("handoff_id"))
    pend = store.pending_handoffs(t4)
    check("handoff listed pending", len(pend) == 1)
    ack = ex.handoff_ack(h["handoff_id"], note="received, resuming draft")
    check("handoff ack ok", ack.get("ok") is True)
    check("no pending handoffs after ack", store.pending_handoffs(t4) == [])

    # --- 7. watchdog: stale -> soft -> hard --------------------------------
    r5 = ex.start_task("Watchdog task", session_id="sess-2", request_id="req-004")
    t5 = r5["task_id"]
    rep = wd.evaluate(task_id=t5)
    check(
        "watchdog tick 1: stale=1, no escalation",
        rep["tasks"][0]["stale_count"] == 1 and rep["tasks"][0]["escalation"] == "none",
    )
    rep = wd.evaluate(task_id=t5)
    check(
        "watchdog tick 2: soft escalation",
        rep["tasks"][0]["stale_count"] == 2 and rep["tasks"][0]["escalation"] == "soft",
    )
    ex.checkpoint(
        t5, phase="research", note="found a source", evidence="http://example.invalid/x"
    )
    rep = wd.evaluate(task_id=t5)
    check(
        "evidence resets stale counter",
        rep["tasks"][0]["stale_count"] == 0,
        json.dumps(rep["tasks"][0]),
    )
    for _ in range(4):
        rep = wd.evaluate(task_id=t5)
    check(
        "watchdog tick 4 stale: hard escalation + blocked",
        rep["tasks"][0]["escalation"] == "hard"
        and store.get_task(t5)["status"] == "blocked",
    )

    # --- 8. circuit breaker --------------------------------------------------
    r6 = ex.start_task("Breaker task", session_id="sess-3", request_id="req-005")
    t6 = r6["task_id"]
    args = {"command": "curl http://example.invalid/x"}
    for _i in range(3):
        tripped = wd.note_tool_result(t6, "terminal", args, ok=False)
    check("breaker trips after 3 identical failures", tripped is True)
    check(
        "breaker blocks the identical call",
        wd.breaker_blocks(t6, "terminal", args) is True,
    )
    check(
        "breaker does NOT block a different call",
        wd.breaker_blocks(t6, "terminal", {"command": "curl http://other.invalid/y"})
        is False,
    )
    check(
        "args_signature stable for identical args",
        args_signature("terminal", args) == args_signature("terminal", dict(args)),
    )
    ex.checkpoint(t6, phase="research", note="pivoted to another source")
    check("checkpoint resets breaker", wd.breaker_blocks(t6, "terminal", args) is False)

    # --- 9. hooks: intake protocol -------------------------------------------
    inj = hooks.pre_llm_call(
        session_id="sess-new",
        user_message=(
            "Tolong riset topik A, lalu tulis ringkasan 3 bagian, kemudian revisi "
            "dan simpan sebagai file. Saya butuh ini lengkap dengan sumber."
        ),
        is_first_turn=True,
    )
    check(
        "pre_llm_call injects protocol for a complex first message",
        inj is not None and "mayo_task_start" in inj.get("context", ""),
        str(inj)[:120],
    )
    inj2 = hooks.pre_llm_call(
        session_id="sess-new", user_message="berapa harga kopi?", is_first_turn=True
    )
    check(
        "pre_llm_call for a trivial message carries no protocol block",
        inj2 is None or "mayo_task_start" not in inj2.get("context", ""),
    )
    # Fresh empty store: a trivial first message stays fully silent.
    store_empty = Store(db_path=str(tmp / "empty.db"))
    hooks_empty = Hooks(
        Executor(settings=settings, store=store_empty, ctx=None),
        Watchdog(settings, store=store_empty),
        settings,
    )
    inj2b = hooks_empty.pre_llm_call(
        session_id="sess-new", user_message="berapa harga kopi?", is_first_turn=True
    )
    check(
        "pre_llm_call stays silent for a trivial message (empty store)", inj2b is None
    )
    inj3 = hooks.pre_llm_call(
        session_id="sess-1", user_message="lanjutkan", is_first_turn=False
    )
    check("pre_llm_call silent when no active task and message trivial", inj3 is None)

    # --- 10. hooks: receipt gate (pre_verify) --------------------------------
    r7 = ex.start_task(
        "Receipt task",
        session_id="sess-4",
        request_id="req-006",
        evidence_paths=[str(tmp / "never-created.md")],
    )
    t7 = r7["task_id"]
    verdict = hooks.pre_verify(
        session_id="sess-4",
        final_response="Selesai! Semua sudah lengkap.",
        attempt=0,
        changed_paths=["note.md"],
    )
    check(
        "pre_verify CONTINUES a completion claim with failing gates",
        verdict is not None and verdict.get("action") == "continue",
        str(verdict)[:160],
    )
    verdict2 = hooks.pre_verify(
        session_id="sess-4",
        final_response="Selesai! Semua sudah lengkap.",
        attempt=1,
        changed_paths=["note.md"],
    )
    check("pre_verify one-shot: attempt=1 lets the turn finish", verdict2 is None)
    verdict3 = hooks.pre_verify(
        session_id="sess-4",
        final_response="Masih mengerjakan bagian kedua.",
        attempt=0,
        changed_paths=["note.md"],
    )
    check("pre_verify silent when no completion claim", verdict3 is None)

    # post_llm_call audit: claim without evidence -> ledger receipt_retracted
    hooks.post_llm_call(session_id="sess-4", assistant_response="Done, task selesai.")
    kinds = [e["kind"] for e in store.ledger_tail(t7, limit=5)]
    check(
        "post_llm_call audits a baseless completion claim",
        "receipt_retracted" in kinds,
        str(kinds),
    )
    # next turn: retraction notice injected
    inj4 = hooks.pre_llm_call(
        session_id="sess-4", user_message="lanjutkan", is_first_turn=False
    )
    check(
        "pre_llm_call injects RETRACTED notice after a baseless claim",
        inj4 is not None and "RETRACTED" in inj4.get("context", ""),
        str(inj4)[:140],
    )

    # --- 11. hooks: breaker block via pre_tool_call ---------------------------
    r8 = ex.start_task("Hook breaker task", session_id="sess-5", request_id="req-007")
    t8 = r8["task_id"]
    for _ in range(3):
        wd.note_tool_result(t8, "terminal", {"command": "false"}, ok=False)
    block = hooks.pre_tool_call(
        tool_name="terminal",
        args={"command": "false"},
        task_id="sess-5",
        session_id="sess-5",
    )
    check(
        "pre_tool_call BLOCKS a breaker-tripped identical call",
        block is not None and block.get("action") == "block",
        str(block)[:140],
    )

    # --- 12. ledger hash chain -------------------------------------------------
    ok, n, bad = store.ledger_verify()
    check(f"ledger hash chain verifies ({n} entries)", ok is True and bad is None)
    # tamper: break the chain, verify must catch it
    store.conn.execute("UPDATE ledger SET detail='tampered' WHERE seq=2")
    store.conn.commit()
    ok2, _, bad2 = store.ledger_verify()
    check("ledger verify CATCHES tampering", ok2 is False and bad2 is not None)

    # --- 13. claims_completion regex -------------------------------------------
    check(
        "claims_completion detects ID/EN claims",
        claims_completion("Selesai, sudah beres.") and claims_completion("Done!"),
    )
    check(
        "claims_completion ignores negated mentions",
        not claims_completion("Masih mengerjakan, belum selesai semua.")
        and not claims_completion("It is not done yet."),
    )

    # --- 14.: + single gate + ledger version -----------
    import hashlib as _hashlib

    # abandoning another session's task is refused without confirmation.
    _rL = ex.start_task("other-session task", session_id="sess-A", request_id="req-L4a")
    _tL = _rL["task_id"]
    _ab_other = ex.abandon(_tL, reason="tidak relevan", caller_session_id="sess-B")
    check(
        "abandoning another session's task REFUSED without confirmation",
        _ab_other.get("ok") is False
        and "another session" in _ab_other.get("error", ""),
        json.dumps(_ab_other)[:200],
    )
    check(
        "task stays active after the refusal",
        store.get_task(_tL)["status"] == "active",
    )
    _tail = store.ledger_tail(_tL, limit=5)
    check(
        "refusal recorded in the ledger (abandon_refused)",
        any(r["kind"] == "abandon_refused" for r in _tail),
    )
    # the confirm_other_session flag ALONE is no longer enough —
    # cross-session abandon needs a one-time confirm token (replay:
    # the agent self-confirming with just the flag). A token can only be
    # made by the operator (CLI); here minted straight from the token
    # module.
    _ab_flag_only = ex.abandon(
        _tL,
        reason="coba flag saja",
        caller_session_id="sess-B",
        confirm_other_session=True,
    )
    check(
        "flag alone WITHOUT a token REFUSED (0.1.6, replay K7d)",
        _ab_flag_only.get("ok") is False
        and "token" in _ab_flag_only.get("error", "").lower(),
    )
    _tok_L, _ = _tokens_m.mint_for_task(store, _tL)
    _ab_conf = ex.abandon(
        _tL,
        reason="user mengonfirmasi",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=_tok_L,
    )
    check(
        "abandoning another session OK after explicit confirmation + token",
        _ab_conf.get("ok") is True
        and _ab_conf.get("terminal_state") == "partial_execution",
    )
    _rL2 = ex.start_task("own-session task", session_id="sess-A", request_id="req-L4b")
    _ab_own = ex.abandon(_rL2["task_id"], reason="buntu", caller_session_id="sess-A")
    check("abandon task sesi sendiri tetap OK", _ab_own.get("ok") is True)
    _rL3 = ex.start_task("local-caller task", session_id="sess-A", request_id="req-L4c")
    _ab_local = ex.abandon(_rL3["task_id"], reason="cleanup operator")
    check(
        "abandon without a caller (local operator/CLI) still OK",
        _ab_local.get("ok") is True,
    )
    # via tool: handler meneruskan session pemanggil.
    _rL4 = ex.start_task("tool task", session_id="sess-A", request_id="req-L4d")
    _ab_tool = json.loads(
        _handlers["mayo_task_abandon"](
            {"task_id": _rL4["task_id"], "reason": "x"}, session_id="sess-B"
        )
    )
    check(
        "mayo_task_abandon tool refuses another session",
        _ab_tool.get("ok") is False,
        json.dumps(_ab_tool)[:200],
    )
    _ab_tool2 = json.loads(
        _handlers["mayo_task_abandon"](
            {
                "task_id": _rL4["task_id"],
                "reason": "user setuju",
                "confirm_other_session": True,
                "confirm_token": _tokens_m.mint_for_task(store, _rL4["task_id"])[0],
            },
            session_id="sess-B",
        )
    )
    check(
        "mayo_task_abandon tool OK with confirm_other_session + token",
        _ab_tool2.get("ok") is True,
    )
    # Single gate: evaluate_task_gates == complete (incl. the default-gate rule).
    # hardening 0.1.3: the count passed is checkpoints WITH evidence
    # (checkpoint_evidence_count).
    _rG = ex.start_task("Gate-single task", session_id="sess-1", request_id="req-G1")
    _tG = _rG["task_id"]
    _ev0, _res0, _err0 = _gates_m.evaluate_task_gates(
        store.get_task(_tG), store.checkpoint_evidence_count(_tG)
    )
    check(
        "gate tunggal: default gate + 0 checkpoint -> FAIL + entri A1",
        _ev0 is False
        and _err0 is None
        and any("needs >=1 checkpoint" in r["name"] for r in _res0),
    )
    _gc0 = json.loads(_handlers["mayo_gates_check"]({"task_id": _tG}))
    check(
        "single gate: mayo_gates_check agrees with complete()",
        _gc0.get("all_passed") is False
        and any("needs >=1 checkpoint" in r["name"] for r in _gc0.get("results", [])),
    )
    check(
        "gate tunggal: complete() menolak (sama seperti gates_check)",
        ex.complete(_tG).get("ok") is False,
    )
    ex.checkpoint(_tG, phase="only", note="kerja", evidence="chat")
    _ev1, _res1, _ = _gates_m.evaluate_task_gates(
        store.get_task(_tG), store.checkpoint_evidence_count(_tG)
    )
    check("gate tunggal: +1 checkpoint -> gates_check PASS", _ev1 is True)
    check(
        "single gate: complete() passes after a checkpoint",
        ex.complete(_tG, evidence="checkpoint berbukti").get("ok") is True,
    )
    # gates_check.py CLI: exit 1 without a checkpoint, exit 0 after.
    _rC = ex.start_task("Gate-CLI task", session_id="sess-1", request_id="req-G2")
    _tC = _rC["task_id"]
    _gp = store.get_task(_tC)["gates_path"]
    _cli0 = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            _gp,
            "--task-id",
            _tC,
            "--db",
            str(db),
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py CLI: exit 1 without a checkpoint",
        _cli0.returncode == 1 and "needs >=1 checkpoint" in _cli0.stdout,
        _cli0.stdout[-200:],
    )
    ex.checkpoint(_tC, phase="only", note="kerja", evidence="chat")
    _cli1 = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            _gp,
            "--task-id",
            _tC,
            "--db",
            str(db),
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py CLI: exit 0 after a checkpoint",
        _cli1.returncode == 0,
        _cli1.stdout[-200:],
    )
    _plain = tmp / "plain-GATES.md"
    _plain.write_text(
        _gates_m.build_gates_md(
            "t-x",
            "obj",
            [
                {
                    "name": "task recorded a checkpoint",
                    "check": "true",
                    "expect": "exit:0",
                }
            ],
        )
    )
    _cli2 = subprocess.run(
        [sys.executable, str(_PARENT / "gates_check.py"), str(_plain)],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py CLI: without a task id, A1 reported NOT EVALUATED",
        _cli2.returncode == 0 and "NOT EVALUATED" in _cli2.stdout,
    )
    # Plugin version in the executor ledger — in a NEW clean Store,
    # because above deliberately breaks the main store's chain (seq=2)
    # and does not
    # memulihkannya.
    _store2 = Store(db_path=str(tmp / "test2.db"))
    _store2.ledger_append(
        "k1", "d1", task_id="t-v", session_id="s-v", plugin_version="0.1.2"
    )
    _store2.ledger_append(
        "k2", "d2", task_id="t-v", session_id="s-v", plugin_version="0.1.2"
    )
    _rows = _store2.ledger_tail("t-v", limit=10)
    check(
        "ledger executor: baris baru mencatat versi plugin 0.1.2",
        len(_rows) == 2 and all(r.get("plugin_version") == "0.1.2" for r in _rows),
    )
    _ok_v, _n_v, _bad_v = _store2.ledger_verify()
    check(
        "executor ledger: verify OK with the version in the chain",
        _ok_v is True and _bad_v is None,
    )
    # Old rows without a version still verify (old payload).
    _prev = _store2.conn.execute(
        "SELECT hash FROM ledger ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    _seq = _store2.conn.execute("SELECT MAX(seq) FROM ledger").fetchone()[0] + 1
    _ts_old = 1796200000.0
    _h_old = _hashlib.sha256(
        f"{_prev}|{_seq}|{_ts_old:.6f}|old-kind|old-detail".encode()
    ).hexdigest()
    _store2.conn.execute(
        "INSERT INTO ledger (task_id, session_id, seq, ts, kind, detail,"
        " f3_override, prev_hash, hash, plugin_version)"
        " VALUES ('', '', ?, ?, 'old-kind', 'old-detail', 0, ?, ?, '')",
        (_seq, _ts_old, _prev, _h_old),
    )
    _store2.conn.commit()
    _ok_v2, _, _ = _store2.ledger_verify()
    check("executor ledger: old row without a version stays valid", _ok_v2 is True)
    _store2.close()
    # Versi plugin == plugin.yaml.
    _yaml = (_PARENT / "plugin.yaml").read_text()
    check(
        "PLUGIN_VERSION == plugin.yaml (0.1.29)",
        _executor_m.PLUGIN_VERSION == "0.1.29" and "version: 0.1.29" in _yaml,
    )

    store.close()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:")
        for name, _, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

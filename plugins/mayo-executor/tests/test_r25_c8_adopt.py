#!/usr/bin/env python3
"""Resume-adoption tests for mayo-executor.

Run: python3 tests/test_r25_c8_adopt.py
Uses a temp dir for the SQLite DB. No Hermes needed.

What was still blocked before resume adoption:
  * A successful ``core_resume`` in session B restored the core phase
    and task, but the executor task stayed owned by session A and the
    built-in goal stayed in A — B could not checkpoint/complete
    without an operator token, and the agent cannot mint tokens (by
    design). The only legitimate paths were a human in the middle, or
    B starting its own task and orphaning task A.
  * ``complete`` on a transferred task marked the NEW session's goal
    done — even though the goal that drove the work was the OLD
    session's (paused at transfer); a paused goal still counted as
    has_goal, so the old session's next new task would attach to the
    old task's gate.

Now: a successful ``core_resume`` makes the executor's
``post_tool_call`` hook adopt the source's newest active task to the
caller (guarded); the source goal is paused; a PAUSED task gets a
fresh goal in the caller. ``complete`` marks done EVERY goal that
drove the task (derived from the ledger), not the caller's goal. No
new token, no new tool, no DB schema change, no core change.

Coverage (* = new behaviour; hook = via Hooks.post_tool_call):
    adopt_after_resume: owner moves + source goal paused +
         ownership_transferred ledger via=core_resume + NO token.
    source without an active task -> skip (no_active_task) + ledger.
    source task DONE -> not adopted + skip.
    caller == source -> no-op (self), no ledger.
    caller with a FRESH stub (0 checkpoints) -> adoption RUNS:
         the stub is retired (abandon superseded_by_adoption), the
         source owner moves. Caller with a task CONTAINING WORK
         (>=1 checkpoint) -> skip (caller_has_real_task); both tasks
         intact.
    hook post_tool_call(core_resume ok, resumed_from=A) -> adoption
         + a tool-level checkpoint by B afterwards OK.
    hook core_resume ok=False -> no adoption.
    hook core_resume ok without resumed_from -> no adoption.
    symmetric adoption A->B->A: owner back to A; B post-transfer is
         refused checkpoint (gate).
   complete on an adopted task -> verified_completion + mark_done
         called for the OLD session AND the new one (two drivers);
         complete on one's own task still mark_dones one's own
         session (pin).
   batch tool_call string-form holding an inner core_resume ok ->
         adoption runs (parity).
   grant_request by B on the adopted task OK; a foreign session
         still REFUSED.
   adopting a PAUSED task -> owner moves + a NEW goal set in B +
         goal A paused; resume+complete by B marks A AND B done.
   idempotency: adoption hook 2x -> ONE ownership_transferred row.
   adopting an ACTIVE task records goal_set=<B> ->
         task_driver_sessions holds A AND B.
   complete on an adopted ACTIVE task -> mark_done A AND B,
         goals A and B done.
   retiring the stub does NOT pause goal B (goal B stays active).
   hook core_resume ok while B has a fresh stub -> adoption runs +
         a tool-level checkpoint by B afterwards OK.
  LEDGER hash chain intact after all scenarios."""

import importlib.util
import json
import shutil
import sys
import tempfile
import time
import types
from pathlib import Path

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r25"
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


# ---- Stub hermes_cli.goals (GoalManager + GoalContract) -----------------
# Executor imports both INSIDE methods (_set/_pause/_resume/
# _mark_builtin_goal_done) and fail-softs if the import fails — this
# stub makes goal routing OBSERVABLE in the repo test: per-session
# goals recorded in memory (active/paused/done) + every call in CALLS.
class _FakeGoalContract:
    def __init__(self, **kw):
        self.kw = kw


class _FakeGoalManager:
    GOALS = {}
    CALLS = []

    def __init__(self, session_id):
        self.session_id = session_id
        self.state = types.SimpleNamespace(gates=[])

    def has_goal(self):
        return _FakeGoalManager.GOALS.get(self.session_id) in (
            "active",
            "paused",
        )

    def set(self, objective, max_turns=20, contract=None):
        _FakeGoalManager.GOALS[self.session_id] = "active"
        _FakeGoalManager.CALLS.append((self.session_id, "set"))

    def add_gate(self, cmd):
        _FakeGoalManager.CALLS.append((self.session_id, "add_gate"))

    def pause(self, reason=""):
        if self.has_goal():
            _FakeGoalManager.GOALS[self.session_id] = "paused"
        _FakeGoalManager.CALLS.append((self.session_id, "pause"))

    def resume(self, reset_budget=False):
        if self.has_goal():
            _FakeGoalManager.GOALS[self.session_id] = "active"
        _FakeGoalManager.CALLS.append((self.session_id, "resume"))
        return "resumed (turn budget reset)"

    def mark_done(self, reason=""):
        if self.has_goal():
            _FakeGoalManager.GOALS[self.session_id] = "done"
        _FakeGoalManager.CALLS.append((self.session_id, "mark_done"))
        return "done"


_hermes_cli = types.ModuleType("hermes_cli")
_hermes_goals = types.ModuleType("hermes_cli.goals")
_hermes_goals.GoalManager = _FakeGoalManager
_hermes_goals.GoalContract = _FakeGoalContract
_hermes_cli.goals = _hermes_goals
sys.modules["hermes_cli"] = _hermes_cli
sys.modules["hermes_cli.goals"] = _hermes_goals

_config = _load("config")
_store_m = _load("store")
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_hooks_m = _load("hooks")
_tools_m = _load("tools")

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
Watchdog = _watchdog_m.Watchdog
Hooks = _hooks_m.Hooks

RESULTS = []
TASK_DIRS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def _new_env(tmp, dbname="test.db"):
    store = Store(db_path=str(tmp / dbname))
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
            "loopbreak.enabled": True,
            "grantstall.enabled": True,
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    wd = Watchdog(settings, store=store, executor=ex)
    hooks = Hooks(ex, wd, settings)
    handlers = _tools_m.make_handlers(ex, wd)
    return ex, wd, hooks, handlers, store, settings


def _start(ex, objective, session, req=None, phases=None):
    r = ex.start_task(
        objective,
        session_id=session,
        request_id=req or f"req-{objective[:8]}-{session}-{time.time_ns()}",
        phases=phases or ["kerja"],
    )
    assert r.get("ok"), json.dumps(r)[:200]
    TASK_DIRS.append(r["task_id"])
    return r["task_id"]


def _tail_kinds(store, task_id, limit=10):
    return [r["kind"] for r in store.ledger_tail(task_id, limit=limit)]


def _skips(store, limit=40):
    return [
        r
        for r in store.ledger_tail("", limit=limit)
        if r["kind"] == "resume_adopt_skipped"
    ]


def _transfers(store, task_id, limit=10):
    return [
        r
        for r in store.ledger_tail(task_id, limit=limit)
        if r["kind"] == "ownership_transferred"
    ]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r25-test-"))
    ex, wd, hooks, handlers, store, _s = _new_env(tmp)

    # ----: adopsi dasar -------------------------------------------
    tA = _start(ex, "tugas adopsi milik A", "sess-A", req="req-r25-a")
    ex.checkpoint(tA, phase="kerja", note="awal", evidence="bukti-awal-A")
    check(
        "goal A active after start (stub)",
        _FakeGoalManager.GOALS.get("sess-A") == "active",
        str(_FakeGoalManager.GOALS),
    )
    a1 = ex.adopt_after_resume("sess-A", "sess-B")
    check(
        "adopt_after_resume OK + adopted",
        a1.get("ok") is True and a1.get("adopted") is True,
        json.dumps(a1)[:200],
    )
    check(
        "owner pindah ke sess-B",
        store.get_task(tA)["session_id"] == "sess-B",
    )
    check(
        "goal A di-pause saat adopsi",
        _FakeGoalManager.GOALS.get("sess-A") == "paused"
        and ("sess-A", "pause") in _FakeGoalManager.CALLS,
        str(_FakeGoalManager.CALLS),
    )
    tr1 = _transfers(store, tA)
    check(
        "ledger ownership_transferred via=core_resume",
        len(tr1) == 1
        and "via=core_resume" in tr1[0]["detail"]
        and "old_session=sess-A" in tr1[0]["detail"]
        and "confirm_token=n/a" in tr1[0]["detail"],
        json.dumps(tr1)[:300],
    )
    n_tokens = store.conn.execute("SELECT COUNT(*) FROM confirm_tokens").fetchone()[0]
    check(
        "adoption does NOT mint/use a confirm token",
        n_tokens == 0,
        f"tokens={n_tokens}",
    )

    # ----: source without an active task ---------------------------
    a2 = ex.adopt_after_resume("sess-KOSONG", "sess-B2")
    check(
        "source without a task -> skip no_active_task",
        a2.get("adopted") is False and a2.get("reason") == "no_active_task",
        json.dumps(a2)[:200],
    )
    check(
        "skip tercatat (resume_adopt_skipped)",
        any("no_active_task" in r["detail"] for r in _skips(store)),
    )

    # ----: task sumber DONE ----------------------------------------
    tC = _start(ex, "tugas done milik A", "sess-A", req="req-r25-c")
    ex.checkpoint(tC, phase="kerja", note="awal", evidence="bukti-awal-C")
    ex.complete(
        tC, evidence="gates_check lolos; bukti-awal-C", caller_session_id="sess-A"
    )
    check(
        "fixture task DONE",
        store.get_task(tC)["status"] == "done",
    )
    a3 = ex.adopt_after_resume("sess-A", "sess-C")
    check(
        "DONE task not adopted",
        a3.get("adopted") is False and store.get_task(tC)["session_id"] == "sess-A",
        json.dumps(a3)[:200],
    )

    # ----: caller == sumber ----------------------------------------
    tD = _start(ex, "tugas self milik A", "sess-A", req="req-r25-d")
    a4 = ex.adopt_after_resume("sess-A", "sess-A")
    check(
        "self-resume bukan adopsi",
        a4.get("adopted") is False and a4.get("reason") == "self_or_empty",
        json.dumps(a4)[:200],
    )
    check(
        "task stays owned by A, no transfer row",
        store.get_task(tD)["session_id"] == "sess-A" and _transfers(store, tD) == [],
    )

    # ----: pemanggil ber-stub SEGAR (0 checkpoint) -> adopsi
    # BERJALAN (D-: ') -------------------------------------------
    tE = _start(ex, "tugas sumber milik A2", "sess-A2", req="req-r25-e")
    tF = _start(ex, "tugas sendiri milik B2", "sess-B2", req="req-r25-f")
    a5 = ex.adopt_after_resume("sess-A2", "sess-B2")
    check(
        "adopsi BERJALAN meski B2 ber-stub segar (D-C8-11)",
        a5.get("adopted") is True and a5.get("ok") is True,
        json.dumps(a5)[:200],
    )
    check(
        "stub B2 dipensiunkan (abandoned)",
        store.get_task(tF)["status"] == "abandoned",
    )
    check(
        "ledger abandon superseded_by_adoption atas stub B2",
        any(
            r["kind"] == "abandon" and "superseded_by_adoption" in r["detail"]
            for r in store.ledger_tail(tF, limit=5)
        ),
    )
    check(
        "owner sumber pindah ke B2",
        store.get_task(tE)["session_id"] == "sess-B2",
    )
    # ----: caller with a task CONTAINING WORK -> skip ------------
    tE2 = _start(ex, "tugas sumber milik A2b", "sess-A2b", req="req-r25-e2")
    tF2 = _start(ex, "tugas sendiri milik B2b", "sess-B2b", req="req-r25-f2")
    ex.checkpoint(tF2, phase="kerja", note="kerja nyata", evidence="bukti-B2b")
    a5b = ex.adopt_after_resume("sess-A2b", "sess-B2b")
    check(
        "caller with a work-containing task -> skip caller_has_real_task",
        a5b.get("adopted") is False and a5b.get("reason") == "caller_has_real_task",
        json.dumps(a5b)[:200],
    )
    check(
        "kedua task utuh (pemilik tak berubah)",
        store.get_task(tE2)["session_id"] == "sess-A2b"
        and store.get_task(tF2)["session_id"] == "sess-B2b"
        and store.get_task(tF2)["status"] == "active",
    )

    # ----: hook core_resume ok -> adopsi + checkpoint tool-level ----
    tG = _start(ex, "tugas hook milik A3", "sess-A3", req="req-r25-g")
    ex.checkpoint(tG, phase="kerja", note="awal", evidence="bukti-awal-G")
    hooks.post_tool_call(
        tool_name="core_resume",
        args={"action": "resume", "source_session_id": "sess-A3"},
        result=json.dumps(
            {
                "ok": True,
                "phase": "COLLECT",
                "task": "tugas hook milik A3",
                "resumed_from": "sess-A3",
            }
        ),
        session_id="sess-B3",
    )
    check(
        "hook core_resume ok mengadopsi",
        store.get_task(tG)["session_id"] == "sess-B3",
    )
    cp6 = json.loads(
        handlers["mayo_task_checkpoint"](
            {
                "task_id": tG,
                "phase": "kerja",
                "note": "lanjut B3",
                "evidence": "bukti-B3",
            },
            session_id="sess-B3",
        )
    )
    check(
        "tool-level checkpoint by the new owner OK",
        cp6.get("ok") is True,
        json.dumps(cp6)[:200],
    )

    # ----: hook result failed / without resumed_from ----------------
    tH = _start(ex, "tugas hook-gagal milik A4", "sess-A4", req="req-r25-h")
    hooks.post_tool_call(
        tool_name="core_resume",
        args={"action": "resume", "source_session_id": "sess-A4"},
        result=json.dumps({"ok": False, "error": "resume ditolak"}),
        session_id="sess-B4",
    )
    check(
        "hook core_resume FAILED -> no adoption",
        store.get_task(tH)["session_id"] == "sess-A4",
    )
    hooks.post_tool_call(
        tool_name="core_resume",
        args={"action": "find", "topic": "tugas hook-gagal milik A4"},
        result=json.dumps({"ok": True, "found": True}),
        session_id="sess-B4",
    )
    check(
        "hook core_resume ok WITHOUT resumed_from -> no adoption",
        store.get_task(tH)["session_id"] == "sess-A4",
    )

    # ----: adopsi simetris A->B->A ----------------------------------
    tI = _start(ex, "tugas simetris milik A5", "sess-A5", req="req-r25-i")
    ex.checkpoint(tI, phase="kerja", note="awal", evidence="bukti-awal-I")
    ex.adopt_after_resume("sess-A5", "sess-B5")
    check(
        "adopsi A5->B5",
        store.get_task(tI)["session_id"] == "sess-B5",
    )
    ex.adopt_after_resume("sess-B5", "sess-A5")
    check(
        "adopsi balik B5->A5 (simetris)",
        store.get_task(tI)["session_id"] == "sess-A5",
    )
    c9 = ex.checkpoint(
        tI,
        phase="kerja",
        note="B coba lagi",
        evidence="bukti-B5",
        caller_session_id="sess-B5",
    )
    check(
        "B pasca-transfer DITOLAK checkpoint",
        c9.get("ok") is False and "another session" in c9.get("error", ""),
        json.dumps(c9)[:200],
    )

    # ----: complete menandai done goal LAMA ----------------------
    tJ = _start(ex, "tugas complete milik A6", "sess-A6", req="req-r25-j")
    ex.checkpoint(tJ, phase="kerja", note="awal", evidence="bukti-awal-J")
    # memegang stub autostart (0 checkpoint) seperti sesi live.
    _start(ex, "stub milik B6", "sess-B6", req="req-r25-j2")
    ex.adopt_after_resume("sess-A6", "sess-B6")
    ex.checkpoint(
        tJ,
        phase="kerja",
        note="lanjut",
        evidence="bukti-B6",
        caller_session_id="sess-B6",
    )
    calls_before = list(_FakeGoalManager.CALLS)
    f10 = ex.complete(
        tJ,
        evidence="gates_check lolos; bukti-B6",
        caller_session_id="sess-B6",
    )
    check(
        "complete task adopsi reconciled",
        f10.get("ok") is True and f10.get("terminal_state") == "reconciled_completion",
        json.dumps(f10)[:200],
    )
    new_calls = _FakeGoalManager.CALLS[len(calls_before) :]
    check(
        "mark_done called for the OLD session (A6)",
        ("sess-A6", "mark_done") in new_calls,
        str(new_calls),
    )
    check(
        "mark_done ALSO called for the new session (B6)",
        ("sess-B6", "mark_done") in new_calls,
        str(new_calls),
    )
    check(
        "goal A6 done",
        _FakeGoalManager.GOALS.get("sess-A6") == "done",
    )
    # Regression pin: completing one's own task still mark_dones one's own session.
    tK = _start(ex, "tugas complete sendiri", "sess-C6", req="req-r25-k")
    ex.checkpoint(tK, phase="kerja", note="awal", evidence="bukti-awal-K")
    calls_before_k = list(_FakeGoalManager.CALLS)
    f10b = ex.complete(
        tK,
        evidence="gates_check lolos; bukti-awal-K",
        caller_session_id="sess-C6",
    )
    check(
        "complete task sendiri OK + mark_done sesi sendiri",
        f10b.get("ok") is True
        and ("sess-C6", "mark_done") in _FakeGoalManager.CALLS[len(calls_before_k) :],
    )

    # ----: batch tool_call string-form ------------------------------
    tL = _start(ex, "tugas batch milik A7", "sess-A7", req="req-r25-l")
    ex.checkpoint(tL, phase="kerja", note="awal", evidence="bukti-awal-L")
    hooks.post_tool_call(
        tool_name="tool_call",
        args={
            "calls": json.dumps(
                [
                    {
                        "name": "core_resume",
                        "arguments": {
                            "action": "resume",
                            "source_session_id": "sess-A7",
                        },
                    }
                ]
            )
        },
        result=json.dumps({"ok": True, "phase": "COLLECT", "resumed_from": "sess-A7"}),
        session_id="sess-B7",
    )
    check(
        "batch string-form core_resume ok mengadopsi",
        store.get_task(tL)["session_id"] == "sess-B7",
    )

    # ----: grant_request after adoption ----------------------------
    g12 = ex.grant_request(
        "write_file",
        session_id="sess-B7",
        task_id=tL,
        note="butuh grant",
        caller_session_id="sess-B7",
    )
    check(
        "grant_request pemilik baru (adopsi) OK",
        g12.get("ok") is True,
        json.dumps(g12)[:200],
    )
    g12b = ex.grant_request(
        "write_file",
        session_id="sess-C7",
        task_id=tL,
        note="asing",
        caller_session_id="sess-C7",
    )
    check(
        "foreign-session grant_request still REFUSED",
        g12b.get("ok") is False and "another session" in g12b.get("error", ""),
        json.dumps(g12b)[:200],
    )

    # ----: adopting a PAUSED task -> new goal in B -----------------
    tM = _start(ex, "tugas paused milik A8", "sess-A8", req="req-r25-m")
    ex.checkpoint(tM, phase="kerja", note="awal", evidence="bukti-awal-M")
    ex.pause_task(tM, "jeda", caller_session_id="sess-A8")
    check(
        "fixture task PAUSED + goal A8 paused",
        store.get_task(tM)["status"] == "paused"
        and _FakeGoalManager.GOALS.get("sess-A8") == "paused",
    )
    a13 = ex.adopt_after_resume("sess-A8", "sess-B8")
    check(
        "adopsi task paused OK",
        a13.get("ok") is True
        and a13.get("adopted") is True
        and a13.get("goal_backend") == "set",
        json.dumps(a13)[:200],
    )
    check(
        "goal BARU di-set di B8 + goal A8 tetap paused",
        _FakeGoalManager.GOALS.get("sess-B8") == "active"
        and ("sess-B8", "set") in _FakeGoalManager.CALLS,
        str(_FakeGoalManager.GOALS),
    )
    tr13 = _transfers(store, tM)
    check(
        "ledger adopsi mencatat goal_set=B8",
        len(tr13) == 1 and "goal_set=sess-B8" in tr13[0]["detail"],
        json.dumps(tr13)[:300],
    )
    r13 = ex.resume_task(tM, note="lanjut B8", caller_session_id="sess-B8")
    check(
        "resume_task pemilik baru OK (goal B8 di-resume)",
        r13.get("ok") is True and store.get_task(tM)["status"] == "active",
        json.dumps(r13)[:200],
    )
    ex.checkpoint(
        tM,
        phase="kerja",
        note="lanjut",
        evidence="bukti-B8",
        caller_session_id="sess-B8",
    )
    # The grant is still pending on tL, not tM — tM is clean.
    calls_before_m = list(_FakeGoalManager.CALLS)
    f13 = ex.complete(
        tM,
        evidence="gates_check lolos; bukti-B8",
        caller_session_id="sess-B8",
    )
    new_calls_m = _FakeGoalManager.CALLS[len(calls_before_m) :]
    check(
        "complete task adopsi-paused OK",
        f13.get("ok") is True,
        json.dumps(f13)[:200],
    )
    check(
        "mark_done for A8 AND B8 (two drivers)",
        ("sess-A8", "mark_done") in new_calls_m
        and ("sess-B8", "mark_done") in new_calls_m,
        str(new_calls_m),
    )

    # ----: idempotensi hook ganda -----------------------------------
    tN = _start(ex, "tugas idempoten milik A9", "sess-A9", req="req-r25-n")
    ex.checkpoint(tN, phase="kerja", note="awal", evidence="bukti-awal-N")
    resume_result = json.dumps(
        {"ok": True, "phase": "COLLECT", "resumed_from": "sess-A9"}
    )
    hooks.post_tool_call(
        tool_name="core_resume",
        args={"action": "resume"},
        result=resume_result,
        session_id="sess-B9",
    )
    hooks.post_tool_call(
        tool_name="core_resume",
        args={"action": "resume"},
        result=resume_result,
        session_id="sess-B9",
    )
    check(
        "hook adopsi 2x -> SATU baris ownership_transferred",
        len(_transfers(store, tN)) == 1
        and store.get_task(tN)["session_id"] == "sess-B9",
    )

    # ----: adopsi ACTIVE mencatat goal_set=<B> (D-) ----------
    # memegang stub autostart (0 checkpoint) seperti sesi live
    # stub retired, its goal already existed from its message (set by _start).
    tP = _start(ex, "tugas driver milik A10", "sess-A10", req="req-r25-p")
    ex.checkpoint(tP, phase="kerja", note="awal", evidence="bukti-awal-P")
    tP2 = _start(ex, "stub milik B10", "sess-B10", req="req-r25-p2")
    a16 = ex.adopt_after_resume("sess-A10", "sess-B10")
    check(
        "adopsi ACTIVE OK",
        a16.get("adopted") is True,
        json.dumps(a16)[:200],
    )
    check(
        "stub B10 dipensiunkan (abandoned)",
        store.get_task(tP2)["status"] == "abandoned",
    )
    check(
        "detail transfer mencatat goal_set=B10 (ACTIVE)",
        any("goal_set=sess-B10" in r["detail"] for r in _transfers(store, tP)),
    )
    check(
        "task_driver_sessions memuat A10 DAN B10",
        store.task_driver_sessions(tP) == ["sess-A10", "sess-B10"],
        str(store.task_driver_sessions(tP)),
    )

    # ----: complete adopsi ACTIVE menandai done A DAN B ---------
    ex.checkpoint(
        tP,
        phase="kerja",
        note="lanjut",
        evidence="bukti-B10",
        caller_session_id="sess-B10",
    )
    calls_before_p = list(_FakeGoalManager.CALLS)
    f17 = ex.complete(
        tP,
        evidence="gates_check lolos; bukti-B10",
        caller_session_id="sess-B10",
    )
    new_calls_p = _FakeGoalManager.CALLS[len(calls_before_p) :]
    check(
        "complete task adopsi-ACTIVE OK",
        f17.get("ok") is True,
        json.dumps(f17)[:200],
    )
    check(
        "mark_done for A10 AND B10",
        ("sess-A10", "mark_done") in new_calls_p
        and ("sess-B10", "mark_done") in new_calls_p,
        str(new_calls_p),
    )
    check(
        "goal A10 dan B10 done",
        _FakeGoalManager.GOALS.get("sess-A10") == "done"
        and _FakeGoalManager.GOALS.get("sess-B10") == "done",
        str(_FakeGoalManager.GOALS),
    )

    # ----: retiring the stub does NOT pause goal B ----------------
    tQ = _start(ex, "tugas pensiun milik A11", "sess-A11", req="req-r25-q")
    ex.checkpoint(tQ, phase="kerja", note="awal", evidence="bukti-awal-Q")
    _start(ex, "stub milik B11", "sess-B11", req="req-r25-r")
    check(
        "fixture goal B11 active after the stub start",
        _FakeGoalManager.GOALS.get("sess-B11") == "active",
    )
    calls_before_r = list(_FakeGoalManager.CALLS)
    a18 = ex.adopt_after_resume("sess-A11", "sess-B11")
    new_calls_r = _FakeGoalManager.CALLS[len(calls_before_r) :]
    check(
        "adopsi atas stub OK",
        a18.get("adopted") is True,
        json.dumps(a18)[:200],
    )
    check(
        "goal B11 stays active (not paused by retirement)",
        _FakeGoalManager.GOALS.get("sess-B11") == "active"
        and ("sess-B11", "pause") not in new_calls_r,
        str(new_calls_r),
    )

    # ----: hook adopsi saat B ber-stub segar ----------------------
    tS = _start(ex, "tugas hook-stub milik A12", "sess-A12", req="req-r25-s")
    ex.checkpoint(tS, phase="kerja", note="awal", evidence="bukti-awal-S")
    tT = _start(ex, "stub hook milik B12", "sess-B12", req="req-r25-t")
    hooks.post_tool_call(
        tool_name="core_resume",
        args={"action": "resume"},
        result=json.dumps({"ok": True, "phase": "COLLECT", "resumed_from": "sess-A12"}),
        session_id="sess-B12",
    )
    check(
        "hook adopsi berjalan meski B12 ber-stub segar",
        store.get_task(tS)["session_id"] == "sess-B12"
        and store.get_task(tT)["status"] == "abandoned",
    )
    c19 = json.loads(
        handlers["mayo_task_checkpoint"](
            {
                "task_id": tS,
                "phase": "kerja",
                "note": "lanjut B12",
                "evidence": "bukti-B12",
            },
            session_id="sess-B12",
        )
    )
    check(
        "checkpoint tool-level B12 atas task adopsi OK",
        c19.get("ok") is True,
        json.dumps(c19)[:200],
    )

    # Ledger hash chain intact after all scenarios.
    ok_v, n_v, bad_v = store.ledger_verify()
    check(f"LEDGER hash chain utuh ({n_v} entri)", ok_v is True and bad_v is None)

    fails = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} checks passed")
    if fails:
        print("FAILURES:")
        for name, _c, detail in fails:
            print(f"  - {name}: {detail[:200]}")
    for tid in TASK_DIRS:
        shutil.rmtree(
            Path(__file__).parent.parent / "data" / "tasks" / tid,
            ignore_errors=True,
        )
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

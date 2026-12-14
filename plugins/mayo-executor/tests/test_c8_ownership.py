#!/usr/bin/env python3
"""Ownership gate tests for mayo-executor.

Run: python3 tests/test_c8_ownership.py
Uses a temp dir for the SQLite DB. No Hermes needed.

What failed live (measured on the host, read-only inspection):
  * A session with no task of its own resumed 3 tasks from OTHER
    sessions as its first 3 tool calls (mayo_task_status x3 — exactly
    the top-3 of the hook's global recent_open_tasks), then COMPLETED
    another session's task (verified_completion — the ONLY
    completion of that task; 's own session left it active) and
    filed 2 grant requests on the builders' tasks.
  * Only abandon had an ownership guard (0.1.6). checkpoint /
    complete / pause / resume / grant_request / handoff had none
    checkpoint/complete did not even receive the caller session.

Coverage (* = behavior, A-* = adversarial):
    checkpoint foreign, no flag -> refused + ownership_refused.
    checkpoint foreign + flag only -> refused (self-confirm).
    checkpoint foreign + flag + wrong token -> refused.
    checkpoint foreign + flag + valid token -> OK + transfer.
    after transfer, the OLD session can no longer checkpoint.
    complete foreign -> refused (the exact hole); + token -> OK.
    complete with token but gates failing -> refused by GATES and
        the token is NOT consumed (peek-then-consume).
    pause foreign -> refused; + token -> OK + transfer.
    resume foreign paused -> refused; + token -> OK + transfer.
   grant_request on a foreign task -> refused (no token path).
   handoff of a foreign task -> refused (no token path).
   abandon still guarded exactly as (regression pin for the
        shared-helper refactor).
   caller None (unknown agent turn) -> refused.
   caller "" (local operator/CLI) -> allowed.
   own-session checkpoint/complete/pause/resume -> OK, no token.
   status: foreign task by id readable; no-id listing shows
        only the caller's own open tasks.
   handoff_ack transfers ownership + pauses the old goal.
    start_task with the same objective from another session -> a
        NEW task owned by the caller + dedup_foreign_skipped ledger
        (NOT dedup_resumed); same-session dedup still resumes with
        no trace. (Superseded by the adoption amendment below.)
   pre_llm_call on a fresh session with foreign open tasks ->
        NO "Stored sleep", NO foreign task id in the context.
   pre_llm_call on the owning session -> "Resuming task" kept.
   tool-level replay of the sequence: status x3 allowed,
        checkpoint refused, complete refused, grant_request refused.
  A-1 token minted for task X used on task Y -> refused.
  A-2 expired token -> refused.
  A-3 token replay after use -> refused (single-use).
  A-4 complete on an already-done foreign task -> "already done"
        (terminal check precedes the ownership gate).
  A-5 no mint tool exists for the agent (no confirm-token tool in
        the tool schemas).
  A-6 grant_request with no task_id -> allowed (no ownership Q).
  A-7 ownerless task (session_id="") stays mutable (documented
        boundary: CLI-created tasks have no owner).
"""

import importlib.util
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_c8"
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


def _tail_kinds(store, task_id, limit=8):
    return [r["kind"] for r in store.ledger_tail(task_id, limit=limit)]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-c8-test-"))
    ex, wd, hooks, handlers, store, _s = _new_env(tmp)

    # ---- fixture: task owned by sess-A -------------------------------
    tA = _start(ex, "tugas milik A", "sess-A", req="req-c8-a")
    ex.checkpoint(tA, phase="kerja", note="awal", evidence="bukti-awal-A")

    # checkpoint foreign, no flag -> refused + ledgered.
    c1 = ex.checkpoint(
        tA,
        phase="kerja",
        note="asing",
        evidence="bukti-asing",
        caller_session_id="sess-B",
    )
    check(
        "foreign checkpoint without the flag REFUSED",
        c1.get("ok") is False and "another session" in c1.get("error", ""),
        json.dumps(c1)[:200],
    )
    check(
        "refusal recorded (ownership_refused)",
        "ownership_refused" in _tail_kinds(store, tA),
    )
    check(
        "task stays active + owner stays sess-A",
        store.get_task(tA)["status"] == "active"
        and store.get_task(tA)["session_id"] == "sess-A",
    )

    # flag alone without a token -> refused.
    c2 = ex.checkpoint(
        tA,
        phase="kerja",
        note="flag saja",
        evidence="bukti-flag",
        caller_session_id="sess-B",
        confirm_other_session=True,
    )
    check(
        "foreign checkpoint flag-without-token REFUSED",
        c2.get("ok") is False and "token" in c2.get("error", "").lower(),
        json.dumps(c2)[:200],
    )

    # token salah -> refused.
    c3 = ex.checkpoint(
        tA,
        phase="kerja",
        note="token salah",
        evidence="bukti-salah",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token="mayo-cf-tebakan-salah",
    )
    check(
        "checkpoint foreign token-salah DITOLAK",
        c3.get("ok") is False and "invalid" in c3.get("error", "").lower(),
        json.dumps(c3)[:200],
    )

    # token valid -> OK + transfer + ledger.
    tok4, _ = _tokens_m.mint_for_task(store, tA)
    c4 = ex.checkpoint(
        tA,
        phase="kerja",
        note="dengan token",
        evidence="bukti-token",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tok4,
    )
    check(
        "checkpoint foreign + token valid OK",
        c4.get("ok") is True,
        json.dumps(c4)[:200],
    )
    check(
        "kepemilikan pindah ke sess-B",
        store.get_task(tA)["session_id"] == "sess-B",
    )
    check(
        "transfer recorded (ownership_transferred)",
        "ownership_transferred" in _tail_kinds(store, tA),
    )

    # the old session is now a foreigner -> refused.
    c5 = ex.checkpoint(
        tA,
        phase="kerja",
        note="sesi lama",
        evidence="bukti-lama",
        caller_session_id="sess-A",
    )
    check(
        "old session (post-transfer) can NO longer checkpoint",
        c5.get("ok") is False and "another session" in c5.get("error", ""),
        json.dumps(c5)[:200],
    )

    # complete foreign -> refused; + token -> OK (replay).
    tB = _start(ex, "tugas complete milik A", "sess-A", req="req-c8-b")
    ex.checkpoint(tB, phase="kerja", note="awal", evidence="bukti-awal-B")
    c6 = ex.complete(
        tB,
        evidence="gates_check lolos; bukti-awal-B",
        caller_session_id="sess-B",
    )
    check(
        "foreign complete without a token REFUSED (the C8 hole)",
        c6.get("ok") is False and "another session" in c6.get("error", ""),
        json.dumps(c6)[:200],
    )
    check(
        "task stays active after the complete refusal",
        store.get_task(tB)["status"] == "active",
    )
    tok6, _ = _tokens_m.mint_for_task(store, tB)
    c6b = ex.complete(
        tB,
        evidence="gates_check lolos; bukti-awal-B",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tok6,
    )
    check(
        "complete foreign + token OK + reconciled",
        c6b.get("ok") is True and c6b.get("terminal_state") == "reconciled_completion",
        json.dumps(c6b)[:200],
    )
    check(
        "ownership moved before complete",
        store.get_task(tB)["session_id"] == "sess-B",
    )

    # the token is NOT burned when gates fail (peek-then-consume).
    tC = _start(ex, "tugas gates milik A", "sess-A", req="req-c8-c")
    tok7, _ = _tokens_m.mint_for_task(store, tC)
    c7 = ex.complete(
        tC,
        evidence="tanpa checkpoint — gates pasti gagal",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tok7,
    )
    check(
        "foreign complete + token but gates fail -> refused by gates",
        c7.get("ok") is False and "checkpoint" in json.dumps(c7).lower(),
        json.dumps(c7)[:200],
    )
    check(
        "token STILL valid after the gates failure (peek)",
        _tokens_m.verify_token(store, tC, tok7) is True,
    )
    ex.checkpoint(
        tC,
        phase="kerja",
        note="awal",
        evidence="bukti-awal-C",
        caller_session_id="sess-A",
    )
    c7b = ex.complete(
        tC,
        evidence="gates_check lolos; bukti-awal-C",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tok7,
    )
    check(
        "the same token works after the gates pass",
        c7b.get("ok") is True,
        json.dumps(c7b)[:200],
    )

    # pause foreign -> refused; + token -> OK + transfer.
    tD = _start(ex, "tugas pause milik A", "sess-A", req="req-c8-d")
    p8 = ex.pause_task(tD, "coba jeda asing", caller_session_id="sess-B")
    check(
        "foreign pause without a token REFUSED",
        p8.get("ok") is False and "another session" in p8.get("error", ""),
        json.dumps(p8)[:200],
    )
    tok8, _ = _tokens_m.mint_for_task(store, tD)
    p8b = ex.pause_task(
        tD,
        "jeda dengan token",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tok8,
    )
    check(
        "pause foreign + token OK + transfer",
        p8b.get("ok") is True
        and store.get_task(tD)["session_id"] == "sess-B"
        and store.get_task(tD)["status"] == "paused",
        json.dumps(p8b)[:200],
    )

    # resume foreign paused -> refused; + token -> OK + transfer.
    r9 = ex.resume_task(tD, note="lanjut asing", caller_session_id="sess-A")
    check(
        "foreign resume (now owned by B) without a token REFUSED",
        r9.get("ok") is False and "another session" in r9.get("error", ""),
        json.dumps(r9)[:200],
    )
    tok9, _ = _tokens_m.mint_for_task(store, tD)
    r9b = ex.resume_task(
        tD,
        note="lanjut dengan token",
        caller_session_id="sess-A",
        confirm_other_session=True,
        confirm_token=tok9,
    )
    check(
        "resume foreign + token OK + transfer kembali ke A",
        r9b.get("ok") is True
        and store.get_task(tD)["session_id"] == "sess-A"
        and store.get_task(tD)["status"] == "active",
        json.dumps(r9b)[:200],
    )

    # grant_request on a foreign task -> refused (no token path).
    tE = _start(ex, "tugas grant milik A", "sess-A", req="req-c8-e")
    g10 = ex.grant_request(
        "write_file",
        session_id="sess-B",
        task_id=tE,
        note="butuh grant",
        caller_session_id="sess-B",
    )
    check(
        "grant_request on a foreign task REFUSED",
        g10.get("ok") is False and "another session" in g10.get("error", ""),
        json.dumps(g10)[:200],
    )
    tok10, _ = _tokens_m.mint_for_task(store, tE)
    g10b = ex.grant_request(
        "write_file",
        session_id="sess-B",
        task_id=tE,
        note="dengan token tetap ditolak",
        caller_session_id="sess-B",
    )
    check(
        "foreign grant_request still refused even with a token",
        g10b.get("ok") is False,
        json.dumps(g10b)[:200],
    )
    check(
        "no grant_requested row for that foreign task",
        not any(r["kind"] == "grant_requested" for r in store.ledger_tail(tE, limit=5)),
    )
    g10c = ex.grant_request(
        "write_file",
        session_id="sess-A",
        task_id=tE,
        note="pemilik boleh",
        caller_session_id="sess-A",
    )
    check(
        "grant_request pemilik sendiri OK",
        g10c.get("ok") is True,
        json.dumps(g10c)[:200],
    )

    # handoff of a foreign task -> refused (no token path).
    tF = _start(ex, "tugas handoff milik A", "sess-A", req="req-c8-f")
    h11 = ex.handoff(tF, "mayo", "serahkan", caller_session_id="sess-B")
    check(
        "foreign-task handoff REFUSED",
        h11.get("ok") is False and "another session" in h11.get("error", ""),
        json.dumps(h11)[:200],
    )
    h11b = ex.handoff(tF, "mayo", "serahkan", caller_session_id="sess-A")
    check(
        "handoff pemilik sendiri OK",
        h11b.get("ok") is True,
        json.dumps(h11b)[:200],
    )

    # abandon — regresi via helper bersama (semantik identik).
    tG = _start(ex, "tugas abandon milik A", "sess-A", req="req-c8-g")
    a12 = ex.abandon(tG, reason="asing", caller_session_id="sess-B")
    check(
        "foreign abandon without confirmation REFUSED (L4)",
        a12.get("ok") is False and "another session" in a12.get("error", ""),
        json.dumps(a12)[:200],
    )
    a12b = ex.abandon(
        tG,
        reason="flag saja",
        caller_session_id="sess-B",
        confirm_other_session=True,
    )
    check(
        "foreign abandon flag-without-token REFUSED (K7d)",
        a12b.get("ok") is False and "token" in a12b.get("error", "").lower(),
        json.dumps(a12b)[:200],
    )
    tok12, _ = _tokens_m.mint_for_task(store, tG)
    a12c = ex.abandon(
        tG,
        reason="user setuju",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tok12,
    )
    check(
        "abandon foreign + token OK",
        a12c.get("ok") is True and a12c.get("terminal_state") == "partial_execution",
        json.dumps(a12c)[:200],
    )

    # caller None (unknown agent session) -> cross-session.
    tH = _start(ex, "tugas unknown-caller milik A", "sess-A", req="req-c8-h")
    c13 = ex.checkpoint(
        tH,
        phase="kerja",
        note="tanpa sesi",
        evidence="bukti-x",
        caller_session_id=None,
    )
    check(
        "checkpoint caller=None DITOLAK",
        c13.get("ok") is False and "another session" in c13.get("error", ""),
        json.dumps(c13)[:200],
    )

    # caller "" (operator lokal/CLI) -> diizinkan.
    c14 = ex.checkpoint(
        tH,
        phase="kerja",
        note="operator",
        evidence="bukti-op",
        caller_session_id="",
    )
    check(
        "checkpoint operator lokal (caller='') OK",
        c14.get("ok") is True,
        json.dumps(c14)[:200],
    )

    # own session without a token -> all OK.
    tI = _start(ex, "tugas milik sendiri", "sess-A", req="req-c8-i")
    c15 = ex.checkpoint(
        tI,
        phase="kerja",
        note="sendiri",
        evidence="bukti-sendiri",
        caller_session_id="sess-A",
    )
    p15 = ex.pause_task(tI, "jeda sendiri", caller_session_id="sess-A")
    r15 = ex.resume_task(tI, note="lanjut sendiri", caller_session_id="sess-A")
    ex.checkpoint(
        tI,
        phase="kerja",
        note="lagi",
        evidence="bukti-sendiri-2",
        caller_session_id="sess-A",
    )
    f15 = ex.complete(
        tI,
        evidence="gates_check lolos; bukti-sendiri-2",
        caller_session_id="sess-A",
    )
    check(
        "own session: checkpoint/pause/resume/complete OK without a token",
        c15.get("ok") is True
        and p15.get("ok") is True
        and r15.get("ok") is True
        and f15.get("ok") is True,
        json.dumps([c15, p15, r15, f15])[:300],
    )

    # read-only status stays open; a no-id listing = own session.
    st16 = ex.status(task_id=tH, session_id="sess-B")
    check(
        "status task asing by-id BOLEH dibaca",
        st16.get("task", {}).get("id") == tH,
    )
    st16b = ex.status(task_id="", session_id="sess-B")
    ids16 = [t["id"] for t in (st16b.get("open_tasks") or [])]
    check(
        "status without an id does NOT show other sessions' tasks",
        tH not in ids16 and tE not in ids16,
        json.dumps(ids16)[:200],
    )
    st16c = ex.status(task_id="", session_id="")
    check(
        "operator status (no session) still sees everything",
        len(st16c.get("open_tasks") or []) >= 3,
        json.dumps([t["id"] for t in st16c.get("open_tasks", [])])[:200],
    )

    # handoff_ack moves ownership + pauses the old goal.
    tJ = _start(ex, "tugas handoff-ack milik A", "sess-A", req="req-c8-j")
    h17 = ex.handoff(tJ, "mayo", "ke B", caller_session_id="sess-A")
    ack17 = ex.handoff_ack(h17["handoff_id"], note="terima", ack_session_id="sess-B")
    check(
        "handoff_ack memindahkan kepemilikan ke sess-B",
        ack17.get("ok") is True and store.get_task(tJ)["session_id"] == "sess-B",
        json.dumps(ack17)[:200],
    )
    tail17 = store.ledger_tail(tJ, limit=5)
    check(
        "ledger handoff_acked menyebut pause goal lama",
        any(
            r["kind"] == "handoff_acked" and "old session goal paused" in r["detail"]
            for r in tail17
        ),
    )

    # cross-session dedup is recorded; own-session dedup is not.
    # Amendment: cross-session OBJECTIVE dedup no longer resumes a
    # foreign task as-is — the other session ADOPTS it (ownership
    # moves first), traced as `ownership_transferred` (not
    # `dedup_resumed`). Cross-session request_id dedup is unchanged;
    # own-session dedup still resumes with no trace.
    tK = _start(ex, "dedup objective unik", "sess-A", req="req-c8-k")
    d18 = ex.start_task("dedup objective unik", session_id="sess-B")
    check(
        "(Phase1) start_task same objective, other session -> adoption "
        "of the old task, ownership moves to the caller",
        d18.get("dedup") is True
        and d18.get("adopted") is True
        and d18.get("task_id") == tK
        and store.get_task(d18.get("task_id", ""))["session_id"] == "sess-B",
        json.dumps(d18)[:200],
    )
    if d18.get("task_id"):
        TASK_DIRS.append(d18["task_id"])
    check(
        "(Phase1) adoption recorded (ownership_transferred, not dedup_foreign_skipped)",
        "ownership_transferred" in _tail_kinds(store, tK)
        and "dedup_resumed" not in _tail_kinds(store, tK),
    )
    # Note: the session-A call below does NOT resume tK — the newest
    # candidate for that objective is now sess-B's task (foreign to
    # A), so A also gets a new task (second skip, traced on that
    # sess-B task, not on tK).
    r18c = ex.start_task("dedup objective unik", session_id="sess-A")
    if r18c.get("task_id"):
        TASK_DIRS.append(r18c["task_id"])
    tail18 = store.ledger_tail(tK, limit=10)
    check(
        "own-session dedup does NOT add a dedup_resumed row",
        sum(1 for r in tail18 if r["kind"] == "dedup_resumed") == 0,
    )

    # hook — Stored sleep gone; own Resuming kept.
    tL = _start(ex, "tugas hook milik A", "sess-A", req="req-c8-l")
    tM = _start(ex, "tugas hook kedua milik A", "sess-A", req="req-c8-m")
    inj19 = hooks.pre_llm_call(
        session_id="sess-BARU", user_message="halo", is_first_turn=True
    )
    ctx19 = (inj19 or {}).get("context", "") if inj19 else ""
    check(
        "new session: NO Stored sleep injection",
        "Stored sleep" not in ctx19,
        ctx19[:200],
    )
    check(
        "new session: NO foreign task id in the context",
        tL not in ctx19 and tM not in ctx19,
        ctx19[:200],
    )
    inj20 = hooks.pre_llm_call(
        session_id="sess-A", user_message="lanjutkan", is_first_turn=True
    )
    check(
        "owning session: Resuming task injection still present",
        inj20 is not None and "Resuming task" in inj20.get("context", ""),
        str(inj20)[:200],
    )

    # tool-level replay of the sequence (status x3 allowed, mutations refused).
    h21 = handlers
    s21a = json.loads(h21["mayo_task_status"]({"task_id": tL}, session_id="sess-B"))
    s21b = json.loads(h21["mayo_task_status"]({"task_id": tM}, session_id="sess-B"))
    s21c = json.loads(h21["mayo_task_status"]({"task_id": tH}, session_id="sess-B"))
    # Task tL must pass gates first (owner checkpoint) so the foreign
    # complete reaches the ownership gate, not a gates refusal.
    ex.checkpoint(
        tL,
        phase="kerja",
        note="awal pemilik",
        evidence="bukti-awal-L",
        caller_session_id="sess-A",
    )
    cp21 = json.loads(
        h21["mayo_task_checkpoint"](
            {"task_id": tL, "phase": "kerja", "note": "x", "evidence": "e"},
            session_id="sess-B",
        )
    )
    cm21 = json.loads(
        h21["mayo_task_complete"](
            {"task_id": tL, "evidence": "gates lolos"}, session_id="sess-B"
        )
    )
    gr21 = json.loads(
        h21["mayo_grant_request"](
            {"tool": "write_file", "task_id": tL, "args": {"path": "x.md"}},
            session_id="sess-B",
        )
    )
    check(
        "tool: status x3 atas task asing BOLEH (read-only)",
        s21a.get("ok") is True and s21b.get("ok") is True and s21c.get("ok") is True,
    )
    check(
        "tool: foreign checkpoint REFUSED",
        cp21.get("ok") is False and "another session" in cp21.get("error", ""),
        json.dumps(cp21)[:200],
    )
    check(
        "tool: foreign complete REFUSED",
        cm21.get("ok") is False and "another session" in cm21.get("error", ""),
        json.dumps(cm21)[:200],
    )
    check(
        "tool: foreign grant_request REFUSED",
        gr21.get("ok") is False and "another session" in gr21.get("error", ""),
        json.dumps(gr21)[:200],
    )
    tok21, _ = _tokens_m.mint_for_task(store, tL)
    cp21b = json.loads(
        h21["mayo_task_checkpoint"](
            {
                "task_id": tL,
                "phase": "kerja",
                "note": "x",
                "evidence": "e2",
                "confirm_other_session": True,
                "confirm_token": tok21,
            },
            session_id="sess-B",
        )
    )
    check(
        "tool: checkpoint asing + token OK",
        cp21b.get("ok") is True,
        json.dumps(cp21b)[:200],
    )
    # A tool with no session_id at all (unknown agent turn) -> refused.
    cp21c = json.loads(
        h21["mayo_task_checkpoint"](
            {"task_id": tM, "phase": "kerja", "note": "x", "evidence": "e"},
        )
    )
    check(
        "tool: checkpoint without session_id REFUSED",
        cp21c.get("ok") is False and "another session" in cp21c.get("error", ""),
        json.dumps(cp21c)[:200],
    )

    # ---- adversarial --------------------------------------------------
    # A-1: a token for task X used on task Y.
    tN = _start(ex, "adv token milik A", "sess-A", req="req-c8-n")
    tO = _start(ex, "adv token lain milik A", "sess-A", req="req-c8-o")
    tokN, _ = _tokens_m.mint_for_task(store, tN)
    a1 = ex.checkpoint(
        tO,
        phase="kerja",
        note="token task lain",
        evidence="e",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tokN,
    )
    check(
        "A-1 token for task X used on task Y REFUSED",
        a1.get("ok") is False and "invalid" in a1.get("error", "").lower(),
        json.dumps(a1)[:200],
    )

    # A-2: token kedaluwarsa.
    tokO, _ = _tokens_m.mint_for_task(store, tO)
    store.conn.execute(
        "UPDATE confirm_tokens SET expires_at=? WHERE token_hash=?",
        (time.time() - 10, _tokens_m.token_hash(tokO)),
    )
    store.conn.commit()
    a2 = ex.checkpoint(
        tO,
        phase="kerja",
        note="token basi",
        evidence="e",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tokO,
    )
    check(
        "A-2 token kedaluwarsa DITOLAK",
        a2.get("ok") is False and "invalid" in a2.get("error", "").lower(),
        json.dumps(a2)[:200],
    )

    # A-3: token replay after use.
    tokO2, _ = _tokens_m.mint_for_task(store, tO)
    ok3 = ex.checkpoint(
        tO,
        phase="kerja",
        note="pakai pertama",
        evidence="e-pertama",
        caller_session_id="sess-B",
        confirm_other_session=True,
        confirm_token=tokO2,
    )
    check("A-3a pemakaian pertama token OK", ok3.get("ok") is True)
    a3 = ex.checkpoint(
        tO,
        phase="kerja",
        note="replay",
        evidence="e-replay",
        caller_session_id="sess-A",
        confirm_other_session=True,
        confirm_token=tokO2,
    )
    check(
        "A-3b replay of the same token REFUSED (single-use)",
        a3.get("ok") is False and "invalid" in a3.get("error", "").lower(),
        json.dumps(a3)[:200],
    )

    # A-4: complete on an ALREADY-done foreign task -> "already done".
    tP = _start(ex, "adv done milik A", "sess-A", req="req-c8-p")
    ex.checkpoint(
        tP, phase="kerja", note="awal", evidence="bukti-p", caller_session_id="sess-A"
    )
    ex.complete(tP, evidence="gates_check lolos; bukti-p", caller_session_id="sess-A")
    a4 = ex.complete(tP, evidence="coba lagi", caller_session_id="sess-B")
    check(
        "A-4 complete on an already-done foreign task -> already done",
        a4.get("ok") is False and "already done" in a4.get("error", ""),
        json.dumps(a4)[:200],
    )

    # A-5: no token-mint tool for the agent.
    check(
        "A-5 no confirm-token tool in SCHEMAS (agent cannot mint)",
        not any("confirm" in name and "token" in name for name in _tools_m.SCHEMAS),
    )

    # A-6: grant_request without task_id -> allowed.
    g6 = ex.grant_request(
        "terminal",
        session_id="sess-B",
        task_id="",
        note="tanpa task",
        caller_session_id="sess-B",
    )
    check(
        "A-6 grant_request without task_id OK",
        g6.get("ok") is True,
        json.dumps(g6)[:200],
    )

    # A-7: an ownerless task (session_id="") stays mutable — the
    # documented boundary: a CLI/operator-made task without a session
    # has no owner.
    tQ = _start(ex, "adv tanpa pemilik", "", req="req-c8-q")
    a7 = ex.checkpoint(
        tQ,
        phase="kerja",
        note="dari sesi mana pun",
        evidence="e",
        caller_session_id="sess-B",
    )
    check(
        "A-7 ownerless task (CLI) can still be checkpointed by any session",
        a7.get("ok") is True,
        json.dumps(a7)[:200],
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
    # Clean up the test tasks' GATES.md files (data/ is gitignored, but tidy).
    for tid in TASK_DIRS:
        shutil.rmtree(
            Path(__file__).parent.parent / "data" / "tasks" / tid,
            ignore_errors=True,
        )
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

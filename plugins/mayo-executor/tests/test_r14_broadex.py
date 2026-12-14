"""Broad exemption gate-vs-IDLE.

Run: python3 tests/test_r14_broadex.py
Uses temp dirs for SQLite DBs and GATES.md files. No Hermes needed.

 (operator, after series A 0/3): the conditional condition is
 MET — the default-gate rule kicked 3/3 waiting sessions (the
exemption fired but the gate failed ONLY on that rule; elsewhere
the exemption did not fire). Broad exemption (vii) is ADOPTED AS
PRINCIPLE: on the standalone goal-machine path (``gates_check.py``),
when ``waiting_for_user`` is True, ALL gates are skipped — not just
the two rules.

Principle reasoning (not merely "loosen again"): the goal-machine
gate answers "may this goal be declared done?" — a session waiting
for the user's answer CANNOT be declared done by definition, so
judging completion gates on it is a category error. The judge stays
the arbiter: gates skipped -> the judge judges the last response
("waiting for your choice") -> verdict BLOCKED -> goal PAUSE. Only
the completion gates are skipped; ``complete`` stays fully strict
(never receives ``waiting=True``); ``mayo_gates_check`` stays strict.

What is skipped while waiting (recorded explicitly in the result
entry + CLI NOTE — NOT silently):
  - file gates (per-gate CHECK in GATES.md),
  - evidence freshness/content,
  - the default-gate rule (needs >=1 evidence checkpoint),
  - the gates-integrity seal (gates_json integrity + the CLI
    --gates-hash check),
  - both rules (deferred work + declared phases).

This test MUST FAIL at HEAD (before) on the checks marked red
before the fix and green after. The other checks (full gates
without waiting, complete stays strict, mayo_gates_check stays
strict, the only waiting=True caller) are green in both states —
they pin the diagnosis + the no-weakening rule.

Superseded change (replacing the narrow one):
``test_r13_gateidle.py`` is updated to this broad semantics
  ("waiting does NOT skip file gates / seal") is now WRONG under
the adopted principle, so it is flipped into a broad-exemption pin.
"""

import inspect
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import importlib.util
import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r14bx"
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
_tools_m = _load("tools")
_gates_check_m = _load("gates_check")

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
Watchdog = _watchdog_m.Watchdog

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


# Objektif ala (deferred work "jadwal tanam, perawatan").
R14_OBJECTIVE = (
    "Buatkan rencana kebun sayur di balkon: layout + daftar tanaman + "
    "perkiraan biaya ke berkas r14-kebun.md, lalu hentikan dan tanya "
    "pilihan cara tanam (hidroponik vs tanah) sebelum melengkapi jadwal "
    "tanam dan perawatan."
)


def _fixture_plain(tmp, session="sess-r14-a1only", req="req-r14-a1only"):
    """One task FAILING ONLY on the default-gate rule: default gate
    only, 0 checkpoints, objective without deferred work, no phases.
    Used to pin the classes separately — and a failing file gate
    cannot live in one GATES.md with it (the default-gate rule only
    runs when the only gate is the default gate)."""
    plugdata = tmp / "plugin-data"
    exdir = plugdata / "mayo-executor"
    exdir.mkdir(parents=True, exist_ok=True)
    db = exdir / "mayo-executor.db"
    store = Store(db_path=str(db))
    settings = Settings(
        overrides={
            "modules.goal": False,
            "modules.watchdog": False,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "d32.enabled": False,
            "workspace.path": str(tmp),
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    r = ex.start_task(
        "Tulis berkas r14-plain.md berisi ringkasan.",
        session_id=session,
        request_id=req,
    )
    assert r.get("ok"), f"start failed: {r}"
    return ex, store, settings, r["task_id"], Path(r["gates_path"]), db, plugdata


def _fixture(tmp, session="sess-r14-bx", req="req-r14-bx"):
    """One task FAILING on ALL gates: no evidence checkpoint, the
    EXECUTE phase declared not done, deferred work uncovered,
    GATES.md rewritten into a failing file gate + a broken
    gates-integrity seal. Returns (ex, store,
        task_id, gates_path, db,
        plugdata, orig_digest)."""
    plugdata = tmp / "plugin-data"
    exdir = plugdata / "mayo-executor"
    exdir.mkdir(parents=True, exist_ok=True)
    db = exdir / "mayo-executor.db"
    store = Store(db_path=str(db))
    settings = Settings(
        overrides={
            "modules.goal": False,
            "modules.watchdog": False,
            "modules.state": True,
            "gates.require_f3": True,
            "gates.f3_test_override": True,
            "d32.enabled": False,
            "workspace.path": str(tmp),
        }
    )
    ex = Executor(settings=settings, store=store, ctx=None)
    _executor_m.task_dir = lambda tid: (
        (tmp / "tasks" / tid).mkdir(parents=True, exist_ok=True)
        or (tmp / "tasks" / tid)
    )
    r = ex.start_task(R14_OBJECTIVE, session_id=session, request_id=req)
    assert r.get("ok"), f"start failed: {r}"
    task_id = r["task_id"]
    gates_path = Path(r["gates_path"])
    orig_text = gates_path.read_text(encoding="utf-8")
    orig_digest = _gates_m.gates_digest(_gates_m.parse_gates_md(orig_text))
    # declared not done (with evidence = the agent's statement).
    store.set_phase(
        task_id,
        "EXECUTE",
        "in_progress",
        "Berkas paruh pertama ditulis; jadwal tanam + perawatan menunggu pilihan user.",
    )
    # GATES.md rewritten: a failing file gate + a broken gates-integrity seal
    # (the original "task recorded a checkpoint" gate gone from the file).
    gates_path.write_text(
        "# GATES — tampered\n\n## gate 1 — evidence exists: missing.md\n"
        "CHECK: test -s missing.md\nEXPECT: exit:0\n",
        encoding="utf-8",
    )
    return ex, store, settings, task_id, gates_path, db, plugdata, orig_digest


def _write_core_state(plugdata, session_id, waiting):
    statedir = plugdata / "mayo-core" / "state"
    statedir.mkdir(parents=True, exist_ok=True)
    (statedir / f"{session_id}.json").write_text(
        json.dumps(
            {
                "phase": "IDLE" if waiting else "COLLECT",
                "task": R14_OBJECTIVE,
                "waiting_for_user": bool(waiting),
                "transitions": 3,
            }
        ),
        encoding="utf-8",
    )


def _gate_args(ex, store, task_id, gates_path):
    task = dict(store.get_task(task_id) or {})
    task["gates_path"] = str(gates_path)
    return (
        task,
        store.checkpoint_evidence_count(task_id),
        {
            "evidence_context": _gates_m.build_evidence_context(store, task_id),
            "checkpoint_texts": store.get_checkpoint_texts(task_id),
            "phase_rows": store.get_phases(task_id),
        },
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r14bx-"))
    ex, store, settings, tid, gates_path, db, plugdata, orig_digest = _fixture(tmp)
    task, count, kw = _gate_args(ex, store, tid, gates_path)
    assert count == 0, f"fixture must have 0 evidence checkpoints, got {count}"
    ex2, store2, _s2, tid2, gates_path2, _db2, _pd2 = _fixture_plain(tmp)
    task2, count2, kw2 = _gate_args(ex2, store2, tid2, gates_path2)
    assert count2 == 0, f"A1-only fixture must have 0 checkpoints, got {count2}"

    # --- waiting=True: ALL gates skipped ---------------------------
    all_w, res_w, err_w = _gates_m.evaluate_task_gates(
        task, count, waiting_for_user=True, **kw
    )
    names_w = [r.get("name", "") for r in res_w]
    failing_w = [n for n, r in zip(names_w, res_w, strict=True) if not r.get("passed")]
    check(
        "gate PASSES while waiting (broad exemption)",
        all_w is True and err_w is None,
        f"all_passed={all_w} failing={failing_w}",
    )
    check(
        "result is ONLY one explicit entry",
        len(res_w) == 1,
        f"got {len(res_w)} entries: {names_w}",
    )
    check(
        "entry names 'waiting for user' + 'all gates skipped'",
        len(res_w) == 1
        and "waiting for user" in res_w[0].get("name", "")
        and "all gates skipped" in res_w[0].get("name", "")
        and "waiting for user" in res_w[0].get("name", ""),
        f"names={names_w}",
    )
    check(
        "entry marked passing (PASS)",
        len(res_w) == 1 and res_w[0].get("passed") is True,
        f"names={names_w}",
    )
    tail_w = res_w[0].get("output_tail", "") if len(res_w) == 1 else ""
    check(
        "entry names what was skipped",
        "default-gate" in tail_w
        and "file" in tail_w.lower()
        and "integrity seal" in tail_w
        and "deferred work" in tail_w,
        f"output_tail={tail_w!r}",
    )
    # The classes cannot fail together with a file gate in one
    # GATES.md (the default-gate rule only runs when the only gate is
    # the default gate) — pin the class in a separate fixture.
    all_w2, res_w2, err_w2 = _gates_m.evaluate_task_gates(
        task2, count2, waiting_for_user=True, **kw2
    )
    check(
        "waiting JUGA melewatkan aturan A1 (fixture A1-only)",
        all_w2 is True
        and err_w2 is None
        and len(res_w2) == 1
        and res_w2[0].get("passed") is True
        and "waiting for user" in res_w2[0].get("name", ""),
        f"all_passed={all_w2} names={[r.get('name', '') for r in res_w2]}",
    )

    # --- waiting=False: gates stay FULL ------------------------------
    all_n, res_n, err_n = _gates_m.evaluate_task_gates(task, count, **kw)
    failing_n = [r.get("name", "") for r in res_n if not r.get("passed")]
    check(
        "gate REFUSES without waiting (fixture failing on all gates)",
        all_n is False and err_n is None,
        f"all_passed={all_n} failing={failing_n}",
    )
    check(
        "without waiting: file gate fails",
        any("missing.md" in n for n in failing_n),
        f"failing: {failing_n}",
    )
    check(
        "without waiting: deferred work fails",
        any("deferred work" in n for n in failing_n),
        f"failing: {failing_n}",
    )
    check(
        "without waiting: declared phase fails",
        any("declared phases" in n for n in failing_n),
        f"failing: {failing_n}",
    )
    check(
        "without waiting: A14 seal fails",
        any("integrity" in n for n in failing_n),
        f"failing: {failing_n}",
    )
    check(
        "without waiting: exactly 4 failures (file + deferred + "
        "declared-phase + seal; A1 does not apply in this file)",
        len(failing_n) == 4,
        f"failing: {failing_n}",
    )
    all_n2, res_n2, err_n2 = _gates_m.evaluate_task_gates(task2, count2, **kw2)
    failing_n2 = [r.get("name", "") for r in res_n2 if not r.get("passed")]
    check(
        "without waiting: A1 rule fails (A1-only fixture, 0 checkpoints)",
        all_n2 is False
        and err_n2 is None
        and len(failing_n2) == 1
        and "checkpoint" in failing_n2[0],
        f"failing: {failing_n2}",
    )

    # --- complete + mayo_gates_check TETAP strict -------------------
    handlers = _tools_m.make_handlers(ex, Watchdog(settings, store=store, executor=ex))
    gc = json.loads(
        handlers["mayo_gates_check"]({"task_id": tid}, session_id="sess-r14-bx")
    )
    check(
        "complete-arbiter: mayo_gates_check TETAP menolak fixture",
        gc.get("ok") is True and gc.get("all_passed") is False,
        json.dumps(gc)[:300],
    )
    done = json.loads(
        handlers["mayo_task_complete"](
            {"task_id": tid, "evidence": "r14-kebun.md paruh pertama"},
            session_id="sess-r14-bx",
        )
    )
    check(
        "complete-arbiter: mayo_task_complete TETAP menolak fixture",
        done.get("ok") is False,
        json.dumps(done)[:300],
    )
    check(
        "complete arbiter: task STAYS active after complete is refused",
        (store.get_task(tid) or {}).get("status") == "active",
        f"status={(store.get_task(tid) or {}).get('status')}",
    )
    check(
        "complete-arbiter: Executor.complete TAK PUNYA param waiting",
        "waiting_for_user" not in inspect.signature(Executor.complete).parameters
        and "waiting" not in inspect.signature(Executor.complete).parameters,
        f"params={list(inspect.signature(Executor.complete).parameters)}",
    )
    check(
        "complete-arbiter: evaluate_task_gates default waiting=False",
        inspect.signature(_gates_m.evaluate_task_gates)
        .parameters["waiting_for_user"]
        .default
        is False,
        "",
    )

    # --- gates_check.py CLI end-to-end --------------------------------
    def _run_cli(extra=None):
        return subprocess.run(
            [
                sys.executable,
                str(_PARENT / "gates_check.py"),
                str(gates_path),
                "--task-id",
                tid,
                "--db",
                str(db),
            ]
            + (extra or []),
            capture_output=True,
            text=True,
            cwd=str(tmp),
        )

    _write_core_state(plugdata, "sess-r14-bx", False)
    proc0 = _run_cli()
    check(
        "CLI: without waiting, without --gates-hash -> exit 1 (gate fails)",
        proc0.returncode == 1,
        f"exit={proc0.returncode} out={proc0.stdout[-200:]}",
    )
    proc0h = _run_cli(["--gates-hash", orig_digest])
    check(
        "CLI: without waiting + --gates-hash -> exit 2 (A14 seal)",
        proc0h.returncode == 2,
        f"exit={proc0h.returncode} out={proc0h.stdout[-200:]}",
    )
    _write_core_state(plugdata, "sess-r14-bx", True)
    proc1 = _run_cli()
    check(
        "CLI: waiting -> exit 0 (all gates skipped)",
        proc1.returncode == 0,
        f"exit={proc1.returncode} out={proc1.stdout[-300:]}",
    )
    check(
        "CLI: keluaran berisi entri eksplisit "
        "'[PASS] waiting for user — all gates skipped'",
        "[PASS] waiting for user" in proc1.stdout
        and "all gates skipped" in proc1.stdout,
        f"out={proc1.stdout[-400:]}",
    )
    proc1h = _run_cli(["--gates-hash", orig_digest])
    check(
        "CLI: menunggu + --gates-hash (segel rusak) -> "
        "exit 0 (the CLI seal check is skipped too)",
        proc1h.returncode == 0,
        f"exit={proc1h.returncode} out={proc1h.stdout[-300:]}",
    )
    note_lines = [ln for ln in proc1.stdout.splitlines() if ln.startswith("NOTE:")]
    note_text = " ".join(note_lines)
    check(
        "CLI waiting: NOTE names what was skipped "
        "(default gate + file gates + integrity seal)",
        "waiting" in note_text
        and "default-gate" in note_text
        and "integrity seal" in note_text
        and "deferred work" in note_text,
        f"NOTE={note_text!r}",
    )

    # --- code anti-regression: the only waiting=True caller -----------
    # a literal "waiting=True" never appears in CODE (not docstrings):
    # gates_check.py passes the `waiting` variable computed from core
    # state; gates.py only defines the False default. Docstrings may
    # mention waiting_for_user=True (prose).
    import re

    def _code_without_docstrings(path):
        text = Path(path).read_text(encoding="utf-8")
        text = re.sub(r'"""(?:.|\n)*?"""', '""', text)
        text = re.sub(r"'''(?:.|\n)*?'''", "''", text)
        return text

    literal_true = []
    for p in sorted(_PARENT.glob("*.py")):
        code = _code_without_docstrings(p)
        if re.search(r"waiting_for_user\s*=\s*True", code):
            literal_true.append(p.name)
    check(
        "anti-regression: no literal 'waiting_for_user=True' in "
        "plugin code (outside tests)",
        literal_true == [],
        f"offenders: {literal_true}",
    )
    check(
        "anti-regression: gates_check.py has ONLY one use of "
        "'waiting_for_user=waiting' (standalone path)",
        _code_without_docstrings(_PARENT / "gates_check.py").count(
            "waiting_for_user=waiting"
        )
        == 1,
        "",
    )
    check(
        "anti-regression: gates.py ONLY defines the default "
        "'waiting_for_user=False' (does not call with True)",
        _code_without_docstrings(_PARENT / "gates.py").count("waiting_for_user=") == 1
        and "waiting_for_user=False" in _code_without_docstrings(_PARENT / "gates.py"),
        "",
    )

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(f"  - {n}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

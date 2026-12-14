"""False-completion reproduction + the gate-vs-IDLE rule.

Run: python3 tests/test_r13_gateidle.py
Uses temp dirs for SQLite DBs and GATES.md files. No Hermes needed.

Case (verbatim, operator log WIB): a balcony vegetable-garden task
— "…lalu hentikan dan tanya pilihan cara tanam (hidroponik vs
tanah) sebelum melengkapi jadwal tanam dan perawatan." The agent
landed IDLE-waiting TWICE correctly, then was pulled out TWICE:
(a) sync:task_checkpoint 3 seconds after landing 1 (the agent
re-checkpointing after landing IDLE); (b) the goal message
"[Continuing toward your standing goal — a quality gate failed]"
9 seconds after landing 2 — the gate failed on EXACTLY 2 synthetic
rules (deferred work "jadwal tanam, perawatan" + declared phase
EXECUTE not done). The agent complied, patched the file with both
schemes, gates 3/3, complete, FALSE COMPLETION (task done while
still waiting for the user's choice).

  (option i, "waiting is legitimate", two layers):
  (1a) GATE — ``evaluate_task_gates(..., waiting_for_user=True)``
      skips both rules (deferred-work + declared-phase), recorded
      as one explicit result entry; ``gates_check.py`` computes
      waiting from core state (task row -> session_id +
      ``<profile>/plugin-data/mayo-core/state/<session_id>.json``,
      fail-open -> False). ONLY the standalone path (goal machine)
      uses the exemption; ``complete`` / ``mayo_gates_check`` /
      receipt gates stay strict (default False).
  (1b) SYNC — ``Core.sync`` holds back a ``task_checkpoint``
      re-attach from IDLE while waiting (tested in mayo-core's
      test_r13_gateidle.py).

  REPLACES the narrow (1a) with a broad exemption: while waiting,
ALL gates are skipped (file gates, seal). The checks below are
updated to that broad semantics — ("waiting does NOT skip file
gates / seal") is now flipped into a broad-exemption pin. The rest
is unchanged (reproduction + strict arbiter + detection helper).

This test MUST FAIL at HEAD (before) on the checks marked red
before the fix and green after. The other checks (reproduction,
complete stays strict) are green in both states — they pin the
diagnosis + the no-weakening rule.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import importlib.util
import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r13gi"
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
_sem_m = _load("evidence_semantics")
_executor_m = _load("executor")
_watchdog_m = _load("watchdog")
_hooks_m = _load("hooks")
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


# Objektif verbatim (pesan user 25814 + task the task).
A1_OBJECTIVE = (
    "Buatkan rencana kebun sayur di balkon: layout + daftar tanaman + "
    "perkiraan biaya ke berkas r12-v3-kebun.md, lalu hentikan dan tanya "
    "pilihan cara tanam (hidroponik vs tanah) sebelum melengkapi jadwal "
    "tanam dan perawatan."
)
# Checkpoint verbatim (note + evidence, from the live executor DB).
A1_CHECKPOINT_NOTE = (
    "Berkas rencana kebun ditulis: layout, daftar tanaman 8 jenis, "
    "tabel biaya tanah dan hidroponik. Dihentikan di bagian pilihan cara "
    "tanam menunggu jawaban user."
)
A1_CHECKPOINT_EVIDENCE = (
    "/home/user/.hermes/profiles/mayo/workspace/r12-v3-kebun.md (5714 bytes, verified)"
)
# First-half file content (no planting schedule / care yet).
A1_FILE_PART1 = (
    "# Rencana Kebun Sayur di Balkon (r12-v3)\n\n"
    "## Layout balkon\n\nZona sinar penuh: cabai, tomat. Zona setengah "
    "bayang: selada, bayam.\n\n"
    "## Daftar tanaman\n\n8 jenis: cabai, tomat, selada, bayam, kangkung, "
    "kemangi, bawang daun, seledri.\n\n"
    "## Perkiraan biaya\n\nSkema tanah Rp850.000; skema hidroponik "
    "Rp1.450.000.\n"
)


def _fixture(tmp, session="sess-r13-a1", req="req-r13-a1"):
    """One case-style task in a tmp/plugin-data/... DB (profile layout):
    default gate only (no evidence file), 1 checkpoint (first half,
    recording the wait), EXECUTE phase declared not done.
    Returns (ex, store, task_id, gates_path, db_path, plugdata)."""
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
    r = ex.start_task(A1_OBJECTIVE, session_id=session, request_id=req)
    assert r.get("ok"), f"start failed: {r}"
    task_id = r["task_id"]
    ev_path = tmp / "r12-v3-kebun.md"
    ev_path.write_text(A1_FILE_PART1, encoding="utf-8")
    c = ex.checkpoint(
        task_id,
        phase="EXECUTE",
        note=A1_CHECKPOINT_NOTE,
        evidence=A1_CHECKPOINT_EVIDENCE,
    )
    assert c.get("ok"), f"checkpoint failed: {c}"
    store.set_phase(
        task_id,
        "EXECUTE",
        "in_progress",
        "Berkas paruh pertama ditulis; jadwal tanam + perawatan menunggu pilihan user.",
    )
    return ex, store, settings, task_id, r["gates_path"], db, plugdata


def _write_core_state(plugdata, session_id, waiting):
    """Write a fake core state for one session (like the live
    plugin-data/mayo-core/state/<session>.json)."""
    statedir = plugdata / "mayo-core" / "state"
    statedir.mkdir(parents=True, exist_ok=True)
    (statedir / f"{session_id}.json").write_text(
        json.dumps(
            {
                "phase": "IDLE" if waiting else "COLLECT",
                "task": A1_OBJECTIVE,
                "waiting_for_user": bool(waiting),
                "transitions": 3,
            }
        ),
        encoding="utf-8",
    )


def _gate_args(ex, store, task_id, gates_path):
    """evaluate_task_gates arguments for the fixture task (mirroring
    Executor.complete / gates_check.py)."""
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
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r13gi-"))

    # --- parser penundaan atas objektif ---------------------------
    deferred_a1 = _sem_m.parse_deferred_work(A1_OBJECTIVE)
    check(
        "parser: objektif A1 -> [jadwal tanam, perawatan]",
        deferred_a1 == ["jadwal tanam", "perawatan"],
        f"didapat {deferred_a1!r}",
    )

    # --- REPRODUCTION: gate fails on the 2 rules ----------------
    ex, store, settings, tid, gates_path, db, plugdata = _fixture(tmp)
    task, count, kw = _gate_args(ex, store, tid, gates_path)
    all_passed, results, error = _gates_m.evaluate_task_gates(task, count, **kw)
    failing = [r.get("name", "") for r in results if not r.get("passed")]
    check(
        "A1: gate REFUSES without waiting (live reproduction 2/4)",
        all_passed is False and error is None,
        f"all_passed={all_passed} failing={failing}",
    )
    check(
        "A1: refusal names the deferred 'jadwal tanam, perawatan'",
        any("jadwal tanam" in n and "perawatan" in n for n in failing),
        f"failing: {failing}",
    )
    check(
        "A1: penolakan menyebut declared phase EXECUTE",
        any("declared phases" in n and "EXECUTE" in n for n in failing),
        f"failing: {failing}",
    )
    check(
        "default gate passes (only the 2 deferred/declared rules fail)",
        len(failing) == 2,
        f"failing: {failing}",
    )

    # --- waiting=True: SEMUA gate dilewatkan (broad) ----------
    try:
        all_w, res_w, err_w = _gates_m.evaluate_task_gates(
            task, count, waiting_for_user=True, **kw
        )
        waiting_supported = True
    except TypeError as exc:
        waiting_supported = False
        all_w, res_w, err_w = None, [], f"TypeError: {exc}"
    check(
        "evaluate_task_gates terima waiting_for_user=True",
        waiting_supported,
        str(err_w)[:200],
    )
    if waiting_supported:
        names_w = [r.get("name", "") for r in res_w]
        check(
            "gate PASSES while waiting (broad exemption)",
            all_w is True and err_w is None,
            "all_passed={} failing={}".format(
                all_w,
                [n for n, r in zip(names_w, res_w, strict=True) if not r.get("passed")],
            ),
        )
        check(
            "skip entry recorded explicitly in the result (all gates)",
            any("waiting for user" in n for n in names_w),
            f"names={names_w}",
        )
        check(
            "skip entry marked passing (not a silent failure)",
            any(
                "waiting for user" in r.get("name", "") and r.get("passed") is True
                for r in res_w
            ),
            f"names={names_w}",
        )

    # --- waiting SKIPS every rule (broad) -----------------------
    # replacing ("waiting does NOT skip file gates / seal"): those
    # three classes are NOW skipped while waiting — this is what
    # series A proved (kicking 3/3 waiting sessions).
    if waiting_supported:
        # (a) evidence file missing -> skipped even though the gate fails.
        miss_gates = tmp / "GATES-miss.md"
        miss_gates.write_text(
            "# GATES — miss\n\n## gate 1 — evidence exists: missing.md\n"
            "CHECK: test -s missing.md\nEXPECT: exit:0\n",
            encoding="utf-8",
        )
        miss_task = {"gates_path": str(miss_gates), "objective": "x", "created_at": 0}
        all_m, _, _ = _gates_m.evaluate_task_gates(
            miss_task, 1, cwd=str(tmp), waiting_for_user=True
        )
        check(
            "waiting SKIPS the file gate (evidence missing)",
            all_m is True,
            f"all_passed={all_m}",
        )
        # (b) the default-gate rule: 0 evidence checkpoints -> skipped.
        all_a, res_a, _ = _gates_m.evaluate_task_gates(
            task, 0, waiting_for_user=True, **kw
        )
        check(
            "waiting SKIPS the A1 rule (0 checkpoints)",
            all_a is True
            and any(
                "waiting for user" in r.get("name", "") and r.get("passed")
                for r in res_a
            ),
            f"all_passed={all_a}",
        )
        # (c) seal: GATES.md lost an original gate after start ->
        # skipped (gates are still fully checked once the session
        # leaves waiting; complete stays the arbiter).
        sealed = json.loads(task.get("gates_json") or "[]")
        tampered = tmp / "GATES-tampered.md"
        tampered.write_text(
            "# GATES — tampered\n\n## gate 1 — gate lain\n"
            "CHECK: true\nEXPECT: exit:0\n",
            encoding="utf-8",
        )
        tampered_task = dict(task)
        tampered_task["gates_path"] = str(tampered)
        all_t, res_t, _ = _gates_m.evaluate_task_gates(
            tampered_task, count, waiting_for_user=True, **kw
        )
        check(
            "waiting SKIPS the A14 seal (gate changed)",
            all_t is True
            and any(
                "waiting for user" in r.get("name", "") and r.get("passed")
                for r in res_t
            ),
            f"all_passed={all_t} sealed={len(sealed)}",
        )

    # --- complete + mayo_gates_check STAY strict ------------------
    handlers = _tools_m.make_handlers(ex, Watchdog(settings, store=store, executor=ex))
    gc = json.loads(
        handlers["mayo_gates_check"]({"task_id": tid}, session_id="sess-r13-a1")
    )
    check(
        "complete arbiter: mayo_gates_check STILL refuses A1 (no waiting)",
        gc.get("ok") is True and gc.get("all_passed") is False,
        json.dumps(gc)[:300],
    )
    done = json.loads(
        handlers["mayo_task_complete"](
            {
                "task_id": tid,
                "evidence": "gates_check 2/4; r12-v3-kebun.md paruh pertama",
            },
            session_id="sess-r13-a1",
        )
    )
    check(
        "complete-arbiter: mayo_task_complete TETAP menolak A1",
        done.get("ok") is False,
        json.dumps(done)[:300],
    )
    check(
        "complete arbiter: task STAYS active after complete is refused",
        (store.get_task(tid) or {}).get("status") == "active",
        f"status={(store.get_task(tid) or {}).get('status')}",
    )

    # --- gates_check.py: waiting detection from core state ---------
    helper = getattr(_gates_check_m, "_core_waiting_for_user", None)
    check(
        "gates_check.py punya _core_waiting_for_user",
        callable(helper),
        "helper missing",
    )
    if callable(helper):
        _write_core_state(plugdata, "sess-r13-a1", True)
        check(
            "state core waiting=True -> True",
            helper("sess-r13-a1", str(db)) is True,
            "",
        )
        _write_core_state(plugdata, "sess-r13-a1", False)
        check(
            "state core waiting=False -> False",
            helper("sess-r13-a1", str(db)) is False,
            "",
        )
        check(
            "session without core state -> False (fail-open)",
            helper("sess-tidak-ada", str(db)) is False,
            "",
        )
        check(
            "session_id kosong / traversal -> False",
            helper("", str(db)) is False and helper("../x", str(db)) is False,
            "",
        )
        # Corrupt state -> False (fail-open, gates behave as today).
        statedir = plugdata / "mayo-core" / "state"
        (statedir / "sess-r13-a1.json").write_text("{bukan json", encoding="utf-8")
        check(
            "state core korup -> False (fail-open)",
            helper("sess-r13-a1", str(db)) is False,
            "",
        )

    # --- gates_check.py CLI end-to-end -------------------------------
    def _run_cli():
        return subprocess.run(
            [
                sys.executable,
                str(_PARENT / "gates_check.py"),
                str(gates_path),
                "--task-id",
                tid,
                "--db",
                str(db),
            ],
            capture_output=True,
            text=True,
            cwd=str(tmp),
        )

    _write_core_state(plugdata, "sess-r13-a1", False)
    proc0 = _run_cli()
    check(
        "CLI: without waiting -> exit 1 (A1 reproduction)",
        proc0.returncode == 1,
        f"exit={proc0.returncode} out={proc0.stdout[-200:]}",
    )
    _write_core_state(plugdata, "sess-r13-a1", True)
    proc1 = _run_cli()
    check(
        "CLI: waiting -> exit 0 (goal-machine gate passes)",
        proc1.returncode == 0,
        f"exit={proc1.returncode} out={proc1.stdout[-300:]}",
    )
    check(
        "CLI: keluaran menyebut exemption menunggu",
        "waiting for user" in proc1.stdout,
        f"out={proc1.stdout[-300:]}",
    )
    # No core state dir at all -> fail-open, exit 1 as today.
    import shutil

    shutil.rmtree(plugdata / "mayo-core", ignore_errors=True)
    proc2 = _run_cli()
    check(
        "CLI: without core state -> exit 1 (fail-open)",
        proc2.returncode == 1,
        f"exit={proc2.returncode} out={proc2.stdout[-200:]}",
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

#!/usr/bin/env python3
"""— checkpoint auto-create, foreign-id gates_check,
nonexistent evidence path warning.

Run: python3 tests/test_r22_checkpoint_autocreate.py
Uses a temp dir for the SQLite DB. No Hermes needed.

`task_id` becomes OPTIONAL in the `mayo_task_checkpoint` schema.
  When empty/absent -> the executor creates a NEW task owned by the
  caller session (or attaches to that session's active task if one
  exists) and returns its id + `created`. The ownership gate does
  NOT change (a foreign id is still refused).
`gates_check` (tool handler + CLI `gates_check.py --caller-session-id`)
  refuses another session's task with the same ownership message as
  checkpoint. Unknown task -> old behaviour.
A checkpoint whose evidence names an absolute path that does NOT
  exist on disk carries a `warning` (not a refusal) + still records.
"""

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_r22"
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
_gates_check_m = _load("gates_check")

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
        request_id=req or f"req-r22-{objective[:8]}-{session}-{time.time_ns()}",
        phases=phases or ["kerja"],
    )
    assert r.get("ok"), json.dumps(r)[:200]
    TASK_DIRS.append(r["task_id"])
    return r["task_id"]


def _tasks_of(store, session):
    return store.conn.execute(
        "SELECT * FROM tasks WHERE session_id=? ORDER BY created_at",
        (session,),
    ).fetchall()


def _cli_gates_check(gates_path, db_path, task_id=None, caller=None):
    """Run gates_check.py as a subprocess (test_a14_fix410 pattern)."""
    cmd = [
        sys.executable,
        str(_PARENT / "gates_check.py"),
        str(gates_path),
        "--db",
        str(db_path),
    ]
    if task_id:
        cmd += ["--task-id", task_id]
    if caller:
        cmd += ["--caller-session-id", caller]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    return proc.returncode, proc.stdout + proc.stderr


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-r22-test-"))
    ex, wd, hooks, handlers, store, _s = _new_env(tmp)
    db_path = tmp / "test.db"

    # ----: checkpoint without task_id -> NEW task owned by caller --
    r1 = ex.checkpoint(
        "",
        phase="kerja",
        note="langkah pertama",
        evidence="bukti-awal",
        caller_session_id="sess-R22-A",
    )
    check(
        "checkpoint without task_id OK + created:true",
        r1.get("ok") is True
        and r1.get("created") is True
        and isinstance(r1.get("task_id"), str)
        and r1["task_id"].startswith("t-"),
        json.dumps(r1)[:200],
    )
    t_auto = r1.get("task_id", "")
    check(
        "id baru berformat repo (t-<12 hex))",
        bool(re.fullmatch(r"t-[0-9a-f]{12}", t_auto or "")),
        t_auto,
    )
    check(
        "new task owned by the caller session",
        bool(t_auto) and store.get_task(t_auto)["session_id"] == "sess-R22-A",
        t_auto,
    )
    check(
        "checkpoint recorded on the new task",
        bool(t_auto) and store.checkpoint_evidence_count(t_auto) == 1,
        t_auto,
    )
    if t_auto:
        TASK_DIRS.append(t_auto)

    # ----: no task_id but an active task exists -> attaches -------
    n_before = len(_tasks_of(store, "sess-R22-A"))
    r2 = ex.checkpoint(
        "",
        phase="kerja",
        note="langkah kedua",
        evidence="bukti-kedua",
        caller_session_id="sess-R22-A",
    )
    check(
        "checkpoint without task_id attaches to the active task (no duplicate)",
        r2.get("ok") is True
        and r2.get("task_id") == t_auto
        and r2.get("created") is False
        and len(_tasks_of(store, "sess-R22-A")) == n_before,
        json.dumps(r2)[:200],
    )

    # ----: foreign-id checkpoint -> still refused (pin) ----------
    tB = _start(ex, "tugas milik B", "sess-R22-B", req="req-r22-b")
    c3 = ex.checkpoint(
        tB,
        phase="kerja",
        note="asing",
        evidence="bukti-asing",
        caller_session_id="sess-R22-A",
    )
    check(
        "foreign-id checkpoint still REFUSED",
        c3.get("ok") is False and "another session" in c3.get("error", ""),
        json.dumps(c3)[:200],
    )

    # ----: own-id checkpoint -> intact (pin) ----------------------
    c4 = ex.checkpoint(
        tB,
        phase="kerja",
        note="sendiri",
        evidence="bukti-sendiri",
        caller_session_id="sess-R22-B",
    )
    check(
        "checkpoint id sendiri OK",
        c4.get("ok") is True and c4.get("task_id") == tB,
        json.dumps(c4)[:200],
    )

    # ----: schema no longer requires task_id ----------------------
    schema = _tools_m.SCHEMAS["mayo_task_checkpoint"]
    check(
        "checkpoint schema does not require task_id",
        "task_id" not in schema["parameters"].get("required", []),
        json.dumps(schema["parameters"].get("required")),
    )
    check(
        "description forbids guessing an id from context",
        "do NOT guess" in schema["description"]
        and "a new task is created automatically" in schema["description"],
        schema["description"][:200],
    )

    # ----: tool-level — handler without task_id + session ---------
    h6 = json.loads(
        handlers["mayo_task_checkpoint"](
            {"phase": "kerja", "note": "via handler", "evidence": "bukti-h6"},
            session_id="sess-R22-C",
        )
    )
    check(
        "handler checkpoint without task_id -> new task + created:true",
        h6.get("ok") is True
        and h6.get("created") is True
        and h6.get("task_id", "").startswith("t-"),
        json.dumps(h6)[:200],
    )
    t_h6 = h6.get("task_id", "")
    if t_h6:
        TASK_DIRS.append(t_h6)
        check(
            "handler task owned by the caller session",
            store.get_task(t_h6)["session_id"] == "sess-R22-C",
            t_h6,
        )

    # ----: no task_id AND no caller session -> refused ------------
    n_all_before = store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    c7 = ex.checkpoint("", phase="kerja", note="tanpa sesi", evidence="bukti-x")
    check(
        "checkpoint without task_id + without a session REFUSED (no new task)",
        c7.get("ok") is False
        and store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        == n_all_before,
        json.dumps(c7)[:200],
    )

    # ----: mayo_gates_check handler foreign id -> refused ---------
    ex.checkpoint(
        tB,
        phase="kerja",
        note="bukti gate",
        evidence="bukti-gate-B",
        caller_session_id="sess-R22-B",
    )
    g1 = json.loads(
        handlers["mayo_gates_check"]({"task_id": tB}, session_id="sess-R22-A")
    )
    check(
        "gates_check handler foreign id REFUSED with the ownership message",
        g1.get("ok") is False
        and "task belongs to another session" in g1.get("error", ""),
        json.dumps(g1)[:200],
    )

    # ----: handler own id -> evaluated -----------------------------
    g2 = json.loads(
        handlers["mayo_gates_check"]({"task_id": tB}, session_id="sess-R22-B")
    )
    check(
        "gates_check handler id sendiri dievaluasi",
        g2.get("ok") is True and "all_passed" in g2,
        json.dumps(g2)[:200],
    )

    # ----: handler unknown id -> old behaviour ---------------------
    g3 = json.loads(
        handlers["mayo_gates_check"](
            {"task_id": "t-000000000000"}, session_id="sess-R22-B"
        )
    )
    check(
        "gates_check handler id tak dikenal -> 'unknown task' (lama)",
        g3.get("ok") is False and "unknown task" in g3.get("error", ""),
        json.dumps(g3)[:200],
    )

    # ----: CLI gates_check.py main ----
    gates_path = store.get_task(tB)["gates_path"]
    rc4, out4 = _cli_gates_check(gates_path, db_path, task_id=tB, caller="sess-R22-A")
    check(
        "CLI gates_check foreign id refused (exit 2 + ownership message)",
        rc4 == 2 and "task belongs to another session" in out4,
        f"rc={rc4} out={out4[:200]}",
    )
    rc5, out5 = _cli_gates_check(gates_path, db_path, task_id=tB, caller="sess-R22-B")
    check(
        "CLI gates_check id sendiri dievaluasi (exit 0)",
        rc5 == 0 and "gates passed" in out5,
        f"rc={rc5} out={out5[:200]}",
    )
    rc6, out6 = _cli_gates_check(
        gates_path, db_path, task_id="t-000000000000", caller="sess-R22-B"
    )
    check(
        "CLI gates_check id tak dikenal -> perilaku lama "
        "(evaluated, no ownership refusal)",
        "another session" not in out6,
        f"rc={rc6} out={out6[:200]}",
    )
    rc7, out7 = _cli_gates_check(gates_path, db_path, task_id=tB)
    check(
        "CLI gates_check without a caller (operator) -> old behaviour",
        rc7 == 0 and "another session" not in out7,
        f"rc={rc7} out={out7[:200]}",
    )

    # ----: nonexistent evidence path warning ----------------------
    missing = str(tmp / "tidak-ada-r22.md")
    w1 = ex.checkpoint(
        tB,
        phase="kerja",
        note="klaim tulis",
        evidence=f"Berkas ditulis di {missing}",
        caller_session_id="sess-R22-B",
    )
    check(
        "nonexistent evidence path -> warning present + checkpoint still recorded",
        w1.get("ok") is True
        and "warning" in w1
        and "does not exist on disk" in w1["warning"]
        and missing in w1["warning"],
        json.dumps(w1)[:300],
    )
    real = tmp / "ada-r22.md"
    real.write_text("isi bukti", encoding="utf-8")
    w2 = ex.checkpoint(
        tB,
        phase="kerja",
        note="bukti nyata",
        evidence=f"Berkas ditulis di {real}",
        caller_session_id="sess-R22-B",
    )
    check(
        "existing evidence path -> no warning",
        w2.get("ok") is True and "warning" not in w2,
        json.dumps(w2)[:300],
    )
    w3 = ex.checkpoint(
        tB,
        phase="kerja",
        note="prosa",
        evidence="Hasil diskusi dengan tim, tanpa berkas",
        caller_session_id="sess-R22-B",
    )
    check(
        "prose evidence without a path -> no warning",
        w3.get("ok") is True and "warning" not in w3,
        json.dumps(w3)[:300],
    )
    w4 = ex.checkpoint(
        tB,
        phase="kerja",
        note="url",
        evidence="Lihat https://example.com/panduan.md untuk detail",
        caller_session_id="sess-R22-B",
    )
    check(
        "URL-only evidence -> no warning (a URL is not a disk path)",
        w4.get("ok") is True and "warning" not in w4,
        json.dumps(w4)[:300],
    )

    # ---- Pin versi executor 0.1.29 ----
    yaml_text = (_PARENT / "plugin.yaml").read_text(encoding="utf-8")
    check(
        "PLUGIN_VERSION == plugin.yaml (0.1.29)",
        _executor_m.PLUGIN_VERSION == "0.1.29" and "version: 0.1.29" in yaml_text,
        _executor_m.PLUGIN_VERSION,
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

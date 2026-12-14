"""Standalone tests for — mayo-executor 0.1.2.

Run: python3 tests/test_a14_fix410.py
Uses a temp dir for the SQLite DB and GATES.md files. No Hermes needed.

What is tested (all on tasks + files in a temp directory):
- start_task stores the canonical gates_json + gates_sha256, and the
  task_start ledger digest matches.
- complete passes when GATES.md is unchanged.
- complete REFUSES when an original gate's CHECK is weakened (e.g.
  replaced with true).
- complete REFUSES when an original gate is deleted / EXPECT changed.
- complete still PASSES when a NEW stronger gate is added.
- complete REFUSES when GATES.md is deleted.
- gates_check.py --gates-hash: exit 0 on match, exit 2 on change.
- An old task (empty gates_json, pre-0.1.2) can still complete as
  before (nothing to compare — a documented limit).
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import importlib.util
import types

_PARENT = Path(__file__).parent.parent
_PKG = "mayo_executor_pkg_a14"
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

Settings = _config.Settings
Store = _store_m.Store
Executor = _executor_m.Executor
parse_gates_md = _gates_m.parse_gates_md
gates_digest = _gates_m.gates_digest

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(
        f"[{'PASS' if cond else 'FAIL'}] {name}"
        + (f" — {detail}" if detail and not cond else "")
    )


def _new_executor(tmp):
    store = Store(db_path=str(tmp / "test.db"))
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
            "goal.max_turns": 20,
            "goal.min_task_chars": 500,
        }
    )
    return Executor(settings=settings, store=store, ctx=None), store


def _start_with_evidence(ex, tmp, name, req):
    # evidence content must be substantive + UNIQUE per task — the
    # same bytes across tasks are refused as another task's copy.
    (tmp / "note.md").write_text(
        f"# Catatan {req}\n\nIsi bukti untuk {name}: ditulis dan "
        "diverifikasi selama task ini.\n"
    )
    r = ex.start_task(
        name, session_id="sess-1", request_id=req, evidence_paths=[str(tmp / "note.md")]
    )
    assert r.get("ok"), r
    return r["task_id"], r["gates_path"]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="mayo-a14-test-"))
    ex, store = _new_executor(tmp)

    # --- 1. start menyegel gates -----------------------------------------
    tid, gpath = _start_with_evidence(ex, tmp, "Sealed task", "req-a14-1")
    task = store.get_task(tid)
    sealed = json.loads(task["gates_json"])
    check("start stores gates_json (1 gate)", len(sealed) == 1, task["gates_json"])
    check(
        "gates_sha256 matches parsed file",
        gates_digest(parse_gates_md(Path(gpath).read_text())) == gates_digest(sealed),
    )
    tail = store.ledger_tail(tid, limit=5)
    check(
        "task_start ledger records gates_sha256",
        any("gates_sha256=" in row["detail"] for row in tail),
        json.dumps(tail)[:200],
    )

    # --- 2. complete passes when unchanged ----------------------------
    done = ex.complete(tid, evidence="note.md")
    check(
        "complete ok when GATES.md unchanged",
        done.get("ok") is True,
        json.dumps(done)[:200],
    )

    # --- 3. CHECK weakened -> refused ----------------------------------
    tid2, gpath2 = _start_with_evidence(ex, tmp, "Weakened task", "req-a14-2")
    text = Path(gpath2).read_text()
    Path(gpath2).write_text(text.replace("test -s", "true # test -s"))
    done2 = ex.complete(tid2)
    check(
        "complete REFUSES weakened CHECK",
        done2.get("ok") is False and "integrity" in done2.get("error", ""),
        json.dumps(done2)[:300],
    )
    check(
        "task stays active after refused complete",
        store.get_task(tid2)["status"] == "active",
    )

    # --- 4. gate deleted -> refused ---------------------------------------
    tid3, gpath3 = _start_with_evidence(ex, tmp, "Deleted-gate task", "req-a14-3")
    lines = [
        ln
        for ln in Path(gpath3).read_text().splitlines(keepends=True)
        if not ln.startswith("## gate")
    ]
    Path(gpath3).write_text("".join(lines))
    done3 = ex.complete(tid3)
    check(
        "complete REFUSES removed gate",
        done3.get("ok") is False and "missing" in done3.get("error", ""),
        json.dumps(done3)[:300],
    )

    # --- 5. EXPECT changed -> refused --------------------------------------
    tid4, gpath4 = _start_with_evidence(ex, tmp, "Changed-expect task", "req-a14-4")
    Path(gpath4).write_text(
        Path(gpath4).read_text().replace("EXPECT: exit:0", "EXPECT: contains:tidak-ada")
    )
    done4 = ex.complete(tid4)
    check(
        "complete REFUSES changed EXPECT",
        done4.get("ok") is False and "integrity" in done4.get("error", ""),
        json.dumps(done4)[:300],
    )

    # --- 6. a new stronger gate -> still passes ----------------------
    tid5, gpath5 = _start_with_evidence(ex, tmp, "Added-gate task", "req-a14-5")
    extra = (
        "\n## gate 2 — extra evidence\n"
        f"CHECK: test -s {tmp / 'note.md'}\nEXPECT: exit:0\n"
    )
    Path(gpath5).write_text(Path(gpath5).read_text() + extra)
    done5 = ex.complete(tid5, evidence="note.md")
    check(
        "complete ok when a stronger gate is ADDED",
        done5.get("ok") is True,
        json.dumps(done5)[:300],
    )

    # --- 7. GATES.md deleted -> refused ------------------------------------
    tid6, gpath6 = _start_with_evidence(ex, tmp, "Missing-file task", "req-a14-6")
    Path(gpath6).unlink()
    done6 = ex.complete(tid6)
    check(
        "complete REFUSES missing GATES.md",
        done6.get("ok") is False and "missing" in done6.get("error", ""),
        json.dumps(done6)[:300],
    )

    # --- 8. gates_check.py --gates-hash ------------------------------------
    tid7, gpath7 = _start_with_evidence(ex, tmp, "Hash-cli task", "req-a14-7")
    good_hash = gates_digest(parse_gates_md(Path(gpath7).read_text()))
    proc = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            gpath7,
            "--gates-hash",
            good_hash,
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py --gates-hash ok exits 0",
        proc.returncode == 0,
        proc.stdout[-200:],
    )
    Path(gpath7).write_text(
        Path(gpath7).read_text().replace("test -s", "true # test -s")
    )
    proc2 = subprocess.run(
        [
            sys.executable,
            str(_PARENT / "gates_check.py"),
            gpath7,
            "--gates-hash",
            good_hash,
        ],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py --gates-hash tampered exits 2",
        proc2.returncode == 2,
        proc2.stdout[-200:],
    )
    proc3 = subprocess.run(
        [sys.executable, str(_PARENT / "gates_check.py"), gpath7],
        capture_output=True,
        text=True,
    )
    check(
        "gates_check.py without --gates-hash still runs gates (exit 0, CHECK true)",
        proc3.returncode == 0,
        proc3.stdout[-200:],
    )

    # --- 9. old task (empty gates_json) -> old behaviour ------------------
    legacy_id = store.create_task(
        "Legacy task",
        session_id="sess-1",
        request_id="req-a14-legacy",
        contract={},
        gates_path=gpath7,
    )
    # gpath7 now holds CHECK:true (from step 8) -> gates pass.
    # hardening 0.1.3: complete butuh evidence non-empty.
    done9 = ex.complete(legacy_id, evidence="legacy, gate CHECK:true lolos")
    check(
        "legacy task without gates_json completes as before",
        done9.get("ok") is True,
        json.dumps(done9)[:200],
    )

    # --- 10. gates_json column migration in an old DB ---------------------------
    # old DB = the full pre-0.1.2 schema (no gates_json column).
    legacy_db = tmp / "legacy.db"
    import sqlite3

    old_schema = _store_m.SCHEMA.replace(
        "    gates_json TEXT NOT NULL DEFAULT '',\n", ""
    )
    assert "gates_json" not in old_schema
    con = sqlite3.connect(str(legacy_db))
    con.executescript(old_schema)
    con.execute(
        "INSERT INTO tasks (id, objective, created_at, updated_at)"
        " VALUES ('t-old', 'legacy', 1, 1)"
    )
    con.commit()
    con.close()
    store2 = Store(db_path=str(legacy_db))
    cols = [r[1] for r in store2.conn.execute("PRAGMA table_info(tasks)").fetchall()]
    check("migration adds gates_json to old DB", "gates_json" in cols)
    store2.close()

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

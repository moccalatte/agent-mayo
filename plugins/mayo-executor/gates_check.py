#!/usr/bin/env python3
"""Standalone gate runner for mayo-executor (GATES.md).

Usage: python3 gates_check.py <path/to/GATES.md> [--cwd DIR] [--timeout S]
       [--gates-hash <sha256>] [--task-id ID] [--db PATH]

Exit 0 only when every gate passes. No imports from the plugin package
except ``gates`` (and, for the checkpoint rule, a read-only SQLite
peek at the executor DB via ``store``) — no model calls. The built-in
goal machine runs this as a quality gate (``/goal gate add``) and the
model can run it by hand before claiming done.

--gates-hash: the canonical hash of the ORIGINAL gates at task start
(from Executor.start_task). When given and the parsed file's gate
hash does not match, exit 2 — GATES.md was changed mid-task. Without
it, only the gates themselves run.

The raw digest is not the sole arbiter when the executor DB can be
read: adding a stronger gate changes the digest even though
complete allows it, which would make the goal-machine gate and
complete disagree. With a task id and DB, the check uses
check_gates_integrity over the sealed gates_json in the DB (original
gates intact, additions allowed). When the DB cannot be read it
falls back to digest comparison, with a note.

Single arbiter: the verdict here comes from
``gates.evaluate_task_gates`` — the SAME function ``Executor.complete``,
``mayo_gates_check``, and the receipt gates use. The default-gate rule
(a task whose only gate is the default "task recorded a checkpoint"
needs >=1 recorded checkpoint WITH evidence) is therefore enforced on
every path, not just in complete. The goal machine's quality-gate
verdict is ADVISORY: a task is done only when ``Executor.complete``
returns ``verified_completion``. When the task DB cannot be located,
the default-gate rule is reported as NOT EVALUATED (rather than
silently passed) and complete remains the arbiter.

Waiting exemption (gate-vs-IDLE, broad): when the task's owning
session is IDLE-waiting for the user, ALL gates are skipped on this
path — file gates, the integrity seal, and both completion rules —
recorded as one explicit entry, "[PASS] waiting for user — all
gates skipped". Rationale: the goal-machine gate answers "may this goal be
declared done?" — a session waiting for the user cannot be declared
done by definition, so judging completion gates on it is a category
error; the judge stays arbiter (gate skipped -> judge reads the last
response -> BLOCKED -> goal PAUSE). The waiting state is read from
mayo-core state (``_core_waiting_for_user``), fail-open. complete
never sees the exemption. The --gates-hash seal pre-check is skipped
too while waiting (the seal is one of the skipped gates; it runs
again in full once the session leaves waiting).
"""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from gates import (
    check_gates_file,
    check_gates_integrity,  # noqa: E402
    evaluate_task_gates,
    gates_digest,
    parse_gates_md,
    resolve_workspace,
)
from evidence_semantics import score_evidence_file_semantics  # noqa: E402


def _core_waiting_for_user(session_id, db_path=None):
    """True when the task's owning session is IDLE-waiting.

    Read from mayo-core state (``<profile>/plugin-data/mayo-core/
    state/<session_id>.json``, field ``waiting_for_user``) — the dir
    is derived from the executor DB path (``<profile>/plugin-data/
    mayo-executor/mayo-executor.db``), which the goal machine always
    passes via ``--db``. Read-only, fail-open: anything that fails
    (no session, no dir/file, corrupt JSON, odd path) -> False, and
    the gate behaves as before. No cross-plugin channel — it only
    reads one public core-state JSON file.
    """
    try:
        sid = (session_id or "").strip()
        if not sid or "/" in sid or "\\" in sid or ".." in sid:
            return False
        db = _db_path(db_path)
        if db is None:
            return False
        state_path = Path(db).parent.parent / "mayo-core" / "state" / f"{sid}.json"
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return bool(isinstance(data, dict) and data.get("waiting_for_user"))
    except Exception:
        return False


def _db_path(explicit=None):
    try:
        if explicit:
            return Path(explicit)
        from store import data_dir

        return data_dir() / "mayo-executor.db"
    except Exception:
        return None


def _load_task(task_id, db_path=None):
    """Full task row (read-only) or None. Used for the evidence
    freshness rule (needs created_at) and the integrity check
    (needs the sealed gates_json)."""
    try:
        db = _db_path(db_path)
        if db is None or not Path(db).is_file():
            return None
        uri = f"file:{db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception:
        return None


def _other_evidence_hashes(task_id, db_path=None):
    """{sha256: task_id} of OTHER tasks' evidence, read read-only from
    the executor DB: hashes recorded when another task was completed
    (completed_evidence) + other tasks' checkpoint hashes.
    HISTORICAL — not a re-hash of the current file (two tasks may
    share one file path; what is forbidden is the same bytes). {}
    when the DB cannot be read (the copy rule is skipped, the local
    content rules still run in evaluate_task_gates)."""
    out = {}
    try:
        db = _db_path(db_path)
        if db is None or not Path(db).is_file():
            return out
        uri = f"file:{db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            try:
                for row in conn.execute(
                    "SELECT task_id, sha256 FROM completed_evidence WHERE task_id != ?",
                    (task_id or "",),
                ).fetchall():
                    out.setdefault(row["sha256"], row["task_id"])
            except sqlite3.OperationalError:
                pass  # old pre-0.1.6 DB without this table
            try:
                for row in conn.execute(
                    "SELECT task_id, evidence_sha256 FROM checkpoints"
                    " WHERE evidence_sha256 != '' AND task_id != ?",
                    (task_id or "",),
                ).fetchall():
                    out.setdefault(row["evidence_sha256"], row["task_id"])
            except sqlite3.OperationalError:
                pass  # old pre-0.1.6 DB without this column
        finally:
            conn.close()
    except Exception:
        return out
    return out


def _checkpoint_texts(task_id, db_path=None):
    """Checkpoint texts of one task (phase + note + evidence),
    read-only corpus for the deferred-work rule. [] when the DB
    cannot be read (the rule is not evaluated on this path; complete
    remains the arbiter)."""
    try:
        db = _db_path(db_path)
        if db is None or not Path(db).is_file():
            return None
        uri = f"file:{db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            out = []
            for row in conn.execute(
                "SELECT phase, note, evidence FROM checkpoints"
                " WHERE task_id=? ORDER BY id ASC",
                (task_id,),
            ).fetchall():
                text = " ".join(
                    part
                    for part in (row["phase"], row["note"], row["evidence"])
                    if part
                ).strip()
                if text:
                    out.append(text)
            return out
        finally:
            conn.close()
    except Exception:
        return None


def _phase_rows(task_id, db_path=None):
    """Phase rows of one task, read-only — the declared-phase rule.
    None when the DB cannot be read (rule not evaluated on this path)."""
    try:
        db = _db_path(db_path)
        if db is None or not Path(db).is_file():
            return None
        uri = f"file:{db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT name, status, evidence FROM phases"
                    " WHERE task_id=? ORDER BY id ASC",
                    (task_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except Exception:
        return None


def _checkpoint_count(task_id, db_path=None):
    """Recorded checkpoint count WITH evidence for a task, read-only.
    None when the executor DB cannot be found/read (caller must say so
    explicitly). hardening 0.1.3: checkpoints without evidence
    are not counted."""
    try:
        db = _db_path(db_path)
        if db is None:
            return None
        uri = f"file:{db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE task_id=?"
                " AND TRIM(evidence) != ''",
                (task_id,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return None


def _covers_mode(args):
    """0.1.8 semantic coverage check for one
    evidence file — the CHECK behind an "evidence covers:" gate.

    Exit 0 only when EVERY aspect is covered by the file's text.
    Relative paths resolve against --cwd, else the process CWD (the
    gate runner already runs gates from the workspace), else the
    profile workspace. Prints covered/missing so the gate failure
    itself tells the agent what to add.
    """
    aspects = [a.strip() for a in (args.aspects or "").split(",") if a.strip()]
    if not aspects:
        print("--covers needs --aspects 'a,b,c' (comma-separated aspect list).")
        return 2
    p = Path(args.covers)
    if not p.is_absolute():
        base = Path(args.cwd) if args.cwd else Path(os.getcwd())
        cand = base / p
        p = cand if cand.is_file() else p
    scored = score_evidence_file_semantics(p, aspects)
    if scored["ok"]:
        print(
            f"evidence covers: {', '.join(scored['covered'])} "
            f"({len(scored['covered'])}/{len(aspects)} aspects covered)"
        )
        return 0
    print(f"evidence NOT complete: {scored['reason']}")
    if scored["covered"]:
        print(f"  covered: {', '.join(scored['covered'])}")
    if scored["missing"]:
        print(f"  not yet covered: {', '.join(scored['missing'])}")
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run GATES.md checks.")
    ap.add_argument(
        "gates_file", nargs="?", help="Path to GATES.md (not needed for --covers)"
    )
    ap.add_argument("--cwd", default=None)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument(
        "--gates-hash",
        default=None,
        help="Canonical SHA-256 of the original gates at task start; "
        "exit 2 on mismatch.",
    )
    ap.add_argument(
        "--task-id",
        default=None,
        help="Task id (default: parent dir name when it looks like t-<hex>).",
    )
    ap.add_argument(
        "--caller-session-id",
        default=None,
        help="Caller session requesting the check. "
        "If given and the task belongs to another session, the check "
        "is refused ('task belongs to another session'). Without this "
        "argument, the old behaviour (operator/goal machine).",
    )
    ap.add_argument(
        "--db",
        default=None,
        help="Executor DB path (default: plugin-data mayo-executor.db).",
    )
    ap.add_argument(
        "--covers",
        default=None,
        metavar="PATH",
        help="0.1.8 (V5): check aspect coverage of one evidence file "
        "(not GATES.md) — needs --aspects.",
    )
    ap.add_argument(
        "--aspects", default=None, help="Comma-separated aspect list for --covers."
    )
    args = ap.parse_args(argv)

    if args.covers:
        return _covers_mode(args)
    if not args.gates_file:
        print("need <path/to/GATES.md> or --covers <file> --aspects 'a,b'.")
        return 2

    path = Path(args.gates_file)
    if not path.is_file():
        print(f"GATES file not found: {path}")
        return 2
    # without --cwd, relative gates run from the profile WORKSPACE
    # (not the process CWD — the goal machine runs from the live home
    # directory). An explicit --cwd still wins.
    cwd = args.cwd or resolve_workspace()
    task_id = args.task_id
    if not task_id:
        parent = path.parent.name
        if parent.startswith("t-") and len(parent) == 14:
            task_id = parent
    task_row = _load_task(task_id, args.db) if task_id else None
    # refuse another session's task — BEFORE any gate evaluation,
    # including the waiting branch below (a foreign IDLE-waiting task
    # must NOT pass via the exemption). Same pattern as checkpoint
    # (_check_ownership): no caller (operator/goal machine) -> old
    # behaviour; ownerless task -> checked; unknown task (task_row
    # None) -> old behaviour. No confirm/transfer path here — a
    # foreign id is always refused.
    if task_row and args.caller_session_id:
        owner = task_row.get("session_id") or ""
        caller = args.caller_session_id
        if owner and caller != owner:
            print(
                f"task belongs to another session ({owner[:24]}), "
                f"not yours ({caller[:24]}) — only the owning session "
                "(or the local operator) can check gates on this task."
            )
            return 2
    # (broad exemption): when the task's owning session is
    # IDLE-waiting, ALL gates are skipped on this goal-machine path,
    # including the --gates-hash seal check below (the gates-integrity
    # seal is skipped too; gates run in full again once the session
    # leaves waiting, and complete remains the arbiter). This branch
    # MUST come before the --gates-hash block: the seal is one of the
    # skipped gates. The judge still judges the last response
    # (BLOCKED -> goal PAUSE, not done).
    waiting = (
        _core_waiting_for_user((task_row or {}).get("session_id") or "", args.db)
        if task_id
        else False
    )
    if waiting:
        print(
            "NOTE: the task's owning session is IDLE-waiting for the "
            "user's answer — all gates are skipped on this path: file "
            "gates, the default-gate rule, the integrity seal, the "
            "(deferred work / declared phases) rules; "
            "Executor.complete() remains the arbiter."
        )
        print("[PASS] waiting for user — all gates skipped")
        print("1/1 gates passed")
        return 0
    if args.gates_hash:
        # hardening 0.1.3: when the sealed gates can be read from the
        # DB, check INTEGRITY (original gates intact; additions
        # allowed), not the raw digest (the digest changes when a gate
        # is added, yet complete allows additions). Digest fallback
        # only when the DB/task cannot be read.
        sealed = None
        if task_row and task_row.get("gates_json"):
            try:
                sealed = json.loads(task_row["gates_json"])
            except ValueError:
                sealed = None
        if sealed is not None:
            ok_seal, seal_detail = check_gates_integrity(path, sealed)
            if not ok_seal:
                print(f"GATES.md changed since task start: {seal_detail} — FAIL.")
                print(
                    (
                        "Original gates must not be changed/deleted/weakened; "
                        "restore GATES.md to its original content."
                    )
                )
                return 2
        else:
            try:
                current = parse_gates_md(path.read_text(encoding="utf-8"))
            except OSError as exc:
                print(f"GATES file cannot be read: {exc}")
                return 2
            if gates_digest(current) != args.gates_hash:
                print(
                    ("GATES.md changed since task start (gate hash mismatch) — FAIL.")
                )
                print(
                    (
                        "Original gates must not be changed/deleted/weakened; "
                        "restore GATES.md to its original content."
                    )
                )
                print(
                    (
                        "NOTE: the check used the raw digest (executor DB "
                        "unreadable) — even adding a gate fails on this path; "
                        "Executor.complete() remains the arbiter."
                    )
                )
                return 2
    if task_id:
        count = _checkpoint_count(task_id, args.db)
        if count is None:
            print(
                "NOTE: checkpoint count unavailable (executor DB not found) — "
                "Default-gate rule NOT EVALUATED here; Executor.complete() remains "
                "the arbiter."
            )
            all_passed, results = check_gates_file(path, cwd=cwd, timeout=args.timeout)
        else:
            # `waiting` is always False here — the waiting branch
            # already returned 0 above, before the --gates-hash block.
            # The waiting_for_user argument is still passed (explicit
            # wiring; True is only possible from this path, never from
            # complete/mayo_gates_check/receipt gates).
            task_arg = dict(task_row) if task_row else {"gates_path": str(path)}
            task_arg["gates_path"] = str(path)
            all_passed, results, error = evaluate_task_gates(
                task_arg,
                count,
                cwd=cwd,
                timeout=args.timeout,
                evidence_context=_other_evidence_hashes(task_id, args.db),
                # the deferred-work + declared-phase rules need
                # checkpoint texts + phase rows (None = not evaluated
                # on this path; complete remains the arbiter).
                checkpoint_texts=_checkpoint_texts(task_id, args.db),
                phase_rows=_phase_rows(task_id, args.db),
                waiting_for_user=waiting,
            )
            if error:
                print(f"GATES evaluation failed: {error}")
                return 2
    else:
        print(
            "NOTE: no task id (GATES.md outside a task dir) — default-gate rule "
            "NOT EVALUATED here; Executor.complete() remains the arbiter."
        )
        all_passed, results = check_gates_file(path, cwd=cwd, timeout=args.timeout)
    if not results:
        print("No gates found in file — FAIL (a task without gates is not verifiable).")
        return 1
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"[{mark}] {r['name']} (exit {r['exit_code']})")
        if not r["passed"]:
            print(f"      CHECK: {r['check']}")
            print(f"      EXPECT: {r['expect']}")
            tail = (r["output_tail"] or "").strip().splitlines()
            for line in tail[-5:]:
                print(f"      > {line}")
    print(f"{sum(r['passed'] for r in results)}/{len(results)} gates passed")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""CLI subcommands for hermes mayo-executor.

status | watchdog | ledger | gates | grants | triage.

Deterministic, no model calls — the same entry points a cron job or an
operator uses to inspect the executor without opening a chat session.
"""

from __future__ import annotations

import json

from .confirm_tokens import TOKEN_TTL_S, mint_for_task
from .executor import PLUGIN_VERSION, Executor
from .gates import evaluate_task_gates
from .grant_flow import operator_grant_text
from .store import Store
from .watchdog import Watchdog


def _print(obj, as_json):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    else:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _grant_resolve(store, request_id, decision="granted", note=""):
    """: close one grant_requests bookkeeping row.

    ``resolve_grant_request`` existed since 0.1.8 but had NO caller
    anywhere (no CLI, no tool, no hook) — that is why the queue never
    drained: 248 pending, 0 resolved. This is the first caller.

    Scope, stated plainly so no operator mistakes it for a grant:
    resolving the row only records the human's decision in the
    executor bookkeeping table + ledger. It does NOT issue a
    mayo-observe grant — the blocked call itself is only unblocked by
    ``grant_cli.py grant --tool <tool> --hash <hash>`` (returned here
    as ``grant_cli_cmd`` when the row carries a hash). Rows without a
    hash cannot be granted by-hash at all; their ``grant_cli_cmd`` is
    empty and the decision should be ``denied``/``stale`` instead.
    """
    rows = store.conn.execute(
        "SELECT * FROM grant_requests WHERE id=?", (request_id,)
    ).fetchone()
    if rows is None:
        return {"ok": False, "error": f"unknown grant request {request_id}"}
    row = dict(rows)
    if row["status"] != "pending":
        return {
            "ok": False,
            "error": f"grant request {request_id} already {row['status']}",
        }
    ok = store.resolve_grant_request(request_id, status=decision)
    if not ok:
        return {"ok": False, "error": f"could not resolve {request_id}"}
    store.ledger_append(
        "grant_resolved",
        f"id={request_id} tool={row['tool']} decision={decision}"
        + (f" note={note}" if note else ""),
        task_id=row.get("task_id", ""),
        session_id=row.get("session_id", ""),
        plugin_version=PLUGIN_VERSION,
    )
    out = {
        "ok": True,
        "id": request_id,
        "tool": row["tool"],
        "decision": decision,
        "warning": "Bookkeeping only: this does NOT issue a "
        "mayo-observe grant. The blocked call is unblocked "
        "only by grant_cli.py (see grant_cli_cmd).",
    }
    if row.get("args_hash"):
        out["grant_cli_cmd"] = (
            f"grant_cli.py grant --tool {row['tool']} --hash {row['args_hash']}"
        )
        # Teks operator lengkap (satu sumber: grant_flow) — CLI saja.
        out["operator_text"] = operator_grant_text(row)
    else:
        out["grant_cli_cmd"] = ""
    return out


def _setup_argparse(subparser):
    subs = subparser.add_subparsers(dest="mayo_executor_cmd")
    p = subs.add_parser("status", help="Show tasks / one task")
    p.add_argument("--task", default="")
    p.add_argument("--json", action="store_true")
    p = subs.add_parser("watchdog", help="Run the watchdog evaluation")
    p.add_argument("--task", default="")
    p.add_argument("--json", action="store_true")
    p = subs.add_parser("ledger", help="Show the audit ledger tail")
    p.add_argument("--task", default="")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--verify", action="store_true", help="Verify the ledger hash chain")
    p = subs.add_parser("gates", help="Run GATES.md checks for a task")
    p.add_argument("task")
    p = subs.add_parser(
        "confirm-token",
        help="Mint a one-time cross-session abandon confirmation token (0.1.6, L4)",
    )
    p.add_argument("--task", required=True)
    p.add_argument(
        "--ttl",
        type=int,
        default=TOKEN_TTL_S,
        help="Token lifetime in seconds (default 600)",
    )
    p = subs.add_parser("pause", help="Pause an active task (0.1.6)")
    p.add_argument("--task", required=True)
    p.add_argument("--reason", required=True)
    p = subs.add_parser("resume", help="Resume a paused task (0.1.6)")
    p.add_argument("--task", required=True)
    p.add_argument("--note", default="")
    p = subs.add_parser("grants", help="List pending grant requests")
    p.add_argument("--session", default="")
    p.add_argument("--task", default="")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument(
        "--oldest",
        action="store_true",
        help="Oldest pending first (default: newest first)",
    )
    p.add_argument(
        "--summary",
        action="store_true",
        help="Queue totals instead of a page (counts by status/tool, oldest pending)",
    )
    p = subs.add_parser(
        "check-files",
        help="Report files referenced by non-terminal tasks that are "
        "missing on disk (read-only; run before cleanup/deleting "
        "artifacts)",
    )
    p.add_argument("--limit", type=int, default=500)
    p = subs.add_parser(
        "grant-resolve",
        help="Close one pending grant request "
        "(bookkeeping only — see warning in output)",
    )
    p.add_argument(
        "--id", type=int, required=True, help="grant_requests id (see grants --oldest)"
    )
    p.add_argument(
        "--decision",
        default="granted",
        choices=["granted", "denied", "stale", "expired", "duplicate"],
        help="granted: human approved it (still needs the real "
        "observe grant via grant_cli.py); denied: human "
        "refused; stale: the session/task is gone",
    )
    p.add_argument("--note", default="")
    p = subs.add_parser(
        "triage",
        help="Open-task triage report (Batch D C9): test-residue"
        " candidates vs stale vs open. Dry-run by default;"
        " --apply archives ONLY proven test-residue candidates"
        " and requires --backup-dir.",
    )
    p.add_argument("--stale-days", type=float, default=7.0)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--backup-dir", default="")
    subparser.set_defaults(func=_handle)


def _handle(args):
    cmd = getattr(args, "mayo_executor_cmd", None)
    try:
        if cmd == "status":
            ex = Executor(store=Store())
            _print(ex.status(task_id=getattr(args, "task", "") or ""), True)
        elif cmd == "watchdog":
            from .config import Settings

            wd = Watchdog(Settings(), store=Store())
            _print(wd.evaluate(task_id=getattr(args, "task", "") or None), True)
        elif cmd == "ledger":
            store = Store()
            if getattr(args, "verify", False):
                ok, checked, bad = store.ledger_verify()
                _print(
                    {
                        "hash_chain_ok": ok,
                        "entries_checked": checked,
                        "first_bad_seq": bad,
                    },
                    True,
                )
            else:
                _print(
                    {
                        "entries": store.ledger_tail(
                            getattr(args, "task", "") or "",
                            limit=getattr(args, "limit", 20),
                        )
                    },
                    True,
                )
        elif cmd == "gates":
            ex = Executor(store=Store())
            task = ex.store.get_task(args.task)
            if not task or not task["gates_path"]:
                print(
                    json.dumps({"ok": False, "error": f"no gates for task {args.task}"})
                )
                return
            # Single gate (item 10): same evaluation as
            # complete, including the checkpoint rule (hardening
            # counts checkpoints WITH evidence).
            # evidence_context is included so copies of another
            # task's evidence are rejected here too, as in complete.
            from .gates import build_evidence_context

            all_passed, results, error = evaluate_task_gates(
                task,
                ex.store.checkpoint_evidence_count(args.task),
                evidence_context=build_evidence_context(ex.store, args.task),
                # like complete — without this the CLI is blind to
                # remaining work declared as waiting.
                checkpoint_texts=ex.store.get_checkpoint_texts(args.task),
                phase_rows=ex.store.get_phases(args.task),
            )
            if error:
                print(json.dumps({"ok": False, "error": error}))
                return
            _print(
                {"task_id": task["id"], "all_passed": all_passed, "results": results},
                True,
            )
        elif cmd == "confirm-token":
            # only the operator mints tokens — no tool does.
            # The token is printed ONCE here; only its SHA-256 is stored.
            from .config import Settings

            store = Store()
            task = store.get_task(args.task)
            if not task:
                print(json.dumps({"ok": False, "error": f"unknown task {args.task}"}))
                return
            ex = Executor(settings=Settings(), store=store, ctx=None)
            token, expires_at = mint_for_task(
                store, args.task, ttl_s=getattr(args, "ttl", TOKEN_TTL_S)
            )
            store.ledger_append(
                "confirm_token_minted",
                f"task={args.task} expires_in={getattr(args, 'ttl', TOKEN_TTL_S)}s",
                task_id=args.task,
                plugin_version=PLUGIN_VERSION,
            )
            _print(
                {
                    "ok": True,
                    "task_id": args.task,
                    "token": token,
                    "expires_at": expires_at,
                    "ttl_seconds": getattr(args, "ttl", TOKEN_TTL_S),
                    "note": "Single-use, bound to this task. Give it to the "
                    "user to paste into the chat; the agent passes it "
                    "as confirm_token to mayo_task_abandon / "
                    "mayo_task_checkpoint / mayo_task_complete / "
                    "mayo_task_pause(action=pause|resume) (with "
                    "confirm_other_session=true). A valid token moves "
                    "ownership of the task to the caller's session.",
                },
                True,
            )
        elif cmd == "pause":
            ex = Executor(store=Store())
            _print(ex.pause_task(args.task, args.reason), True)
        elif cmd == "resume":
            ex = Executor(store=Store())
            _print(ex.resume_task(args.task, note=getattr(args, "note", "")), True)
        elif cmd == "grants":
            # what is blocked waiting for a
            # human grant — without digging the transcript. The operator
            # grants via mayo-observe grant_cli.py (tool + hash).
            # the list used to silently show only the newest 20
            # of N pending; the output now always carries the total so
            # the queue size is visible, plus --summary / --oldest for
            # the "oldest pending + decide" triage flow.
            store = Store()
            if getattr(args, "summary", False):
                _print({"grant_summary": store.grant_summary()}, True)
            else:
                reqs = store.pending_grant_requests(
                    session_id=getattr(args, "session", "") or "",
                    task_id=getattr(args, "task", "") or "",
                    limit=getattr(args, "limit", 20),
                    oldest_first=getattr(args, "oldest", False),
                )
                _print(
                    {
                        "pending_grant_requests": reqs,
                        "total_pending": store.grant_summary()["pending"],
                        "shown": len(reqs),
                    },
                    True,
                )
        elif cmd == "check-files":
            # read-only — no writes.
            from .executor import missing_task_files

            _print(
                missing_task_files(Store(), limit=getattr(args, "limit", 500)),
                True,
            )
        elif cmd == "triage":
            import shutil
            from pathlib import Path

            store = Store()
            if getattr(args, "apply", False):
                backup_dir = getattr(args, "backup_dir", "") or ""
                if not backup_dir:
                    _print(
                        {
                            "ok": False,
                            "error": "triage --apply requires --backup-dir"
                            " (the executor DB is copied there first)",
                        },
                        True,
                    )
                    return
                dest = Path(backup_dir).expanduser()
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy2(store.db_path, dest / "mayo-executor.db")
                result = store.archive_test_residue(
                    stale_days=getattr(args, "stale_days", 7.0),
                    dry_run=False,
                )
                result["backup"] = str(dest / "mayo-executor.db")
                _print(result, True)
            else:
                _print(
                    store.archive_test_residue(
                        stale_days=getattr(args, "stale_days", 7.0),
                        dry_run=True,
                    ),
                    True,
                )
        elif cmd == "grant-resolve":
            # first caller of store.resolve_grant_request.
            store = Store()
            _print(
                _grant_resolve(
                    store,
                    args.id,
                    decision=getattr(args, "decision", "granted"),
                    note=getattr(args, "note", "") or "",
                ),
                True,
            )
        else:
            print("Usage: hermes mayo-executor <status|watchdog|ledger|gates>")
            print(
                "  status [--task ID] | watchdog [--task ID] |"
                " ledger [--task ID] [--verify] | gates <task-id>"
            )
            print(
                "  confirm-token --task ID [--ttl S] | pause --task ID --reason R |"
                " resume --task ID [--note N] | grants [--session ID] [--task ID]"
                " [--limit N] [--oldest] [--summary]"
            )
            print(
                "  grant-resolve --id N [--decision granted|denied|stale] [--note TEXT]"
            )
            print("  check-files [--limit N]")
    except Exception as exc:  # CLI must print, not traceback
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))

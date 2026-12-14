#!/usr/bin/env python3
"""mayo-memory CLI: deterministic memory operations over the vault.

Stdlib only. This is the operator/agent write path: claim files are
never free-written, they are created and changed through this script
(or the plugin tools, which share the same store). Every command
prints one JSON envelope; the database path is explicit or resolved
from the plugin profile, never silently defaulted to a shadow file.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

# Same import pattern as review.py/digest.py/triage.py: relative when
# used as a plugin package, absolute when used top-level
# (cron script / tests).
try:  # top-level import, no parent package
    from .store import MemoryError, Store, resolve_live_db_path, shadow_db_path
    from .review import review_proposal
    from .digest import review_digest
    from .triage import triage_proposals, TRIAGE_THRESHOLD, SchemaMismatchError
except ImportError:
    from store import MemoryError, Store, resolve_live_db_path, shadow_db_path
    from review import review_proposal
    from digest import review_digest
    from triage import triage_proposals, TRIAGE_THRESHOLD, SchemaMismatchError


def _warn_if_shadow_present(db: Path) -> None:
    """Stderr-only warning when the legacy shadow DB still exists.

    Stat only — never opens it (opening a WAL DB creates -shm/-wal
    sidecars). The shadow is ignored as a source; this warning is the
    tripwire the brief asked for if it ever reappears.
    """
    try:
        shadow = shadow_db_path()
        if shadow.resolve() == db.resolve():
            print(
                "WARNING mayo-memory: --db points at the legacy shadow "
                f"location ({shadow}). That is NOT the live DB; use the "
                "live DB (profiles/<profile>/plugin-data/mayo-memory/"
                "mayo-memory.db).",
                file=sys.stderr,
            )
            return
        if shadow.exists():
            st = shadow.stat()
            print(
                "WARNING mayo-memory: the legacy shadow DB still exists "
                f"({shadow}, {st.st_size} bytes) — IGNORED, not a source "
                f"of truth. DB used by this run: {db}. Delete the shadow "
                "file after verification (not before the 0.3.4 deploy).",
                file=sys.stderr,
            )
    except Exception:
        pass  # warning must never fail the command


def _store(args) -> Store:
    vault = Path(args.vault).expanduser()
    if args.db:
        db = Path(args.db).expanduser()
    else:
        # Fail-loud: MemoryError when the live DB cannot be determined.
        db = resolve_live_db_path()
    _warn_if_shadow_present(db)
    return Store(vault, db)


def add_subcommands(sub):
    """Add the 21 memory subcommands to the given subparsers action.

    The single source of subcommand definitions: used by
    build_parser() (script) and memory_cli._setup_argparse
    (``hermes -p mayo mayo-memory``) so the two never drift.
    """
    p = sub.add_parser("remember")
    p.add_argument("--subject", required=True)
    p.add_argument("--relation", required=True)
    p.add_argument("--object", required=True)
    p.add_argument("--scope", default="semantic")
    p.add_argument("--source", default="user:direct")
    p.add_argument("--evidence", required=True)
    p.add_argument("--origin", default="user")
    p.add_argument("--confidence", type=float, default=0.8)
    p.add_argument("--verb", default="assert", choices=["assert", "revise"])
    p.add_argument("--confirm-delete", action="store_true")

    p = sub.add_parser("recall")
    p.add_argument("--query", required=True)
    p.add_argument("--scope", default=None)
    p.add_argument("--include-superseded", action="store_true")
    p.add_argument("--limit", type=int, default=10)

    p = sub.add_parser("supersede")
    p.add_argument("--id", required=True)
    p.add_argument("--object", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--evidence", required=True)
    p.add_argument("--source", default="agent")
    p.add_argument("--origin", default="agent")
    p.add_argument(
        "--confirm-delete",
        action="store_true",
        help="Only for an explicit user-confirmed deletion.",
    )

    p = sub.add_parser("revise")
    p.add_argument("--id", required=True)
    p.add_argument("--object", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--confirm-delete", action="store_true")

    p = sub.add_parser("merge")
    p.add_argument("--a", required=True)
    p.add_argument("--b", required=True)
    p.add_argument("--object", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--evidence", required=True)

    sub.add_parser("status")
    sub.add_parser("rebuild")

    p = sub.add_parser("dream")
    p.add_argument("--mode", default="light", choices=["light", "deep", "rem"])
    p.add_argument(
        "--session-db",
        default="",
        help="DEPRECATED (legacy fail-loud path): path to "
        "state.db (read-only) for proposal topics; without "
        "it topics fall back to the session id. Outside the "
        "agent there is no official replacement path yet (see "
        "REPORT B7); unrecognised schema -> exit 2.",
    )

    p = sub.add_parser("adopt")
    p.add_argument("--proposal", required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument(
        "--resolve",
        default=None,
        choices=["confirm", "deprecate"],
        help="Decision for a confirm-or-deprecate proposal "
        "(0.3.10): confirm or deprecate the target draft. "
        "Required for that action; refused elsewhere.",
    )
    p.add_argument("--reason", default="")

    p = sub.add_parser("review")
    p.add_argument("--proposal", required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument("--decision", required=True, choices=["approve", "reject"])
    p.add_argument("--reason", default="")
    p.add_argument(
        "--resolve",
        default=None,
        choices=["confirm", "deprecate"],
        help="Decision for a confirm-or-deprecate proposal on approve (0.3.10).",
    )

    p = sub.add_parser("conflicts")
    p.add_argument(
        "--limit",
        type=int,
        default=20,
        help="How many recent CONFLICT audit rows to list.",
    )

    # one-page daily review digest (read-only). The bottleneck
    # was reported as "367 proposals" — the digest separates the two
    # universes (proposal files vs claim rows), counts drafts by
    # relation, flags test-candidates, and prints the exact review
    # commands a human would run. It never approves/rejects anything.
    sub.add_parser("digest")

    # Batch reviewer triage (0.3.10): score every draft
    # capture proposal from its session transcript (read-only state.db)
    # and optionally bulk-reject the junk ones. Human-operated only:
    # there is deliberately NO agent tool for bulk reject.
    p = sub.add_parser("triage")
    p.add_argument(
        "--session-db",
        default="",
        help="DEPRECATED (legacy fail-loud path): path to "
        "state.db (read-only); without it every capture "
        "scores neutral (kept). Unrecognised schema -> "
        "exit 2, not a silent neutral score.",
    )
    p.add_argument("--threshold", type=int, default=TRIAGE_THRESHOLD)
    p.add_argument(
        "--reject-junk",
        action="store_true",
        help="Bulk-reject draft captures scoring below threshold.",
    )
    p.add_argument(
        "--reviewer",
        default="",
        help="Required with --reject-junk (audited per proposal).",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Only list/reject the first N junk proposals.",
    )

    p = sub.add_parser("pin")
    p.add_argument("--id", required=True)
    p = sub.add_parser("unpin")
    p.add_argument("--id", required=True)

    # Human-only lifecycle path (hardening): the
    # agent has no tool for draft -> confirmed (by design — it must
    # never self-confirm); a human reviewer confirms/deprecates via
    # these CLI commands. No memory_confirm / memory_deprecate agent
    # tool exists, deliberately.
    p = sub.add_parser("confirm")
    p.add_argument("--id", required=True)
    p.add_argument("--actor", default="human")
    p = sub.add_parser("deprecate")
    p.add_argument("--id", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--actor", default="human")
    # Restore: bring a superseded claim back to life — the fix for a
    # wrong supersede (tea displaced by coffee). Human-operated only,
    # default dry-run (report only); --apply performs the restore.
    # There is no agent tool for this.
    p = sub.add_parser("restore")
    p.add_argument("--id", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="human")
    p.add_argument(
        "--apply",
        action="store_true",
        help="Perform the restore (default: dry-run, report only).",
    )

    p = sub.add_parser("queue")
    p.add_argument("--session", required=True)
    p.add_argument("--note", default="")
    p.add_argument(
        "--topic",
        default="",
        help="Short topic for the session (shown on its capture "
        "proposal so a reviewer can triage without opening it).",
    )

    p = sub.add_parser("get")
    p.add_argument("--id", required=True)

    # Deterministic repairs (/): dedupe identical-body
    # active claims under one ckey; deprecate deletion-marker zombies.
    # Default dry-run (report only); --apply performs the repair.
    # Human-operated only — no agent tool exists for these.
    p = sub.add_parser("dedupe")
    p.add_argument(
        "--apply",
        action="store_true",
        help="Perform the repair (default: dry-run, report only).",
    )
    p.add_argument("--actor", default="human")
    p = sub.add_parser("cleanup-deleted")
    p.add_argument(
        "--apply",
        action="store_true",
        help="Perform the repair (default: dry-run, report only).",
    )
    p.add_argument("--actor", default="human")


def build_parser() -> argparse.ArgumentParser:
    """Script parser: --vault/--db + all subcommands."""
    ap = argparse.ArgumentParser(prog="mayo-memory")
    ap.add_argument("--vault", default="~/vault/mayo")
    ap.add_argument("--db", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    add_subcommands(sub)
    return ap


def run(args) -> int:
    """Run one command from an already-parsed argparse namespace.

    Used by main() (script) and memory_cli._handle (``hermes -p mayo
    mayo-memory``). ``args`` must carry ``vault`` and ``db`` (on the
    Hermes path both are injected from plugin config, not from flags
    — the operator never points at a DB manually there).
    """

    try:
        st = _store(args)
        try:
            if args.cmd == "remember":
                out = st.remember(
                    args.subject,
                    args.relation,
                    args.object,
                    scope=args.scope,
                    source=args.source,
                    evidence=args.evidence,
                    origin=args.origin,
                    confidence=args.confidence,
                    verb=args.verb,
                    confirm_delete=args.confirm_delete,
                )
            elif args.cmd == "recall":
                out = {
                    "results": st.recall(
                        args.query,
                        scope=args.scope,
                        include_superseded=args.include_superseded,
                        limit=args.limit,
                    )
                }
                for r in out["results"]:
                    st._audit("recall", "RECALL", r["id"], f"query={args.query[:80]!r}")
                st._db.commit()
            elif args.cmd == "supersede":
                out = st.supersede(
                    args.id,
                    args.object,
                    args.reason,
                    args.evidence,
                    source=args.source,
                    origin=args.origin,
                    confirm_delete=args.confirm_delete,
                )
            elif args.cmd == "revise":
                out = st.revise(
                    args.id,
                    args.object,
                    args.reason,
                    confirm_delete=args.confirm_delete,
                )
            elif args.cmd == "merge":
                out = st.merge(args.a, args.b, args.object, args.reason, args.evidence)
            elif args.cmd == "status":
                out = st.status()
            elif args.cmd == "rebuild":
                out = st.rebuild_index()
            elif args.cmd == "dream":
                if args.session_db:
                    print(
                        "mayo-memory: WARNING --session-db is "
                        "deprecated (B7): legacy SQL path over state.db, "
                        "fail-loud on an unrecognised schema.",
                        file=sys.stderr,
                    )
                out = st.dream(args.mode, session_db=args.session_db or None)
            elif args.cmd == "adopt":
                out = st.adopt(
                    args.proposal,
                    args.reviewer,
                    resolve=args.resolve,
                    reason=args.reason,
                )
            elif args.cmd == "review":
                out = review_proposal(
                    st,
                    args.proposal,
                    args.reviewer,
                    args.decision,
                    reason=args.reason,
                    resolve=args.resolve,
                )
            elif args.cmd == "triage":
                if args.session_db:
                    print(
                        "mayo-memory: WARNING --session-db is "
                        "deprecated (B7): legacy SQL path over state.db, "
                        "fail-loud on an unrecognised schema.",
                        file=sys.stderr,
                    )
                scored = triage_proposals(
                    st, args.session_db or None, threshold=args.threshold
                )
                junk = [
                    s
                    for s in scored
                    if s.get("score") is not None and not s.get("keep")
                ]
                kept = [
                    s for s in scored if s.get("score") is not None and s.get("keep")
                ]
                out = {
                    "drafts": len(scored),
                    "capture": len([s for s in scored if s.get("score") is not None]),
                    "keep": len(kept),
                    "junk": len(junk),
                    "threshold": args.threshold,
                    "scored": scored,
                }
                if args.reject_junk:
                    if not args.reviewer or not args.reviewer.strip():
                        raise MemoryError("triage --reject-junk needs --reviewer NAME")
                    targets = junk[: args.limit] if args.limit else junk
                    rejected = []
                    for s in targets:
                        r = review_proposal(
                            st,
                            s["proposal"],
                            args.reviewer,
                            "reject",
                            reason="triage batch: junk (score "
                            f"{s['score']}: " + ",".join(s["reasons"]) + ")",
                        )
                        rejected.append(r["rejected"])
                    out["rejected"] = rejected
            elif args.cmd == "conflicts":
                out = {"conflicts": st.conflicts(limit=args.limit)}
            elif args.cmd == "digest":
                out = review_digest(st)
            elif args.cmd == "pin":
                out = st.pin(args.id)
            elif args.cmd == "unpin":
                out = st.unpin(args.id)
            elif args.cmd == "confirm":
                out = st.confirm(args.id, actor=args.actor)
            elif args.cmd == "deprecate":
                out = st.deprecate(args.id, actor=args.actor, reason=args.reason)
            elif args.cmd == "restore":
                if not args.apply:
                    current = st.get(args.id)
                    out = {
                        "dry_run": True,
                        "would_restore": args.id,
                        "current_status": current.get("status"),
                        "current_path": current.get("path"),
                        "reason": args.reason,
                    }
                else:
                    out = st.restore(args.id, reason=args.reason, actor=args.actor)
            elif args.cmd == "queue":
                out = st.queue_session(args.session, args.note, topic=args.topic)
            elif args.cmd == "get":
                out = st.get(args.id)
            elif args.cmd == "dedupe":
                out = st.dedupe_duplicates(dry_run=not args.apply, actor=args.actor)
            elif args.cmd == "cleanup-deleted":
                out = st.cleanup_deleted_markers(
                    dry_run=not args.apply, actor=args.actor
                )
            else:  # pragma: no cover
                raise MemoryError(f"unknown command {args.cmd}")
        finally:
            st.close()
        print(
            json.dumps(
                {"ok": True, "db": str(st.db_path), **out}, ensure_ascii=False, indent=2
            )
        )
        return 0
    except MemoryError as exc:
        print(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2)
        )
        print(f"mayo-memory: FAILED — {exc}", file=sys.stderr)
        return 2
    except SchemaMismatchError as exc:  # fail-LOUD: unrecognised
        # state.db schema -> a visible exit 2, not a traceback exit 1.
        print(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2)
        )
        print(f"mayo-memory: FAILED (state.db schema) — {exc}", file=sys.stderr)
        return 2


def main(argv=None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())

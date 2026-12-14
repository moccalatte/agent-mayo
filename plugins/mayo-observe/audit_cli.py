#!/usr/bin/env python3
"""audit_cli.py — audit anchors, cross-verify, prune, lesson review.

Run by a HUMAN over SSH on the host, NOT by the agent and NOT a
Hermes tool. This is the only path that writes anchors and prunes
the audit log (the agent tool ``observe_auditlog_anchor_verify`` is
read-only cross-verification).

Commands:
    python3 ~/.hermes/profiles/<profile>/plugins/mayo-observe/audit_cli.py \
        anchor [--anchor-dir DIR]
    python3.../audit_cli.py verify
    python3.../audit_cli.py verify-anchor [--anchor PATH]
    python3.../audit_cli.py prune --keep-last N --anchor PATH
    python3.../audit_cli.py lessons list [--unreviewed] [--outcome success|failure]
    python3.../audit_cli.py lessons review <id>

- anchor: write a JSON anchor plus a full JSONL export to the anchor
  directory (default: <audit DB dir>/anchors). Refuses when the DB
  does not pass verify.
- verify: ordinary verification (chain + watermark + prune
  checkpoint).
- verify-anchor: cross-verify DB vs anchor (the newest when --anchor
  is not given). Fails (exit 1) when the anchor/export is damaged,
  the DB does not pass verify, or a total wipe is detected via the
  anchor.
- prune: delete old events, keep the N newest. Hard requirement: an
  anchor that passes cross-verification AND covers every row being
  deleted. Without an anchor (or with a stale one) it is refused and
  the DB is untouched.
- lessons: review lessons recorded from executor tasks — successful
  lessons are recorded with reviewed=0 (pending review), failed ones
  are auto-reviewed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent


def _load_module(name: str):
    path = PLUGIN_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mayo_observe_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _default_db() -> Path:
    env = os.environ.get("MAYO_OBSERVE_AUDIT_DB")
    if env:
        return Path(env)
    profile_dir = PLUGIN_DIR.parent.parent  # .../profiles/<profile>
    return profile_dir / "plugin-data" / "mayo-observe" / "mayo-observe-audit.db"


def _audit(db_path: Path):
    audit_mod = _load_module("audit")
    return audit_mod.AuditLog(db_path)


def _default_lessons_db() -> Path:
    env = os.environ.get("MAYO_OBSERVE_LESSONS_DB")
    if env:
        return Path(env)
    profile_dir = PLUGIN_DIR.parent.parent  # .../profiles/<profile>
    return profile_dir / "plugin-data" / "mayo-observe" / "mayo-observe-lessons.db"


def _lessons(db_path: Path):
    lessons_mod = _load_module("lessons")
    return lessons_mod.LessonStore(db_path)


def cmd_lessons(ns) -> int:
    store = _lessons(Path(ns.lessons_db) if ns.lessons_db else _default_lessons_db())
    try:
        if ns.lessons_cmd == "list":
            reviewed = 0 if ns.unreviewed else None
            rows = store.list(
                outcome=ns.outcome or "", reviewed=reviewed, limit=ns.limit
            )
            if not rows:
                print("no lessons.")
                return 0
            for r in rows:
                flag = "reviewed" if r.get("reviewed") else "PENDING-REVIEW"
                out = r.get("outcome") or "-"
                print(
                    f"#{r['id']} [{out}|{flag}] topic={r.get('topic') or '-'} "
                    f"session={str(r.get('session_id') or '')[:16]}"
                )
                print(f"   {r.get('lesson') or ''}")
            return 0
        if ns.lessons_cmd == "review":
            ok = store.mark_reviewed(ns.lesson_id)
            print(
                f"lesson #{ns.lesson_id}: {'marked reviewed.' if ok else 'not found.'}"
            )
            return 0 if ok else 1
        raise SystemExit(f"unknown lessons subcommand: {ns.lessons_cmd}")
    finally:
        store.close()


def _resolve_anchor(log, ns_anchor: str | None) -> Path:
    if ns_anchor:
        return Path(ns_anchor)
    latest = log.latest_anchor(log.default_anchor_dir())
    if latest is None:
        raise SystemExit(
            "no anchor yet in the anchors directory — write one first: "
            "audit_cli.py anchor"
        )
    return latest


def cmd_anchor(ns) -> int:
    log = _audit(Path(ns.db) if ns.db else _default_db())
    try:
        out = log.write_anchor(ns.anchor_dir)
    finally:
        log.close()
    print(f"anchor OK: {out['anchor_path']}")
    print(f"  export: {out['export_path']}")
    print(f"  event_count={out['event_count']} last_event_id={out['last_event_id']}")
    print(f"  last_event_hash={out['last_event_hash'][:12]}…")
    print(f"  anchor_hash={out['anchor_hash'][:12]}…")
    return 0


def cmd_verify(ns) -> int:
    log = _audit(Path(ns.db) if ns.db else _default_db())
    try:
        r = log.verify()
    finally:
        log.close()
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r["ok"] else 1


def cmd_verify_anchor(ns) -> int:
    log = _audit(Path(ns.db) if ns.db else _default_db())
    try:
        anchor = _resolve_anchor(log, ns.anchor)
        r = log.verify_against_anchor(anchor)
    finally:
        log.close()
    print(f"anchor: {anchor}")
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r["ok"] else 1


def cmd_prune(ns) -> int:
    if ns.keep_last is None:
        raise SystemExit("prune needs --keep-last N.")
    log = _audit(Path(ns.db) if ns.db else _default_db())
    try:
        anchor = _resolve_anchor(log, ns.anchor)
        out = log.prune(ns.keep_last, anchor)
    finally:
        log.close()
    print(f"prune OK (anchor: {anchor}):")
    print(
        f"  pruned={out['pruned']} kept={out['kept']} "
        f"cutoff_id={out['cutoff_id']} event_count={out['event_count']}"
    )
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=(
            "Audit anchors + cross-verify + prune for mayo-observe (human over SSH)."
        )
    )
    ap.add_argument(
        "--db", default=None, help="Audit DB path (default: Mayo plugin-data)."
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("anchor", help="Write a JSON anchor + JSONL export.")
    a.add_argument(
        "--anchor-dir",
        default=None,
        help="Anchor directory (default: <DB dir>/anchors).",
    )
    a.set_defaults(fn=cmd_anchor)
    v = sub.add_parser("verify", help="Plain verify() (chain + watermark + prune).")
    v.set_defaults(fn=cmd_verify)
    va = sub.add_parser("verify-anchor", help="Cross-verify DB vs anchor.")
    va.add_argument(
        "--anchor",
        default=None,
        help="Anchor .json file path (default: newest).",
    )
    va.set_defaults(fn=cmd_verify_anchor)
    pr = sub.add_parser(
        "prune",
        help="Retention prune (needs an anchor covering deleted rows).",
    )
    pr.add_argument(
        "--keep-last",
        type=int,
        required=True,
        help="Keep the N newest events (>=1).",
    )
    pr.add_argument(
        "--anchor",
        default=None,
        help="Anchor .json file path (default: newest).",
    )
    pr.set_defaults(fn=cmd_prune)
    le = sub.add_parser("lessons", help="Review task-outcome lessons (list/review).")
    le.add_argument(
        "--lessons-db",
        default=None,
        help=(
            "Lessons DB path (default: Mayo plugin-data; env MAYO_OBSERVE_LESSONS_DB)."
        ),
    )
    le_sub = le.add_subparsers(dest="lessons_cmd", required=True)
    ll = le_sub.add_parser("list", help="List lessons.")
    ll.add_argument(
        "--unreviewed",
        action="store_true",
        help="Only unreviewed ones (successful lessons awaiting review).",
    )
    ll.add_argument(
        "--outcome",
        default=None,
        choices=["success", "failure"],
        help="Filter outcome.",
    )
    ll.add_argument("--limit", type=int, default=20, help="Count (default 20).")
    lr = le_sub.add_parser("review", help="Mark one lesson as reviewed.")
    lr.add_argument("lesson_id", type=int, help="Lesson ID.")
    le.set_defaults(fn=cmd_lessons)
    ns = ap.parse_args(argv)
    return ns.fn(ns)


if __name__ == "__main__":
    sys.exit(main())

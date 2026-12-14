#!/usr/bin/env python3
"""mayo-retention.py — retention report + purge, dry-run by default.

Retention policy (see docs/reliability.md for the full text):

- Transcripts (Hermes state.db messages/sessions): reported, NEVER
  purged by this tool. Deleting Hermes' own DB rows from a plugin
  script is how you corrupt a profile; transcript retention is a
  Hermes/operator decision with a full profile backup.
- Lessons (mayo-observe lessons DB): archived lessons older than
  --days are purge candidates. Unreviewed lessons are never purged.
- Claims (mayo-memory index): deprecated/superseded claims older than
  --days are purge candidates for the INDEX only. The vault Markdown
  files are the record and are never deleted here; removing a claim
  for real means deleting its vault file through the memory tools so
  the audit chain records it.
- Audit/ledger chains: never purged here. Observe audit pruning has
  its own anchored path (audit_cli.py prune).

Default is --dry-run: print candidate counts, change nothing.
--apply requires --backup-dir and copies each touched DB there first;
it refuses to run without one. --project TEXT narrows candidates to
rows whose topic/scope contains TEXT (case-insensitive).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def _count(conn: sqlite3.Connection, sql: str, params: tuple) -> int:
    return int(conn.execute(sql, params).fetchone()[0])


def report(
    profile: Path, days: float, project: str, now: float | None = None
) -> dict[str, Any]:
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    like = f"%{project.lower()}%" if project else "%"
    out: dict[str, Any] = {"cutoff_days": days, "project": project or None}

    state = profile / "state.db"
    if state.is_file():
        try:
            conn = _ro(state)
            try:
                out["transcripts"] = {
                    "messages_total": _count(conn, "SELECT COUNT(*) FROM messages", ()),
                    "sessions_total": _count(conn, "SELECT COUNT(*) FROM sessions", ()),
                    "purge": "never by this tool (Hermes-owned DB)",
                }
            finally:
                conn.close()
        except sqlite3.Error as exc:
            out["transcripts"] = {"error": str(exc)}

    lessons_db = profile / "plugin-data" / "mayo-observe" / "mayo-observe-lessons.db"
    if lessons_db.is_file() and lessons_db.stat().st_size > 0:
        conn = _ro(lessons_db)
        try:
            out["lessons"] = {
                "total": _count(conn, "SELECT COUNT(*) FROM lessons", ()),
                "archived": _count(
                    conn, "SELECT COUNT(*) FROM lessons WHERE archived=1", ()
                ),
                "unreviewed": _count(
                    conn, "SELECT COUNT(*) FROM lessons WHERE reviewed=0", ()
                ),
                "purge_candidates": _count(
                    conn,
                    "SELECT COUNT(*) FROM lessons WHERE archived=1"
                    " AND reviewed=1 AND ts < ? AND lower(topic) LIKE ?",
                    (cutoff, like),
                ),
            }
        finally:
            conn.close()

    memory_db = profile / "plugin-data" / "mayo-memory" / "mayo-memory.db"
    if memory_db.is_file() and memory_db.stat().st_size > 0:
        conn = _ro(memory_db)
        try:
            out["claims"] = {
                "total": _count(conn, "SELECT COUNT(*) FROM claims", ()),
                "by_status": dict(
                    conn.execute(
                        "SELECT COALESCE(status,''), COUNT(*) FROM claims GROUP BY 1"
                    ).fetchall()
                ),
                "purge_candidates_index_only": _count(
                    conn,
                    "SELECT COUNT(*) FROM claims WHERE status IN"
                    " ('deprecated','superseded') AND updated < ?"
                    " AND lower(COALESCE(scope,'')) LIKE ?",
                    (int(cutoff), like),
                ),
                "note": "vault Markdown files are never deleted here",
            }
        finally:
            conn.close()
    return out


def apply_purge(
    profile: Path, days: float, project: str, backup_dir: Path, now: float | None = None
) -> dict[str, Any]:
    """Delete purge candidates after copying DBs to backup_dir."""
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    like = f"%{project.lower()}%" if project else "%"
    backup_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {"backup_dir": str(backup_dir)}
    targets = [
        (
            profile / "plugin-data" / "mayo-observe" / "mayo-observe-lessons.db",
            "DELETE FROM lessons WHERE archived=1 AND reviewed=1"
            " AND ts < ? AND lower(topic) LIKE ?",
            (cutoff, like),
            "lessons_deleted",
        ),
        (
            profile / "plugin-data" / "mayo-memory" / "mayo-memory.db",
            "DELETE FROM claims WHERE status IN"
            " ('deprecated','superseded') AND updated < ?"
            " AND lower(COALESCE(scope,'')) LIKE ?",
            (int(cutoff), like),
            "claims_index_deleted",
        ),
    ]
    for db, sql, params, key in targets:
        if not db.is_file() or db.stat().st_size == 0:
            result[key] = 0
            continue
        shutil.copy2(db, backup_dir / db.name)
        conn = sqlite3.connect(db, timeout=10)
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            result[key] = cur.rowcount
        finally:
            conn.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile-dir", default=os.environ.get("MAYO_PROFILE_DIR"))
    parser.add_argument("--profile", default=os.environ.get("MAYO_PROFILE", "mayo"))
    parser.add_argument("--days", type=float, default=180.0)
    parser.add_argument("--project", default="")
    parser.add_argument(
        "--dry-run", action="store_true", help="default: report only, change nothing"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually purge candidates (needs --backup-dir)",
    )
    parser.add_argument("--backup-dir", default="")
    args = parser.parse_args(argv)
    profile = (
        Path(args.profile_dir).expanduser()
        if args.profile_dir
        else Path.home() / ".hermes" / "profiles" / args.profile
    )
    print(
        json.dumps(
            report(profile, args.days, args.project), ensure_ascii=False, indent=2
        )
    )
    if args.apply:
        if not args.backup_dir:
            print("refusing --apply without --backup-dir", file=sys.stderr)
            return 2
        print(
            json.dumps(
                apply_purge(
                    profile, args.days, args.project, Path(args.backup_dir).expanduser()
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(
            "dry-run: nothing deleted (pass --apply --backup-dir DIR"
            " to purge candidates)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""mayo-observe session lessons store.

Lessons the agent extracts from past sessions are stored in
plugin-owned SQLite
(``plugin-data/mayo-observe/mayo-observe-lessons.db``) — SEPARATE
from ``state.db`` (survives core schema changes and the 90-day
prune) and SEPARATE from the decision ledger (``mayo-observe.db``)
and the audit log (``mayo-observe-audit.db``): a failed lesson
write/read does not disturb search, audit, or approval.

Honest claim: these are agent NOTES, not audit evidence. There is no
hash chain here (lessons may be corrected or deleted by the agent;
the evidence chain belongs to the audit log and the decision
ledger). Every lesson links to its ``session_id`` +
``source_message_id`` so it can be re-verified against its source
session — a lesson without a link is not stored.

Staleness: a lesson can go stale — its source session is pruned from
``state.db`` (90 days) and the link breaks, or the fact is superseded
in memory. This store does NOT judge content truth (that is the
agent's and memory's job); what it provides is
``check_links(db_path)`` — per lesson, whether its ``session_id``
still exists in ``state.db`` — so the agent/operator can drop or
re-verify lessons with broken links instead of quoting them blind.
The ``topic`` filter in ``list`` escapes LIKE wildcards (``%``/``_``
in a topic are searched literally, not as a pattern).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
import contextlib

SCHEMA_VERSION = 3
MAX_LESSON_CHARS = 1000
MAX_TOPIC_CHARS = 120
# outcome: "" (not recorded — old lessons / via the old tool), "success",
# "failure". reviewed: 0 = unreviewed (successful lessons awaiting
# human/agent review, the lesson bridge), 1 = reviewed / automatic
# (failed lessons recorded automatically without review — the failure
# itself is the evidence).

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  session_id TEXT NOT NULL,
  profile TEXT NOT NULL DEFAULT 'mayo',
  topic TEXT NOT NULL DEFAULT '',
  lesson TEXT NOT NULL,
  source_message_id INTEGER,
  outcome TEXT NOT NULL DEFAULT '',
  reviewed INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_lessons_topic ON lessons (topic);
CREATE INDEX IF NOT EXISTS idx_lessons_session ON lessons (session_id);
CREATE INDEX IF NOT EXISTS idx_lessons_ts ON lessons (ts);
"""


class LessonError(Exception):
    """Lesson store failure (fail-soft at the tool layer)."""


class LessonStore:
    """Lesson SQLite — its own connection + lock, its own file."""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._open()

    def _open(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.path),
                timeout=5.0,
                check_same_thread=False,
                isolation_level=None,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'",
                (str(SCHEMA_VERSION),),
            )
            # Migration v1 -> v2: outcome + reviewed columns for
            # executor task-outcome lessons (success = awaiting review,
            # failure = automatic). Old DBs without the columns stay readable.
            # Order matters: ALTER first, the outcome index after it —
            # CREATE INDEX on a missing column fails (v1 -> v2).
            cols = [r[1] for r in conn.execute("PRAGMA table_info(lessons)").fetchall()]
            if "outcome" not in cols:
                conn.execute(
                    "ALTER TABLE lessons ADD COLUMN outcome TEXT NOT NULL DEFAULT ''"
                )
            if "reviewed" not in cols:
                conn.execute(
                    "ALTER TABLE lessons ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0"
                )
            # Migration v2 -> v3 (12-13): archived column.
            # 318 success-unreviewed lessons had no way out except
            # mark_reviewed — which ENABLES injection.
            # archived=1 = removed from lookup/review without
            # deleting the row (the trail stays, a human decision).
            if "archived" not in cols:
                conn.execute(
                    "ALTER TABLE lessons ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_lessons_outcome ON lessons (outcome)"
            )
            self._conn = conn
        except sqlite3.Error as exc:
            raise LessonError(
                f"lesson store cannot be opened: {self.path}: {exc}"
            ) from exc

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None

    def save(
        self,
        *,
        session_id: str,
        lesson: str,
        topic: str = "",
        profile: str = "mayo",
        source_message_id: int | None = None,
        outcome: str = "",
        reviewed: int = 0,
    ) -> dict[str, Any]:
        """Save one lesson. A session link is required (re-checkable evidence).

        outcome: "" | "success" | "failure" — the outcome of the task that
        produced this lesson (the lesson bridge). reviewed: 0 = awaiting
        review (successful lesson), 1 = reviewed / automatic (failed lesson).
        """
        session_id = (session_id or "").strip()
        lesson = (lesson or "").strip()
        if not session_id:
            raise LessonError("needs 'session_id' (link to the source session).")
        if not lesson:
            raise LessonError("needs 'lesson' (lesson text, non-empty).")
        if len(lesson) > MAX_LESSON_CHARS:
            raise LessonError(f"lesson max {MAX_LESSON_CHARS} characters.")
        outcome = (outcome or "").strip().lower()
        if outcome not in ("", "success", "failure"):
            raise LessonError("outcome must be '' | 'success' | 'failure'.")
        reviewed = 1 if reviewed else 0
        topic = (topic or "").strip()[:MAX_TOPIC_CHARS]
        with self._lock:
            assert self._conn is not None
            try:
                cur = self._conn.execute(
                    (
                        "INSERT INTO lessons (ts, session_id, profile, topic, "
                        "lesson, source_message_id, outcome, reviewed) VALUES (?, ?, "
                        "?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        time.time(),
                        session_id,
                        (profile or "mayo").strip(),
                        topic,
                        lesson,
                        source_message_id,
                        outcome,
                        reviewed,
                    ),
                )
                return {"id": cur.lastrowid}
            except sqlite3.Error as exc:
                raise LessonError(f"failed to save lesson: {exc}") from exc

    def list(
        self,
        *,
        topic: str = "",
        session_id: str = "",
        outcome: str = "",
        reviewed: int | None = None,
        archived: int | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 20), 50))
        where: list[str] = []
        params: list[Any] = []
        if topic:
            # LIKE-escape: %/_ in the topic are searched literally, not as pattern.
            escaped = (
                topic.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            where.append("topic LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        if session_id:
            where.append("session_id = ?")
            params.append(session_id)
        if outcome:
            where.append("outcome = ?")
            params.append((outcome or "").strip().lower())
        if reviewed is not None:
            where.append("reviewed = ?")
            params.append(1 if reviewed else 0)
        if archived is not None:
            where.append("archived = ?")
            params.append(1 if archived else 0)
        sql = (
            "SELECT id, ts, session_id, profile, topic, lesson,"
            " source_message_id, outcome, reviewed, archived FROM lessons"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            assert self._conn is not None
            try:
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                raise LessonError(f"failed to read lessons: {exc}") from exc
        cols = (
            "id",
            "ts",
            "session_id",
            "profile",
            "topic",
            "lesson",
            "source_message_id",
            "outcome",
            "reviewed",
            "archived",
        )
        return [dict(zip(cols, r, strict=False)) for r in rows]

    def mark_reviewed(self, lesson_id: int) -> bool:
        """Mark one lesson as reviewed (the successful-lesson review path,
        the lesson bridge). True if the row exists and changed."""
        with self._lock:
            assert self._conn is not None
            try:
                cur = self._conn.execute(
                    "UPDATE lessons SET reviewed=1 WHERE id=?", (int(lesson_id),)
                )
                return cur.rowcount > 0
            except sqlite3.Error as exc:
                raise LessonError(f"failed to mark reviewed: {exc}") from exc

    def mark_archived(self, lesson_id: int) -> bool:
        """Archive one lesson: out of lookup + the review queue,
        without deleting the row and WITHOUT enabling injection
        (unlike mark_reviewed). True if the row exists."""
        with self._lock:
            assert self._conn is not None
            try:
                cur = self._conn.execute(
                    "UPDATE lessons SET archived=1 WHERE id=?", (int(lesson_id),)
                )
                return cur.rowcount > 0
            except sqlite3.Error as exc:
                raise LessonError(f"failed to archive lesson: {exc}") from exc

    def check_links(self, state_db_path: str | Path) -> dict[str, Any]:
        """Check each lesson's session link against ``state.db`` (read-only).

        -> {checked, linked, dangling, dangling_ids}. A lesson whose
        link is broken (session pruned / missing) = STALE to quote
        without re-verification — report it, do not auto-delete (deletion
        is an operator/agent decision). Failing to open state.db -> LessonError.
        """
        with self._lock:
            assert self._conn is not None
            try:
                ids = [
                    r[0]
                    for r in self._conn.execute(
                        "SELECT session_id FROM lessons"
                    ).fetchall()
                ]
            except sqlite3.Error as exc:
                raise LessonError(f"failed to read lessons: {exc}") from exc
        try:
            con = sqlite3.connect(
                f"file:{state_db_path}?mode=ro",
                uri=True,
                timeout=3.0,
                check_same_thread=False,
            )
            con.execute("PRAGMA query_only=ON")
        except sqlite3.Error as exc:
            raise LessonError(f"state.db cannot be opened read-only: {exc}") from exc
        try:
            existing = {r[0] for r in con.execute("SELECT id FROM sessions").fetchall()}
        except sqlite3.Error as exc:
            raise LessonError(f"failed to read sessions: {exc}") from exc
        finally:
            con.close()
        dangling = sorted({s for s in ids if s not in existing})
        return {
            "checked": len(ids),
            "linked": len(ids) - len(dangling),
            "dangling": len(dangling),
            "dangling_ids": dangling,
        }

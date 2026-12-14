"""mayo-observe audit log.

A dedicated SQLite file
(``plugin-data/mayo-observe/mayo-observe-audit.db``), SEPARATE from
the decision ledger (``mayo-observe.db``) and the lessons store
(``mayo-observe-lessons.db``), with its own connection, lock, and
failure path: a failed audit write NEVER fails the turn (the tool
returns ``success:false``), a failed read NEVER blocks anything, and
an audit failure NEVER touches the decision ledger. The two failure
policies differ on purpose: oversight may stop a turn, an audit log
only records — a missing audit record must not become a reason to
block the agent's work.

Contents:
- An append-only ``events`` table: SQLite triggers reject
  UPDATE/DELETE.
- A SHA-256 hash chain (``prev_hash`` / ``event_hash``) over sorted
  canonical JSON — the same pattern as the decision ledger, rewritten
  here on purpose (not imported) so the audit log keeps working if
  the approval module breaks, and vice versa.
- Redaction: only the tool name, argument names, argument hash,
  outcome, and a short note are stored. NEVER raw values or content,
  file contents, or raw commands. The free-text ``note`` is capped at
  280 characters; do not write secrets in it.

Honest claim: tamper-EVIDENT, not tamper-proof. An admin with direct
SQLite access could in theory rewrite rows; ``verify`` names the
first broken entry (``first_bad_id``) but cannot prevent the rewrite.
The audit log proves the log was not altered, not that its contents
were honest.

Retention and external anchors:
- ``write_anchor(dir)`` writes TWO files outside the DB: an anchor
  summary (``anchor-<n>-<ts>.json``) and a full JSONL export
  (``audit-export-<n>-<ts>.jsonl``, oldest event first, chain
  recomputed on write). The anchor records the genesis, event_count,
  last_event_id/hash, the export's sha256, and ``anchor_prev`` (the
  previous anchor's hash — an anchor chain).
- ``verify_against_anchor(path)`` cross-verifies: the anchor's own
  hash, the JSONL export's sha256 and hash chain, then DB vs anchor.
  A fresh DB (0 rows, no watermark) whose anchor records N>0 events
  FAILS — a total wipe including ``meta`` is detected. The DB may be
  newer than the anchor (DB event_count >= anchor); rows pruned from
  the DB still verify through the JSONL chain plus the prune
  checkpoint.
- ``prune(keep_last, anchor_path)``: retention, ONLY with an anchor
  that passes cross-verification AND covers every row being deleted
  (the anchor is the external archive). Old rows are deleted (the
  no-delete trigger is dropped and reinstalled in one transaction)
  and a prune checkpoint is kept in ``meta`` (``pruned_count``,
  ``pruned_before_id``, ``prune_last_hash``) so ``verify`` stays
  whole. Prune never deletes anchors/exports, is refused without an
  anchor, and always leaves at least one row (an empty DB is a wipe
  signal).
- Remaining honest limit: anchors and exports live in separate files
  from the DB (``plugin-data/mayo-observe/anchors/``) — they survive
  an SQL-level wipe (DELETE/DROP), but an attacker who deletes the DB
  file AND the anchor/export files (full filesystem access) is
  indistinguishable from a fresh DB. Operational mitigation: copy
  the anchors directory off the machine periodically; anchors hold
  hashes only, no sensitive values.

Anti-wipe watermark:
- ``meta`` stores ``genesis_event_hash`` (the first event's hash),
  ``genesis_ts``, and ``event_count`` (a monotonic counter, only
  rising, updated in the same transaction as the append).
- ``verify`` FAILS when: the table is empty while the watermark
  records events (total wipe), the row count differs from the
  watermark (rows removed/added outside append), the first event
  differs from the genesis watermark, or the watermark is missing
  while events exist.
- Migration: an older DB without a watermark derives one once, on
  open, from the ``events`` content at that moment — after that, any
  change fails verification. If the watermark is regenerated that
  way, ``verify`` reports ``backfilled: true`` with a note, so
  self-healing is never silent.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
import contextlib

SCHEMA_VERSION = 1
MAX_NOTE_CHARS = 280
MAX_TOOL_CHARS = 80
MAX_ARG_NAMES_CHARS = 500
MAX_REF_CHARS = 200
MAX_EXPORT_ROWS = 200  # Wart: query clamps to 200; 500 never reached
ANCHOR_FORMAT = "mayo-observe-audit-anchor/1"
# Anchor + export are written outside the DB file (survives SQL-level wipe).
ANCHOR_DIR_NAME = "anchors"

_KIND_RE = __import__("re").compile(r"^[a-z][a-z0-9_]{0,31}$")
_ACTORS = {"agent", "human", "system"}
_OUTCOMES = {"ok", "fail", "denied", "escalated", "info"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'agent',
  kind TEXT NOT NULL,
  tool TEXT NOT NULL DEFAULT '',
  arg_names TEXT NOT NULL DEFAULT '',
  args_hash TEXT NOT NULL DEFAULT '',
  outcome TEXT NOT NULL DEFAULT 'info',
  note TEXT NOT NULL DEFAULT '',
  ref TEXT NOT NULL DEFAULT '',
  prev_hash TEXT NOT NULL,
  event_hash TEXT NOT NULL,
  plugin_version TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events (kind);
CREATE INDEX IF NOT EXISTS idx_events_tool ON events (tool);
CREATE INDEX IF NOT EXISTS idx_events_session ON events (session_id);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
CREATE TRIGGER IF NOT EXISTS events_no_update
  BEFORE UPDATE ON events BEGIN
    SELECT RAISE(ABORT, 'mayo-observe-audit: events append-only');
  END;
CREATE TRIGGER IF NOT EXISTS events_no_delete
  BEFORE DELETE ON events BEGIN
    SELECT RAISE(ABORT, 'mayo-observe-audit: events append-only');
  END;
"""

# The no-delete trigger definition as its own constant — prune
# drops then reinstalls the EXACT SAME trigger in one transaction.
_TRIGGER_NO_DELETE = """CREATE TRIGGER IF NOT EXISTS events_no_delete
  BEFORE DELETE ON events BEGIN
    SELECT RAISE(ABORT, 'mayo-observe-audit: events append-only');
  END;"""


def derive_approver(row: dict[str, Any]) -> str:
    """Who approved this event, derived at read time (Batch D C4).

    No schema migration and the hash chain is untouched: the approver
    is read back out of fields already stored. auto_approve events
    carry ``auto-approve[<rule-id>]`` in the note (Batch A); grant
    events recorded by a human carry actor="human". Everything else
    was not an approval, so the field is empty — stated, not guessed.
    A stored human identity (who, not just "human") needs an identity
    system this plugin does not have; see docs/reliability.md.
    """
    note = row.get("note") or ""
    m = re.search(r"auto-approve\[([^\]]+)\]", note)
    if row.get("kind") == "auto_approve" and m:
        return f"auto-approve:{m.group(1)}"
    if row.get("actor") == "human":
        return "human"
    if row.get("kind") in ("grant", "grant_used"):
        return "human-grant"
    return ""


class AuditError(Exception):
    """Audit log failure (fail-soft at the tool layer — not fail-closed)."""


def _chain_hash(prev_hash: str, row: dict[str, Any]) -> str:
    canon = json.dumps(
        {"prev": prev_hash, **row},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _is_hash64(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _event_row_for_hash(r: tuple) -> dict[str, Any]:
    """Build the event-row dict for hash recomputation — used by verify
    and anchor-export chain verification (ONE construction, no drift)."""
    (
        rid,
        ts,
        session_id,
        actor,
        kind,
        tool,
        arg_names,
        args_hash,
        outcome,
        note,
        ref,
        prev_hash,
        event_hash,
        plugin_version,
    ) = r
    row: dict[str, Any] = {
        "ts": ts,
        "session_id": session_id,
        "actor": actor,
        "kind": kind,
        "tool": tool,
        "arg_names": arg_names,
        "args_hash": args_hash,
        "outcome": outcome,
        "note": note,
        "ref": ref,
    }
    if plugin_version:
        row["plugin_version"] = plugin_version
    return row


def _anchor_hash(record: dict[str, Any]) -> str:
    """Anchor hash over canonical JSON without its own 'anchor_hash' key."""
    canon = json.dumps(
        {k: v for k, v in record.items() if k != "anchor_hash"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _verify_export_chain(
    export_path: Path, expected_sha256: str | None = None, start_prev: str = "GENESIS"
) -> dict[str, Any]:
    """Recompute the hash chain from a JSONL export file.

    ``start_prev`` = the expected prev_hash of the first row (``"GENESIS"``
    for a full export; ``prune_last_hash`` for a post-prune export — a
    post-prune export holds only the remaining rows, its chain
    continuing from the prune checkpoint, not from GENESIS).
    -> {ok, count, first_event_id, first_event_hash, last_event_id,
        last_event_hash, reason?}. Also checks the file sha256 when asked.
    The file is NOT trusted: each row is parsed + the chain recomputed."""
    try:
        raw = export_path.read_bytes()
    except OSError as exc:
        return {"ok": False, "reason": f"anchor export file unreadable: {exc}"}
    if expected_sha256 is not None:
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expected_sha256:
            return {
                "ok": False,
                "reason": "export file sha256 does not match the anchor — "
                "export changed after the anchor was written",
            }
    prev = start_prev
    count = 0
    first_id: int | None = None
    first_hash: str | None = None
    last_id: int | None = None
    last_hash: str | None = None
    prev_id = 0
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return {"ok": False, "reason": f"export is not valid UTF-8: {exc}"}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError as exc:
            return {"ok": False, "reason": f"export line {lineno} is not JSON: {exc}"}
        try:
            rid = int(r["id"])
            row_tuple = (
                rid,
                r["ts"],
                r["session_id"],
                r["actor"],
                r["kind"],
                r["tool"],
                r["arg_names"],
                r["args_hash"],
                r["outcome"],
                r["note"],
                r["ref"],
                r["prev_hash"],
                r["event_hash"],
                r.get("plugin_version", ""),
            )
        except (KeyError, TypeError, ValueError) as exc:
            return {
                "ok": False,
                "reason": f"export line {lineno} incomplete: {exc}",
            }
        if rid <= prev_id:
            return {
                "ok": False,
                "reason": (
                    f"export line {lineno}: id not ascending ({rid} <= {prev_id})"
                ),
            }
        prev_id = rid
        if row_tuple[11] != prev:
            return {
                "ok": False,
                "reason": f"export line {lineno} (id {rid}): prev_hash broken",
            }
        if _chain_hash(prev, _event_row_for_hash(row_tuple)) != row_tuple[12]:
            return {
                "ok": False,
                "reason": f"export line {lineno} (id {rid}): event_hash mismatch",
            }
        if first_id is None:
            first_id = rid
            first_hash = row_tuple[12]
        prev = row_tuple[12]
        count += 1
        last_id = rid
        last_hash = row_tuple[12]
    if count == 0:
        return {"ok": False, "reason": "anchor export empty (0 events)"}
    return {
        "ok": True,
        "count": count,
        "first_event_id": first_id,
        "first_event_hash": first_hash,
        "last_event_id": last_id,
        "last_event_hash": last_hash,
    }


def _read_anchor(anchor_path: Path) -> dict[str, Any]:
    """Read + verify an anchor file's self-hash. -> record (dict)."""
    try:
        record = json.loads(anchor_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuditError(f"anchor unreadable: {anchor_path}: {exc}") from exc
    if not isinstance(record, dict) or record.get("format") != ANCHOR_FORMAT:
        raise AuditError(f"anchor is not {ANCHOR_FORMAT}: {anchor_path}")
    expect = _anchor_hash(record)
    if record.get("anchor_hash") != expect:
        raise AuditError("anchor hash mismatch — anchor file changed")
    return record


class AuditLog:
    """Audit SQLite — own connection + lock + file, separate from approval."""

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
            # Migration (item 10): like the ledger — new rows
            # record the plugin version; old rows (plugin_version='') stay
            # verified with the old payload.
            _cols = [r[1] for r in conn.execute("PRAGMA table_info(events)")]
            if "plugin_version" not in _cols:
                conn.execute(
                    "ALTER TABLE events ADD COLUMN"
                    " plugin_version TEXT NOT NULL DEFAULT ''"
                )
            self._backfill_watermark(conn)
            self._conn = conn
        except sqlite3.Error as exc:
            raise AuditError(f"audit log cannot be opened: {self.path}: {exc}") from exc

    def _backfill_watermark(self, conn: sqlite3.Connection) -> None:
        """One-time migration (pre-0.2.4): an old DB without a watermark is
        derived from the ``events`` contents at that time. Best-effort: on
        failure, verify will name the problem (watermark missing + events).

        Hardening-af: if the backfill REALLY runs (DB holds events but
        the watermark is missing — a legitimate migration OR meta wiped),
        its trace is recorded in meta ``watermark_backfilled=1`` and
        verify reports it (``backfilled: True``). Silent healing must
        not happen: the operator must be able to see that the watermark
        was regenerated, then compare it against the anchor."""
        try:
            has = conn.execute(
                "SELECT value FROM meta WHERE key='event_count'"
            ).fetchone()
            if has is not None:
                return
            rows = conn.execute(
                "SELECT event_hash, ts FROM events ORDER BY id ASC"
            ).fetchall()
            if not rows:
                return
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value)"
                " VALUES ('genesis_event_hash', ?)",
                (rows[0][0],),
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('genesis_ts', ?)",
                (str(rows[0][1]),),
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('event_count', ?)",
                (str(len(rows)),),
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value)"
                " VALUES ('watermark_backfilled', '1')"
            )
        except sqlite3.Error:
            pass

    def _meta(self, conn: sqlite3.Connection, key: str) -> str | None:
        try:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None

    # -- write -------------------------------------------------------------
    def append(
        self,
        *,
        kind: str,
        tool: str = "",
        session_id: str = "",
        actor: str = "agent",
        arg_names: str = "",
        args_hash: str = "",
        outcome: str = "info",
        note: str = "",
        ref: str = "",
        plugin_version: str = "",
    ) -> dict[str, Any]:
        """Append one event; return {id, event_hash, ts}.

        Hard validation here (not in the tool): kind/actor/outcome from
        allowlists, lengths capped, args_hash must be 64-hex or empty.
        """
        kind = (kind or "").strip()
        if not _KIND_RE.match(kind):
            raise AuditError(
                "kind must be [a-z0-9_], max 32 chars, starting with a letter."
            )
        actor = (actor or "agent").strip()
        if actor not in _ACTORS:
            raise AuditError(f"actor must be one of: {sorted(_ACTORS)}.")
        outcome = (outcome or "info").strip()
        if outcome not in _OUTCOMES:
            raise AuditError(f"outcome must be one of: {sorted(_OUTCOMES)}.")
        tool = (tool or "").strip()[:MAX_TOOL_CHARS]
        arg_names = (arg_names or "").strip()[:MAX_ARG_NAMES_CHARS]
        args_hash = (args_hash or "").strip().lower()
        if args_hash and not _is_hash64(args_hash):
            raise AuditError("args_hash must be 64-hex SHA-256 or empty.")
        note = (note or "").strip()[:MAX_NOTE_CHARS]
        ref = (ref or "").strip()[:MAX_REF_CHARS]
        with self._lock:
            conn = self._conn
            assert conn is not None
            try:
                conn.execute("BEGIN IMMEDIATE")
                prev = conn.execute(
                    "SELECT event_hash FROM events ORDER BY id DESC LIMIT 1"
                ).fetchone()
                prev_hash = prev[0] if prev else "GENESIS"
                ts = time.time()
                ver = (plugin_version or "").strip()
                row = {
                    "ts": ts,
                    "session_id": session_id,
                    "actor": actor,
                    "kind": kind,
                    "tool": tool,
                    "arg_names": arg_names,
                    "args_hash": args_hash,
                    "outcome": outcome,
                    "note": note,
                    "ref": ref,
                }
                if ver:
                    row["plugin_version"] = ver
                event_hash = _chain_hash(prev_hash, row)
                cur = conn.execute(
                    (
                        "INSERT INTO events (ts, session_id, actor, kind, tool, "
                        "arg_names, args_hash, outcome, note, ref, prev_hash, "
                        "event_hash, plugin_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, "
                        "?, ?, ?, ?, ?)"
                    ),
                    (
                        ts,
                        session_id,
                        actor,
                        kind,
                        tool,
                        arg_names,
                        args_hash,
                        outcome,
                        note,
                        ref,
                        prev_hash,
                        event_hash,
                        ver,
                    ),
                )
                # Anti-wipe watermark: genesis once + a monotonic
                # counter, in the same transaction as the append.
                if self._meta(conn, "genesis_event_hash") is None:
                    self._set_meta(conn, "genesis_event_hash", event_hash)
                if self._meta(conn, "genesis_ts") is None:
                    self._set_meta(conn, "genesis_ts", str(ts))
                prev_count = self._meta(conn, "event_count")
                try:
                    count = int(prev_count) if prev_count is not None else 0
                except ValueError:
                    count = 0
                self._set_meta(conn, "event_count", str(count + 1))
                conn.execute("COMMIT")
                return {"id": cur.lastrowid, "event_hash": event_hash, "ts": ts}
            except sqlite3.Error as exc:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise AuditError(f"audit append failed: {exc}") from exc

    # -- read --------------------------------------------------------------
    def query(
        self,
        *,
        kind: str = "",
        tool: str = "",
        session_id: str = "",
        since: float = 0.0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 200))
        where: list[str] = []
        params: list[Any] = []
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if tool:
            where.append("tool = ?")
            params.append(tool)
        if session_id:
            where.append("session_id = ?")
            params.append(session_id)
        if since:
            where.append("ts >= ?")
            params.append(since)
        sql = (
            "SELECT id, ts, session_id, actor, kind, tool, arg_names,"
            " args_hash, outcome, note, ref, prev_hash, event_hash,"
            " plugin_version"
            " FROM events"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            conn = self._conn
            assert conn is not None
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                raise AuditError(f"audit query failed: {exc}") from exc
        cols = (
            "id",
            "ts",
            "session_id",
            "actor",
            "kind",
            "tool",
            "arg_names",
            "args_hash",
            "outcome",
            "note",
            "ref",
            "prev_hash",
            "event_hash",
            "plugin_version",
        )
        out = [dict(zip(cols, r, strict=False)) for r in rows]
        for row in out:
            row["approver"] = derive_approver(row)
        return out

    def verify(self) -> dict[str, Any]:
        """Recompute the hash chain from GENESIS + check the anti-wipe
        watermark + check the prune checkpoint.
        -> {ok, rows_checked, first_bad_id, reason?}. Names the first
        damaged entry. The success shape is kept exactly
        {"ok": True, "rows_checked": N, "first_bad_id": None} (old test
        contract). A fresh never-used DB (0 rows, no watermark) stays
        ok=True — the limit documented in the module docstring: a total
        wipe including meta cannot be told apart from a fresh DB without
        an external anchor (see verify_against_anchor)."""
        with self._lock:
            conn = self._conn
            assert conn is not None
            try:
                rows = conn.execute(
                    "SELECT id, ts, session_id, actor, kind, tool, arg_names,"
                    " args_hash, outcome, note, ref, prev_hash, event_hash,"
                    " plugin_version"
                    " FROM events ORDER BY id ASC"
                ).fetchall()
                count_raw = self._meta(conn, "event_count")
                genesis = self._meta(conn, "genesis_event_hash")
                pruned_raw = self._meta(conn, "pruned_count")
                pruned_before_raw = self._meta(conn, "pruned_before_id")
                prune_last_hash = self._meta(conn, "prune_last_hash")
                backfilled = self._meta(conn, "watermark_backfilled") == "1"
            except sqlite3.Error as exc:
                raise AuditError(f"audit verify failed: {exc}") from exc
        # -- checkpoint prune --------------------------------------
        try:
            pruned = int(pruned_raw) if pruned_raw is not None else 0
        except ValueError:
            return {
                "ok": False,
                "rows_checked": 0,
                "first_bad_id": None,
                "reason": (
                    f"prune checkpoint damaged: pruned_count={pruned_raw!r} "
                    "not a number"
                ),
            }
        if pruned < 0:
            return {
                "ok": False,
                "rows_checked": 0,
                "first_bad_id": None,
                "reason": f"prune checkpoint damaged: pruned_count={pruned} negative",
            }
        if pruned > 0:
            if pruned_before_raw is None or prune_last_hash is None:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "reason": "prune checkpoint missing: pruned_count>0 but "
                    "pruned_before_id/prune_last_hash absent",
                }
            try:
                pruned_before = int(pruned_before_raw)
            except ValueError:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "reason": (
                        "prune checkpoint damaged: pruned_before_id="
                        f"{pruned_before_raw!r}"
                    ),
                }
            if not _is_hash64(prune_last_hash):
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "reason": "prune checkpoint damaged: prune_last_hash not 64-hex",
                }
        else:
            pruned_before = None
        if count_raw is None:
            if rows:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "reason": "genesis watermark missing: meta empty but "
                    f"{len(rows)} events exist — DB changed outside append",
                }
            if pruned > 0:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "reason": "watermark missing though the prune checkpoint records "
                    f"{pruned} pruned rows — DB changed outside prune",
                }
            return {"ok": True, "rows_checked": 0, "first_bad_id": None}
        try:
            expected = int(count_raw)
        except ValueError:
            return {
                "ok": False,
                "rows_checked": 0,
                "first_bad_id": None,
                "reason": f"watermark damaged: event_count={count_raw!r} not a number",
            }
        if pruned > expected:
            return {
                "ok": False,
                "rows_checked": 0,
                "first_bad_id": None,
                "reason": f"prune checkpoint damaged: pruned_count ({pruned}) > "
                f"event_count ({expected})",
            }
        expected_rows = expected - pruned
        if not rows:
            if expected_rows > 0:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "reason": f"audit empty: watermark records {expected} events"
                    f" ({pruned} pruned, {expected_rows} should remain),"
                    " 0 rows remain — total wipe detected",
                }
            return {"ok": True, "rows_checked": 0, "first_bad_id": None}
        if len(rows) != expected_rows:
            return {
                "ok": False,
                "rows_checked": 0,
                "first_bad_id": None,
                "reason": f"row count ({len(rows)}) does not match "
                f"watermark ({expected} events - {pruned} pruned = "
                f"{expected_rows}) — rows lost/added outside append/prune",
            }
        if pruned == 0:
            if genesis is None:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "reason": "genesis watermark missing though "
                    f"{len(rows)} events are recorded",
                }
            if rows[0][12] != genesis:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": rows[0][0],
                    "reason": "genesis event does not match the watermark",
                }
            prev = "GENESIS"
        else:
            # The first post-prune row must continue from the last pruned
            # hash (the chain does not break at the prune point).
            assert pruned_before is not None and prune_last_hash is not None
            if rows[0][0] != pruned_before:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": rows[0][0],
                    "reason": f"first post-prune row (id {rows[0][0]}) does not "
                    f"match the prune checkpoint (pruned_before_id={pruned_before})",
                }
            if rows[0][11] != prune_last_hash:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": rows[0][0],
                    "reason": "first post-prune row prev_hash does not match "
                    "prune_last_hash — chain broken at the prune point",
                }
            prev = prune_last_hash
        for r in rows:
            (
                rid,
                ts,
                session_id,
                actor,
                kind,
                tool,
                arg_names,
                args_hash,
                outcome,
                note,
                ref,
                prev_hash,
                event_hash,
                plugin_version,
            ) = r
            if prev_hash != prev:
                return {
                    "ok": False,
                    "rows_checked": rid - 1 if rid else 0,
                    "first_bad_id": rid,
                    "reason": "prev_hash broken",
                }
            if _chain_hash(prev, _event_row_for_hash(r)) != event_hash:
                return {
                    "ok": False,
                    "rows_checked": rid - 1 if rid else 0,
                    "first_bad_id": rid,
                    "reason": "event_hash mismatch",
                }
            prev = event_hash
        out: dict[str, Any] = {
            "ok": True,
            "rows_checked": len(rows),
            "first_bad_id": None,
        }
        if backfilled:
            # Watermark regenerated from contents at open (legitimate
            # migration OR meta wiped) — report it, do not hide it. This key
            # appears ONLY if a backfill ever ran, so the old success-dict
            # contract (without this key) does not change.
            out["backfilled"] = True
            out["note"] = (
                "watermark regenerated from events contents at DB open "
                "(pre-0.2.4 migration or meta wiped) — compare "
                "against the anchor via verify_against_anchor"
            )
        return out

    def export(self, *, fmt: str = "jsonl", limit: int = 200) -> str:
        """Export events (newest first) as JSONL or CSV.

        At most 200 rows (the query clamps the limit).
        """
        limit = max(1, min(int(limit or 200), MAX_EXPORT_ROWS))
        rows = self.query(limit=limit)
        fmt = (fmt or "jsonl").strip().lower()
        if fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(
                [
                    "id",
                    "ts",
                    "session_id",
                    "actor",
                    "kind",
                    "tool",
                    "arg_names",
                    "args_hash",
                    "outcome",
                    "note",
                    "ref",
                    "event_hash",
                    "plugin_version",
                    "approver",
                ]
            )
            for r in rows:
                w.writerow(
                    [
                        r[c]
                        for c in (
                            "id",
                            "ts",
                            "session_id",
                            "actor",
                            "kind",
                            "tool",
                            "arg_names",
                            "args_hash",
                            "outcome",
                            "note",
                            "ref",
                            "event_hash",
                            "plugin_version",
                            "approver",
                        )
                    ]
                )
            return buf.getvalue()
        if fmt != "jsonl":
            raise AuditError("export format must be 'jsonl' or 'csv'.")
        return "\n".join(
            json.dumps(
                {
                    k: r[k]
                    for k in (
                        "id",
                        "ts",
                        "session_id",
                        "actor",
                        "kind",
                        "tool",
                        "arg_names",
                        "args_hash",
                        "outcome",
                        "note",
                        "ref",
                        "event_hash",
                        "plugin_version",
                        "approver",
                    )
                },
                ensure_ascii=False,
            )
            for r in rows
        )

    # -- external anchor + prune -----------------
    def default_anchor_dir(self) -> Path:
        """Default anchor directory: <DB dir>/anchors (separate from the DB)."""
        return self.path.parent / ANCHOR_DIR_NAME

    @staticmethod
    def latest_anchor(anchor_dir: str | Path) -> Path | None:
        """Newest anchor in the directory (by created_ts in the file contents)."""
        d = Path(anchor_dir)
        best: Path | None = None
        best_ts = -1.0
        if not d.is_dir():
            return None
        for fp in d.glob("anchor-*.json"):
            try:
                rec = json.loads(fp.read_text(encoding="utf-8"))
                ts = float(rec.get("created_ts", 0) or 0)
            except (OSError, ValueError, TypeError):
                continue
            if ts > best_ts:
                best_ts = ts
                best = fp
        return best

    def _anchor_summary(self, conn: sqlite3.Connection) -> dict[str, Any]:
        """DB status summary for the anchor (called under the lock)."""
        rows = conn.execute(
            "SELECT id, event_hash FROM events ORDER BY id ASC"
        ).fetchall()
        count_raw = self._meta(conn, "event_count")
        genesis = self._meta(conn, "genesis_event_hash")
        genesis_ts = self._meta(conn, "genesis_ts")
        pruned_raw = self._meta(conn, "pruned_count")
        prune_last_hash = self._meta(conn, "prune_last_hash")
        return {
            "rows": len(rows),
            "event_count": int(count_raw) if count_raw is not None else 0,
            "genesis_event_hash": genesis,
            "genesis_ts": float(genesis_ts) if genesis_ts else None,
            "last_event_id": rows[-1][0] if rows else None,
            "last_event_hash": rows[-1][1] if rows else None,
            "first_event_id": rows[0][0] if rows else None,
            "pruned_count": int(pruned_raw) if pruned_raw else 0,
            "prune_last_hash": prune_last_hash,
        }

    def write_anchor(self, anchor_dir: str | Path | None = None) -> dict[str, Any]:
        """Write an anchor + full JSONL export to the anchor directory.

        Refuses if the DB does not pass verify (an anchor must not be
        built on an already-damaged chain) or the DB is empty (nothing to
        anchor). Writes atomically (temp file + rename). Returns a
        summary {anchor_path, export_path, event_count, last_event_id,
        last_event_hash, anchor_hash}.
        """
        v = self.verify()
        if not v["ok"]:
            raise AuditError(
                f"anchor refused: DB does not pass verify(): {v.get('reason', '?')}"
            )
        out_dir = (
            Path(anchor_dir) if anchor_dir is not None else self.default_anchor_dir()
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._conn
            assert conn is not None
            summary = self._anchor_summary(conn)
            if summary["rows"] == 0:
                raise AuditError("anchor refused: audit still empty (0 events)")
            ts = int(time.time())
            export_name = f"audit-export-{summary['event_count']}-{ts}.jsonl"
            anchor_name = f"anchor-{summary['event_count']}-{ts}.json"
            export_tmp = out_dir / (export_name + ".tmp")
            anchor_tmp = out_dir / (anchor_name + ".tmp")
            # Streaming: write JSONL oldest-first + recompute the chain
            # as it goes (without loading all rows into memory). Post-prune,
            # the export chain continues from the prune checkpoint, not GENESIS.
            hasher = hashlib.sha256()
            chain_start_prev = (
                summary["prune_last_hash"] if summary["pruned_count"] > 0 else "GENESIS"
            )
            prev = chain_start_prev
            n = 0
            try:
                cur = conn.execute(
                    "SELECT id, ts, session_id, actor, kind, tool, arg_names,"
                    " args_hash, outcome, note, ref, prev_hash, event_hash,"
                    " plugin_version FROM events ORDER BY id ASC"
                )
                with open(export_tmp, "w", encoding="utf-8") as fh:
                    while True:
                        batch = cur.fetchmany(500)
                        if not batch:
                            break
                        for r in batch:
                            if r[11] != prev:
                                raise AuditError(
                                    "anchor refused: prev_hash broken at id "
                                    f"{r[0]} during export"
                                )
                            if _chain_hash(prev, _event_row_for_hash(r)) != r[12]:
                                raise AuditError(
                                    "anchor refused: event_hash mismatch at id "
                                    f"{r[0]} during export"
                                )
                            prev = r[12]
                            line = json.dumps(
                                {
                                    "id": r[0],
                                    "ts": r[1],
                                    "session_id": r[2],
                                    "actor": r[3],
                                    "kind": r[4],
                                    "tool": r[5],
                                    "arg_names": r[6],
                                    "args_hash": r[7],
                                    "outcome": r[8],
                                    "note": r[9],
                                    "ref": r[10],
                                    "prev_hash": r[11],
                                    "event_hash": r[12],
                                    "plugin_version": r[13],
                                },
                                ensure_ascii=False,
                            )
                            data = (line + "\n").encode("utf-8")
                            fh.write(line + "\n")
                            hasher.update(data)
                            n += 1
            except AuditError:
                with contextlib.suppress(OSError):
                    export_tmp.unlink()
                raise
            if n != summary["rows"]:
                with contextlib.suppress(OSError):
                    export_tmp.unlink()
                raise AuditError(
                    f"anchor refused: export wrote {n} rows, "
                    f"DB records {summary['rows']}"
                )
            export_path = out_dir / export_name
            export_tmp.replace(export_path)
            # Anchor chain: anchor_prev = hash of the previous newest anchor.
            prev_anchor_hash = ""
            latest = self.latest_anchor(out_dir)
            if latest is not None:
                try:
                    prev_anchor_hash = _read_anchor(latest)["anchor_hash"]
                except AuditError as exc:
                    with contextlib.suppress(OSError):
                        export_path.unlink()
                    raise AuditError(
                        "anchor refused: previous anchor damaged "
                        f"({latest.name}: {exc})"
                    ) from exc
            # Plugin version read from plugin.yaml beside this module
            # (one source of truth for the deployed version). Do NOT
            # hardcode here (a stale 0.2.5 once sat in an anchor) and do NOT
            # import engine: engine imports AuditLog from this module
            # (a cycle) and a relative engine import fails when audit_cli
            # loads audit as a top-level module — proven live:
            # the 0.2.7 anchor command failed with ImportError before the
            # anchor was written (export 194 existed, anchor-194 did not).
            _pv = "unknown"
            try:
                _yaml = (Path(__file__).resolve().parent / "plugin.yaml").read_text(
                    encoding="utf-8"
                )
                for _line in _yaml.splitlines():
                    _line = _line.strip()
                    if _line.startswith("version:"):
                        _pv = _line.split(":", 1)[1].strip().strip('"').strip("'")
                        break
            except OSError:
                pass
            record: dict[str, Any] = {
                "format": ANCHOR_FORMAT,
                "genesis_event_hash": summary["genesis_event_hash"],
                "genesis_ts": summary["genesis_ts"],
                "event_count": summary["event_count"],
                "first_event_id": summary["first_event_id"],
                "chain_start_prev": chain_start_prev,
                "pruned_count": summary["pruned_count"],
                "last_event_id": summary["last_event_id"],
                "last_event_hash": summary["last_event_hash"],
                "export_file": export_name,
                "export_sha256": hasher.hexdigest(),
                "created_ts": time.time(),
                "plugin_version": _pv,
                "anchor_prev": prev_anchor_hash,
            }
            record["anchor_hash"] = _anchor_hash(record)
            anchor_tmp.write_text(
                json.dumps(record, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            anchor_path = out_dir / anchor_name
            anchor_tmp.replace(anchor_path)
            return {
                "anchor_path": str(anchor_path),
                "export_path": str(export_path),
                "event_count": summary["event_count"],
                "last_event_id": summary["last_event_id"],
                "last_event_hash": summary["last_event_hash"],
                "plugin_version": record["plugin_version"],
                "anchor_hash": record["anchor_hash"],
            }

    def verify_against_anchor(
        self, anchor_path: str | Path, export_path: str | Path | None = None
    ) -> dict[str, Any]:
        """Cross-verify DB vs the external anchor.

        -> {ok, anchor_event_count, db_event_count, db_rows, pruned,
            note?, reason?}. FAILS if: anchor/export damaged, DB does not
        pass verify, a fresh DB though the anchor records events (total
        wipe detected), genesis differs, DB lags the anchor, or the
        anchor event hash does not match the same DB row."""
        try:
            record = _read_anchor(Path(anchor_path))
        except AuditError as exc:
            return {"ok": False, "reason": str(exc)}
        anchor_dir = Path(anchor_path).parent
        exp_path = (
            Path(export_path)
            if export_path is not None
            else anchor_dir / str(record.get("export_file", ""))
        )
        chain = _verify_export_chain(
            exp_path,
            record.get("export_sha256"),
            start_prev=str(record.get("chain_start_prev", "GENESIS")),
        )
        if not chain["ok"]:
            return {"ok": False, "reason": f"anchor export damaged: {chain['reason']}"}
        first_id = int(record.get("first_event_id", 1))
        if chain["first_event_id"] != first_id:
            return {
                "ok": False,
                "reason": f"anchor inconsistent with its export: first_event_id "
                f"anchor={first_id} export={chain['first_event_id']}",
            }
        if chain["last_event_id"] != int(record["last_event_id"]):
            return {
                "ok": False,
                "reason": "anchor inconsistent with its export: last_event_id "
                f"anchor={record['last_event_id']} export={chain['last_event_id']}",
            }
        if chain["last_event_hash"] != record["last_event_hash"]:
            return {
                "ok": False,
                "reason": (
                    "anchor inconsistent with its export: last_event_hash differs"
                ),
            }
        if chain["count"] != int(record["event_count"]) - int(
            record.get("pruned_count", 0)
        ):
            return {
                "ok": False,
                "reason": "anchor inconsistent with its export: export row count "
                f"ekspor ({chain['count']}) != event_count - pruned_count "
                f"({record['event_count']} - {record.get('pruned_count', 0)})",
            }
        if first_id == 1 and chain["first_event_hash"] != record["genesis_event_hash"]:
            return {
                "ok": False,
                "reason": (
                    "anchor inconsistent with its export: first export event "
                    "hash != anchor genesis"
                ),
            }
        v = self.verify()
        if not v["ok"]:
            return {
                "ok": False,
                "anchor_event_count": record["event_count"],
                "reason": f"DB does not pass verify(): {v.get('reason', '?')}",
            }
        with self._lock:
            conn = self._conn
            assert conn is not None
            try:
                count_raw = self._meta(conn, "event_count")
                genesis = self._meta(conn, "genesis_event_hash")
                pruned_raw = self._meta(conn, "pruned_count")
                pruned_before_raw = self._meta(conn, "pruned_before_id")
                n_rows = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            except sqlite3.Error as exc:
                raise AuditError(f"verify-anchor failed to read DB: {exc}") from exc
        anchor_count = int(record["event_count"])
        # Key case (caveat #2): fresh DB + anchor records events.
        if count_raw is None and n_rows == 0 and anchor_count > 0:
            return {
                "ok": False,
                "anchor_event_count": anchor_count,
                "db_event_count": 0,
                "db_rows": 0,
                "reason": f"TOTAL WIPE DETECTED via anchor: anchor records "
                f"{anchor_count} events (genesis "
                f"{str(record['genesis_event_hash'])[:12]}…), but the DB is "
                "empty without a watermark — DB replaced/recreated",
            }
        db_count = int(count_raw) if count_raw is not None else 0
        if genesis is not None and genesis != record["genesis_event_hash"]:
            return {
                "ok": False,
                "anchor_event_count": anchor_count,
                "db_event_count": db_count,
                "db_rows": n_rows,
                "reason": "DB genesis does not match the anchor — DB replaced "
                "with another chain",
            }
        if db_count < anchor_count:
            return {
                "ok": False,
                "anchor_event_count": anchor_count,
                "db_event_count": db_count,
                "db_rows": n_rows,
                "reason": f"DB lags the anchor ({db_count} < {anchor_count})"
                " — rows lost after the anchor was written",
            }
        pruned = int(pruned_raw) if pruned_raw else 0
        pruned_before = int(pruned_before_raw) if pruned_before_raw else None
        last_id = int(record["last_event_id"])
        if pruned == 0 or (pruned_before is not None and last_id >= pruned_before):
            # The anchor event still exists in the DB: hash must match exactly.
            with self._lock:
                conn = self._conn
                assert conn is not None
                row = conn.execute(
                    "SELECT event_hash FROM events WHERE id = ?", (last_id,)
                ).fetchone()
            if row is None:
                return {
                    "ok": False,
                    "anchor_event_count": anchor_count,
                    "db_event_count": db_count,
                    "db_rows": n_rows,
                    "reason": f"anchor event id {last_id} absent from the DB",
                }
            if row[0] != record["last_event_hash"]:
                return {
                    "ok": False,
                    "anchor_event_count": anchor_count,
                    "db_event_count": db_count,
                    "db_rows": n_rows,
                    "reason": f"event id {last_id} hash in the DB does not match "
                    "the anchor — chain changed after the anchor was written",
                }
            return {
                "ok": True,
                "anchor_event_count": anchor_count,
                "db_event_count": db_count,
                "db_rows": n_rows,
                "pruned": pruned,
            }
        # Anchor already pruned from the DB: evidence rests on the export
        # JSONL chain (verified above) + the prune checkpoint.
        return {
            "ok": True,
            "anchor_event_count": anchor_count,
            "db_event_count": db_count,
            "db_rows": n_rows,
            "pruned": pruned,
            "note": f"anchor already pruned from the DB (last anchor id "
            f"{last_id} < pruned_before_id {pruned_before}); verification "
            "rests on the export JSONL chain + prune checkpoint",
        }

    def prune(self, keep_last: int, anchor_path: str | Path) -> dict[str, Any]:
        """Retention prune: delete old events, keep the newest ``keep_last``.

        Hard requirement: an anchor that passes verify_against_anchor AND
        covers every row being deleted (anchor = external archive).
        Without an anchor (or a stale one) -> AuditError, DB untouched.
        Always keeps >=1 row. Returns {pruned, kept, cutoff_id,
        pruned_before_id, event_count}.
        """
        try:
            keep_last = int(keep_last)
        except (TypeError, ValueError) as exc:
            raise AuditError(f"keep_last must be an integer: {keep_last!r}") from exc
        if keep_last < 1:
            raise AuditError(
                "keep_last minimum 1 (prune must not "
                "empty the audit — an empty DB = wipe signal)"
            )
        va = self.verify_against_anchor(anchor_path)
        if not va["ok"]:
            raise AuditError(
                "prune refused: anchor does not pass cross-verification: "
                f"{va.get('reason', '?')}"
            )
        record = _read_anchor(Path(anchor_path))
        with self._lock:
            conn = self._conn
            assert conn is not None
            try:
                conn.execute("BEGIN IMMEDIATE")
                max_row = conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
                if max_row is None:
                    conn.execute("ROLLBACK")
                    raise AuditError("prune refused: audit empty")
                cutoff = int(max_row) - keep_last
                if cutoff <= 0:
                    conn.execute("ROLLBACK")
                    return {
                        "pruned": 0,
                        "kept": int(max_row),
                        "cutoff_id": 0,
                        "pruned_before_id": 1,
                        "event_count": int(self._meta(conn, "event_count") or 0),
                    }
                if int(record["last_event_id"]) < cutoff:
                    conn.execute("ROLLBACK")
                    raise AuditError(
                        "prune refused: stale anchor — anchor only covers "
                        f"up to id {record['last_event_id']}, but prune would "
                        f"delete up to id {cutoff}. Write a new anchor first."
                    )
                prune_last = conn.execute(
                    "SELECT event_hash FROM events WHERE id = ?", (cutoff,)
                ).fetchone()
                if prune_last is None:
                    conn.execute("ROLLBACK")
                    raise AuditError(f"prune refused: event id {cutoff} absent")
                prune_last_hash = prune_last[0]
                conn.execute("DROP TRIGGER IF EXISTS events_no_delete")
                cur = conn.execute("DELETE FROM events WHERE id <= ?", (cutoff,))
                deleted = cur.rowcount
                conn.execute(_TRIGGER_NO_DELETE)
                prev_pruned_raw = self._meta(conn, "pruned_count")
                prev_pruned = int(prev_pruned_raw) if prev_pruned_raw else 0
                self._set_meta(conn, "pruned_count", str(prev_pruned + deleted))
                self._set_meta(conn, "pruned_before_id", str(cutoff + 1))
                self._set_meta(conn, "prune_last_hash", prune_last_hash)
                # Inline check before COMMIT (verify cannot be called
                # here — the lock is already held): count + chain continuity.
                event_count = int(self._meta(conn, "event_count") or 0)
                n_rows = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
                first = conn.execute(
                    "SELECT id, prev_hash FROM events ORDER BY id ASC LIMIT 1"
                ).fetchone()
                if n_rows != event_count - (prev_pruned + deleted):
                    conn.execute("ROLLBACK")
                    raise AuditError(
                        "prune failed inline check: post-prune row count "
                        "does not match the watermark"
                    )
                if (
                    first is None
                    or first[0] != cutoff + 1
                    or first[1] != prune_last_hash
                ):
                    conn.execute("ROLLBACK")
                    raise AuditError(
                        "prune failed inline check: chain broken at the prune point"
                    )
                conn.execute("COMMIT")
                return {
                    "pruned": deleted,
                    "kept": n_rows,
                    "cutoff_id": cutoff,
                    "pruned_before_id": cutoff + 1,
                    "event_count": event_count,
                }
            except sqlite3.Error as exc:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise AuditError(f"prune failed: {exc}") from exc

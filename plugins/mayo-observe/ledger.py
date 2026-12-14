"""mayo-observe ledger — plugin-owned SQLite (not Hermes state.db).

Two tables, kept strictly apart:
- ``decisions``: append-only with a SHA-256 hash chain
  (tamper-EVIDENT, not tamper-proof). SQLite triggers reject
  UPDATE/DELETE. Redaction: tool name, argument names, and the
  argument hash only; NEVER raw values or content.
- ``grants``: time-boxed allowances for one exact call. Expired rows
  may be pruned; they are not part of the audit chain.

Grants are inside verification: ``meta`` stores ``grants_digest``
(SHA-256 over the canonical JSON of all grant rows, sorted by
tool+call_hash), updated in the same transaction on every official
grant/revoke/prune. ``verify`` recomputes the digest from the table
and FAILS on mismatch: a fake grant inserted directly into the DB, or
a grant silently deleted, is detected — without putting grants in
the decisions chain (grants may be pruned on expiry, decisions may
not). The same honest limit as the audit log: deleting the digest
TOGETHER with its rows from ``meta`` makes the DB look grantless;
official prunes stay recorded in decisions as an outside trace.

Decisions also carry a watermark (``decisions_genesis_hash`` +
``decisions_count`` in ``meta``); ``verify`` fails when decisions is
empty or shrunk while the watermark records use — the same wipe hole
as the audit log.

A failed ledger write is a failed oversight: the caller must
fail-closed (the engine decides; this module only raises
LedgerError).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

# ("ingat ya" forced loop): the loop-block deny reason prefix.
# Used by the engine to mark loop rows in the decisions table, and
# by operators/tests to tell loop rows from built-in-memory denies
# (the built-in-memory deny reason contains the disabled-memory marker
# — loop rows do NOT contain it, so deny counts stay unpolluted).
LOOP_BLOCK_REASON_PREFIX = "loop ingat-ya:"

# Built-in-memory deny reason marker (`memory` write tool) — the only deny
# that arms a loop episode. This text is stable since
# (operators count built-in-memory denies from this text).
D17_DENY_REASON_MARKER = "built-in memory is disabled"
# Pre-Batch-D reason text; old decision rows still carry it, and the
# remember-loop derivation must keep recognising them across deploy.
D17_DENY_REASON_MARKER_LEGACY = "memori bawaan nonaktif"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  tool TEXT NOT NULL,
  arg_names TEXT NOT NULL DEFAULT '',
  args_hash TEXT NOT NULL,
  decision TEXT NOT NULL,
  tier TEXT NOT NULL,
  reason TEXT NOT NULL,
  rule_key TEXT NOT NULL DEFAULT '',
  prev_hash TEXT NOT NULL,
  event_hash TEXT NOT NULL,
  plugin_version TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS grants (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tool TEXT NOT NULL,
  call_hash TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'call',
  choice TEXT NOT NULL DEFAULT '',
  rule_key TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL,
  expires REAL NOT NULL,
  UNIQUE (tool, call_hash)
);
CREATE INDEX IF NOT EXISTS idx_decisions_tool ON decisions (tool);
CREATE INDEX IF NOT EXISTS idx_decisions_ts ON decisions (ts);
CREATE INDEX IF NOT EXISTS idx_decisions_session ON decisions (session_id);
CREATE TRIGGER IF NOT EXISTS decisions_no_update
  BEFORE UPDATE ON decisions BEGIN
    SELECT RAISE(ABORT, 'mayo-observe: decisions append-only');
  END;
CREATE TRIGGER IF NOT EXISTS decisions_no_delete
  BEFORE DELETE ON decisions BEGIN
    SELECT RAISE(ABORT, 'mayo-observe: decisions append-only');
  END;
"""


class LedgerError(Exception):
    pass


def _chain_hash(prev_hash: str, row: dict[str, Any]) -> str:
    canon = json.dumps(
        {"prev": prev_hash, **row},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _grants_digest(rows: list[tuple]) -> str:
    """SHA-256 over the canonical JSON of all grant rows.

    ``rows``: tuple (tool, call_hash, choice, rule_key, created, expires)
    sorted by tool+call_hash. SQLite float values are stable for equal
    values, so the digest is deterministic for equal table contents."""
    canon = json.dumps(
        [
            {
                "tool": r[0],
                "call_hash": r[1],
                "choice": r[2],
                "rule_key": r[3],
                "created": r[4],
                "expires": r[5],
            }
            for r in rows
        ],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


class Ledger:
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
            # Migration (item 10): every decision records the plugin
            # version in force. Old DBs lack this column — add it
            # without touching old rows (plugin_version='' = pre-version;
            # verify recomputes old-row hashes with the old payload,
            # so the chain stays valid).
            _cols = [r[1] for r in conn.execute("PRAGMA table_info(decisions)")]
            if "plugin_version" not in _cols:
                conn.execute(
                    "ALTER TABLE decisions ADD COLUMN"
                    " plugin_version TEXT NOT NULL DEFAULT ''"
                )
            self._backfill_watermarks(conn)
            self._conn = conn
        except sqlite3.Error as exc:
            raise LedgerError(f"ledger cannot be opened: {self.path}: {exc}") from exc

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

    def _backfill_watermarks(self, conn: sqlite3.Connection) -> None:
        """One-time migration (pre-0.2.4): decisions watermark + grants digest
        derived from the table contents at that time. Best-effort; verify
        names the problem if a watermark is missing while rows exist.

        Hardening-af: like audit — if the backfill REALLY
        runs, its trace is recorded (``watermark_backfilled=1``) and
        verify reports it (``backfilled: True``)."""
        try:
            touched = False
            if self._meta(conn, "decisions_count") is None:
                rows = conn.execute(
                    "SELECT event_hash FROM decisions ORDER BY id ASC"
                ).fetchall()
                if rows:
                    self._set_meta(conn, "decisions_genesis_hash", rows[0][0])
                    self._set_meta(conn, "decisions_count", str(len(rows)))
                    touched = True
            if self._meta(conn, "grants_digest") is None:
                n_grants = int(
                    conn.execute("SELECT COUNT(*) FROM grants").fetchone()[0]
                )
                self._refresh_grants_digest(conn)
                if n_grants:
                    touched = True
            if touched:
                self._set_meta(conn, "watermark_backfilled", "1")
        except sqlite3.Error:
            pass

    def _refresh_grants_digest(self, conn: sqlite3.Connection) -> None:
        """Recompute grants_digest from the current table.

        Called in the same transaction as every grant change
        through the official path (grant/revoke/prune)."""
        rows = conn.execute(
            "SELECT tool, call_hash, choice, rule_key, created, expires"
            " FROM grants ORDER BY tool, call_hash"
        ).fetchall()
        self._set_meta(conn, "grants_digest", _grants_digest(rows))

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            self._open()
        assert self._conn is not None
        return self._conn

    def close(self) -> None:
        """Close the connection (WAL checkpoint). Used by tests/backup;
        the engine does not call it."""
        with self._lock:
            if self._conn is not None:
                with __import__("contextlib").suppress(Exception):
                    self._conn.close()
                self._conn = None

    # -- decisions ---------------------------------------------------------
    def append_decision(
        self,
        *,
        session_id: str,
        tool: str,
        arg_names: str,
        args_hash: str,
        decision: str,
        tier: str,
        reason: str,
        rule_key: str = "",
        plugin_version: str = "",
    ) -> dict[str, Any]:
        """Append one decision; return the row (id + event_hash).

        plugin_version is recorded + bound into the hash chain when set;
        old rows (plugin_version='') are hashed without a version segment
        (compatible with verify — see _chain_row)."""
        with self._lock:
            conn = self._conn_or_raise()
            try:
                conn.execute("BEGIN IMMEDIATE")
                prev = conn.execute(
                    "SELECT event_hash FROM decisions ORDER BY id DESC LIMIT 1"
                ).fetchone()
                prev_hash = prev[0] if prev else "GENESIS"
                ts = time.time()
                ver = (plugin_version or "").strip()
                row = {
                    "ts": ts,
                    "session_id": session_id,
                    "tool": tool,
                    "arg_names": arg_names,
                    "args_hash": args_hash,
                    "decision": decision,
                    "tier": tier,
                    "reason": reason,
                    "rule_key": rule_key,
                }
                if ver:
                    row["plugin_version"] = ver
                event_hash = _chain_hash(prev_hash, row)
                cur = conn.execute(
                    "INSERT INTO decisions (ts, session_id, tool, arg_names, args_hash,"
                    " decision, tier, reason, rule_key, prev_hash, event_hash,"
                    " plugin_version)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ts,
                        session_id,
                        tool,
                        arg_names,
                        args_hash,
                        decision,
                        tier,
                        reason,
                        rule_key,
                        prev_hash,
                        event_hash,
                        ver,
                    ),
                )
                # Decisions watermark (audit mirror): genesis once +
                # a monotonic counter, in the same transaction.
                if self._meta(conn, "decisions_genesis_hash") is None:
                    self._set_meta(conn, "decisions_genesis_hash", event_hash)
                prev_count = self._meta(conn, "decisions_count")
                try:
                    count = int(prev_count) if prev_count is not None else 0
                except ValueError:
                    count = 0
                self._set_meta(conn, "decisions_count", str(count + 1))
                conn.execute("COMMIT")
                return {"id": cur.lastrowid, "event_hash": event_hash, "ts": ts}
            except sqlite3.Error as exc:
                with __import__("contextlib").suppress(Exception):
                    conn.execute("ROLLBACK")
                raise LedgerError(f"failed to append decision: {exc}") from exc

    def tail(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                "SELECT id, ts, session_id, tool, arg_names, args_hash, decision,"
                " tier, reason, rule_key, prev_hash, event_hash, plugin_version"
                " FROM decisions"
                " ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        cols = (
            "id",
            "ts",
            "session_id",
            "tool",
            "arg_names",
            "args_hash",
            "decision",
            "tier",
            "reason",
            "rule_key",
            "prev_hash",
            "event_hash",
            "plugin_version",
        )
        return [dict(zip(cols, r, strict=False)) for r in rows]

    def filter(
        self,
        *,
        tool: str = "",
        decision: str = "",
        session_id: str = "",
        since: float = 0.0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            where: list[str] = []
            params: list = []
            if tool:
                where.append("tool = ?")
                params.append(tool)
            if decision:
                where.append("decision = ?")
                params.append(decision)
            if session_id:
                where.append("session_id = ?")
                params.append(session_id)
            if since:
                where.append("ts >= ?")
                params.append(since)
            sql = (
                "SELECT id, ts, session_id, tool, arg_names, args_hash, decision,"
                " tier, reason, rule_key, prev_hash, event_hash, plugin_version"
                " FROM decisions"
            )
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
            rows = conn.execute(sql, params).fetchall()
        cols = (
            "id",
            "ts",
            "session_id",
            "tool",
            "arg_names",
            "args_hash",
            "decision",
            "tier",
            "reason",
            "rule_key",
            "prev_hash",
            "event_hash",
            "plugin_version",
        )
        return [dict(zip(cols, r, strict=False)) for r in rows]

    def verify(self) -> dict[str, Any]:
        """Recompute the decisions hash chain + check the decisions
        watermark + check the grants digest. -> {ok, rows_checked,
        first_bad_id, grants_checked, reason?}. The old success shape is
        kept (ok/rows_checked/first_bad_id) + the new ``grants_checked`` key."""
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                "SELECT id, ts, session_id, tool, arg_names, args_hash, decision,"
                " tier, reason, rule_key, prev_hash, event_hash, plugin_version"
                " FROM decisions ORDER BY id ASC"
            ).fetchall()
            count_raw = self._meta(conn, "decisions_count")
            genesis = self._meta(conn, "decisions_genesis_hash")
            meta_digest = self._meta(conn, "grants_digest")
            backfilled = self._meta(conn, "watermark_backfilled") == "1"
            grant_rows = conn.execute(
                "SELECT tool, call_hash, choice, rule_key, created, expires"
                " FROM grants ORDER BY tool, call_hash"
            ).fetchall()
        # -- decisions watermark (audit mirror) ----------------------
        if count_raw is None:
            if rows:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "grants_checked": len(grant_rows),
                    "reason": "decisions watermark missing: meta empty but "
                    f"{len(rows)} decisions exist — DB changed outside append",
                }
        else:
            try:
                expected = int(count_raw)
            except ValueError:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "grants_checked": len(grant_rows),
                    "reason": (
                        f"decisions watermark damaged: decisions_count={count_raw!r}"
                    ),
                }
            if not rows and expected > 0:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "grants_checked": len(grant_rows),
                    "reason": f"decisions empty: watermark records {expected} "
                    "decisions, 0 rows remain — total wipe detected",
                }
            if rows and len(rows) != expected:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": None,
                    "grants_checked": len(grant_rows),
                    "reason": f"decision count ({len(rows)}) does not match "
                    f"watermark ({expected})",
                }
            if rows and genesis is not None and rows[0][11] != genesis:
                return {
                    "ok": False,
                    "rows_checked": 0,
                    "first_bad_id": rows[0][0],
                    "grants_checked": len(grant_rows),
                    "reason": "genesis decision does not match the watermark",
                }
        # -- hash-chain decisions -----------------------------------------
        prev = "GENESIS"
        for r in rows:
            (
                rid,
                ts,
                session_id,
                tool,
                arg_names,
                args_hash,
                decision,
                tier,
                reason,
                rule_key,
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
                    "grants_checked": len(grant_rows),
                }
            row = {
                "ts": ts,
                "session_id": session_id,
                "tool": tool,
                "arg_names": arg_names,
                "args_hash": args_hash,
                "decision": decision,
                "tier": tier,
                "reason": reason,
                "rule_key": rule_key,
            }
            if plugin_version:
                row["plugin_version"] = plugin_version
            if _chain_hash(prev, row) != event_hash:
                return {
                    "ok": False,
                    "rows_checked": rid - 1 if rid else 0,
                    "first_bad_id": rid,
                    "reason": "event_hash mismatch",
                    "grants_checked": len(grant_rows),
                }
            prev = event_hash
        # -- digest grants ------------------------------------------
        digest = _grants_digest(grant_rows)
        if meta_digest is None:
            if grant_rows:
                return {
                    "ok": False,
                    "rows_checked": len(rows),
                    "first_bad_id": None,
                    "grants_checked": len(grant_rows),
                    "reason": "grants watermark missing: meta empty but "
                    f"{len(grant_rows)} grants exist — grants inserted "
                    "outside the official path?",
                }
        elif digest != meta_digest:
            return {
                "ok": False,
                "rows_checked": len(rows),
                "first_bad_id": None,
                "grants_checked": len(grant_rows),
                "reason": "grants changed outside the official path (fake grant "
                "inserted / grant silently deleted) — digest mismatch",
            }
        out: dict[str, Any] = {
            "ok": True,
            "rows_checked": len(rows),
            "first_bad_id": None,
            "grants_checked": len(grant_rows),
        }
        if backfilled:
            out["backfilled"] = True
            out["note"] = (
                "watermark/digest regenerated from table contents at DB open "
                "(pre-0.2.4 migration or meta wiped)"
            )
        return out

    # -- grants ------------------------------------------------------------
    def grant(
        self,
        *,
        tool: str,
        call_hash: str,
        choice: str,
        rule_key: str,
        ttl_seconds: float,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO grants (tool, call_hash, scope, choice, rule_key,"
                    " created, expires) VALUES (?, ?, 'call', ?, ?, ?, ?)"
                    " ON CONFLICT (tool, call_hash) DO UPDATE SET"
                    " choice=excluded.choice, rule_key=excluded.rule_key,"
                    " created=excluded.created, expires=excluded.expires",
                    (tool, call_hash, choice, rule_key, now, now + ttl_seconds),
                )
                self._refresh_grants_digest(conn)  # same transaction
                conn.execute("COMMIT")
                return {
                    "tool": tool,
                    "call_hash": call_hash,
                    "expires": now + ttl_seconds,
                }
            except sqlite3.Error as exc:
                with __import__("contextlib").suppress(Exception):
                    conn.execute("ROLLBACK")
                raise LedgerError(f"failed to save grant: {exc}") from exc

    def find_live_grant(self, tool: str, call_hash: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT tool, call_hash, choice, rule_key, created, expires"
                " FROM grants WHERE tool = ? AND call_hash = ? AND expires > ?",
                (tool, call_hash, now),
            ).fetchone()
            if row:
                return {
                    "tool": row[0],
                    "call_hash": row[1],
                    "choice": row[2],
                    "rule_key": row[3],
                    "created": row[4],
                    "expires": row[5],
                }
            return None

    def revoke_grant(self, tool: str, call_hash: str) -> int:
        """Revoke one grant (used by grant_cli.py). Return rows deleted."""
        with self._lock:
            conn = self._conn_or_raise()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "DELETE FROM grants WHERE tool = ? AND call_hash = ?",
                    (tool, call_hash),
                )
                self._refresh_grants_digest(conn)  # same transaction
                conn.execute("COMMIT")
                return cur.rowcount
            except sqlite3.Error as exc:
                with __import__("contextlib").suppress(Exception):
                    conn.execute("ROLLBACK")
                raise LedgerError(f"failed to revoke grant: {exc}") from exc

    def prune_expired_grants(self) -> int:
        with self._lock:
            conn = self._conn_or_raise()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "DELETE FROM grants WHERE expires <= ?", (time.time(),)
                )
                self._refresh_grants_digest(conn)  # same transaction
                conn.execute("COMMIT")
                return cur.rowcount
            except sqlite3.Error as exc:
                with __import__("contextlib").suppress(Exception):
                    conn.execute("ROLLBACK")
                raise LedgerError(f"failed to prune grants: {exc}") from exc

    def list_grants(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                "SELECT tool, call_hash, choice, rule_key, created, expires"
                " FROM grants WHERE expires > ? ORDER BY expires ASC LIMIT ?",
                (time.time(), max(1, min(int(limit), 100))),
            ).fetchall()
        return [
            {
                "tool": r[0],
                "call_hash": r[1],
                "choice": r[2],
                "rule_key": r[3],
                "created": r[4],
                "expires": r[5],
            }
            for r in rows
        ]

    def pending_remember_state(self, session_id: str) -> tuple[int | None, int]:
        """The "ingat ya" loop episode for one session.

                -> (deny_id, loop_blocks): deny_id = id of the LAST
                built-in-memory deny in this session not yet retried via
                `memory_remember` (an allow after that deny clears the
                episode); None if no episode is active. loop_blocks = the
                number of loop blocks since that deny (engine fail-open cap).

                Derived from the decisions table (durable — survives a
                gateway restart; precedent: `count_non_describe_decisions
        _for_session`). Does NOT use in-memory state: the only in-memory
                part is the content echo (engine), which may be lost on
                restart without changing enforcement.
        """
        if not session_id:
            return None, 0
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT id FROM decisions WHERE session_id = ?"
                " AND tool = 'memory' AND decision = 'deny'"
                " AND (reason LIKE ? OR reason LIKE ?)"
                " ORDER BY id DESC LIMIT 1",
                (
                    session_id,
                    f"%{D17_DENY_REASON_MARKER}%",
                    f"%{D17_DENY_REASON_MARKER_LEGACY}%",
                ),
            ).fetchone()
            if row is None:
                return None, 0
            deny_id = int(row[0])
            cleared = conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE session_id = ?"
                " AND tool = 'memory_remember' AND decision = 'allow'"
                " AND id > ?",
                (session_id, deny_id),
            ).fetchone()
            if cleared and int(cleared[0]) > 0:
                return None, 0
            loops = conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE session_id = ?"
                " AND decision = 'deny' AND reason LIKE ? AND id > ?",
                (session_id, LOOP_BLOCK_REASON_PREFIX + "%", deny_id),
            ).fetchone()
            return deny_id, int(loops[0]) if loops else 0

    def count_decisions(self) -> int:
        with self._lock:
            conn = self._conn_or_raise()
            return int(conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0])

    def count_decisions_for_session(self, session_id: str) -> int:
        """Number of decisions already recorded for one session.

        Called by the engine BEFORE the current decision is appended, so
        the count never includes the call being decided. The
        idx_decisions_session index keeps this query cheap as the
        table grows.
        """
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return int(row[0]) if row else 0

    def count_non_describe_decisions_for_session(self, session_id: str) -> int:
        """Number of NON-``tool_describe`` decisions for one session.

         (first-call gate tightening): a first-call ``tool_describe``
        deny HOLDS until one OTHER tool call is decided in this
        session — the describe deny itself does NOT open the next
        describe (the hole: a recorded deny, then a repeated describe
        directly ALLOWed; live use exploited this hole: deny id 10298
        then 1x allow of 4 names without ``tool_search`` first). 0 = the
        agent has not tried any tool besides describe in this session —
        the next describe call is still "first". Called by the engine
        BEFORE the current decision is appended. Uses the same
        idx_decisions_session index.
        """
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT COUNT(*) FROM decisions "
                "WHERE session_id = ? AND tool != 'tool_describe'",
                (session_id,),
            ).fetchone()
            return int(row[0]) if row else 0

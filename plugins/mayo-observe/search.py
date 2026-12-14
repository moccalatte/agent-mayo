"""mayo-observe session search (thin layer).

PRIMARY PATH: the built-in ``session_search`` tool through
``ctx.dispatch_tool``. This module adapts its JSON answer to the
older shape ({via, results[{message_id, session_id, role,
snippet,...}]}) so the ``observe_session_*`` tools and the session
injection keep their contract without a single SQL query over
``state.db``. The dispatcher is injected by the caller
(``tools.make_handlers_fase3(..., dispatch_tool=...)`` /
``session_inject.build_session_context(..., dispatch=...)``); without
a dispatcher, the legacy SQL path is used, fail-loud (below).

LEGACY PATH (direct SQL over ``state.db``, DEPRECATED — a conscious,
reviewed exception): used only when there is no dispatcher (cron/CLI
outside the agent, and ``mayo-executor/lessons_bridge.py`` until it
injects a dispatcher). Legacy is no longer silently fail-open: every
connection validates the schema (``PRAGMA table_info`` over the
columns the SQL uses) and raises ``SchemaMismatchError`` plus an
ERROR log on an unrecognized schema — if a future Hermes changes
``state.db``, this path dies hard and audibly instead of returning
neutral scores or empty results.

Behavior differences, primary vs legacy (measured):
- ``session_search`` dedupes per lineage (1 entry per session) and
  titles are already covered in discovery (no separate LIKE/title
  fallback); there is no LIKE fallback for acronyms/short tokens.
- The ``in:<source>`` filter does not exist in the built-in tool — it
  is filtered here, client-side, from each entry's ``source``.
- ``after:``/``before:`` in the built-in tool bind
  ``sessions.started_at``, not the message timestamp (legacy binds
  the message timestamp).
- OR-group queries (``target|targetku``) translate to
  ``"target" OR "targetku" AND...`` — the OR/AND words pass the
  built-in sanitizer but parentheses are stripped, so FTS5 OR/AND
  precedence makes the query LOOSER than legacy (one variant of one
  group can already match); recall rises, per-row precision can
  fall — results stay BM25-ranked and deduped per session.
- The built-in ``read`` truncates a long session to head 20 + tail 10
  (same as legacy); scrolling needs an ``around_message_id`` anchor.

Safety / fail-soft (both paths):
- Read ONLY. Legacy: ``mode=ro`` connection + ``PRAGMA
  query_only=ON``; never an INSERT/UPDATE/DELETE into ``state.db``.
- Hidden sources (kanban/subagent/tool) are excluded and cron is
  demoted — parity with the built-in tool.
- Any failure raises ``SearchError``; the tool layer turns it into
  JSON ``success:false`` — it NEVER raises into the agent's turn.
- Per-message content is capped (2000 chars user/assistant, 500
  tool), mirroring the built-in tool; a full ``read`` is capped at
  head 20 / tail 10.
- No model calls; no writes to any store here.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Session sources the built-in tool hides from search/discovery.
_HIDDEN_SOURCES = ("kanban", "subagent", "tool")
# Sources that stay searchable but are demoted in ranking.
_DEMOTED_SOURCES = ("cron",)

_MSG_CAP = 2000  # user/assistant content character cap (built-in mirror)
_TOOL_MSG_CAP = 500  # tool output is cut much shorter
_SNIPPET_CHARS = 400  # find-result snippet length
_READ_HEAD = 20
_READ_TAIL = 10

_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RELATIVE_RE = re.compile(r"^(\d+)\s*(h|d|w)$", re.IGNORECASE)
_RELATIVE_UNIT = {"h": 3600, "d": 86400, "w": 604800}
_FILTER_RE = re.compile(r"\b(in|after|before):(\S+)")
_ME_RE = re.compile(r"\bme:(?=\s|$)")


class SearchError(Exception):
    """Session search failure (fail-soft at the tool layer)."""


class SchemaMismatchError(SearchError):
    """Unrecognized state.db schema — the legacy SQL path DIES HARD.

    Fail-LOUD: do not catch and stay silent; the tool layer turns it
    into JSON success:false WITH this message, and _open_ro already
    wrote an ERROR log. If this appears live, the Hermes schema changed
    and the legacy path must switch to the dispatch path (or the
    expected schema is deliberately updated in DECISIONS.md)."""


# Columns the legacy SQL uses (the only ones validated).
# Deliberately MINIMAL — exactly the columns in the find/read/
# timeline queries below (messages.tool_name is NOT used by this
# module's SQL, so it is not validated; old fixtures without that
# column still pass): other columns may be added/changed without
# killing legacy; a column below missing/renamed = unknown schema.
_EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "messages": frozenset({"id", "session_id", "role", "content", "timestamp"}),
    "sessions": frozenset(
        {"id", "title", "source", "started_at", "model", "message_count"}
    ),
}


def validate_schema(db_path: str | Path) -> None:
    """Fail-LOUD: make sure the columns the legacy SQL uses still exist.

    Open read-only, read ``PRAGMA table_info`` for both tables, raise
    ``SchemaMismatchError`` if a table/column is missing. Writes
    nothing; changes no DB. Called on every ``_open_ro``.
    """
    con = sqlite3.connect(
        f"file:{db_path}?mode=ro", uri=True, timeout=3.0, check_same_thread=False
    )
    try:
        con.execute("PRAGMA query_only=ON")
        missing: list[str] = []
        for table, cols in _EXPECTED_COLUMNS.items():
            try:
                have = {
                    r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()
                }
            except sqlite3.Error:
                have = set()
            for col in sorted(cols - have):
                missing.append(f"{table}.{col}")
        if missing:
            raise SchemaMismatchError(
                "UNRECOGNIZED state.db SCHEMA (mayo-observe legacy SQL path "
                "DISABLED — use the built-in session_search tool): missing "
                f"columns: {', '.join(missing)}; db={db_path}"
            )
    finally:
        con.close()


def resolve_state_db(
    profile: str | None = None, home: str | Path | None = None
) -> Path:
    """Profile ``state.db`` path — LEGACY ONLY (dispatch path unused).

    Profile + home are DERIVED from the plugin layout, not hardcoded:
    this file lives at
    ``<home>/.hermes/profiles/<profile>/plugins/mayo-observe/search.py``,
    so profile = the ``profiles/<profile>`` component above it and home
    = its ``.hermes`` ancestor. Explicit arguments win (used for
    cross-profile + tests). If the layout is unrecognized (e.g. a repo
    checkout on the VM), the last fallback = the tool-schema default
    ``"mayo"`` + ``Path.home`` (debug-logged) — that is the tool
    contract default, not the main path. Reject traversal; the profile
    must exist on disk.
    """
    prof = (profile or "").strip() or None
    base = Path(home) if home is not None else None
    if prof is None or base is None:
        here = Path(__file__).resolve()
        parts = here.parts
        # .../profiles/<prof>/plugins/mayo-observe/search.py
        if (
            len(parts) >= 5
            and parts[-2] == "mayo-observe"
            and parts[-3] == "plugins"
            and parts[-5] == "profiles"
        ):
            if prof is None:
                prof = parts[-4]
            if base is None:
                # Its .hermes ancestor (HOME), NOT .hermes itself:
                # parts[:-5] still contains '.hermes', and the db below is
                # built as base / ".hermes" /... — with [:-5] that becomes
                # a doubled '.hermes/.hermes' and state.db is never found
                # in a real install (found at deploy +:
                # the host suite failed 3, the VM passed via HOME fallback).
                base = Path(*parts[:-6])
    if prof is None:
        # Last fallback: the tool-schema default ("mayo") — NOT the main
        # path; the layout above is used when the plugin is installed in
        # a profile (the host). Debug-logged so it is not silent.
        logger.debug(
            "[mayo-observe] profile cannot be derived from the "
            "plugin layout; falling back to tool-schema default 'mayo'"
        )
        prof = "mayo"
    if not _PROFILE_RE.match(prof):
        raise SearchError(f"invalid profile name: {prof!r}")
    if base is None:
        base = Path.home()
    db = base / ".hermes" / "profiles" / prof / "state.db"
    if not db.is_file():
        raise SearchError(f"profile '{prof}' state.db not found")
    return db


def _open_ro(db_path: str | Path) -> sqlite3.Connection:
    """Open read-only + query_only. Short timeout: do not hold the turn.

    Fail-LOUD: validate the schema first; if unrecognized, ERROR log
    + raise SchemaMismatchError (not a silently neutral score).
    """
    try:
        validate_schema(db_path)
    except SchemaMismatchError:
        logger.error(
            "[mayo-observe] %s",
            "unrecognized state.db schema; legacy SQL path disabled",
        )
        raise
    except sqlite3.Error as exc:
        raise SearchError(f"state.db cannot be opened read-only: {exc}") from exc
    try:
        con = sqlite3.connect(
            f"file:{db_path}?mode=ro", uri=True, timeout=3.0, check_same_thread=False
        )
        con.execute("PRAGMA query_only=ON")
        return con
    except sqlite3.Error as exc:
        raise SearchError(f"state.db cannot be opened read-only: {exc}") from exc


def parse_time_bound(value: str | None, now: float | None = None) -> float | None:
    """'7d'/'24h'/'2w' | ISO date/datetime -> Unix ts (UTC).

    A bare date = UTC midnight that day (same as the built-in tool).
    Empty / unknown value -> None (not an error: optional bound).
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    now = time.time() if now is None else now
    m = _RELATIVE_RE.match(raw)
    if m:
        return now - int(m.group(1)) * _RELATIVE_UNIT[m.group(2).lower()]
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_query_filters(text: str) -> dict[str, Any]:
    """Split typed filters from free text.

    ``in:<source>`` (e.g. ``in:cron``, ``in:oneshot``),
    ``after:<bound>`` / ``before:<bound>`` (ISO or relative 7d/24h),
    ``me:`` (user messages only, no value). Remaining text = FTS query.
    Syntax pattern follows Session Find (MIT) — own implementation.
    """
    text = (text or "").strip()
    out: dict[str, Any] = {
        "query": text,
        "source": "",
        "after": None,
        "before": None,
        "me": False,
    }
    for m in _FILTER_RE.finditer(text):
        key, val = m.group(1), m.group(2)
        if key == "in":
            out["source"] = val
        elif key == "after":
            out["after"] = val
        elif key == "before":
            out["before"] = val
    if _ME_RE.search(text):
        out["me"] = True
    if out["source"] or out["after"] or out["before"] or out["me"]:
        out["query"] = _FILTER_RE.sub("", text)
        out["query"] = _ME_RE.sub("", out["query"]).strip()
        out["query"] = re.sub(r"\s+", " ", out["query"]).strip()
    return out


def _fts_query(text: str) -> str:
    """Sanitize free text into a safe FTS5 query.

    Each token is quoted as a phrase ("token") and joined with explicit
    AND so FTS5 operators from user input never pass through raw. 1-char
    tokens are dropped (the FTS5 tokenizer ignores them; LIKE handles
    those). One token may carry OR variants separated by "|" (from
    session_inject.fts_query): "target|targetku" becomes
    ("target" OR "targetku") — one AND group with the other groups.
    """
    groups: list[str] = []
    for chunk in re.split(r"\s+", text.strip()):
        if not chunk:
            continue
        alts = [a.replace('"', "") for a in chunk.split("|") if len(a) > 1]
        if not alts:
            continue
        if len(alts) == 1:
            groups.append(f'"{alts[0]}"')
        else:
            groups.append("(" + " OR ".join(f'"{a}"' for a in alts) + ")")
    return " AND ".join(groups)


def _like_query(text: str) -> str:
    """Plain text for the LIKE fallback: first variant of each OR group."""
    parts: list[str] = []
    for chunk in re.split(r"\s+", text.strip()):
        if not chunk:
            continue
        first = chunk.split("|")[0].replace('"', "")
        if len(first) > 1:
            parts.append(first)
    return " ".join(parts)


def _like_pattern(text: str) -> str:
    """LIKE pattern for acronym/short-token fallback (% and _ escaped)."""
    return (
        "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    )


def _fmt_ts(ts: float | None) -> dict[str, str]:
    """Timestamp -> ISO UTC + WIB (UTC+7). Both, no timezone guessing."""
    if ts is None:
        return {"when_utc": "", "when_wib": ""}
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    wib = dt.astimezone(timezone(timedelta(hours=7)))
    return {
        "when_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "when_wib": wib.strftime("%Y-%m-%d %H:%M WIB"),
    }


def _session_meta(con: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    row = con.execute(
        "SELECT title, source, started_at, model FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return {"title": "", "source": "", "started_at": None, "model": ""}
    return {
        "title": row[0] or "",
        "source": row[1] or "",
        "started_at": row[2],
        "model": row[3] or "",
    }


def find(
    db_path: str | Path,
    query: str,
    *,
    after: str | None = None,
    before: str | None = None,
    me: bool = False,
    source: str = "",
    role_filter: str = "user,assistant",
    limit: int = 5,
    recent_first: bool = False,
) -> dict[str, Any]:
    """Search messages in FTS5 (LIKE fallback if FTS is empty/fails).

    LEGACY (direct SQL) — deprecated; use ``find_via_dispatch``
    when a dispatcher exists. Schema validated fail-LOUD in ``_open_ro``.

    -> {"via": "fts5"|"like", "results": [...], "count": n}.
    Each result: message_id, session_id, role, snippet, when_utc/when_wib,
    title, source, link (@session:<profile>/<id> filled by the caller —
    here a raw session_id; the tool layer that knows the profile
    assembles the link).
    """
    limit = max(1, min(int(limit or 5), 10))
    roles = [
        r.strip() for r in (role_filter or "user,assistant").split(",") if r.strip()
    ]
    if me:
        roles = ["user"]
    if not roles:
        roles = ["user", "assistant"]
    after_ts = parse_time_bound(after)
    before_ts = parse_time_bound(before)
    fts = _fts_query(query)
    con = _open_ro(db_path)
    try:
        rows: list[tuple] = []
        via = "like"
        if fts:
            try:
                rows = _find_fts(
                    con,
                    fts,
                    roles,
                    source,
                    after_ts,
                    before_ts,
                    limit,
                    recent_first=recent_first,
                )
                via = "fts5"
            except sqlite3.Error:
                rows = []
        if not rows:
            rows = _find_like(
                con, _like_query(query), roles, source, after_ts, before_ts, limit
            )
            via = "like"
        if not rows:
            # Title fallback (hardening, operator): FTS only
            # indexes message CONTENT, not session titles — a session
            # titled "Review jadwal les kemarin" is not found by the query
            # "review jadwal les kemarin" because "review" only appears
            # in the title. If content misses, search titles (LIKE) and
            # return the first message of each matching session.
            rows = _find_title(
                con, _like_query(query), roles, source, after_ts, before_ts, limit
            )
            via = "title"
        results = []
        for mid, sid, role, content, ts in rows:
            meta = _session_meta(con, sid)
            snippet = (content or "")[:_SNIPPET_CHARS]
            results.append(
                {
                    "message_id": mid,
                    "session_id": sid,
                    "role": role,
                    "snippet": snippet,
                    "title": meta["title"],
                    "source": meta["source"],
                    **_fmt_ts(ts),
                }
            )
        return {"via": via, "results": results, "count": len(results)}
    except sqlite3.Error as exc:
        raise SearchError(f"search failed: {exc}") from exc
    finally:
        con.close()


def _role_placeholders(roles: list[str]) -> str:
    return ",".join("?" for _ in roles)


def _find_fts(
    con: sqlite3.Connection,
    fts: str,
    roles: list[str],
    source: str,
    after_ts: float | None,
    before_ts: float | None,
    limit: int,
    recent_first: bool = False,
) -> list[tuple]:
    sql = (
        "SELECT m.id, m.session_id, m.role, m.content, m.timestamp "
        "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
        "JOIN sessions s ON s.id = m.session_id "
        "WHERE messages_fts MATCH ? "
        f"AND m.role IN ({_role_placeholders(roles)}) "
        "AND s.source NOT IN ('kanban','subagent','tool')"
    )
    params: list[Any] = [fts, *roles]
    if source:
        sql += " AND s.source = ?"
        params.append(source)
    if after_ts is not None:
        sql += " AND m.timestamp >= ?"
        params.append(after_ts)
    if before_ts is not None:
        sql += " AND m.timestamp < ?"
        params.append(before_ts)
    # Cron is demoted below interactive sessions (built-in parity).
    # recent_first (session hook/T-): the newest session beats
    # BM25 relevance — a correction in a new session must beat a stale plan.
    if recent_first:
        sql += " ORDER BY (s.source = 'cron') ASC, m.timestamp DESC, rank LIMIT ?"
    else:
        sql += " ORDER BY (s.source = 'cron') ASC, rank LIMIT ?"
    params.append(limit)
    return con.execute(sql, params).fetchall()


def _find_like(
    con: sqlite3.Connection,
    query: str,
    roles: list[str],
    source: str,
    after_ts: float | None,
    before_ts: float | None,
    limit: int,
) -> list[tuple]:
    # LIKE fallback: for acronyms/short tokens FTS5 skips
    # (precedent: the mayo-session-search skill — read-only, mode=ro).
    sql = (
        "SELECT m.id, m.session_id, m.role, m.content, m.timestamp "
        "FROM messages m JOIN sessions s ON s.id = m.session_id "
        "WHERE m.content LIKE ? ESCAPE '\\' "
        f"AND m.role IN ({_role_placeholders(roles)}) "
        "AND s.source NOT IN ('kanban','subagent','tool')"
    )
    params: list[Any] = [_like_pattern(query), *roles]
    if source:
        sql += " AND s.source = ?"
        params.append(source)
    if after_ts is not None:
        sql += " AND m.timestamp >= ?"
        params.append(after_ts)
    if before_ts is not None:
        sql += " AND m.timestamp < ?"
        params.append(before_ts)
    sql += " ORDER BY (s.source = 'cron') ASC, m.timestamp DESC LIMIT ?"
    params.append(limit)
    return con.execute(sql, params).fetchall()


def _find_title(
    con: sqlite3.Connection,
    query: str,
    roles: list[str],
    source: str,
    after_ts: float | None,
    before_ts: float | None,
    limit: int,
) -> list[tuple]:
    """Title fallback: sessions whose TITLE matches LIKE (message content
    missed both FTS and LIKE). Returns the first message of each
    matching session (role + time bounds still apply) — the snippet is
    message content, the title is the matching title. Read-only,
    mode=ro (caller).
    """
    sql = (
        "SELECT s.id FROM sessions s "
        "WHERE s.title LIKE ? ESCAPE '\\' "
        "AND s.source NOT IN ('kanban','subagent','tool')"
    )
    params: list[Any] = [_like_pattern(query)]
    if source:
        sql += " AND s.source = ?"
        params.append(source)
    sql += " ORDER BY s.started_at DESC LIMIT ?"
    params.append(limit)
    rows: list[tuple] = []
    for (sid,) in con.execute(sql, params).fetchall():
        msg_sql = (
            "SELECT m.id, m.session_id, m.role, m.content, "
            "m.timestamp FROM messages m "
            "WHERE m.session_id = ? "
            f"AND m.role IN ({_role_placeholders(roles)})"
        )
        mparams: list[Any] = [sid, *roles]
        if after_ts is not None:
            msg_sql += " AND m.timestamp >= ?"
            mparams.append(after_ts)
        if before_ts is not None:
            msg_sql += " AND m.timestamp < ?"
            mparams.append(before_ts)
        msg_sql += " ORDER BY m.id ASC LIMIT 1"
        first = con.execute(msg_sql, mparams).fetchone()
        if first is not None:
            rows.append(first)
    return rows


def read_session(
    db_path: str | Path,
    session_id: str,
    *,
    around_message_id: int | None = None,
    window: int = 5,
    profile: str = "mayo",
) -> dict[str, Any]:
    """Read one session: scroll (window around an anchor) or head/tail.

    LEGACY (direct SQL) — deprecated; use ``read_via_dispatch``
    when a dispatcher exists. Schema validated fail-LOUD in ``_open_ro``.

    -> {"session": {...meta...}, "messages": [...], "mode": "scroll"|"read"}.
    Content is cut: user/assistant 2000 characters, tool 500 characters.
    """
    window = max(1, min(int(window or 5), 20))
    con = _open_ro(db_path)
    try:
        meta = _session_meta(con, session_id)
        if not meta["source"] and meta["started_at"] is None:
            raise SearchError(f"session not found: {session_id}")
        if around_message_id is not None:
            rows = con.execute(
                "SELECT id, role, content, timestamp FROM messages "
                "WHERE session_id = ? AND id BETWEEN ? AND ? ORDER BY id ASC",
                (session_id, around_message_id - window, around_message_id + window),
            ).fetchall()
            mode = "scroll"
        else:
            head = con.execute(
                "SELECT id, role, content, timestamp FROM messages "
                "WHERE session_id = ? ORDER BY id ASC LIMIT ?",
                (session_id, _READ_HEAD),
            ).fetchall()
            tail = con.execute(
                "SELECT id, role, content, timestamp FROM messages "
                "WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, _READ_TAIL),
            ).fetchall()
            seen = {r[0] for r in head}
            rows = head + [r for r in reversed(tail) if r[0] not in seen]
            mode = "read"
        msgs = []
        for mid, role, content, ts in rows:
            cap = _TOOL_MSG_CAP if role == "tool" else _MSG_CAP
            text = content or ""
            msgs.append(
                {
                    "message_id": mid,
                    "role": role,
                    "content": text[:cap],
                    "truncated": len(text) > cap,
                    **_fmt_ts(ts),
                }
            )
        session = {
            "session_id": session_id,
            "title": meta["title"],
            "source": meta["source"],
            "model": meta["model"],
            "link": f"@session:{profile}/{session_id}",
            **_fmt_ts(meta["started_at"]),
        }
        return {"session": session, "messages": msgs, "mode": mode, "count": len(msgs)}
    except sqlite3.Error as exc:
        raise SearchError(f"session read failed: {exc}") from exc
    finally:
        con.close()


def timeline(
    db_path: str | Path, *, limit: int = 10, profile: str = "mayo"
) -> dict[str, Any]:
    """Newest sessions (browse). Hidden sources excluded.

    LEGACY (direct SQL) — deprecated; use
    ``timeline_via_dispatch`` when a dispatcher exists.
    """
    limit = max(1, min(int(limit or 10), 20))
    con = _open_ro(db_path)
    try:
        rows = con.execute(
            "SELECT id, title, source, started_at, message_count "
            "FROM sessions WHERE source NOT IN ('kanban','subagent','tool') "
            "ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        items = [
            {
                "session_id": r[0],
                "title": r[1] or "",
                "source": r[2] or "",
                "message_count": r[4] or 0,
                "link": f"@session:{profile}/{r[0]}",
                **_fmt_ts(r[3]),
            }
            for r in rows
        ]
        return {"sessions": items, "count": len(items)}
    except sqlite3.Error as exc:
        raise SearchError(f"timeline failed: {exc}") from exc
    finally:
        con.close()


# ----------------------------------------------------------------------
# PRIMARY path: delegate to the built-in session_search tool.
#
# ``dispatch`` is a callable ``(tool_name, args) -> str | dict``
# in production ``ctx.dispatch_tool`` (the official plugin surface,
# Hermes plugin docs: "call any other tool... with the parent agent's
# context wired up automatically"). ``session_search`` itself opens
# state.db via ``hermes_state_registry.acquire`` — this plugin
# never touches the DB path/schema again. With no ``db`` passed,
# ``session_search`` acquires the active profile DB itself;
# ``profile=`` switches to another profile DB (read-only, in core).
# ----------------------------------------------------------------------

_MARKER_RE = re.compile(r">>>(.*?)<<<")


def _strip_markers(text: str) -> str:
    """Strip built-in FTS highlight markers (``>>>word<<<``) from snippets."""
    return _MARKER_RE.sub(r"\1", text or "")


def _call_dispatch(dispatch: Callable[[str, dict], Any], args: dict) -> dict:
    """Call session_search via the dispatcher; return the payload dict.

    Accepts a JSON str result or a dict (the registry normalizes to str,
    but a fake dispatcher in tests may return a dict). Failure
    (unknown tool / success:false / broken JSON) -> SearchError.
    """
    try:
        raw = dispatch("session_search", args)
    except Exception as exc:
        raise SearchError(f"dispatch session_search failed: {exc}") from exc
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError) as exc:
        raise SearchError(f"session_search returned non-JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SearchError(
            f"session_search returned an unknown shape: {type(payload).__name__}"
        )
    if payload.get("success") is False:
        raise SearchError(f"session_search failed: {payload.get('error') or payload}")
    return payload


def _msg_ts(messages: list[dict]) -> float | None:
    """Newest timestamp among the messages (unix) — for when_*."""
    best: float | None = None
    for m in messages or []:
        ts = m.get("timestamp")
        try:
            ts = float(ts) if ts is not None else None
        except (TypeError, ValueError):
            ts = None
        if ts is not None and (best is None or ts > best):
            best = ts
    return best


def _anchor_message(entry: dict) -> dict:
    """Anchor message of one discovery entry (id == match_message_id)."""
    anchor = entry.get("match_message_id")
    for m in entry.get("messages") or []:
        if m.get("id") == anchor:
            return m
    msgs = entry.get("messages") or []
    return msgs[0] if msgs else {}


def translate_dispatch_query(query: str) -> str:
    """Translate the internal FTS query to the built-in session_search query.

    The internal shape uses OR groups ``a|b|c`` (suffix variants, from
    ``session_inject.fts_query`` / ``_fts_query``). The built-in sanitizer
    (``hermes_state_search._sanitize_fts5_query``) strips ``|``,
    ``(`` and ``)``, but KEEPS the OR/AND words + quoted phrases
    — so each group becomes ``"a" OR "b" OR "c"`` and groups join
    with AND. FTS5 OR/AND precedence makes results LOOSER than
    legacy (one variant of one group can already match); results
    stay BM25-sorted + deduped per lineage. A plain query (no ``|``)
    passes through unchanged.
    """
    groups: list[str] = []
    for chunk in re.split(r"\s+", (query or "").strip()):
        if not chunk:
            continue
        alts = [a.replace('"', "") for a in chunk.split("|") if len(a) > 1]
        if not alts:
            continue
        if len(alts) == 1:
            groups.append(f'"{alts[0]}"')
        else:
            groups.append(" OR ".join(f'"{a}"' for a in alts))
    return " AND ".join(groups)


def adapt_discover(payload: dict) -> dict[str, Any]:
    """Built-in discovery JSON -> the old ``find`` shape (one row/session).

    Each discovery entry = one session (lineage dedupe by core); the row
    uses the anchor message as the snippet (content cut to 400 chars,
    like legacy). ``when_*`` from the anchor message timestamp (unix),
    NOT from the built-in ``when`` string (local format, not reliably
    parseable). ``via`` = ``"session_search"``.
    """
    results = []
    for entry in payload.get("results") or []:
        anchor = _anchor_message(entry)
        content = (anchor.get("content") or "") or ""
        if not content and entry.get("snippet"):
            content = _strip_markers(str(entry.get("snippet") or ""))
        ts = anchor.get("timestamp")
        try:
            ts = float(ts) if ts is not None else None
        except (TypeError, ValueError):
            ts = None
        if ts is None:
            ts = _msg_ts(entry.get("messages") or [])
        role = entry.get("matched_role") or anchor.get("role") or ""
        if role == "session_title":
            role = anchor.get("role") or "user"
        results.append(
            {
                "message_id": entry.get("match_message_id"),
                "session_id": entry.get("session_id") or "",
                "role": role,
                "snippet": content[:_SNIPPET_CHARS],
                "title": entry.get("title") or "",
                "source": entry.get("source") or "",
                **_fmt_ts(ts),
            }
        )
    return {"via": "session_search", "results": results, "count": len(results)}


def find_via_dispatch(
    dispatch: Callable[[str, dict], Any],
    query: str,
    *,
    after: str | None = None,
    before: str | None = None,
    me: bool = False,
    source: str = "",
    role_filter: str = "user,assistant",
    limit: int = 5,
    recent_first: bool = False,
    profile: str | None = None,
    exclude_session_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Search sessions via the built-in session_search tool (primary path).

    ``query`` = free text (may contain OR groups ``a|b`` — see
    ``translate_dispatch_query``). ``in:<source>`` is filtered client-side
    (the built-in tool has no source filter). ``me:`` -> role_filter user.
    ``after:/before:`` pass through raw (ISO/relative — they bind the
    session start in core, not the message timestamp). The current
    session is excluded via ``exclude_session_ids`` when given.
    """
    limit = max(1, min(int(limit or 5), 10))
    roles = [
        r.strip() for r in (role_filter or "user,assistant").split(",") if r.strip()
    ]
    if me:
        roles = ["user"]
    if not roles:
        roles = ["user", "assistant"]
    q = translate_dispatch_query(query)
    args: dict[str, Any] = {
        "query": q,
        "limit": limit,
        "role_filter": ",".join(roles),
        "detail": "full",
    }
    if recent_first:
        args["sort"] = "newest"
    if after:
        args["after"] = after
    if before:
        args["before"] = before
    if profile:
        args["profile"] = profile
    if exclude_session_ids:
        args["exclude_session_ids"] = list(exclude_session_ids)
    out = adapt_discover(_call_dispatch(dispatch, args))
    if source:
        out["results"] = [r for r in out["results"] if r.get("source") == source]
        out["count"] = len(out["results"])
    return out


def adapt_read(payload: dict) -> dict[str, Any]:
    """Built-in read/scroll JSON -> the old ``read_session`` shape.

    ``messages`` uses ``message_id`` (not ``id``) + legacy content caps
    (user/assistant 2000, tool 500) + the ``truncated`` flag.
    Session ``when`` from the earliest message timestamp (session start).
    """
    mode = payload.get("mode") or "read"
    msgs_in = payload.get("messages") or []
    meta = payload.get("session_meta") or {}
    msgs = []
    for m in msgs_in:
        role = m.get("role") or ""
        cap = _TOOL_MSG_CAP if role == "tool" else _MSG_CAP
        text = m.get("content") or ""
        ts = m.get("timestamp")
        try:
            ts = float(ts) if ts is not None else None
        except (TypeError, ValueError):
            ts = None
        msgs.append(
            {
                "message_id": m.get("id"),
                "role": role,
                "content": text[:cap],
                "truncated": len(text) > cap,
                **_fmt_ts(ts),
            }
        )
    started: float | None = None
    for m in msgs_in:
        ts = m.get("timestamp")
        try:
            ts = float(ts) if ts is not None else None
        except (TypeError, ValueError):
            ts = None
        if ts is not None and (started is None or ts < started):
            started = ts
    session = {
        "session_id": payload.get("session_id") or "",
        "title": meta.get("title") or "",
        "source": meta.get("source") or "",
        "model": meta.get("model") or "",
        "link": payload.get("link") or "",
        **_fmt_ts(started),
    }
    return {"session": session, "messages": msgs, "mode": mode, "count": len(msgs)}


def read_via_dispatch(
    dispatch: Callable[[str, dict], Any],
    session_id: str,
    *,
    around_message_id: int | None = None,
    window: int = 5,
    profile: str | None = None,
) -> dict[str, Any]:
    """Read one session via the built-in tool (primary path).

    Without an anchor: read shape (head 20 + tail 10, like legacy).
    With an anchor: scroll shape (±window). ``profile`` only for
    cross-profile; ``current_session_id`` is deliberately NOT passed —
    the core lineage guard would reject scrolling the active session,
    while this tool is exactly for reading the active session back
    (e.g. ``observe_session_read`` from the agent in that session).
    """
    window = max(1, min(int(window or 5), 20))
    args: dict[str, Any] = {"session_id": session_id, "window": window}
    if around_message_id is not None:
        args["around_message_id"] = int(around_message_id)
    if profile:
        args["profile"] = profile
    payload = _call_dispatch(dispatch, args)
    if payload.get("mode") not in ("read", "scroll"):
        raise SearchError(
            f"session_search returned an unknown mode: {payload.get('mode')!r}"
        )
    return adapt_read(payload)


def adapt_browse(payload: dict) -> dict[str, Any]:
    """Built-in browse JSON -> the old ``timeline`` shape."""
    items = []
    for s in payload.get("results") or []:
        ts = s.get("started_at")
        try:
            ts = float(ts) if ts is not None else None
        except (TypeError, ValueError):
            ts = None
        items.append(
            {
                "session_id": s.get("session_id") or "",
                "title": s.get("title") or "",
                "source": s.get("source") or "",
                "message_count": s.get("message_count") or 0,
                "link": s.get("link") or "",
                **_fmt_ts(ts),
            }
        )
    return {"sessions": items, "count": len(items)}


def timeline_via_dispatch(
    dispatch: Callable[[str, dict], Any], *, limit: int = 10, profile: str | None = None
) -> dict[str, Any]:
    """Newest sessions via the built-in browse shape (primary path)."""
    limit = max(1, min(int(limit or 10), 20))
    args: dict[str, Any] = {"limit": limit}
    if profile:
        args["profile"] = profile
    return adapt_browse(_call_dispatch(dispatch, args))

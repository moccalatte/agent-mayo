#!/usr/bin/env python3
"""mayo-social-search MCP server (stdio): read-only corpus search.

Search over the SQLite corpus built by mining/scraping (v2 schema).
This is not memory: memory recall answers "what does the user know or
decide" from claims; this server answers "which posts were seen,
when, and where" from dated, verifiable verbatim quotes.

Tools (read-only, no outbound network, no API key, stdlib only):
- social_search(query, ...): FTS5 (BM25) plus platform/author/date
  range/kind/status/insight filters and explainable ranking (bm25,
  posting date, id). Three match modes: "all" (every word present)
  first, an "any" fallback (one word) on zero hits, then a LIKE
  substring fallback on zero FTS hits for partial CJK text and short
  codes that FTS5 tokenization misses. The mode used is always
  reported. LIKE also runs as a complement when FTS has hits: the
  total is the union of FTS and LIKE with the same combinator (AND in
  "all", OR in "any"), because FTS5 tokenizes glued CJK text (a Latin
  name stuck to Japanese characters) as one whole token, so a partial
  token does not match and FTS alone silently undercounts. When LIKE
  adds hits, match_mode becomes "all+like"/"any+like" and
  like_extra_ids is filled.
- social_get_post(id | url | platform+post_id): one complete post
  (full text, latest metrics, revisions, article, memory_links,
  thread), for a verifiable quote. When an id is looked up without
  db_path and exists in both DBs with different content, the tool
  refuses with an ``ambiguous_id`` error (a summary of both posts
  plus the instruction to pass an explicit db_path) instead of
  silently returning the default DB. When the id exists in only one
  DB, that post is returned with a ``db_note`` naming its DB.
- social_similar_post(id, ...): lexically similar posts (FTS5 word
  overlap over the source post's distinctive terms), honestly
  labelled lexical, not semantic/vector search. Its total is the
  same FTS + LIKE union as social_search, with audit fields
  fts_total_hits/like_total_hits/like_extra_ids/total_hits. The same
  two-DB id ambiguity guard as get_post applies.
- social_stats(): corpus contents, FTS health, and which DB answers.

Two-distinct-phrases-per-DB stopping rule: ``social_search`` accepts
an internal optional ``_session_id`` argument, injected by the
plugin's pre_tool_call hook and not meant for the agent (see
guard.py). When present, the tool tracks distinct phrases per
(session, DB): a third distinct phrase in the same DB is refused with
a ``search_stop`` error that directs the agent to get_post /
similar_post and names the best hit so far and its db_path. The exact
same phrase again (a retry) is not a new phrase; a respelling that
changes the tokens counts as a new phrase, because fuzzy matching
would merge legitimate distinct phrases that share one token.
Without ``_session_id`` (direct MCP calls, tests) the guard is
inactive and fail-open, and the result says so honestly through
``guard_status`` = "inactive-no-session".

Guard state is persistent and atomic. An in-process budget dict would
die whenever the MCP server is spawned fresh per call and would race
when three phrases run in parallel, so the budget lives in a small
SQLite file beside the server script (``mayo-social-guard.sqlite3``;
override with ``MAYO_SOCIAL_GUARD_DB`` for tests), one
``BEGIN IMMEDIATE`` transaction per phrase reservation. A phrase is
reserved before the search runs, so a third phrase in one parallel
block is still refused; it is released when the search fails, so a
failure does not spend budget; and it is marked complete with the
best hit stored after the search runs. When the state file cannot be
opened or written, the guard fails open with ``guard_status`` =
"inactive-guard-error": a dead guard must never kill search. The
state file is neither the corpus DB nor the host state DB; it belongs
to this server alone.

Adaptive schema: reads both the v2 corpus (bi-temporal
posted_at_utc, status, kind, insight_score, articles,
metrics_snapshots, memory_links) and the v1 corpus (free-text
posted_at, Asia/Jakarta collected_at). Responses always name the
answering schema_version and db_path, and filters the schema does not
support are recorded in ``ignored_filters`` instead of being silently
applied. Posting date is never silently replaced by collection date:
v1 has no canonical posting date, so v1 date filters use
collected_date and report that in ``date_filter_applied_to``.

Read safety: DBs open with ``mode=ro`` plus ``PRAGMA query_only=ON``;
the server never writes and never creates a DB. A missing DB fails
loud (``corpus_db_missing`` plus the checked paths), never as a fake
empty result. User queries are never passed raw to MATCH: only word
tokens are used, combined with AND/OR by the server, so FTS5 syntax
from input cannot leak through.

Transport: JSON-RPC over stdio (initialize, tools/list, tools/call;
logs to stderr, never stdout). Normal calls go through the
``tool_call`` bridge, because a direct ``mcp__mayo_social_search__*``
call is answered "does not exist" on the chat-bridge path. On the
one-shot worker path the host unwraps the bridge first, so the
pre_tool_call hook sees the direct ``mcp__...`` name; the hook
(guard.py) therefore handles both call shapes.

Stdlib only. One self-contained file: it imports no plugin package,
so the deployed copy runs on its own.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.1.6"

PLATFORMS = ("x", "threads", "facebook", "instagram", "linkedin", "reddit")
KINDS = ("post", "reply", "quote", "repost", "comment", "article", "story")
STATUSES = ("active", "edited", "deleted", "unavailable")
MAX_LIMIT = 20
DEFAULT_LIMIT = 5
EXCERPT_CHARS = 500
SIMILAR_MAX_TERMS = 8
# A term longer than this is almost certainly an unspaced run
# (Japanese/Chinese text has no word breaks), not a word, and would
# only match near-identical duplicates. Dropped from similar terms.
SIMILAR_MAX_TERM_CHARS = 24

WIB = timezone(timedelta(hours=7))
KNOWN_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

# MCP calls go only via the tool_call bridge; see the module docstring.
VIA_TOOL_CALL = (
    "[CALL ONLY VIA tool_call — never call mcp__mayo_social_search__... "
    "directly; a direct call fails with 'does not exist'. Call tool_call "
    'with calls=[{"name": "mcp__mayo_social_search__<tool>", '
    '"arguments": {...}}].] '
)

# Function words (Indonesian + English) that never become "similar"
# search terms — lexical only, not a scientific stopword list.
# Japanese is not word-split (\w+ tokenizes whole kana/kanji runs),
# so Japanese terms pass through as they are.
STOPWORDS = frozenset(
    (
        "yang",
        "dan",
        "atau",
        "di",
        "ke",
        "dari",
        "untuk",
        "dengan",
        "pada",
        "adalah",
        "ini",
        "itu",
        "ada",
        "tidak",
        "juga",
        "akan",
        "bisa",
        "karena",
        "kalau",
        "saat",
        "sebagai",
        "oleh",
        "dalam",
        "antara",
        "setelah",
        "sebelum",
        "tentang",
        "tanpa",
        "lebih",
        "kurang",
        "sangat",
        "sudah",
        "belum",
        "pernah",
        "baru",
        "semua",
        "setiap",
        "masing",
        "hanya",
        "saja",
        "pun",
        "lah",
        "kah",
        "punnya",
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "to",
        "in",
        "on",
        "for",
        "with",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "as",
        "at",
        "by",
        "from",
        "not",
        "no",
        "do",
        "does",
        "did",
        "can",
        "could",
        "will",
        "would",
        "should",
        "have",
        "has",
        "had",
        "you",
        "your",
        "we",
        "our",
        "they",
        "their",
        "he",
        "she",
    )
)


class SearchError(Exception):
    """Deterministic failure: nothing was read, error_code names it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Lokasi DB + buka read-only
# ---------------------------------------------------------------------------

_DB_ENV = "MAYO_SOCIAL_CORPUS_DB"
# Candidate order in the live mayo-corpus data dir: canonical v2,
# then the profile-scrape v2 DB, then live v1. If a migration ever
# produces another name, add it here; never glob, which would be
# non-deterministic when two v2 files exist.
_DB_CANDIDATES = (
    "corpus-v2.db",
    "corpus-v2-r42b-profile-scrape.db",
    "corpus.db",
)


def _default_db_dir() -> Path | None:
    """Corpus dir of the active profile — never a hardcoded profile.

    Resolution: MAYO_PROFILE / HERMES_PROFILE env, then this file's
    layout when deployed inside a profile
    (.../profiles/<p>/plugins/mayo-data/), then HERMES_HOME pointing
    at a profile dir, then — only when exactly one profile on this
    machine actually has a corpus DB — that profile. Several corpus
    profiles with no explicit choice is ambiguous and returns None
    (the caller fails loud naming MAYO_PROFILE) instead of silently
    reading another profile's corpus.
    """
    for var in ("MAYO_PROFILE", "HERMES_PROFILE"):
        name = os.environ.get(var, "").strip()
        if name and "/" not in name and name not in (".", ".."):
            return (
                Path.home()
                / ".hermes"
                / "profiles"
                / name
                / "plugin-data"
                / "mayo-corpus"
            )
    here = Path(__file__).resolve()
    if (
        len(here.parts) >= 5
        and here.parts[-2] == "mayo-data"
        and here.parts[-3] == "plugins"
        and here.parts[-5] == "profiles"
    ):
        return Path(*here.parts[:-3]) / "plugin-data" / "mayo-corpus"
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        candidate = Path(hermes_home).expanduser()
        if candidate.parent.name == "profiles":
            return candidate / "plugin-data" / "mayo-corpus"
    profiles = Path.home() / ".hermes" / "profiles"
    found = []
    if profiles.is_dir():
        for prof in sorted(profiles.iterdir()):
            d = prof / "plugin-data" / "mayo-corpus"
            if any((d / name).is_file() for name in _DB_CANDIDATES):
                found.append(d)
    if len(found) == 1:
        return found[0]
    return None


def resolve_db_path(explicit: str | None = None) -> Path:
    """One way to determine the corpus DB. Order: explicit
    argument/env -> v2 candidate -> v1. All missing = fail-loud
    (not an empty result)."""
    for raw in (explicit, os.environ.get(_DB_ENV)):
        if raw:
            p = Path(str(raw)).expanduser()
            if p.is_file():
                return p
            raise SearchError(
                "corpus_db_missing",
                f"mayo-social-search: corpus DB does not exist: {p} "
                f"(from {'argument' if raw is explicit else 'env ' + _DB_ENV})",
            )
    d = _default_db_dir()
    if d is None:
        raise SearchError(
            "corpus_db_missing",
            "mayo-social-search: corpus profile cannot be "
            "determined (none / more than one profile with a "
            f"corpus DB) — set {_DB_ENV}=<DB path> or "
            "MAYO_PROFILE=<profile> in the MCP server env. "
            "Refusing to guess another profile.",
        )
    checked = []
    for name in _DB_CANDIDATES:
        p = d / name
        checked.append(str(p))
        if p.is_file():
            return p
    raise SearchError(
        "corpus_db_missing",
        "mayo-social-search: no corpus DB at " + "; ".join(checked),
    )


def open_ro(path: Path) -> sqlite3.Connection:
    """Open read-only. mode=ro + query_only: the server never
    writes and never creates a DB file (a plain connect would
    create an empty file when the path is wrong — that is what
    this avoids)."""
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise SearchError(
            "corpus_open_failed",
            f"mayo-social-search: DB cannot be opened read-only: {path}: {exc}",
        ) from exc
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    return conn


def detect_schema(conn: sqlite3.Connection) -> dict:
    """Recognize v1 vs v2 from the columns that EXIST (not from
    meta claims alone). v2 = posted_at_utc present. Optional
    tables are recorded as they are."""
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "posts" not in tables:
        raise SearchError(
            "corpus_no_posts_table",
            "mayo-social-search: this DB is not a corpus (no posts table)",
        )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    meta_ver = None
    if "meta" in tables:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if row is not None:
            try:
                meta_ver = int(row[0])
            except (TypeError, ValueError):
                meta_ver = None
    is_v2 = "posted_at_utc" in cols
    return {
        "schema_version": meta_ver if meta_ver is not None else (2 if is_v2 else 1),
        "is_v2": is_v2,
        "columns": sorted(cols),
        "has_articles": "articles" in tables,
        "has_metrics": "metrics_snapshots" in tables,
        "has_memory_links": "memory_links" in tables,
        "has_revisions": "post_revisions" in tables,
        "has_fts": "posts_fts" in tables,
    }


# ---------------------------------------------------------------------------
# Normalisasi + waktu tampil
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    return (
        re.sub(
            r"\s+",
            " ",
            unicodedata.normalize("NFKC", text or ""),
        )
        .strip()
        .lower()
    )


_FTS_OPERATORS = frozenset({"and", "or", "not", "near"})


def tokenize(query: str) -> list[str]:
    """Word tokens from the user query. Only \\w+ is passed to
    MATCH, and each token is quoted when assembled — FTS5
    operators (OR, AND, NOT, NEAR, ...) from the input become
    literal words, not interpreted operators. The operator words
    themselves are DROPPED from the tokens (AND/OR intent is
    already expressed by the all->any fallback, see tool_search);
    a query of operators only = empty query."""
    return [
        t
        for t in re.findall(r"\w+", query or "", flags=re.UNICODE)
        if t.lower() not in _FTS_OPERATORS
    ]


def wib_display(utc_s: str | None) -> str | None:
    """WIB display of a UTC stamp — computed, never stored."""
    if not utc_s:
        return None
    try:
        dt = datetime.strptime(utc_s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return dt.astimezone(WIB).strftime("%Y-%m-%d %H:%M WIB")


_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATETIME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$")


def _parse_date_bound(value: str, *, is_until: bool) -> str:
    """Accept YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ, return UTC
    ...Z. Date only: since = 00:00:00Z, until = 23:59:59Z
    (inclusive)."""
    raw = (value or "").strip()
    m = _DATE_RE.match(raw)
    if m:
        y, mo, d = m.groups()
        hh, mm, ss = ("23", "59", "59") if is_until else ("00", "00", "00")
        try:
            datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss))
        except ValueError as exc:
            raise SearchError("bad_date", f"invalid date: {raw}") from exc
        return f"{y}-{mo}-{d}T{hh}:{mm}:{ss}Z"
    if _DATETIME_RE.match(raw):
        try:
            datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise SearchError("bad_date", f"invalid date: {raw}") from exc
        return raw
    raise SearchError(
        "bad_date",
        f"date must be YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ, got: {raw!r}",
    )


def _validate_limit(limit) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise SearchError(
            "bad_limit", f"limit must be an integer 1..{MAX_LIMIT}, got: {limit!r}"
        )
    if not 1 <= limit <= MAX_LIMIT:
        raise SearchError("bad_limit", f"limit must be 1..{MAX_LIMIT}, got: {limit}")
    return limit


def _like_param(value: str) -> str:
    """Escape LIKE so %/_ from the input stay literal, not wildcards."""
    return (
        "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    )


def _like_conds_params(tokens: list[str], *, any_mode: bool) -> tuple[str, list]:
    """LIKE conditions + parameters for one token set.

    The combinator FOLLOWS the FTS mode in use (AND in "all"
    mode, OR in "any" mode) — so "all" still means "every token
    present (as a word OR substring)" and "any" still means
    ">= 1 token present". Each token matches the text OR the
    author name (mirroring the FTS-indexed columns: text +
    author_name).
    """
    joiner = " OR " if any_mode else " AND "
    conds = joiner.join(
        "(p.text LIKE ? ESCAPE '\\' OR p.author_name LIKE ? ESCAPE '\\')"
        for _ in tokens
    )
    params: list = []
    for t in tokens:
        lp = _like_param(t)
        params.extend([lp, lp])
    return conds, params


# ---------------------------------------------------------------------------
# Filters + search SQL
# ---------------------------------------------------------------------------


def _build_filters(args: dict, schema: dict) -> tuple[str, list, list, list]:
    """Return (where_sql, params, applied, ignored).

    Rule: filters this schema does not support are recorded in
    `ignored` (not applied silently, not an error — the agent
    still gets results with an honest note). Invalid values =
    fail-loud error.
    """
    is_v2 = schema["is_v2"]
    where: list[str] = []
    params: list = []
    applied: list[str] = []
    ignored: list[str] = []

    platform = args.get("platform")
    if platform is not None:
        p = str(platform).strip().lower()
        if p not in PLATFORMS:
            raise SearchError(
                "bad_platform",
                f"platform must be one of {', '.join(PLATFORMS)}, got: {p!r}",
            )
        where.append("p.platform = ?")
        params.append(p)
        applied.append(f"platform={p}")

    author = args.get("author")
    if author is not None:
        a = str(author).strip()
        if not a:
            raise SearchError("bad_author", "author is empty")
        where.append(
            "(p.author_handle LIKE ? ESCAPE '\\' OR p.author_name LIKE ? ESCAPE '\\')"
        )
        params.extend([_like_param(a), _like_param(a)])
        applied.append(f"author~{a}")

    since = args.get("since")
    until = args.get("until")
    if since is not None or until is not None:
        if is_v2:
            col = "p.posted_at_utc"
            target = "posted_at_utc"
        else:
            # v1 has no canonical posting date: the filter uses
            # collected_date (the date WE stored it). Reported in
            # date_filter_applied_to — never claim it as the
            # posting date.
            col = "p.collected_date"
            target = "collected_date"
        if since is not None:
            bound = _parse_date_bound(str(since), is_until=False)
            if is_v2:
                where.append(f"{col} >= ?")
                params.append(bound)
            else:
                where.append(f"{col} >= ?")
                params.append(bound[:10])
            applied.append(f"since={bound[:10]}")
        if until is not None:
            bound = _parse_date_bound(str(until), is_until=True)
            if is_v2:
                where.append(f"{col} <= ?")
                params.append(bound)
            else:
                where.append(f"{col} <= ?")
                params.append(bound[:10])
            applied.append(f"until={bound[:10]}")
        applied.append(f"date_filter_applied_to={target}")

    kind = args.get("kind")
    if kind is not None:
        k = str(kind).strip().lower()
        if k not in KINDS:
            raise SearchError(
                "bad_kind",
                f"kind must be one of {', '.join(KINDS)}, got: {k!r}",
            )
        if is_v2:
            where.append("p.kind = ?")
            params.append(k)
            applied.append(f"kind={k}")
        else:
            ignored.append(f"kind={k} (schema v1 has no kind column)")

    status = args.get("status")
    if is_v2:
        wanted = ["active"] if status is None else status
        if isinstance(wanted, str):
            wanted = [wanted]
        if not isinstance(wanted, list) or not wanted:
            raise SearchError(
                "bad_status", "status must be a non-empty list, e.g. ['active']"
            )
        clean = []
        for s in wanted:
            s = str(s).strip().lower()
            if s not in STATUSES:
                raise SearchError(
                    "bad_status",
                    f"status must be one of {', '.join(STATUSES)}, got: {s!r}",
                )
            clean.append(s)
        placeholders = ",".join("?" for _ in clean)
        where.append(f"p.status IN ({placeholders})")
        params.extend(clean)
        applied.append(f"status={','.join(clean)}")
    elif status is not None:
        ignored.append("status (schema v1 has no status column)")

    if args.get("insight_only"):
        if is_v2:
            where.append("p.insight_flag = 1")
            applied.append("insight_only=true")
        else:
            ignored.append("insight_only (schema v1 has no insight_flag)")

    return (" AND " + " AND ".join(where)) if where else "", params, applied, ignored


def _order_by(sort, is_v2: bool) -> str:
    """NULL posting dates always last — undated posts must never
    top 'newest' or 'oldest'."""
    s = str(sort or "relevance").strip().lower()
    if s not in ("relevance", "newest", "oldest"):
        raise SearchError(
            "bad_sort",
            f"sort must be relevance|newest|oldest, got: {sort!r}",
        )
    if is_v2:
        date_col = "p.posted_at_utc"
    else:
        date_col = "p.collected_at"
    nulls_last = f"({date_col} IS NULL) ASC"
    if s == "newest":
        return f"{nulls_last}, {date_col} DESC, p.id DESC"
    if s == "oldest":
        return f"{nulls_last}, {date_col} ASC, p.id DESC"
    return f"bm25(posts_fts) ASC, {nulls_last}, {date_col} DESC, p.id DESC"


def _format_hit(row: sqlite3.Row, schema: dict) -> dict:
    is_v2 = schema["is_v2"]
    text = row["text"] or ""
    excerpt = text[:EXCERPT_CHARS]
    if is_v2:
        posted = row["posted_at_utc"]
        if posted:
            when_note = (
                f"posted {posted} UTC ({wib_display(posted)}), "
                f"precision {row['posted_at_precision']}, "
                f"source {row['posted_at_source']}"
            )
        else:
            when_note = (
                "posting time UNKNOWN — first seen "
                f"{row['collected_at_utc']} UTC "
                f"({wib_display(row['collected_at_utc'])}); "
                "collected_at_utc is NOT the posting date"
            )
        hit = {
            "id": row["id"],
            "platform": row["platform"],
            "post_id": row["post_id"],
            "kind": row["kind"],
            "url": row["url"],
            "author_handle": row["author_handle"],
            "author_name": row["author_name"],
            "group_name": row["group_name"],
            "posted_at_utc": posted,
            "posted_at_precision": row["posted_at_precision"],
            "posted_at_source": row["posted_at_source"],
            "posted_at_raw": row["posted_at_raw"],
            "posted_wib": wib_display(posted),
            "collected_at_utc": row["collected_at_utc"],
            "status": row["status"],
            "insight_flag": row["insight_flag"],
            "when": when_note,
        }
    else:
        posted_raw = row["posted_at"] or ""
        hit = {
            "id": row["id"],
            "platform": row["platform"],
            "post_id": row["post_id"],
            "url": row["url"],
            "author_handle": row["author_handle"],
            "author_name": row["author_name"],
            "group_name": row["group_name"],
            "posted_at_raw": posted_raw,
            "posted_at_utc": None,
            "posted_wib": None,
            "collected_at": row["collected_at"],
            "collected_date": row["collected_date"],
            "when": (
                "posting date NOT CANONICAL in schema v1 "
                f"(raw posted_at: {posted_raw!r}); "
                f"first seen {row['collected_at']}"
            ),
        }
    hit["text_excerpt"] = excerpt
    hit["text_truncated"] = len(text) > EXCERPT_CHARS
    hit["text_chars"] = len(text)
    hit["bm25"] = row["_bm25"]
    return hit


# ---------------------------------------------------------------------------
# Two-distinct-phrases-per-DB guard for social_search
# ---------------------------------------------------------------------------
#
# Persistent, atomic state (SQLite file). An in-process budget dict
# would reset whenever the server is spawned fresh (the host spawns
# one server process per agent session/turn) and would race when three
# phrases run in parallel. The budget therefore lives in a small
# SQLite file beside the server script (override with
# MAYO_SOCIAL_GUARD_DB for tests); each phrase reservation is one
# BEGIN IMMEDIATE transaction, so phrases in one parallel block are
# counted together and a third phrase in the same block is still
# refused. A phrase is reserved before the search runs, released when
# the search fails, and marked complete with the best hit stored
# after it runs. When the state file cannot be opened or written, the
# guard fails open with an honest guard_status; search keeps running.
# This file is neither the corpus DB nor the host state DB.
#
# Why the state lives here, in the MCP server, and not in the gateway
# process: the server holds the search results (the best hit), the
# hook holds the session_id, and injecting one argument connects the
# two. State is keyed per (session_id, db_path): there is no global
# cross-session counter, and another session never sees this
# session's phrases. Session entries are bounded
# (_GUARD_MAX_SESSIONS, oldest dropped) so the file cannot grow
# without limit; each entry is small (at most 2 phrases plus one hit
# summary).
#
# Phrase identity rule (deterministic): a phrase is its word tokens,
# lowercased, in order. The exact same phrase again (a retry, for
# example after an error or with different filters) is not a new
# phrase. A respelling or typo that changes the tokens counts as a
# new phrase: fuzzy matching is rejected because legitimate distinct
# phrases sharing one token would be merged. A phrase is recorded
# only after the search actually ran; a failed search (invalid
# filter, missing DB) does not spend budget, because the reservation
# made by check() is released again by release().
#
# There is no budget reset inside a session, deliberately: the usage
# guidance is "at most two phrases per DB" with no topic exception,
# and a reset (for example after get_post) would let the same
# keyword-guessing pattern repeat after verification. Known cost: a
# session with two different corpus topics runs out of budget on the
# second topic; the error message directs recovery (answer from the
# hits already found, or conclude "not there" when there are none).

MAX_DISTINCT_PHRASES_PER_DB = 2
_GUARD_MAX_SESSIONS = 500
_GUARD_DB_FILENAME = "mayo-social-guard.sqlite3"


class _GuardUnavailable(Exception):
    """Guard state file cannot be opened/written — the caller
    must fail open (guard inactive) with an honest guard_status,
    not fail the search."""


def _guard_db_path() -> Path:
    """Guard state file location. Env override
    MAYO_SOCIAL_GUARD_DB (tests + special deploys); default beside
    this server script. The path is resolved on EVERY call (not
    cached): tests change the env between modules within one
    unittest process."""
    override = os.environ.get("MAYO_SOCIAL_GUARD_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent / _GUARD_DB_FILENAME


def _guard_session_id(args: dict) -> str | None:
    """Session id from the internal _session_id argument (hook).
    None when absent / not a non-empty string -> guard inactive
    (fail-open: direct MCP calls / tests without the hook)."""
    sid = args.get("_session_id")
    if isinstance(sid, str) and sid.strip():
        return sid.strip()
    return None


def _phrase_key(tokens: list[str]) -> str:
    """Phrase identity: word tokens, lowercased, in order."""
    return " ".join(t.lower() for t in tokens)


def _best_hit_brief(hit: dict, db_path: str) -> dict:
    """Best-hit summary for the search_stop message (not the full
    text — the agent fetches the text via get_post)."""
    return {
        "id": hit["id"],
        "platform": hit["platform"],
        "author_handle": hit.get("author_handle") or "",
        "author_name": hit.get("author_name") or "",
        "url": hit.get("url") or "",
        "when": hit.get("when") or "",
        "db_path": db_path,
    }


class _SearchGuard:
    """social_search phrase tracker per (session, DB), persistent
    across processes. One module instance (_SEARCH_GUARD) — its
    state is a SQLite TABLE keyed per (session, DB), not a global
    counter and not an in-process dict (see the module note
    above).

    Row: guard_state(session_id, db_key, phrases, best,
    updated_at). ``phrases`` = JSON list of [phrase, done] pairs:
    the reservation (done=false) is made by check() BEFORE the
    search runs, marked done=true by note_result() after the
    search runs, deleted by release() when the search fails — so
    the budget is counted ATOMICALLY (one BEGIN IMMEDIATE
    transaction per operation; two processes reserving at once
    cannot both pass as phrase 1/2) and a failed search does not
    spend budget. ``best`` = JSON best-hit summary (or NULL).
    When the state file cannot be opened/written, every operation
    raises _GuardUnavailable — the caller fails open.
    """

    _SCHEMA = (
        "CREATE TABLE IF NOT EXISTS guard_state ("
        "session_id TEXT NOT NULL, db_key TEXT NOT NULL, "
        "phrases TEXT NOT NULL DEFAULT '[]', best TEXT, "
        "updated_at REAL NOT NULL, "
        "PRIMARY KEY (session_id, db_key))"
    )

    def _connect(self) -> sqlite3.Connection:
        """New connection to the guard state file (opened per
        operation — MCP processes can be many and short-lived).
        Raises _GuardUnavailable when it cannot be opened/written."""
        path = _guard_db_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
        except Exception as exc:  # fail-open, not a raise
            raise _GuardUnavailable(f"guard DB cannot be opened {path}: {exc}") from exc
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(self._SCHEMA)
        except Exception as exc:  # fail-open, not a raise
            conn.close()
            raise _GuardUnavailable(
                f"guard DB cannot be prepared {path}: {exc}"
            ) from exc
        return conn

    @staticmethod
    def _load(conn: sqlite3.Connection, session_id: str, db_key: str) -> tuple:
        row = conn.execute(
            "SELECT phrases, best FROM guard_state WHERE session_id = ? AND db_key = ?",
            (session_id, db_key),
        ).fetchone()
        if row is None:
            return [], None
        try:
            phrases = json.loads(row[0]) or []
        except (ValueError, TypeError):
            phrases = []
        phrases = [[p, bool(d)] for p, d in phrases if isinstance(p, str)]
        best = None
        if row[1]:
            try:
                best = json.loads(row[1])
            except (ValueError, TypeError):
                best = None
        return phrases, best

    @staticmethod
    def _save(
        conn: sqlite3.Connection,
        session_id: str,
        db_key: str,
        phrases: list,
        best: dict | None,
    ) -> None:
        conn.execute(
            "INSERT INTO guard_state "
            "(session_id, db_key, phrases, best, updated_at) "
            "VALUES (?, ?, ?, ?, julianday('now')) "
            "ON CONFLICT(session_id, db_key) DO UPDATE SET "
            "phrases = excluded.phrases, best = excluded.best, "
            "updated_at = excluded.updated_at",
            (
                session_id,
                db_key,
                json.dumps(phrases, ensure_ascii=False),
                json.dumps(best, ensure_ascii=False) if best is not None else None,
            ),
        )

    def _prune(self, conn: sqlite3.Connection) -> None:
        """Drop the oldest sessions above the cap (best-effort; a
        failed prune does not fail the reservation)."""
        try:
            rows = conn.execute(
                "SELECT session_id, MAX(updated_at) AS m FROM guard_state "
                "GROUP BY session_id ORDER BY m DESC"
            ).fetchall()
            for row in rows[_GUARD_MAX_SESSIONS:]:
                conn.execute("DELETE FROM guard_state WHERE session_id = ?", (row[0],))
        except Exception:  # prune best-effort
            pass

    def check(self, session_id: str, db_key: str, phrase: str) -> bool:
        """Reserve a phrase slot ATOMICALLY, before the search
        runs. Returns True when this phrase was newly reserved,
        False when the phrase already exists (retry — passes). A
        new 3rd distinct phrase -> raises SearchError
        "search_stop" (recording NOTHING). Raises
        _GuardUnavailable when the state file is unusable — the
        caller fails open."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                phrases, best = self._load(conn, session_id, db_key)
                known = [p for p, _ in phrases]
                if phrase in known:
                    conn.execute("COMMIT")
                    return False
                if len(phrases) >= MAX_DISTINCT_PHRASES_PER_DB:
                    conn.execute("ROLLBACK")
                    raise SearchError(
                        "search_stop",
                        self._stop_message(db_key, {"phrases": known, "best": best}),
                    )
                phrases.append([phrase, False])
                self._save(conn, session_id, db_key, phrases, best)
                self._prune(conn)
                conn.execute("COMMIT")
                return True
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def note_result(
        self, session_id: str, db_key: str, phrase: str, result: dict
    ) -> None:
        """Mark the phrase complete after the search ran + store
        the best hit (the first hit of the first search that
        returned hits in this (session, DB) — the "best" hit by
        the tool's own ranking; never overwritten afterwards,
        because that first identification is what should stop the
        guessing). When the phrase is not in the list (e.g. the
        reservation was released by another process), it is added
        again as complete. Raises _GuardUnavailable when the state
        file is unusable — the caller ignores it (best-effort)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                phrases, best = self._load(conn, session_id, db_key)
                marked = False
                for entry in phrases:
                    if entry[0] == phrase:
                        entry[1] = True
                        marked = True
                if not marked:
                    phrases.append([phrase, True])
                if best is None:
                    hits = result.get("hits") or []
                    if hits:
                        best = _best_hit_brief(hits[0], result.get("db_path") or db_key)
                self._save(conn, session_id, db_key, phrases, best)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def release(self, session_id: str, db_key: str, phrase: str) -> None:
        """Release the reservation of a phrase whose search
        FAILED: delete only the [phrase, done=false] pair. A
        completed phrase (done=true) is NEVER deleted here — so a
        release by one failed call does not erase the budget of
        another successful call with the same phrase. Best-effort:
        raises _GuardUnavailable when the state file is unusable."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                phrases, best = self._load(conn, session_id, db_key)
                kept = [
                    entry
                    for entry in phrases
                    if not (entry[0] == phrase and entry[1] is False)
                ]
                if len(kept) != len(phrases):
                    if kept or best is not None:
                        self._save(conn, session_id, db_key, kept, best)
                    else:
                        conn.execute(
                            "DELETE FROM guard_state "
                            "WHERE session_id = ? AND db_key = ?",
                            (session_id, db_key),
                        )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @staticmethod
    def _stop_message(db_key: str, bucket: dict) -> str:
        tried = ", ".join(f'"{p}"' for p in bucket["phrases"])
        best = bucket["best"]
        if best is not None:
            author = best["author_handle"] or best["author_name"]
            best_part = (
                f"Best hit so far in this DB: id {best['id']} "
                f"({best['platform']}, {author}, {best['when']}, "
                f"{best['url']}). Continue with "
                f'social_get_post(id={best["id"]}, db_path="{db_key}") '
                f"to verify that post, then "
                f'social_similar_post(id={best["id"]}, db_path="{db_key}") '
                f'if the question is "similar posts".'
            )
        else:
            best_part = (
                "No hits yet in this DB from the earlier phrases — "
                "this topic (as far as searched) is not in this DB; "
                'if both DBs were checked, answer "not there", do '
                "not guess another phrase."
            )
        return (
            "social_search STOP: this is the 3rd distinct phrase "
            f"in DB {db_key} in this session — at most "
            f"{MAX_DISTINCT_PHRASES_PER_DB} distinct phrases per DB "
            "(skill mayo-social-search §3: STOP once the source is "
            "identified). Phrases already tried in this DB: "
            f"{tried}. STOP guessing keywords — a 3rd+ search never "
            'produces a "similar" answer and only repeats keyword '
            f"guessing. {best_part} Do not call social_search "
            "again for this topic in this DB."
        )


_SEARCH_GUARD = _SearchGuard()


# ---------------------------------------------------------------------------
# Two-DB id ambiguity guard for get_post / similar_post
# ---------------------------------------------------------------------------
#
# A corpus id only means something inside its own DB: the same numeric
# id in v1 and v2 is two different posts. When get_post/similar_post
# is called with an id and no db_path, the tool checks the sibling DB
# (the v1/v2 pair side by side in one directory, named per
# _DB_CANDIDATES): if the same id exists there too, it raises
# SearchError "ambiguous_id" with a summary of both posts and the
# instruction to pass an explicit db_path. If the id exists in only
# one DB, that post is returned with a db_note naming its DB, never
# silently. If no sibling is found (a different layout or name), the
# guard fails open to the old behaviour and the db_note says so.
#
# Only id lookups are checked: a URL or platform+post_id identifies
# the post itself rather than a rowid, so a cross-DB collision on
# that key means the same post ingested twice, which is out of scope
# for this guard.


def _sibling_db_paths(resolved: Path) -> list[Path]:
    """Other canonical corpus DBs in the same directory as the
    answering DB (not that DB itself)."""
    out: list[Path] = []
    try:
        real = resolved.resolve()
    except OSError:
        real = resolved
    for name in _DB_CANDIDATES:
        p = resolved.parent / name
        try:
            if p.is_file() and p.resolve() != real:
                out.append(p)
        except OSError:
            continue
    return out


def _post_brief(row: sqlite3.Row, schema: dict, db_path: str) -> dict:
    """One-post summary for the ambiguous_id message: platform,
    author, date, URL, DB — not the full text (the text is
    fetched via get_post with an explicit db_path)."""
    if schema["is_v2"]:
        posted = row["posted_at_utc"] or ""
        when_txt = f"posted {posted} UTC" if posted else "posting date unknown"
    else:
        raw = row["posted_at"] or ""
        when_txt = (
            f"posting date not canonical (raw: {raw!r})"
            if raw
            else f"posting date not canonical; collected {row['collected_at']}"
        )
    return {
        "id": row["id"],
        "platform": row["platform"],
        "author_handle": row["author_handle"],
        "author_name": row["author_name"],
        "when": when_txt,
        "url": row["url"],
        "db_path": db_path,
        "schema_version": schema["schema_version"],
    }


def _find_id_in_sibling(
    resolved: Path, row_id: int
) -> tuple[str, sqlite3.Row, dict] | None:
    """Look for the same rowid in a sibling DB. Returns
    (path, row, schema) when present; None when absent / no
    sibling / sibling cannot be opened. Read-only; never raises
    (a sibling that fails to open = fail-open, not an error)."""
    for sib in _sibling_db_paths(resolved):
        try:
            conn = open_ro(sib)
        except SearchError:
            continue
        try:
            schema = detect_schema(conn)
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (row_id,)).fetchone()
            if row is not None:
                return (str(sib), row, schema)
        except (sqlite3.Error, SearchError):
            continue
        finally:
            conn.close()
    return None


def _ambiguous_message(tool: str, row_id: int, mine: dict, other: dict) -> str:
    """ambiguous_id error message: summaries of both posts + the
    instruction to pass an explicit db_path."""

    def fmt(b: dict) -> str:
        author = b["author_handle"] or b["author_name"]
        return (
            f"DB v{b['schema_version']} {b['db_path']}: {b['platform']}, "
            f"{author} ({b['author_name']}), {b['when']}, {b['url']}"
        )

    return (
        f"{tool} AMBIGUOUS: id {row_id} exists in BOTH corpus DBs "
        f"with DIFFERENT content — do not guess the DB. "
        f"(1) {fmt(mine)} (2) {fmt(other)} Call again with an "
        f"explicit db_path to the intended DB, e.g. "
        f"{tool}(id={row_id}, "
        f'db_path="{mine["db_path"]}") or db_path="{other["db_path"]}".'
    )


def _ambiguity_check_or_note(
    *,
    resolved: Path,
    row_id: int,
    row: sqlite3.Row,
    schema: dict,
    tool: str,
    explicit_db: bool,
) -> str | None:
    """Two-DB id ambiguity guard.

    An id lookup without an explicit db_path whose id exists in both
    DBs raises SearchError ambiguous_id. When it exists in only one
    DB, returns a db_note naming that DB. With an explicit db_path,
    returns None: the agent already chose, nothing to disclose."""
    if explicit_db:
        return None
    sib = _find_id_in_sibling(resolved, row_id)
    if sib is not None:
        sib_path, sib_row, sib_schema = sib
        raise SearchError(
            "ambiguous_id",
            _ambiguous_message(
                tool,
                row_id,
                _post_brief(row, schema, str(resolved)),
                _post_brief(sib_row, sib_schema, sib_path),
            ),
        )
    sibs = _sibling_db_paths(resolved)
    if sibs:
        return (
            f"id {row_id} exists only in this DB ({resolved}); "
            f"sibling DBs were checked "
            f"({'; '.join(str(s) for s in sibs)}) and do not have "
            f"id {row_id}."
        )
    return (
        f"id {row_id} was looked up without db_path; there is no "
        f"sibling DB (v1/v2) in the same directory to cross-check "
        f"— this result is from the default DB {resolved}."
    )


# ---------------------------------------------------------------------------
# Tool: social_search
# ---------------------------------------------------------------------------


def tool_search(args: dict, db_path: Path | None = None) -> dict:
    query = str(args.get("query") or "").strip()
    tokens = tokenize(query)
    if not tokens:
        raise SearchError(
            "empty_query",
            "social_search: 'query' is empty or wordless (needs >= 1 word)",
        )
    limit = _validate_limit(args.get("limit", DEFAULT_LIMIT))
    sort = args.get("sort", "relevance")
    path = resolve_db_path(args.get("db_path") or db_path)
    # Guard status for the result (honest when fail-open) plus the
    # reservation flag, released when the search fails. The default
    # means no _session_id: guard inactive.
    guard_status = "inactive-no-session"
    reserved = False
    session_id: str | None = None
    db_key = ""
    phrase = ""
    conn = open_ro(path)
    try:
        schema = detect_schema(conn)
        if not schema["has_fts"]:
            raise SearchError(
                "corpus_no_fts",
                "mayo-social-search: corpus DB has no posts_fts table",
            )
        # Stopping guard: a third distinct phrase in this (session,
        # DB) is refused before the search runs. check() reserves the
        # slot atomically (BEGIN IMMEDIATE in the guard state file),
        # so a third phrase in one parallel block is still refused.
        # Without _session_id from the hook the guard is inactive and
        # fail-open, and the result marks that honestly through
        # guard_status. An unusable state file also fails open
        # (guard_status = "inactive-guard-error"); search keeps
        # running, because a dead guard must not kill search.
        session_id = _guard_session_id(args)
        db_key = str(path.resolve())
        phrase = _phrase_key(tokens)
        if session_id is not None:
            try:
                reserved = _SEARCH_GUARD.check(session_id, db_key, phrase)
                guard_status = "active"
            except SearchError:
                raise
            except _GuardUnavailable as exc:
                _log(f"guard unavailable, fail-open: {exc}")
                guard_status = "inactive-guard-error"
        where_sql, params, applied, ignored = _build_filters(args, schema)
        order = _order_by(sort, schema["is_v2"])

        # "all" mode first (every word must be present); on 0 hits,
        # "any" mode (any one word). The mode that produced hits is
        # always reported. Each token is QUOTED ("tok") — unquoted,
        # words like OR/AND/NOT from the input would be read as
        # FTS5 operators.
        modes_tried: list[str] = ["all"]
        match_mode = "all"
        match_expr = " AND ".join(f'"{t}"' for t in tokens)
        base = (
            "FROM posts_fts JOIN posts p ON p.id = posts_fts.rowid "
            "WHERE posts_fts MATCH ?" + where_sql
        )
        total = conn.execute(
            "SELECT COUNT(*) " + base, [match_expr, *params]
        ).fetchone()[0]
        if total == 0 and len(tokens) > 1:
            modes_tried.append("any")
            match_mode = "any"
            match_expr = " OR ".join(f'"{t}"' for t in tokens)
            total = conn.execute(
                "SELECT COUNT(*) " + base, [match_expr, *params]
            ).fetchone()[0]
        rows: list[sqlite3.Row] = []
        # Total composition, split out so it can be audited: FTS
        # alone silently undercounts glued-CJK text, so the reported
        # total must be the union, never just one side.
        fts_total = 0
        like_total = 0
        like_extra_ids: list[int] = []
        if total > 0:
            rows = conn.execute(
                "SELECT p.*, bm25(posts_fts) AS _bm25 "
                + base
                + f" ORDER BY {order} LIMIT ?",
                [match_expr, *params, limit],
            ).fetchall()
            # LIKE as a complement, not only a zero-hit fallback:
            # FTS5 tokenizes whole words, so a token glued into a CJK
            # run becomes one whole token and does not match a partial
            # token, while LIKE %token% (substring) does. LIKE does
            # not simply replace the FTS total either: the reverse
            # also happens (FTS folds diacritics and case that
            # ASCII-only LIKE does not), so the correct total is the
            # union of both, with the same combinator as the FTS mode
            # in use (AND in "all", OR in "any") so the mode keeps its
            # meaning. Cost: two extra id queries plus one extra row
            # query per search (an unindexed LIKE full scan), which is
            # negligible for a small corpus; revisit with a trigram
            # index if the corpus grows to tens of thousands.
            fts_total = total
            fts_ids = {
                r[0] for r in conn.execute("SELECT p.id " + base, [match_expr, *params])
            }
            like_conds, like_params = _like_conds_params(
                tokens, any_mode=(match_mode == "any")
            )
            like_ids = {
                r[0]
                for r in conn.execute(
                    # The LIKE OR group must be parenthesized: without
                    # parentheses the where_sql filters (AND ...) bind
                    # only to the last OR branch in "any" mode
                    # (A OR B AND C = A OR (B AND C)).
                    "SELECT p.id FROM posts p WHERE (" + like_conds + ")" + where_sql,
                    [*like_params, *params],
                )
            }
            like_total = len(like_ids)
            like_extra_ids = sorted(like_ids - fts_ids)
            modes_tried.append("like")  # the LIKE complement is always tried
            if like_extra_ids:
                match_mode = match_mode + "+like"
                total = fts_total + len(like_extra_ids)
                if len(rows) < limit:
                    date_col = (
                        "p.posted_at_utc" if schema["is_v2"] else "p.collected_at"
                    )
                    if str(sort).strip().lower() == "oldest":
                        like_order = (
                            f"({date_col} IS NULL) ASC, {date_col} ASC, p.id DESC"
                        )
                    else:
                        like_order = (
                            f"({date_col} IS NULL) ASC, {date_col} DESC, p.id DESC"
                        )
                    placeholders = ",".join("?" for _ in like_extra_ids)
                    extra_rows = conn.execute(
                        "SELECT p.*, NULL AS _bm25 FROM posts p WHERE "
                        f"p.id IN ({placeholders}) ORDER BY {like_order} LIMIT ?",
                        [*like_extra_ids, limit - len(rows)],
                    ).fetchall()
                    rows = [*rows, *extra_rows]
                    if str(sort).strip().lower() in ("newest", "oldest"):
                        # Merge, then re-sort by date (NULLs last)
                        # — the FTS bm25 order alone is no longer
                        # right for the whole union.
                        date_key = (
                            "posted_at_utc" if schema["is_v2"] else "collected_at"
                        )
                        dated = sorted(
                            rows,
                            key=lambda r: r[date_key] or "",
                            reverse=(str(sort).strip().lower() == "newest"),
                        )
                        rows = [r for r in dated if r[date_key]] + [
                            r for r in dated if not r[date_key]
                        ]
        else:
            # LIKE fallback (precedent: skill mayo-session-search
            # §5): FTS5 tokenizes whole words — a CJK run
            # ("算定基礎届のご案内") does not match a partial phrase
            # token ("算定基礎届"), and acronyms/short codes often
            # slip past FTS. LIKE %token% is a byte substring — it
            # fits that case. No bm25 score (NULL); newest date
            # first.
            modes_tried.append("like")
            like_conds, like_params = _like_conds_params(tokens, any_mode=False)
            total = conn.execute(
                "SELECT COUNT(*) FROM posts p WHERE " + like_conds + where_sql,
                [*like_params, *params],
            ).fetchone()[0]
            like_total = total
            if total > 0:
                match_mode = "like"
                date_col = "p.posted_at_utc" if schema["is_v2"] else "p.collected_at"
                if str(sort).strip().lower() == "oldest":
                    like_order = f"({date_col} IS NULL) ASC, {date_col} ASC, p.id DESC"
                else:
                    like_order = f"({date_col} IS NULL) ASC, {date_col} DESC, p.id DESC"
                rows = conn.execute(
                    "SELECT p.*, NULL AS _bm25 FROM posts p WHERE "
                    + like_conds
                    + where_sql
                    + f" ORDER BY {like_order} LIMIT ?",
                    [*like_params, *params, limit],
                ).fetchall()
            else:
                match_mode = "none"
        hits = [_format_hit(r, schema) for r in rows]
        sort_norm = str(sort).strip().lower()
        if match_mode in ("all+like", "any+like"):
            rank_note = (
                "Order: FTS5 hits first (bm25 for relevance, date "
                "for newest/oldest), then LIKE-only hits (no bm25 "
                "score, newest date first; for newest/oldest the "
                "whole union is re-sorted by date). LIKE-only = the "
                "token matched as a substring but not as an FTS5 "
                "token (e.g. glued CJK characters) — total_hits = "
                "the FTS + LIKE union, see fts_total_hits / "
                "like_total_hits / like_extra_ids."
            )
        elif match_mode == "like":
            rank_note = (
                "Order: newest posting date first (LIKE substring "
                "fallback — no bm25 score; FTS5 did not match, e.g. "
                "partial CJK characters or a short code)."
            )
        elif match_mode == "none":
            rank_note = "No hits in any mode (all, any, LIKE)."
        elif sort_norm == "relevance":
            rank_note = (
                "Order: FTS5 bm25 ascending (more negative = more "
                "relevant), then newest posting date, then id. "
                "bm25 is a word score (not a meaning/semantic "
                "score). Posts without a posting date are always "
                "last."
            )
        else:
            rank_note = (
                "Order: "
                + ("newest" if sort_norm == "newest" else "oldest")
                + " posting date first; posts without a posting "
                "date are always last."
            )
        out = {
            "ok": True,
            "tool": "social_search",
            "version": VERSION,
            "db_path": str(path),
            "schema_version": schema["schema_version"],
            "query": query,
            "tokens": tokens,
            "match_mode": match_mode,
            "match_modes_tried": modes_tried,
            "fts_total_hits": fts_total,
            "like_total_hits": like_total,
            "like_extra_ids": like_extra_ids,
            "filters_applied": applied,
            "ignored_filters": ignored,
            "sort": sort_norm,
            "total_hits": total,
            "returned": len(hits),
            "hits": hits,
            "rank_explanation": rank_note,
        }
        # Mark the phrase complete after the search ran (on failure
        # the reservation is released in the except below, not here)
        # and store the best hit for the search_stop message.
        # note_result is best-effort: a dead state file must not fail
        # a search that already succeeded.
        out["guard_status"] = guard_status
        if session_id is not None and guard_status == "active":
            # note_result is idempotent (mark complete, or re-add if
            # the reservation was released): it is also called when
            # check() returned False (a same-phrase retry), so a
            # successful parallel search with the same phrase is still
            # recorded even if its sibling failed and released.
            try:
                _SEARCH_GUARD.note_result(session_id, db_key, phrase, out)
            except _GuardUnavailable as exc:
                _log(f"guard note_result failed (best-effort): {exc}")
        return out
    except BaseException:
        # A search that failed after reserving releases its slot:
        # failure does not spend budget. search_stop never reaches
        # here with reserved=True, because check() raises before
        # recording anything.
        if reserved and session_id is not None:
            with contextlib.suppress(Exception):
                _SEARCH_GUARD.release(session_id, db_key, phrase)
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tool: social_get_post
# ---------------------------------------------------------------------------


def _lookup_post(conn: sqlite3.Connection, args: dict) -> sqlite3.Row:
    """One post from exactly one key: id (rowid) | url |
    platform+post_id. Two keys at once = error (ambiguous)."""
    keys = []
    if args.get("id") is not None:
        keys.append("id")
    if args.get("url"):
        keys.append("url")
    if args.get("platform") or args.get("post_id"):
        keys.append("platform+post_id")
    if len(keys) != 1:
        raise SearchError(
            "bad_lookup",
            "social_get_post: use EXACTLY ONE key: id | url | "
            "platform+post_id (got: " + (", ".join(keys) if keys else "no key") + ")",
        )
    if "id" in keys:
        row_id = args.get("id")
        if isinstance(row_id, bool) or not isinstance(row_id, int):
            raise SearchError(
                "bad_lookup",
                f"social_get_post: 'id' must be an integer, got: {row_id!r}",
            )
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (row_id,)).fetchone()
    elif "url" in keys:
        url = str(args.get("url") or "").strip()
        try:
            row = conn.execute(
                "SELECT * FROM posts WHERE url = ? OR canonical_url = ?",
                (url, url),
            ).fetchone()
        except sqlite3.Error:
            # Schema v1 has no canonical_url — try url alone.
            row = conn.execute("SELECT * FROM posts WHERE url = ?", (url,)).fetchone()
    else:
        platform = str(args.get("platform") or "").strip().lower()
        post_id = str(args.get("post_id") or "").strip()
        if platform not in PLATFORMS:
            raise SearchError(
                "bad_platform",
                f"platform must be one of {', '.join(PLATFORMS)}, got: {platform!r}",
            )
        if not post_id:
            raise SearchError("bad_lookup", "social_get_post: 'post_id' is empty")
        row = conn.execute(
            "SELECT * FROM posts WHERE platform = ? AND post_id = ?",
            (platform, post_id),
        ).fetchone()
    if row is None:
        raise SearchError(
            "post_not_found",
            f"social_get_post: post not in the corpus (key: {', '.join(keys)})",
        )
    return row


def tool_get_post(args: dict, db_path: Path | None = None) -> dict:
    path = resolve_db_path(args.get("db_path") or db_path)
    conn = open_ro(path)
    try:
        schema = detect_schema(conn)
        row = _lookup_post(conn, args)
        # Two-DB id ambiguity guard: only for id lookups without an
        # explicit db_path; raises ambiguous_id when the id exists in
        # both DBs, or sets db_note when it exists in only one.
        explicit_db = args.get("db_path") is not None or db_path is not None
        db_note = None
        if args.get("id") is not None:
            db_note = _ambiguity_check_or_note(
                resolved=path,
                row_id=row["id"],
                row=row,
                schema=schema,
                tool="social_get_post",
                explicit_db=explicit_db,
            )
        is_v2 = schema["is_v2"]
        text = row["text"] or ""
        out: dict = {
            "ok": True,
            "tool": "social_get_post",
            "version": VERSION,
            "db_path": str(path),
            "schema_version": schema["schema_version"],
            "id": row["id"],
            "platform": row["platform"],
            "post_id": row["post_id"],
            "url": row["url"],
            "author_handle": row["author_handle"],
            "author_name": row["author_name"],
            "group_name": row["group_name"],
            "text": text,
            "text_chars": len(text),
            "content_hash": row["content_hash"],
            "provenance": row["provenance"],
            "batch_id": row["batch_id"],
        }
        if db_note is not None:
            out["db_note"] = db_note
        if is_v2:
            out.update(
                {
                    "kind": row["kind"],
                    "canonical_url": row["canonical_url"],
                    "text_first_seen": row["text_first_seen"],
                    "posted_at_utc": row["posted_at_utc"],
                    "posted_at_precision": row["posted_at_precision"],
                    "posted_at_source": row["posted_at_source"],
                    "posted_at_raw": row["posted_at_raw"],
                    "posted_wib": wib_display(row["posted_at_utc"]),
                    "collected_at_utc": row["collected_at_utc"],
                    "last_seen_at_utc": row["last_seen_at_utc"],
                    "seen_count": row["seen_count"],
                    "status": row["status"],
                    "insight_flag": row["insight_flag"],
                    "insight_score": row["insight_score"],
                    "insight_signals": row["insight_signals"],
                    "collection_method": row["collection_method"],
                    "collection_kind": row["collection_kind"],
                    "topic": row["topic"],
                    "truncated": row["truncated"],
                }
            )
            if row["posted_at_utc"]:
                out["when"] = (
                    f"posted {row['posted_at_utc']} UTC "
                    f"({wib_display(row['posted_at_utc'])}), "
                    f"precision {row['posted_at_precision']}, "
                    f"source {row['posted_at_source']}"
                )
            else:
                out["when"] = (
                    "posting time UNKNOWN — first seen "
                    f"{row['collected_at_utc']} UTC; collected_at_utc "
                    "is NOT the posting date"
                )
        else:
            out.update(
                {
                    "posted_at_raw": row["posted_at"] or "",
                    "posted_at_utc": None,
                    "posted_wib": None,
                    "collected_at": row["collected_at"],
                    "collected_date": row["collected_date"],
                    "last_seen_at": row["last_seen_at"],
                    "seen_count": row["seen_count"],
                    "truncated": row["truncated"],
                    "when": (
                        "posting date NOT CANONICAL in schema v1; "
                        f"first seen {row['collected_at']}"
                    ),
                }
            )
        # v2 attachments (when their tables exist): latest
        # metrics, revisions, article, claim links, thread. v1:
        # all empty + recorded as such.
        if is_v2 and schema["has_metrics"]:
            m = conn.execute(
                "SELECT likes, reposts, replies, views, bookmarks, "
                "observed_at_utc FROM metrics_snapshots "
                "WHERE post_rowid = ? ORDER BY observed_at_utc DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            out["latest_metrics"] = dict(m) if m is not None else None
        else:
            out["latest_metrics"] = None
        if is_v2 and schema["has_revisions"]:
            out["revision_count"] = conn.execute(
                "SELECT COUNT(*) FROM post_revisions WHERE post_rowid = ?",
                (row["id"],),
            ).fetchone()[0]
        else:
            out["revision_count"] = None
        if is_v2 and schema["has_articles"]:
            a = conn.execute(
                "SELECT article_id, title, body_text, body_chars, "
                "source_url, fetched_at_utc FROM articles "
                "WHERE post_rowid = ?",
                (row["id"],),
            ).fetchone()
            out["article"] = dict(a) if a is not None else None
        else:
            out["article"] = None
        if is_v2 and schema["has_memory_links"]:
            out["memory_links"] = [
                {"claim_id": r[0], "link_kind": r[1], "note": r[2]}
                for r in conn.execute(
                    "SELECT claim_id, link_kind, note FROM memory_links "
                    "WHERE post_rowid = ?",
                    (row["id"],),
                )
            ]
        else:
            out["memory_links"] = []
        if is_v2 and row["root_post_id"]:
            out["thread_size"] = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE root_post_id = ?",
                (row["root_post_id"],),
            ).fetchone()[0]
            out["thread_posts"] = [
                {
                    "id": r[0],
                    "kind": r[1],
                    "depth": r[2],
                    "posted_at_utc": r[3],
                    "author_handle": r[4],
                }
                for r in conn.execute(
                    "SELECT id, kind, depth, posted_at_utc, author_handle "
                    "FROM posts WHERE root_post_id = ? "
                    "ORDER BY depth ASC, id ASC LIMIT 10",
                    (row["root_post_id"],),
                )
            ]
        else:
            out["thread_size"] = 0
            out["thread_posts"] = []
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tool: social_similar_post (LEXICAL — not semantic)
# ---------------------------------------------------------------------------


def _distinctive_terms(text: str) -> list[str]:
    """Distinctive terms of the source post: tokens len>=4, not
    stopwords, deduped, ordered (length desc, first occurrence).
    Deterministic. Tokens >24 chars are dropped (spaceless runs,
    not words)."""
    seen: dict[str, int] = {}
    for i, tok in enumerate(tokenize(normalize_text(text))):
        if (
            4 <= len(tok) <= SIMILAR_MAX_TERM_CHARS
            and tok not in STOPWORDS
            and tok not in seen
        ):
            seen[tok] = i
    ranked = sorted(seen.items(), key=lambda kv: (-len(kv[0]), kv[1]))
    return [t for t, _ in ranked[:SIMILAR_MAX_TERMS]]


def tool_similar(args: dict, db_path: Path | None = None) -> dict:
    row_id = args.get("id")
    if isinstance(row_id, bool) or not isinstance(row_id, int):
        raise SearchError(
            "bad_lookup",
            "social_similar_post: 'id' (source post rowid) must "
            f"be an integer, got: {row_id!r}",
        )
    limit = _validate_limit(args.get("limit", DEFAULT_LIMIT))
    path = resolve_db_path(args.get("db_path") or db_path)
    conn = open_ro(path)
    try:
        schema = detect_schema(conn)
        if not schema["has_fts"]:
            raise SearchError(
                "corpus_no_fts",
                "mayo-social-search: corpus DB has no posts_fts table",
            )
        src = conn.execute("SELECT * FROM posts WHERE id = ?", (row_id,)).fetchone()
        if src is None:
            raise SearchError(
                "post_not_found",
                f"social_similar_post: source post id={row_id} not in the corpus",
            )
        # The same two-DB id ambiguity guard as get_post: an id
        # without db_path that exists in both DBs is ambiguous_id; in
        # only one DB it sets db_note. Checked before terms are
        # computed, because the source identity must be certain first.
        explicit_db = args.get("db_path") is not None or db_path is not None
        db_note = _ambiguity_check_or_note(
            resolved=path,
            row_id=row_id,
            row=src,
            schema=schema,
            tool="social_similar_post",
            explicit_db=explicit_db,
        )
        terms = _distinctive_terms(src["text"] or "")
        if len(terms) < 2:
            raise SearchError(
                "too_few_terms",
                "social_similar_post: source post text too "
                f"short/generic (< 2 distinctive terms; got: "
                f"{terms}) — no lexical basis for finding similar "
                "posts",
            )
        # The caller's date/kind/status filters still apply; but
        # an 'author' filter makes no sense for similar — drop it
        # before building the WHERE, noted in ignored_filters.
        args2 = dict(args)
        ignored_author = False
        if args2.pop("author", None) is not None:
            ignored_author = True
        where_sql, params, applied, ignored = _build_filters(args2, schema)
        if ignored_author:
            ignored.append("author (not used for similar posts)")
        match_expr = " OR ".join(f'"{t}"' for t in terms)
        base = (
            "FROM posts_fts JOIN posts p ON p.id = posts_fts.rowid "
            "WHERE posts_fts MATCH ? AND p.id != ?" + where_sql
        )
        order = _order_by("relevance", schema["is_v2"])
        # Total is the FTS + LIKE union, the same pattern as
        # social_search adapted to this path. FTS5 tokenizes whole
        # words: a term glued into CJK characters becomes one whole
        # token and does not match, while LIKE %term% does, so
        # without the complement such similar posts are silently
        # missed. The LIKE combinator is OR (similar means at least
        # one shared term, mirroring the MATCH OR above), and the OR
        # group is parenthesized so the where_sql filters (AND ...)
        # apply to the whole group, not only the last OR branch; the
        # same parenthesization is used in tool_search.
        fts_ids = {
            r[0]
            for r in conn.execute("SELECT p.id " + base, [match_expr, row_id, *params])
        }
        like_conds, like_params = _like_conds_params(terms, any_mode=True)
        like_ids = {
            r[0]
            for r in conn.execute(
                "SELECT p.id FROM posts p WHERE (" + like_conds + ") "
                "AND p.id != ?" + where_sql,
                [*like_params, row_id, *params],
            )
        }
        fts_total = len(fts_ids)
        like_total = len(like_ids)
        like_extra_ids = sorted(like_ids - fts_ids)
        total = len(fts_ids | like_ids)
        rows = conn.execute(
            "SELECT p.*, bm25(posts_fts) AS _bm25 "
            + base
            + f" ORDER BY {order} LIMIT ?",
            [match_expr, row_id, *params, limit],
        ).fetchall()
        if like_extra_ids and len(rows) < limit:
            date_col = "p.posted_at_utc" if schema["is_v2"] else "p.collected_at"
            like_order = f"({date_col} IS NULL) ASC, {date_col} DESC, p.id DESC"
            placeholders = ",".join("?" for _ in like_extra_ids)
            extra_rows = conn.execute(
                "SELECT p.*, NULL AS _bm25 FROM posts p WHERE "
                f"p.id IN ({placeholders}) ORDER BY {like_order} LIMIT ?",
                [*like_extra_ids, limit - len(rows)],
            ).fetchall()
            rows = [*rows, *extra_rows]
        hits = []
        for r in rows:
            hit = _format_hit(r, schema)
            norm = normalize_text(r["text"] or "")
            hit["shared_terms"] = [t for t in terms if t in norm]
            hits.append(hit)
        out: dict = {
            "ok": True,
            "tool": "social_similar_post",
            "version": VERSION,
            "db_path": str(path),
            "schema_version": schema["schema_version"],
            "source_id": row_id,
            "source_url": src["url"],
            "method": (
                "lexical-overlap: FTS5 OR over the source text's "
                "distinctive terms (not embedding/semantic — no "
                "vectors yet). Total = the FTS ∪ LIKE union (terms "
                "glued to CJK characters are caught by LIKE); see "
                "fts_total_hits / like_total_hits / like_extra_ids."
            ),
            "terms_used": terms,
            "filters_applied": applied,
            "ignored_filters": ignored,
            "total_hits": total,
            "fts_total_hits": fts_total,
            "like_total_hits": like_total,
            "like_extra_ids": like_extra_ids,
            "returned": len(hits),
            "hits": hits,
        }
        if db_note is not None:
            out["db_note"] = db_note
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tool: social_stats
# ---------------------------------------------------------------------------


def _sibling_dbs() -> list[dict]:
    """Other corpus DBs in the live data dir (v1/v2 side by
    side) — so the agent knows when the answering DB is not the
    only store."""
    out = []
    d = _default_db_dir()
    if d is None or not d.is_dir():
        return out
    for name in _DB_CANDIDATES:
        p = d / name
        if not p.is_file():
            continue
        info: dict = {"path": str(p), "bytes": p.stat().st_size}
        try:
            conn = open_ro(p)
            try:
                info["total_posts"] = conn.execute(
                    "SELECT COUNT(*) FROM posts"
                ).fetchone()[0]
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
                info["schema_version"] = int(row[0]) if row else None
            finally:
                conn.close()
        except (sqlite3.Error, SearchError, ValueError):
            info["total_posts"] = None
            info["error"] = "cannot be read"
        out.append(info)
    return out


def tool_stats(args: dict, db_path: Path | None = None) -> dict:
    path = resolve_db_path(args.get("db_path") or db_path)
    conn = open_ro(path)
    try:
        schema = detect_schema(conn)
        is_v2 = schema["is_v2"]
        total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        by_platform = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT platform, COUNT(*) FROM posts GROUP BY platform"
            )
        }
        by_prov = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT provenance, COUNT(*) FROM posts GROUP BY provenance"
            )
        }
        fts_rows = (
            conn.execute("SELECT COUNT(*) FROM posts_fts").fetchone()[0]
            if schema["has_fts"]
            else 0
        )
        if is_v2:
            oldest, newest = conn.execute(
                "SELECT MIN(posted_at_utc), MAX(posted_at_utc) FROM posts"
            ).fetchone()
            posted_null = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE posted_at_utc IS NULL"
            ).fetchone()[0]
            by_kind = {
                r[0]: r[1]
                for r in conn.execute("SELECT kind, COUNT(*) FROM posts GROUP BY kind")
            }
            by_status = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT status, COUNT(*) FROM posts GROUP BY status"
                )
            }
            collected_range = conn.execute(
                "SELECT MIN(collected_at_utc), MAX(collected_at_utc) FROM posts"
            ).fetchone()
        else:
            # v1 has no canonical posting date: posted_range_utc
            # = [None, None] (do not fill it with collected_at —
            # that is WIB and not the posting date). The collected
            # range still exists as collected_range (WIB strings
            # as they are).
            oldest, newest = None, None
            posted_null = None
            by_kind = {}
            by_status = {}
            collected_range = conn.execute(
                "SELECT MIN(collected_at), MAX(collected_at) FROM posts"
            ).fetchone()
        return {
            "ok": True,
            "tool": "social_stats",
            "version": VERSION,
            "db_path": str(path),
            "db_bytes": path.stat().st_size,
            "schema_version": schema["schema_version"],
            "total_posts": total,
            "by_platform": by_platform,
            "by_provenance": by_prov,
            "by_kind": by_kind,
            "by_status": by_status,
            "posted_range_utc": [oldest, newest],
            "posted_null_count": posted_null,
            "collected_range_utc": list(collected_range),
            "fts_rows": fts_rows,
            "fts_matches_posts": fts_rows == total,
            "sibling_dbs": _sibling_dbs(),
            "note": (
                "Read this before claiming anything about the "
                "corpus contents. total_posts = posts STORED, not "
                "posts ever seen; the corpus grows from "
                "mining/scraping (ingest is NOT this server's job)."
                + (
                    " Schema v2: posting date = posted_at_utc "
                    "(bi-temporal); posted_null_count = posts whose "
                    "posting date is unknown."
                    if is_v2
                    else " Schema v1: no canonical posting date — "
                    "posted_range_utc = [null, null]; "
                    "collected_range_utc is the collected_at WIB "
                    "range (when stored), NOT when posted."
                )
            ),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# MCP stdio (ambient-browser-mcp.py pattern: JSON-RPC per stdin line)
# ---------------------------------------------------------------------------


def _log(msg: str) -> None:
    with contextlib.suppress(Exception):
        print(f"mayo-social-search-mcp: {msg}", file=sys.stderr, flush=True)


def _result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": message},
    }


def _fail(code: str, message: str) -> dict:
    return {"ok": False, "error_code": code, "error": message}


_TOOLS: list[tuple[str, str, dict]] = [
    (
        "social_search",
        "Search the Mayo social corpus (SQLite FTS5, read-only): verbatim "
        "posts Mayo has seen via mining/scraping, with date + source per "
        'hit. Example: {"query": "sepeda listrik", "platform": "x", '
        '"limit": 5}. Recall is NOT memory: results are dated quotable posts, not '
        "claims about the user. Search BEFORE deciding anything about "
        "social posts. At most 2 DISTINCT query phrases per DB per "
        "session: a 3rd distinct phrase in the same DB is rejected "
        "(search_stop) with direction to get_post/similar_post and the "
        "best hit so far — do NOT keep guessing keywords. Filters: "
        "platform/author/since/until/kind/status/"
        "insight_only. Ranking is explainable (FTS5 BM25, then post date). "
        "Date filters use posted_at_utc on schema v2; on schema v1 they "
        "use collected_date and the response says so — never present "
        "collected time as post time.",
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords (literal words; "
                    "FTS5 operators in the input are ignored).",
                },
                "platform": {
                    "type": "string",
                    "description": "One of: x, threads, facebook, "
                    "instagram, linkedin, reddit.",
                },
                "author": {
                    "type": "string",
                    "description": "Author handle or name "
                    "(substring, matches author_handle OR "
                    "author_name).",
                },
                "since": {
                    "type": "string",
                    "description": "Posting-date lower bound "
                    "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ.",
                },
                "until": {
                    "type": "string",
                    "description": "Posting-date upper bound "
                    "YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ.",
                },
                "kind": {
                    "type": "string",
                    "description": "Schema v2 only: post, reply, "
                    "quote, repost, comment, article, story.",
                },
                "status": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Schema v2 only, default "
                    "['active']: active, edited, deleted, "
                    "unavailable.",
                },
                "insight_only": {
                    "type": "boolean",
                    "description": "Schema v2 only: insight posts "
                    "only (insight_flag=1).",
                },
                "sort": {
                    "type": "string",
                    "description": "relevance (default, BM25) | "
                    "newest | oldest. Undated posts always last.",
                },
                "limit": {
                    "type": "integer",
                    "description": "1..20, default 5.",
                },
                "_session_id": {
                    "type": "string",
                    "description": "Internal — injected by the "
                    "mayo-social pre_tool_call hook (NOT for the agent): "
                    "the Hermes session id; the tool uses it to enforce "
                    "at most 2 distinct phrases per DB per session "
                    "(3rd distinct phrase -> search_stop). Agents do not "
                    "need to set it.",
                },
            },
            "required": ["query"],
        },
    ),
    (
        "social_get_post",
        "Get ONE corpus post by exactly one key: id (rowid) | url | "
        "platform+post_id. Returns full verbatim text + canonical post "
        "date (posted_at_utc + precision + source on v2) + latest metrics "
        "+ article body + memory_links + thread. Use after social_search "
        "to quote a hit verifiably. If id is given WITHOUT db_path and "
        "that id exists in BOTH DBs with different content, the call is "
        "rejected (ambiguous_id) with summaries of both posts — pass an "
        "explicit db_path instead.",
        {
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": "Post rowid in the corpus.",
                },
                "url": {
                    "type": "string",
                    "description": "Post URL (or canonical_url, v2).",
                },
                "platform": {
                    "type": "string",
                    "description": "Used together with post_id.",
                },
                "post_id": {
                    "type": "string",
                    "description": "Native platform ID from the URL.",
                },
            },
        },
    ),
    (
        "social_similar_post",
        "Find posts LEXICALLY similar to one corpus post (FTS5 OR over "
        "the source post's distinctive terms, unioned with LIKE substring "
        "matches so CJK-attached terms are not missed). NOT "
        "semantic/embedding similarity — no vectors yet; "
        "shared_terms per hit shows why it matched. Needs source id "
        "(rowid). If id is given WITHOUT db_path and that id exists in "
        "BOTH DBs with different content, the call is rejected "
        "(ambiguous_id) — pass an explicit db_path instead.",
        {
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": "Source post rowid.",
                },
                "platform": {
                    "type": "string",
                    "description": "Limit to one platform (optional).",
                },
                "limit": {
                    "type": "integer",
                    "description": "1..20, default 5.",
                },
            },
            "required": ["id"],
        },
    ),
    (
        "social_stats",
        "One snapshot of the social corpus: total posts, per platform / "
        "kind / status / provenance, post-date range, posts with unknown "
        "post date, FTS health, which DB file answered, sibling DBs. Read "
        "this before claiming anything about corpus coverage.",
        {
            "type": "object",
            "properties": {},
        },
    ),
]

_HANDLERS = {
    "social_search": tool_search,
    "social_get_post": tool_get_post,
    "social_similar_post": tool_similar,
    "social_stats": tool_stats,
}


def _send(resp: dict) -> None:
    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _handle(msg: dict):
    method = msg.get("method")
    msg_id = msg.get("id")
    if method == "initialize":
        params = msg.get("params") or {}
        want = params.get("protocolVersion") or "2024-11-05"
        version = want if want in KNOWN_PROTOCOLS else "2024-11-05"
        _log(f"initialize (client protocol {want}, answering {version})")
        return _result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mayo_social_search", "version": VERSION},
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        tools = [
            {
                "name": name,
                "description": VIA_TOOL_CALL + desc,
                "inputSchema": schema,
            }
            for name, desc, schema in _TOOLS
        ]
        return _result(msg_id, {"tools": tools})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        fn = _HANDLERS.get(name)
        if fn is None:
            return _result(
                msg_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                _fail("unknown_tool", f"unknown tool: {name}"),
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            )
        _log(f"tools/call {name} {json.dumps(args, ensure_ascii=False)[:200]}")
        try:
            out = fn(args if isinstance(args, dict) else {})
        except SearchError as exc:
            out = _fail(exc.code, exc.message)
        except Exception as exc:  # MCP must never raise
            _log(f"tools/call {name} raised: {exc}")
            out = _fail("internal_error", f"{name}: {exc}")
        return _result(
            msg_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(out, ensure_ascii=False),
                    }
                ],
                "isError": not out.get("ok", True),
            },
        )
    if msg_id is None:
        return None  # notification: no reply
    return _error(msg_id, -32601, f"Method not found: {method}")


def main() -> None:
    _log(f"mayo-social-search MCP server v{VERSION} starting (stdio)")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:  # bad line never kills server
            _log(f"bad JSON on stdin: {exc}")
            continue
        try:
            resp = _handle(msg)
        except Exception as exc:  # handler error -> JSON-RPC error
            _log(f"handler error: {exc}")
            resp = _error(msg.get("id"), -32603, f"Internal error: {exc}")
        if resp is not None:
            _send(resp)
    _log("stdin closed, exiting")


if __name__ == "__main__":
    main()

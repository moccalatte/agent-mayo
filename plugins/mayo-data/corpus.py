"""Verbatim post corpus store (SQLite: posts + FTS5 + mining_claims).

Corpus sources, by design:
  (A) Primary: posts the agent itself sees while browsing (live DOM,
      provenance ``live-dom``), collected into mining raw batches and
      imported here. Not a scraper extension and not a service outside
      the agent host: no shared pipeline, no side bridge.
  (B) Supplement: official platform data exports the user requested
      themselves (X archive, Facebook "Download your information",
      LinkedIn export, Instagram/Threads download), converted to JSONL
      and imported with provenance ``export-<platform>`` plus a sha256
      manifest. Only the user's own data (including likes/bookmarks);
      DMs must be dropped before import.
  (C) Rejected: official RSS/feeds. The social platforms here do not
      offer public RSS for social feeds, and blog/news RSS is not
      social posts.
  (D) Rejected: third-party archives. Not an official source, partial
      coverage, terms-of-service risk.
  (E) Rejected: scraper extensions and external digests. Any
      provenance naming a scraper/extension/digest/bridge pipeline is
      refused explicitly (reason ``provenance_forbidden``) and counted,
      as a tripwire.

What is stored is the original post text plus link, author, date, and
provenance: not a summary and not a claim. One post is one row.

Storage rules, enforced in code with no off switch:
  - Provenance must be ``live-dom`` or a known ``export-<platform>``;
    anything else is refused, and scraper/extension/digest provenance
    is refused as a tripwire.
  - Platform must be one of x, threads, facebook, instagram,
    linkedin, reddit.
  - The batch action must not be a forbidden action (DMs and the
    like); this is a second line of defence, mining blocks them
    before a batch is written.
  - The URL must be http(s) and not a DM/message URL.
  - Normalized text must be at least 20 characters; text over 10,000
    characters is truncated and flagged.
  - No language filter.
  - Dedupe by content hash (URL + normalized text, same algorithm as
    mining) and by (platform, post_id) when a post id can be extracted
    from the URL. Duplicates never overwrite the original text
    (first seen wins); only ``seen_count`` and ``last_seen_at`` rise.
  - Volume caps: at most 200 items per import, 500 posts per day
    (Asia/Jakarta), 50,000 posts total. A full cap refuses and counts
    further imports; nothing is auto-deleted.
  - Imports are idempotent: the same ``batch_id`` is never processed
    twice.

Search is not built here: the FTS5 index is a verbatim-text index and
evidence that collection works (the CLI ``check`` command runs one
MATCH query). No embeddings or reranking in this module.

Stdlib only, zero model calls. Dates are Asia/Jakarta.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.1.2"
SCHEMA_VERSION = 1

# --- Storage rules (constants are policy; change deliberately) ---
PLATFORMS = ("x", "threads", "facebook", "instagram", "linkedin", "reddit")
PROVENANCE_LIVE = "live-dom"
EXPORT_PROVENANCES = (
    "export-x",
    "export-facebook",
    "export-instagram",
    "export-linkedin",
    "export-threads",
)
# Provenance substrings that mean "scraper-extension / digest
# pipeline": a tripwire, refused explicitly, never silently accepted.
# The marker list itself is functional matching data.
FORBIDDEN_PROVENANCE_MARKERS = ("scraper", "extension", "digest", "bridge")
MIN_TEXT_CHARS = 20
MAX_TEXT_CHARS = 10_000
MAX_ITEMS_PER_IMPORT = 200
MAX_POSTS_PER_DAY = 500
MAX_POSTS_TOTAL = 50_000
# Private-message URL patterns: second line of defence (mining blocks DMs).
DM_URL_MARKERS = ("/messages/", "/direct/", "/inbox/", "/message/")
# Export filenames that clearly contain DMs: JSONL import refuses them.
DM_EXPORT_FILENAME_MARKERS = (
    "direct_message",
    "direct-message",
    "_dm.",
    "-dm.",
    "messages.",
)

WIB = timezone(timedelta(hours=7))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY,
  platform TEXT NOT NULL,
  post_id TEXT NOT NULL DEFAULT '',
  author_name TEXT NOT NULL DEFAULT '',
  author_handle TEXT NOT NULL DEFAULT '',
  group_name TEXT NOT NULL DEFAULT '',
  group_slug TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL,
  text TEXT NOT NULL,
  content_hash TEXT NOT NULL UNIQUE,
  provenance TEXT NOT NULL,
  batch_id TEXT NOT NULL DEFAULT '',
  topic TEXT NOT NULL DEFAULT '',
  posted_at TEXT NOT NULL DEFAULT '',
  collected_at TEXT NOT NULL,
  collected_date TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  seen_count INTEGER NOT NULL DEFAULT 1,
  truncated INTEGER NOT NULL DEFAULT 0,
  source_file TEXT NOT NULL DEFAULT '',
  source_sha256 TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_platform_postid
  ON posts(platform, post_id) WHERE post_id <> '';
CREATE INDEX IF NOT EXISTS idx_posts_date ON posts(collected_date);
CREATE INDEX IF NOT EXISTS idx_posts_platform ON posts(platform);
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
  text, author_name, content='posts', content_rowid='id',
  tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;
CREATE TRIGGER IF NOT EXISTS posts_ad AFTER DELETE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
END;
CREATE TRIGGER IF NOT EXISTS posts_au AFTER UPDATE ON posts BEGIN
  INSERT INTO posts_fts(posts_fts, rowid, text, author_name)
  VALUES ('delete', old.id, old.text, old.author_name);
  INSERT INTO posts_fts(rowid, text, author_name)
  VALUES (new.id, new.text, new.author_name);
END;
CREATE TABLE IF NOT EXISTS rejections(
  id INTEGER PRIMARY KEY,
  batch_id TEXT NOT NULL DEFAULT '',
  platform TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0,
  at TEXT NOT NULL,
  UNIQUE(batch_id, platform, reason));
CREATE TABLE IF NOT EXISTS imports(
  id INTEGER PRIMARY KEY,
  batch_id TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  provenance TEXT NOT NULL DEFAULT '',
  received INTEGER NOT NULL,
  stored INTEGER NOT NULL,
  duplicates INTEGER NOT NULL,
  rejected_json TEXT NOT NULL DEFAULT '{}',
  at TEXT NOT NULL,
  UNIQUE(batch_id, provenance));
"""

# Mining claims table. It is not part of the posts v1 schema: this DDL
# lives separately and only store_claims()/claims_stats() execute it,
# so SCHEMA_VERSION stays 1 and the posts/rejections schema is
# unchanged. One row is one mined claim, not a post, so claims are
# never written to `posts`.
#   claim_id         claim id (migrated rows keep their old vault id;
#                    new rows are "mining:<batch_id>#<n>")
#   batch_id         originating mining batch
#   platform         collection target platform (x/threads/...)
#   host             the actual host of the evidence URL, which is not
#                    always the target platform (aggregator results)
#   subject / body   claim subject and text
#   evidence_url     evidence URL
#   confidence       mining confidence (0.7)
#   council_verdicts per-claim council verdict ("<id>:APPROVE", "" when
#                    the gate is off; never fabricated when absent)
#   moved_at_wib     when the claim was written to the corpus
#                    (Asia/Jakarta)
#   memory_status    "corpus-only" (new claim, never in the vault) or
#                    "deprecated" (migrated from the vault)
#   group_name       source group name (for example a Facebook group):
#                    from the synthesize draft for new claims, from
#                    evidence-marker backfill for migrated rows. ""
#                    when unknown; never guessed.
#   author_name      posting person's name, same sources as above.
#                    "" when unknown; never guessed.
# A live table may also carry extra `evidence` + `notes` columns from
# an external migration; they are not part of this DDL. The code
# tolerates them (explicit column lists in every SELECT/INSERT) and
# backfill reads `evidence` when present.
_MINING_CLAIMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS mining_claims(
  claim_id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  host TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  evidence_url TEXT NOT NULL DEFAULT '',
  confidence REAL NOT NULL DEFAULT 0.0,
  council_verdicts TEXT NOT NULL DEFAULT '',
  moved_at_wib TEXT NOT NULL,
  memory_status TEXT NOT NULL DEFAULT 'corpus-only',
  group_name TEXT NOT NULL DEFAULT '',
  author_name TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mining_claims_batch
  ON mining_claims(batch_id);
CREATE INDEX IF NOT EXISTS idx_mining_claims_platform
  ON mining_claims(platform);
"""

# Attribution markers in the `evidence` column (synthesize/migration
# format; the markers themselves are functional data):
#   "[grup: <name> / <slug>]" — group name before " / " (slug dropped)
#   "[oleh: <name> @<handle>]" — name before " @<handle>" (dropped)
_GROUP_MARK_RE = re.compile(r"\[grup:\s*([^\]]+?)\s*\]")
_AUTHOR_MARK_RE = re.compile(r"\[oleh:\s*([^\]]+?)\s*\]")

# post_id per platform, from the url (no query/fragment). '' if unknown.
_POST_ID_PATTERNS = {
    "x": [re.compile(r"(?:x\.com|twitter\.com)/[^/]+/status/(\d+)")],
    "threads": [re.compile(r"threads\.com/(?:t|post)/([A-Za-z0-9_-]+)")],
    "facebook": [
        re.compile(r"facebook\.com/(?:groups/[^/]+/)?posts/(\d+)"),
        re.compile(r"facebook\.com/[^/]+/posts/(\d+)"),
        re.compile(r"facebook\.com/permalink\.php\?story_fbid=(\d+)"),
    ],
    "instagram": [re.compile(r"instagram\.com/(?:p|reel)/([A-Za-z0-9_-]+)")],
    "linkedin": [
        re.compile(r"linkedin\.com/posts/[^_]+_([0-9]+)"),
        re.compile(r"linkedin\.com/feed/update/urn:li:activity:(\d+)"),
    ],
    "reddit": [re.compile(r"reddit\.com/r/[^/]+/comments/([a-z0-9]+)")],
}


class CorpusError(Exception):
    """Deterministic rejection: nothing was written."""


def wib_now() -> datetime:
    """Current time in WIB. zoneinfo when available, else fixed +07:00."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Jakarta"))
    except Exception:
        return datetime.now(WIB)


def wib_date(dt: datetime | None = None) -> str:
    return (dt or wib_now()).strftime("%Y-%m-%d")


def normalize_text(text: str) -> str:
    """Canonical text for hashing/comparison: NFKC, lowercase, single
    spaces. The SAME algorithm as mining.content_hash — the same
    post via two paths hashes the same."""
    return (
        re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip().lower()
    )


def content_hash(url: str, text: str) -> str:
    return hashlib.sha256(
        (normalize_text(url) + "\n" + normalize_text(text)).encode("utf-8")
    ).hexdigest()


def post_id_from_url(platform: str, url: str) -> str:
    """Platform-native post id from a post url, '' when not extractable."""
    clean = (url or "").split("?")[0].split("#")[0].rstrip("/")
    for pat in _POST_ID_PATTERNS.get((platform or "").strip().lower(), []):
        m = pat.search(clean)
        if m:
            return m.group(1)
    return ""


def _is_dm_url(url: str) -> bool:
    low = (url or "").lower()
    return any(m in low for m in DM_URL_MARKERS)


def _is_forbidden_provenance(prov: str) -> bool:
    low = (prov or "").strip().lower()
    return any(m in low for m in FORBIDDEN_PROVENANCE_MARKERS)


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open (creating + migrating) the corpus DB. WAL like the other
    Mayo stores; one file, no second store."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(_SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
        ("schema_version", str(SCHEMA_VERSION)),
    )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
        ("created", wib_now().isoformat(timespec="seconds")),
    )
    conn.commit()
    return conn


def _count_total(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]


def _count_today(conn: sqlite3.Connection, date: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM posts WHERE collected_date = ?", (date,)
    ).fetchone()[0]


def _bump_seen(conn: sqlite3.Connection, row_id: int, now: str) -> None:
    conn.execute(
        "UPDATE posts SET seen_count = seen_count + 1, last_seen_at = ? WHERE id = ?",
        (now, row_id),
    )


def _record_rejections(
    conn: sqlite3.Connection,
    batch_id: str,
    platform: str,
    rejected: dict[str, int],
    now: str,
) -> None:
    for reason, n in sorted(rejected.items()):
        if n <= 0:
            continue
        conn.execute(
            "INSERT INTO rejections(batch_id, platform, reason, n, at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(batch_id, platform, reason) DO UPDATE "
            "SET n = n + excluded.n, at = excluded.at",
            (batch_id, platform, reason, n, now),
        )


# ---------------------------------------------------------------------------
# Storage rules — one pure function, one rejection reason per item
# ---------------------------------------------------------------------------


def decide(item: dict, platform: str, action: str = "") -> str | None:
    """Return None = worth storing, else the rejection reason.

    Deterministic order (first matching reason wins):
    provenance_forbidden > provenance_other > platform_unknown >
    action_forbidden > no_url > dm_url > too_short.
    """
    prov = str(item.get("provenance") or "").strip()
    if _is_forbidden_provenance(prov):
        return "provenance_forbidden"
    if prov != PROVENANCE_LIVE and prov not in EXPORT_PROVENANCES:
        return "provenance_other"
    if (platform or "").strip().lower() not in PLATFORMS:
        return "platform_unknown"
    if (action or "").strip().lower() in ("dm", "message", "messages"):
        return "action_forbidden"
    url = str(item.get("url") or "").strip()
    if not url or not url.lower().startswith(("http://", "https://")):
        # LinkedIn feed cards carry no permalink in the DOM (SDUI,
        # probed 2026-12-13): url is honestly empty, identity is the
        # card_token + page_url it was seen on, dedupe falls to
        # content_hash. Rejecting these as no_url silently dropped
        # every live feed batch (held-out 2026-12-13: 13/13 rejected).
        page_url = str(item.get("page_url") or "").strip()
        if not (
            (platform or "").strip().lower() == "linkedin"
            and prov == PROVENANCE_LIVE
            and page_url.lower().startswith(("http://", "https://"))
            and not _is_dm_url(page_url)
            and (item.get("card_token") or item.get("author_url"))
        ):
            return "no_url"
        url = page_url
    if _is_dm_url(url):
        return "dm_url"
    if len(normalize_text(str(item.get("text") or ""))) < MIN_TEXT_CHARS:
        return "too_short"
    return None


def _clean_item(
    item: dict,
    platform: str,
    batch_id: str,
    topic: str,
    now: str,
    date: str,
    source_file: str = "",
    source_sha256: str = "",
) -> dict:
    text = str(item.get("text") or "").strip()
    truncated = 0
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
        truncated = 1
    url = str(item.get("url") or "").strip()
    if not url and platform.strip().lower() == "linkedin":
        # Feed card without permalink: store the page it was seen on
        # (canonical feed), never an invented post URL. Dedupe is by
        # content_hash(url, text), so distinct cards stay distinct.
        url = str(item.get("page_url") or "").strip()
    return {
        "platform": platform.strip().lower(),
        "post_id": post_id_from_url(platform, url),
        "author_name": str(item.get("author_name") or item.get("author") or "").strip()[
            :80
        ],
        "author_handle": str(item.get("author_handle") or "").strip()[:80],
        "group_name": str(item.get("group_name") or "").strip()[:120],
        "group_slug": str(item.get("group_slug") or "").strip()[:120],
        "url": url,
        "text": text,
        "content_hash": content_hash(url, text),
        "provenance": str(item.get("provenance") or "").strip()[:40],
        "batch_id": batch_id,
        "topic": (topic or "").strip()[:200],
        "posted_at": str(item.get("created_at") or item.get("time") or "").strip()[:80],
        "collected_at": now,
        "collected_date": date,
        "last_seen_at": now,
        "truncated": truncated,
        "source_file": source_file[:200],
        "source_sha256": source_sha256,
    }


def _insert_or_duplicate(conn: sqlite3.Connection, row: dict, now: str) -> str:
    """'stored' or 'duplicate'. Duplicate: the original text is NOT
    overwritten — only seen_count + last_seen_at rise (first-seen
    wins)."""
    cols = (
        "platform, post_id, author_name, author_handle, group_name, "
        "group_slug, url, text, content_hash, provenance, batch_id, "
        "topic, posted_at, collected_at, collected_date, last_seen_at, "
        "truncated, source_file, source_sha256"
    )
    try:
        conn.execute(
            f"INSERT INTO posts({cols}) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["platform"],
                row["post_id"],
                row["author_name"],
                row["author_handle"],
                row["group_name"],
                row["group_slug"],
                row["url"],
                row["text"],
                row["content_hash"],
                row["provenance"],
                row["batch_id"],
                row["topic"],
                row["posted_at"],
                row["collected_at"],
                row["collected_date"],
                row["last_seen_at"],
                row["truncated"],
                row["source_file"],
                row["source_sha256"],
            ),
        )
        return "stored"
    except sqlite3.IntegrityError:
        pass
    # Duplicate via content hash, or via (platform, post_id).
    hit = conn.execute(
        "SELECT id FROM posts WHERE content_hash = ?", (row["content_hash"],)
    ).fetchone()
    if hit is None and row["post_id"]:
        hit = conn.execute(
            "SELECT id FROM posts WHERE platform = ? AND post_id = ?",
            (row["platform"], row["post_id"]),
        ).fetchone()
    if hit is not None:
        _bump_seen(conn, hit[0], now)
        return "duplicate"
    raise CorpusError(
        f"corpus: untraceable duplicate (hash {row['content_hash'][:12]})"
    )


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def import_items(
    conn: sqlite3.Connection,
    items: list[dict],
    platform: str,
    batch_id: str,
    provenance: str,
    topic: str = "",
    action: str = "",
    source_file: str = "",
    source_sha256: str = "",
) -> dict:
    """Import one set of items into the corpus with storage rules +
    caps.

    Idempotent per (batch_id, provenance): the same batch is not
    processed twice. Returns received/stored/duplicates/
    rejected{reason: n} counts. Full caps -> remaining eligible
    items count as cap_day/cap_total rejections (not an error).
    """
    now = wib_now().isoformat(timespec="seconds")
    date = wib_date()
    plat = (platform or "").strip().lower()
    if not batch_id:
        raise CorpusError("corpus: empty batch_id")
    if not isinstance(items, list) or not items:
        raise CorpusError("corpus: 'items' must be a non-empty list")
    if len(items) > MAX_ITEMS_PER_IMPORT:
        raise CorpusError(
            f"corpus: max {MAX_ITEMS_PER_IMPORT} items per import, got {len(items)}"
        )
    done = conn.execute(
        "SELECT received, stored, duplicates, rejected_json FROM imports "
        "WHERE batch_id = ? AND provenance = ?",
        (batch_id, provenance),
    ).fetchone()
    if done is not None:
        return {
            "ok": True,
            "batch_id": batch_id,
            "platform": plat,
            "provenance": provenance,
            "received": done[0],
            "stored": done[1],
            "duplicates": done[2],
            "rejected": json.loads(done[3] or "{}"),
            "already_imported": True,
        }
    total = _count_total(conn)
    today = _count_today(conn, date)
    stored = duplicates = 0
    rejected: dict[str, int] = {}
    for raw in items:
        if not isinstance(raw, dict):
            rejected["not_a_dict"] = rejected.get("not_a_dict", 0) + 1
            continue
        reason = decide(raw, plat, action)
        if reason is not None:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        if total >= MAX_POSTS_TOTAL:
            rejected["cap_total"] = rejected.get("cap_total", 0) + 1
            continue
        if today >= MAX_POSTS_PER_DAY:
            rejected["cap_day"] = rejected.get("cap_day", 0) + 1
            continue
        row = _clean_item(
            raw, plat, batch_id, topic, now, date, source_file, source_sha256
        )
        outcome = _insert_or_duplicate(conn, row, now)
        if outcome == "stored":
            stored += 1
            total += 1
            today += 1
        else:
            duplicates += 1
    _record_rejections(conn, batch_id, plat, rejected, now)
    conn.execute(
        "INSERT INTO imports(batch_id, platform, provenance, received, "
        "stored, duplicates, rejected_json, at) VALUES (?, ?, ?, ?, ?, ?, "
        "?, ?)",
        (
            batch_id,
            plat,
            provenance,
            len(items),
            stored,
            duplicates,
            json.dumps(rejected, ensure_ascii=False),
            now,
        ),
    )
    conn.commit()
    return {
        "ok": True,
        "batch_id": batch_id,
        "platform": plat,
        "provenance": provenance,
        "received": len(items),
        "stored": stored,
        "duplicates": duplicates,
        "rejected": rejected,
        "already_imported": False,
    }


def import_batch_dict(conn: sqlite3.Connection, data: dict) -> dict:
    """Import one raw mining batch (the load_raw dict: platform,
    action, topic, batch_id, items). Per-item provenance decides
    accepted/refused — a mixed batch (part live-dom, part
    web_search) still imports partially, with honest counts."""
    if not isinstance(data, dict) or "items" not in data:
        raise CorpusError("corpus: malformed mining batch (no 'items')")
    batch_id = str(data.get("batch_id") or "")
    platform = str(data.get("platform") or "")
    action = str(data.get("action") or "")
    topic = str(data.get("topic") or "")
    # Batch provenance = the first live-dom item's provenance, if
    # any — only a label for the imports table; per-item decisions
    # stay in decide().
    provs = [
        str(it.get("provenance") or "").strip()
        for it in data["items"]
        if isinstance(it, dict)
    ]
    provenance = (
        PROVENANCE_LIVE if PROVENANCE_LIVE in provs else (provs[0] if provs else "")
    )
    return import_items(
        conn, data["items"], platform, batch_id, provenance, topic=topic, action=action
    )


def import_batch_file(
    conn: sqlite3.Connection, path: str | Path, batch_id: str = ""
) -> dict:
    """Import a raw mining batch from a JSON file. Path guard: only
    files under .../mining/raw/ ending in .json — the hook must not
    be baited into reading arbitrary files via a crafted tool
    result."""
    p = Path(path)
    norm = str(p).replace("\\", "/")
    if "/mining/raw/" not in norm or not norm.endswith(".json"):
        raise CorpusError(
            f"corpus: invalid batch path (must be .../mining/raw/*.json): {p}"
        )
    if not p.is_file():
        raise CorpusError(f"corpus: batch file does not exist: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise CorpusError(f"corpus: batch corrupt: {exc}") from exc
    if batch_id and str(data.get("batch_id") or "") not in ("", batch_id):
        raise CorpusError(
            f"corpus: batch_id file ({data.get('batch_id')}) != "
            f"the requested one ({batch_id})"
        )
    return import_batch_dict(conn, data)


def import_jsonl(
    conn: sqlite3.Connection,
    path: str | Path,
    platform: str,
    provenance: str,
    batch_id: str = "",
    source_sha256: str = "",
) -> dict:
    """Import a user's own platform export from a JSONL file, one item
    per line: url, text, author_name?, author_handle?, created_at?,
    provenance (must equal the provenance argument, or be empty and
    get filled in).

    Guard: a filename marking DMs (direct_message and the like) is
    refused outright; X/Facebook archives contain DMs, and DMs never
    enter the corpus. ``source_sha256`` is the source file hash for
    the manifest; when empty it is computed.
    """
    p = Path(path)
    low_name = p.name.lower()
    if any(m in low_name for m in DM_EXPORT_FILENAME_MARKERS):
        raise CorpusError(
            f"corpus: export file resembles DMs ({p.name}) — DMs never enter the corpus"
        )
    if provenance not in EXPORT_PROVENANCES:
        raise CorpusError(
            f"corpus: unknown export provenance: {provenance} "
            f"(must be one of {', '.join(EXPORT_PROVENANCES)})"
        )
    plat = (platform or "").strip().lower()
    if plat not in PLATFORMS or provenance != f"export-{plat}":
        raise CorpusError(
            f"corpus: provenance {provenance} does not match platform {plat}"
        )
    if not p.is_file():
        raise CorpusError(f"corpus: JSONL file does not exist: {p}")
    blob = p.read_bytes()
    sha = source_sha256 or hashlib.sha256(blob).hexdigest()
    items: list[dict] = []
    for lineno, line in enumerate(blob.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise CorpusError(f"corpus: JSONL line {lineno} corrupt: {exc}") from exc
        if not isinstance(item, dict):
            raise CorpusError(f"corpus: JSONL line {lineno} is not an object")
        item = dict(item)
        if not str(item.get("provenance") or "").strip():
            item["provenance"] = provenance
        items.append(item)
        if len(items) > MAX_ITEMS_PER_IMPORT:
            raise CorpusError(
                f"corpus: max {MAX_ITEMS_PER_IMPORT} items per import, "
                f"file has more — split it per {MAX_ITEMS_PER_IMPORT} first"
            )
    bid = batch_id or f"{provenance}-{sha[:12]}"
    return import_items(
        conn, items, plat, bid, provenance, source_file=str(p), source_sha256=sha
    )


# ---------------------------------------------------------------------------
# Mined claims: the corpus is the source of truth for mining content
# ---------------------------------------------------------------------------


def _parse_claim_attribution(evidence: str) -> tuple[str, str]:
    """(group_name, author_name) from evidence markers, deterministically.

    "[grup: <name> / <slug>]" gives the name before " / " (slug
    dropped); "[oleh: <name> @<handle>]" gives the name before " @"
    (handle dropped). The markers themselves are functional data
    written into evidence text. No marker gives ("", ""): attribution
    is never guessed from the subject, which mixes title, author, and
    host and is not a trustworthy attribution source.
    """
    group = author = ""
    text = evidence or ""
    m = _GROUP_MARK_RE.search(text)
    if m:
        group = m.group(1).split(" / ")[0].strip()
    m = _AUTHOR_MARK_RE.search(text)
    if m:
        author = m.group(1).split(" @")[0].strip()
    return group, author


def _run_backfill(conn: sqlite3.Connection) -> dict:
    """Fill empty group_name/author_name from evidence markers.

    Only rows with an empty/NULL column and a marker in their evidence
    change; a filled value is never overwritten (first seen wins).
    Without an `evidence` column this is a no-op. Idempotent: a second
    run changes 0 rows, and unparseable rows stay empty rather than
    being guessed.
    """
    cols = [c[1] for c in conn.execute("PRAGMA table_info(mining_claims)")]
    if "evidence" not in cols:
        return {"ok": True, "examined": 0, "updated": 0, "updated_ids": []}
    rows = conn.execute(
        "SELECT claim_id, evidence FROM mining_claims "
        "WHERE group_name IS NULL OR group_name = '' "
        "OR author_name IS NULL OR author_name = ''"
    ).fetchall()
    updated_ids: list[str] = []
    for claim_id, evidence in rows:
        group, author = _parse_claim_attribution(evidence or "")
        if not group and not author:
            continue
        cur = conn.execute(
            "SELECT group_name, author_name FROM mining_claims WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        cur_group = (cur[0] or "") if cur else ""
        cur_author = (cur[1] or "") if cur else ""
        new_group = cur_group or group
        new_author = cur_author or author
        if new_group == cur_group and new_author == cur_author:
            continue
        conn.execute(
            "UPDATE mining_claims SET group_name = ?, author_name = ? "
            "WHERE claim_id = ?",
            (new_group, new_author, claim_id),
        )
        updated_ids.append(claim_id)
    conn.commit()
    return {
        "ok": True,
        "examined": len(rows),
        "updated": len(updated_ids),
        "updated_ids": updated_ids,
    }


def backfill_claim_attribution(conn: sqlite3.Connection) -> dict:
    """Run attribution backfill explicitly (CLI `backfill`).

    Ensures the schema first, which itself runs the backfill, so this
    is idempotent."""
    return _ensure_mining_claims(conn)


def _ensure_mining_claims(conn: sqlite3.Connection) -> dict:
    """Create mining_claims if absent; migrate an older table.

    The group_name/author_name columns are added with ALTER TABLE
    ADD COLUMN when missing (idempotent: existing columns are
    skipped). After migration, attribution backfill runs over empty
    rows with parseable markers. Returns the backfill result."""
    conn.executescript(_MINING_CLAIMS_SCHEMA)
    cols = [c[1] for c in conn.execute("PRAGMA table_info(mining_claims)")]
    for col in ("group_name", "author_name"):
        if col not in cols:
            conn.execute(
                f"ALTER TABLE mining_claims ADD COLUMN {col} TEXT NOT NULL DEFAULT ''"
            )
    conn.commit()
    return _run_backfill(conn)


def store_claims(conn: sqlite3.Connection, claims: list[dict]) -> dict:
    """Write mined claims into mining_claims.

    One claim is one row with a unique, stable claim_id
    ("mining:<batch_id>#<n>" for new claims, the old vault id for
    migrated ones). A duplicate claim_id never overwrites the old row
    (first seen wins, as with posts). ``moved_at_wib`` and
    ``memory_status`` get defaults when empty ("corpus-only").
    ``council_verdicts`` accepts a string (for example "<id>:APPROVE")
    or a list/dict (JSON-encoded); "" when the gate is off. Platform
    is not validated against PLATFORMS, because claims can come from
    commerce batches and the like; posts still use the strict
    ``decide()`` path.
    """
    if not isinstance(claims, list) or not claims:
        raise CorpusError("corpus: 'claims' must be a non-empty list")
    _ensure_mining_claims(conn)
    now = wib_now().isoformat(timespec="seconds")
    stored = duplicates = 0
    claim_ids: list[str] = []
    outcomes: list[dict] = []
    for raw in claims:
        if not isinstance(raw, dict):
            raise CorpusError("corpus: claim is not a dict")
        claim_id = str(raw.get("claim_id") or "").strip()
        batch_id = str(raw.get("batch_id") or "").strip()
        if not claim_id:
            raise CorpusError("corpus: claim without claim_id")
        if not batch_id:
            raise CorpusError(f"corpus: claim {claim_id} without batch_id")
        verdicts = raw.get("council_verdicts", "")
        if isinstance(verdicts, str):
            verdicts_str = verdicts
        else:
            verdicts_str = json.dumps(verdicts, ensure_ascii=False)
        try:
            conn.execute(
                "INSERT INTO mining_claims(claim_id, batch_id, platform, "
                "host, subject, body, evidence_url, confidence, "
                "council_verdicts, moved_at_wib, memory_status, "
                "group_name, author_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    claim_id,
                    batch_id,
                    str(raw.get("platform") or "").strip()[:40],
                    str(raw.get("host") or "").strip()[:120],
                    str(raw.get("subject") or "").strip()[:500],
                    str(raw.get("body") or "").strip(),
                    str(raw.get("evidence_url") or "").strip()[:1000],
                    float(raw.get("confidence") or 0.0),
                    verdicts_str,
                    str(raw.get("moved_at_wib") or "").strip() or now,
                    str(raw.get("memory_status") or "").strip() or "corpus-only",
                    # Attribution from the synthesize draft: new
                    # claims are filled at write time, no backfill.
                    str(raw.get("group_name") or "").strip()[:120],
                    str(raw.get("author_name") or "").strip()[:80],
                ),
            )
            stored += 1
            outcomes.append({"claim_id": claim_id, "decision": "stored"})
        except sqlite3.IntegrityError:
            duplicates += 1
            outcomes.append({"claim_id": claim_id, "decision": "duplicate"})
        claim_ids.append(claim_id)
    conn.commit()
    return {
        "ok": True,
        "received": len(claims),
        "stored": stored,
        "duplicates": duplicates,
        "claim_ids": claim_ids,
        "outcomes": outcomes,
    }


def claims_stats(conn: sqlite3.Connection) -> dict:
    """mining_claims counts: total, per platform, per memory_status,
    plus attribution coverage."""
    _ensure_mining_claims(conn)
    total = conn.execute("SELECT COUNT(*) FROM mining_claims").fetchone()[0]
    by_platform = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT platform, COUNT(*) FROM mining_claims GROUP BY platform"
        )
    }
    by_status = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT memory_status, COUNT(*) FROM mining_claims GROUP BY memory_status"
        )
    }
    with_group = conn.execute(
        "SELECT COUNT(*) FROM mining_claims "
        "WHERE group_name IS NOT NULL AND group_name <> ''"
    ).fetchone()[0]
    with_author = conn.execute(
        "SELECT COUNT(*) FROM mining_claims "
        "WHERE author_name IS NOT NULL AND author_name <> ''"
    ).fetchone()[0]
    return {
        "ok": True,
        "total_claims": total,
        "by_platform": by_platform,
        "by_memory_status": by_status,
        "attributed": {
            "with_group_name": with_group,
            "with_author_name": with_author,
        },
    }


# Claim columns search_claims reads (explicit list — the LIVE table
# has extra `evidence`/`notes` columns absent from the repo DDL;
# SELECT * would break if the shape differed).
_CLAIM_COLUMNS = (
    "claim_id",
    "batch_id",
    "platform",
    "host",
    "subject",
    "body",
    "evidence_url",
    "confidence",
    "council_verdicts",
    "moved_at_wib",
    "memory_status",
    "group_name",
    "author_name",
)


def search_claims(conn: sqlite3.Connection, query: str, limit: int = 10) -> list[dict]:
    """Search mined claims in mining_claims; this backs recall.

    Deterministic, no FTS: the query is split into word tokens and a
    claim matches only when every token appears as a whole word in
    subject + body + evidence_url + evidence (when present) +
    group_name + author_name. Whole words, not substrings, so a common
    short token cannot match inside a longer name, and one absent
    token returns 0 results instead of every claim containing the
    common words. Ordered by moved_at_wib descending, then claim_id
    ascending. Limit is clamped to 1..50.
    """
    q = (query or "").strip()
    if not q:
        raise CorpusError("corpus: empty claim query")
    tokens = list(dict.fromkeys(re.findall(r"\w+", q.lower(), flags=re.UNICODE)))
    if not tokens:
        raise CorpusError("corpus: claim query without words")
    _ensure_mining_claims(conn)
    cols = [c[1] for c in conn.execute("PRAGMA table_info(mining_claims)")]
    names = list(_CLAIM_COLUMNS)
    if "evidence" in cols:
        names.append("evidence")
    rows = conn.execute(f"SELECT {', '.join(names)} FROM mining_claims").fetchall()
    hits: list[dict] = []
    for r in rows:
        d = dict(zip(names, r, strict=True))
        hay_words = set(
            re.findall(
                r"\w+",
                " ".join(
                    str(d.get(k) or "")
                    for k in (
                        "subject",
                        "body",
                        "evidence_url",
                        "evidence",
                        "group_name",
                        "author_name",
                    )
                ).lower(),
                flags=re.UNICODE,
            )
        )
        if all(t in hay_words for t in tokens):
            d.setdefault("evidence", "")
            d["group_name"] = d.get("group_name") or ""
            d["author_name"] = d.get("author_name") or ""
            hits.append(d)
    hits.sort(key=lambda d: d["claim_id"])
    hits.sort(key=lambda d: str(d.get("moved_at_wib") or ""), reverse=True)
    n = max(1, min(int(limit or 10), 50))
    return hits[:n]


# ---------------------------------------------------------------------------
# Statistics and collection evidence (not corpus search)
# ---------------------------------------------------------------------------


def stats(conn: sqlite3.Connection) -> dict:
    """One corpus snapshot: contents, origin, rejections, caps, FTS health."""
    now = wib_now()
    date = wib_date(now)
    total = _count_total(conn)
    today = _count_today(conn, date)
    by_platform = {
        r[0]: r[1]
        for r in conn.execute("SELECT platform, COUNT(*) FROM posts GROUP BY platform")
    }
    by_prov = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT provenance, COUNT(*) FROM posts GROUP BY provenance"
        )
    }
    by_date = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT collected_date, COUNT(*) FROM posts GROUP BY "
            "collected_date ORDER BY collected_date DESC LIMIT 7"
        )
    }
    rejected = {
        r[0]: r[1]
        for r in conn.execute("SELECT reason, SUM(n) FROM rejections GROUP BY reason")
    }
    fts = conn.execute("SELECT COUNT(*) FROM posts_fts").fetchone()[0]
    oldest = conn.execute(
        "SELECT MIN(collected_at), MAX(collected_at) FROM posts"
    ).fetchone()
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    size = Path(db_path).stat().st_size if db_path else 0
    schema = conn.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()
    return {
        "ok": True,
        "version": VERSION,
        "schema_version": int(schema[0]) if schema else None,
        "db_path": db_path,
        "db_bytes": size,
        "total_posts": total,
        "today_posts": today,
        "by_platform": by_platform,
        "by_provenance": by_prov,
        "by_date_last7": by_date,
        "rejected_by_reason": rejected,
        "fts_rows": fts,
        "fts_matches_posts": fts == total,
        "oldest_collected_at": oldest[0],
        "newest_collected_at": oldest[1],
        "caps": {
            "max_total": MAX_POSTS_TOTAL,
            "max_per_day": MAX_POSTS_PER_DAY,
            "remaining_total": max(0, MAX_POSTS_TOTAL - total),
            "remaining_today": max(0, MAX_POSTS_PER_DAY - today),
        },
        "rules": {
            "min_text_chars": MIN_TEXT_CHARS,
            "max_text_chars": MAX_TEXT_CHARS,
            "max_items_per_import": MAX_ITEMS_PER_IMPORT,
        },
    }


def fts_check(conn: sqlite3.Connection, query: str, limit: int = 5) -> dict:
    """Prove FTS5 works: one MATCH query over the verbatim text.

    A collection-verification tool, not the corpus search surface."""
    q = (query or "").strip()
    if not q:
        raise CorpusError("corpus: empty FTS query")
    # NEVER pass the raw query to MATCH — FTS5 syntax (quotes, -,
    # OR, ^, etc.) would be read as operators and can even error
    # ("no such column"). Treat the input as literal words:
    # tokenize -> one phrase query.
    tokens = re.findall(r"\w+", q, flags=re.UNICODE)
    if not tokens:
        raise CorpusError("corpus: FTS query without words")
    phrase = '"' + " ".join(tokens) + '"'
    rows = conn.execute(
        "SELECT p.id, p.platform, p.url, substr(p.text, 1, 200) "
        "FROM posts_fts JOIN posts p ON p.id = posts_fts.rowid "
        "WHERE posts_fts MATCH ? LIMIT ?",
        (phrase, max(1, min(limit, 20))),
    ).fetchall()
    return {
        "ok": True,
        "query": q,
        "hits": [
            {"id": r[0], "platform": r[1], "url": r[2], "text": r[3]} for r in rows
        ],
    }

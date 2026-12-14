"""Corpus storage adapter: the only seam to the v2 corpus schema.

Profile scrape writes through the v2 schema module
(``corpus_v2.py``, schema version 2), vendored in this plugin under
``schema/`` since 2026-12-14 (it used to live outside the repo, which
made the profile-scrape tools unusable from a clean clone).
This file is the single place that knows that module's contract, so
if the schema changes, only the field mapping in ``_to_v2_item`` and
the module lookup here change; slice/manifest/resume logic in
``profile_scrape.py`` is untouched.

Contract the schema module must provide:
  - ``connect(db_path)`` -> connection (creates the DB from its DDL)
  - ``import_items(conn, items, platform, batch_id, provenance,
    now=None, reference=None)`` -> dict with ``stored``,
    ``duplicates``, ``edited``, and ``rejected`` {reason: count}.
    Idempotent per (batch_id, provenance); dedupe by
    (platform, post_id), then content hash, then canonical URL;
    first seen wins for text.

Canonical record mapping (``profile_scrape.normalize_tweet``) to a v2
item:
  tweet_id -> post_id (re-extracted from the URL by the schema)
  kind -> kind (post/repost/quote/reply)
  text -> text; lang -> text_lang
  posted_at (ISO Z) -> posted_at_utc + precision "second" +
    source "platform_timestamp"
  posted_at_raw -> posted_at_raw (parsed by the schema when
    posted_at is empty; relative times need the reference)
  captured_at_utc -> reference for relative-time parsing
  in_reply_to_tweet_id -> parent_post_id
  retweeted_tweet_id -> reposted_post_id
  quoted_tweet_id -> quoted_post_id
  provenance -> "live-dom" (how it was observed; "profile-scrape" is
    not used as a provenance value)
  collection_kind -> "profile_scrape" (which collector path)
  run_id / slice_id / batch_id <- context from ``store_slice()``
  reply/retweet/like/view counts are not yet written to the schema's
    metrics snapshots (a known gap: it needs a rowid lookup per new
    row; counts can be re-observed, while text/time/author archival
    is complete)

Schema module lookup order:
  1. ``MAYO_R41_SCHEMA_FILE`` environment variable (module file path).
  2. ``MAYO_R41_SCHEMA_DIR`` environment variable (directory holding
     ``corpus_v2.py`` / ``schema.py``).
  3. The vendored in-repo copy, ``schema/corpus_v2.py`` next to this
     file (see ``schema/README.md`` for provenance).

An explicit environment override that points nowhere is a hard
failure, never a silent fall-through to the vendored copy: the
operator asked for a specific schema, so writing with a different
one would be a lie. When no module is found, ``R41SchemaStore()``
raises ``SchemaNotReadyError`` at construction time, before a single
byte is written. This plugin never writes its own schema and never
silently falls back to another one.
"""

from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import contextlib

# Vendored schema (schema/README.md): canonical copy inside the repo,
# so a clean clone runs the profile-scrape tools with no external dir.
_VENDORED_SCHEMA_DIR = Path(__file__).resolve().parent / "schema"
_SCHEMA_MODULE_NAMES = ("corpus_v2.py", "schema.py", "r41_schema.py")


class SchemaNotReadyError(Exception):
    """The v2 schema module is unavailable: storing is refused."""


class StoreProtocolError(Exception):
    """The v2 schema module was found but does not meet the contract."""


def find_r41_schema_file() -> Path | None:
    """Location of the v2 schema module, or None when unavailable.

    Explicit env overrides win and fail hard when they point nowhere
    (no silent fall-through); otherwise the vendored in-repo copy.
    """
    env_file = os.environ.get("MAYO_R41_SCHEMA_FILE", "").strip()
    if env_file:
        p = Path(env_file).expanduser()
        return p if p.is_file() else None
    env_dir = os.environ.get("MAYO_R41_SCHEMA_DIR", "").strip()
    if env_dir:
        d = Path(env_dir).expanduser()
        for name in _SCHEMA_MODULE_NAMES:
            p = d / name
            if p.is_file():
                return p
        return None
    for name in _SCHEMA_MODULE_NAMES:
        p = _VENDORED_SCHEMA_DIR / name
        if p.is_file():
            return p
    return None


def load_r41_schema_module(path: Path | None = None) -> Any:
    """Load the v2 schema module and validate the minimal contract.

    Returns the module. Raises SchemaNotReadyError when no file is
    available and StoreProtocolError when the module lacks
    ``connect``/``import_items``.
    """
    p = path or find_r41_schema_file()
    if p is None:
        raise SchemaNotReadyError(
            "v2 schema not available yet (the in-repo copy "
            "plugins/mayo-data/schema/corpus_v2.py is missing, or "
            "MAYO_R41_SCHEMA_DIR/MAYO_R41_SCHEMA_FILE points "
            "nowhere) — corpus store REFUSED. Do not write your "
            "own schema."
        )
    spec = importlib.util.spec_from_file_location("r41_corpus_schema", str(p))
    if spec is None or spec.loader is None:
        raise StoreProtocolError(f"cannot load schema module: {p}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for attr in ("connect", "import_items"):
        if not callable(getattr(mod, attr, None)):
            raise StoreProtocolError(
                f"v2 schema module ({p}) does not meet the contract: "
                f"no callable {attr}()"
            )
    return mod


def _parse_reference(captured_at_utc: str) -> datetime | None:
    """Reference for relative-time parsing — ISO Z only; anything
    else -> None (relative becomes 'unknown', honest, not guessed)."""
    val = (captured_at_utc or "").strip()
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


# V2 kinds the v2 schema knows. LinkedIn non-post kinds
# (job/profile/company/connection) do NOT extend the schema enum
# (the schema/ file + existing DB CHECKs); they map to "article"
# with the original kind kept in topic "linkedin:<kind>" so they
# can be filtered/migrated later.
_V2_KINDS = ("post", "reply", "quote", "repost", "comment", "article", "story")


def _to_v2_item(record: dict, context: dict) -> dict:
    """Canonical record -> v2 import_items() item.

    Tweets (profile_scrape) and generic items (e.g. the LinkedIn
    extractor via mining._clean_item) are both accepted: generic
    fields (posted_at_utc/precision/source, parent_post_id,
    collection_*) win when present, tweet fields are the fallback.
    """
    posted = (record.get("posted_at") or "").strip()
    kind = str(record.get("kind") or "post").strip()
    topic = str(record.get("topic") or "").strip()
    if kind not in _V2_KINDS:
        if not topic:
            topic = f"linkedin:{kind}" if kind else ""
        kind = "article"
    item: dict[str, Any] = {
        "url": record["url"],
        "text": record["text"],
        "text_lang": record.get("lang") or record.get("text_lang") or None,
        "kind": kind,
        "topic": topic,
        "author_handle": record.get("author_handle") or "",
        "author_name": record.get("author_name") or "",
        "parent_post_id": (
            record.get("parent_post_id") or record.get("in_reply_to_tweet_id") or ""
        ),
        "reposted_post_id": record.get("retweeted_tweet_id") or "",
        "quoted_post_id": record.get("quoted_post_id") or "",
        "posted_at_raw": (record.get("posted_at_raw") or record.get("time") or ""),
        "provenance": "live-dom",
        "collection_kind": (
            record.get("collection_kind")
            or context.get("collection_kind")
            or "profile_scrape"
        ),
        "collection_method": (
            record.get("collection_method") or context.get("collection_method") or ""
        ),
        "run_id": context.get("run_id", ""),
        "slice_id": context.get("slice_id", ""),
    }
    if record.get("posted_at_utc"):
        item["posted_at_utc"] = record["posted_at_utc"]
        item["posted_at_precision"] = record.get("posted_at_precision") or "unknown"
        item["posted_at_source"] = record.get("posted_at_source") or "unknown"
    elif posted:
        # Self-parsed ISO Z -> second precision, timestamp source.
        item["posted_at_utc"] = posted
        item["posted_at_precision"] = "second"
        item["posted_at_source"] = "platform_timestamp"
    return item


# Manifest status -> v2 scrape_slices status (CHECK).
_SLICE_STATUS_MAP = {
    "pending": "pending",
    "in_progress": "running",
    "done": "done",
    "failed": "failed",
    "capped": "capped",
}


class R41SchemaStore:
    """Real store: full delegation to the vendored v2 schema.

    store_tweets(records, context) -> {"stored", "duplicates",
    "rejected"}. context = {"batch_id", "run_id", "slice_id",
    "since", "until"} from store_slice().
    record_slice(...) -> mirror the manifest into the v2
    scrape_slices table.
    """

    def __init__(self, db_path: str | Path, schema_path: str | Path | None = None):
        self.db_path = Path(db_path)
        self.schema_file = str(
            Path(schema_path) if schema_path else find_r41_schema_file()
        )
        self.schema_mod = load_r41_schema_module(
            Path(schema_path) if schema_path else None
        )
        self.conn = self.schema_mod.connect(str(self.db_path))

    def store_tweets(self, records: list[dict], context: dict | None = None) -> dict:
        return self.store_items(records, "x", context)

    def store_items(
        self, records: list[dict], platform: str, context: dict | None = None
    ) -> dict:
        """Generic v2 store (LinkedIn extractor items). Same
        idempotence/dedupe contract as store_tweets;
        platform is no longer hardcoded to "x"."""
        if not isinstance(records, list):
            raise TypeError("store_items: records must be a list")
        ctx = dict(context or {})
        batch_id = str(ctx.get("batch_id") or "").strip()
        if not batch_id:
            batch_id = "profile-scrape:" + datetime.now(timezone.utc).strftime(
                "%Y%m%dT%H%M%SZ"
            )
        if not records:
            # An empty slice is a valid result (a month with no
            # tweets), not an error: v2 import_items refuses an
            # empty list — do not call it.
            return {
                "stored": 0,
                "duplicates": 0,
                "rejected": 0,
                "edited": 0,
                "rejected_detail": {},
                "batch_id": batch_id,
            }
        reference = None
        for r in records:
            reference = _parse_reference(
                str(r.get("captured_at_utc") or r.get("collected_at") or "")
            )
            if reference is not None:
                break
        items = [_to_v2_item(r, ctx) for r in records]
        result = self.schema_mod.import_items(
            self.conn, items, platform, batch_id, "live-dom", reference=reference
        )
        if not isinstance(result, dict):
            raise StoreProtocolError("v2 schema import_items must return a dict")
        rejected = result.get("rejected") or {}
        rejected_n = (
            sum(int(v) for v in rejected.values())
            if isinstance(rejected, dict)
            else int(rejected)
        )
        return {
            "stored": int(result.get("stored", 0) or 0),
            "duplicates": int(result.get("duplicates", 0) or 0),
            "rejected": rejected_n,
            "edited": int(result.get("edited", 0) or 0),
            "rejected_detail": rejected,
            "batch_id": batch_id,
        }

    def record_slice(
        self,
        *,
        run_id: str,
        slice_id: str,
        since: str,
        until: str,
        status: str,
        stored: int,
        duplicates: int,
        last_post_id: str,
        attempts: int,
        username: str = "",
        platform: str = "x",
    ) -> None:
        """Mirror one manifest slice into v2 scrape_runs/scrape_slices.

        Manifest status maps to the v2 CHECK; a done slice with 0
        stored is recorded 'empty' (v2 distinguishes empty from
        filled). Upsert: a retry overwrites the same slice row
        (not a duplicate).
        """
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        v2_status = _SLICE_STATUS_MAP.get(status, "pending")
        if v2_status == "done" and int(stored or 0) == 0:
            v2_status = "empty"
        start_utc = f"{since}T00:00:00Z" if since else ""
        end_utc = f"{until}T00:00:00Z" if until else ""
        conn = self.conn
        conn.execute(
            "INSERT OR IGNORE INTO scrape_runs(id, platform, "
            "target_handle, target_kind, started_at_utc, status) "
            "VALUES (?, ?, ?, 'profile', ?, 'running')",
            (run_id, platform, username, now),
        )
        conn.execute(
            "INSERT INTO scrape_slices(id, run_id, slice_start_utc, "
            "slice_end_utc, status, stored, duplicates, last_post_id, "
            "attempts, finished_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status = excluded.status, "
            "stored = excluded.stored, duplicates = excluded.duplicates, "
            "last_post_id = excluded.last_post_id, "
            "attempts = excluded.attempts, "
            "finished_at_utc = excluded.finished_at_utc",
            (
                slice_id,
                run_id,
                start_utc,
                end_utc,
                v2_status,
                int(stored or 0),
                int(duplicates or 0),
                last_post_id or "",
                int(attempts or 0),
                now if v2_status in ("done", "empty", "capped", "failed") else None,
            ),
        )
        conn.commit()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.conn.close()

    def __enter__(self) -> "R41SchemaStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

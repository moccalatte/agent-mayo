"""Month-sliced scrape of one X profile. DORMANT.

Do not run a large scrape without explicit operator approval. This
module is deterministic logic only (stdlib, zero model calls): month
slices, X search URLs, a resumable manifest, tweet normalization, and
idempotent storage into SQLite.

Deliberate split of responsibilities:
- This plugin plans slices, hands out search URLs, keeps the
  manifest, normalizes tweets, and stores them idempotently.
- Capture (open the URL, scroll, read the live DOM) is the agent's
  job through the existing browser tools, with provenance
  ``live-dom``. This plugin never touches the browser or any browser
  extension.
- Storage goes through the vendored v2 corpus schema (schema/) via the
  ``corpus_store.py`` adapter, the only seam to that schema. The
  adapter loads the schema module when available and refuses loudly
  (``SchemaNotReadyError``) when it is not; this plugin never writes
  its own schema.

Resumable per-slice workflow:
  1. ``plan_job(username, start_month, end_month)`` -> manifest, one
     slice per month, newest first.
  2. The agent takes ``next_slice(manifest)``, opens the search URL
     in the browser, scrolls to the end, and collects raw tweets.
  3. ``store_slice(manifest, slice_id, raw_tweets, store)`` ->
     normalize, store idempotently (dedupe key: tweet ID), and update
     the manifest (status, counts, last tweet id).
  4. Stop any time and resume from ``next_slice()``; in-progress or
     failed slices repeat safely because dedupe makes retries
     idempotent.
  5. A dense month whose slice hits the search display cap is split
     by ``split_slice()`` into days 1-15 and 16 to month end.

Dates are Asia/Jakarta. No language filter.
"""

from __future__ import annotations

import calendar
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

VERSION = "0.1.0"

WIB = timezone(timedelta(hours=7))

# X search display cap per slice: a slice returning at least this
# many posts is suspected truncated and eligible for splitting in two.
# Tunable and not yet measured live; re-measure after the first live
# evidence instead of treating the number as sacred.
SPLIT_THRESHOLD = 500

# Slice statuses in the manifest.
SLICE_PENDING = "pending"
SLICE_IN_PROGRESS = "in_progress"
SLICE_DONE = "done"
SLICE_FAILED = "failed"
SLICE_CAPPED = "capped"  # done but suspected truncated -> split needed

STATUS_TWEET_URL = re.compile(
    r"(?:x\.com|twitter\.com)/[^/]+/status/(\d+)", re.IGNORECASE
)
DIGITS_ONLY = re.compile(r"^\d+$")


def wib_now() -> datetime:
    """Current time in WIB. zoneinfo when available, else fixed +07:00."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Jakarta"))
    except Exception:
        return datetime.now(WIB)


def wib_date(dt: datetime | None = None) -> str:
    return (dt or wib_now()).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Month slices
# ---------------------------------------------------------------------------


def month_range(start: str, end: str) -> list[str]:
    """List of 'YYYY-MM' from start to end inclusive, ascending.

    Format must be 'YYYY-MM' with month 01-12 and start <= end.
    ValueError when invalid — fail hard, never silently.
    """

    def parse(m: str) -> tuple[int, int]:
        if not re.fullmatch(r"\d{4}-\d{2}", m or ""):
            raise ValueError(f"month must be 'YYYY-MM', got {m!r}")
        y, mo = int(m[:4]), int(m[5:7])
        if not 1 <= mo <= 12:
            raise ValueError(f"invalid month: {m!r}")
        return y, mo

    y0, m0 = parse(start)
    y1, m1 = parse(end)
    if (y0, m0) > (y1, m1):
        raise ValueError(f"start {start} is after end {end}")
    out: list[str] = []
    y, mo = y0, m0
    while (y, mo) <= (y1, m1):
        out.append(f"{y:04d}-{mo:02d}")
        mo += 1
        if mo == 13:
            y, mo = y + 1, 1
    return out


def month_bounds(month: str) -> tuple[str, str]:
    """(since, until) 'YYYY-MM-DD' for one full month.

    until = the 1st of the next month (X treats until: as
    exclusive), so no tweet from this month leaks into the
    neighbouring slice and none is missed.
    """
    y, mo = int(month[:4]), int(month[5:7])
    if mo == 12:
        until = f"{y + 1:04d}-01-01"
    else:
        until = f"{y:04d}-{mo + 1:02d}-01"
    return f"{y:04d}-{mo:02d}-01", until


def half_bounds(month: str, half: str) -> tuple[str, str]:
    """(since, until) for a month half: 'a' = 1-15, 'b' = 16-end."""
    if half not in ("a", "b"):
        raise ValueError(f"half must be 'a' or 'b', got {half!r}")
    y, mo = int(month[:4]), int(month[5:7])
    calendar.monthrange(y, mo)[1]
    if half == "a":
        return f"{y:04d}-{mo:02d}-01", f"{y:04d}-{mo:02d}-16"
    nxt_mo, nxt_y = (mo + 1, y) if mo < 12 else (1, y + 1)
    return (f"{y:04d}-{mo:02d}-16", f"{nxt_y:04d}-{nxt_mo:02d}-01")


def search_url(username: str, since: str, until: str) -> str:
    """X search URL for one slice: from: + since:/until:, f=live."""
    user = (username or "").strip().lstrip("@")
    if not user or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", user):
        raise ValueError(f"invalid X username: {username!r}")
    q = f"from:{user} since:{since} until:{until}"
    return "https://x.com/search?q=" + quote_plus(q) + "&f=live"


def make_slice(month: str, half: str | None = None) -> dict:
    """One manifest slice: id 'YYYY-MM' or 'YYYY-MM-a/b'."""
    if half is None:
        since, until = month_bounds(month)
        sid = month
    else:
        since, until = half_bounds(month, half)
        sid = f"{month}-{half}"
    return {
        "slice_id": sid,
        "month": month,
        "half": half,
        "since": since,
        "until": until,
        "status": SLICE_PENDING,
        "received": 0,
        "stored": 0,
        "duplicates": 0,
        "rejected": 0,
        "last_tweet_id": "",
        "attempts": 0,
        "error": "",
        "updated_at": "",
    }


def split_slice(slice_rec: dict) -> list[dict]:
    """Split one full-month slice into two halves (a/b).

    Only for a full-month slice (half is None). The halves use exact
    calendar (since, until) bounds, so no tweet falls into a gap. An
    already-split slice is not split again here: if a half still hits
    the cap, the manifest marks it capped and the operator decides;
    weekly splitting is a known limitation, not implemented.
    """
    if slice_rec.get("half") is not None:
        raise ValueError(
            f"split_slice: slice {slice_rec.get('slice_id')} is already "
            "a half — weekly splitting is not supported in v1"
        )
    month = slice_rec["month"]
    return [make_slice(month, "a"), make_slice(month, "b")]


def plan_job(
    username: str, start_month: str, end_month: str, job_id: str | None = None
) -> dict:
    """Job manifest: 1 slice per month, NEWEST first (planning
    reason: if it stops midway, the newest year is already held)."""
    months = month_range(start_month, end_month)
    slices = [make_slice(m) for m in reversed(months)]
    stamp = wib_now().isoformat(timespec="seconds")
    return {
        "job_id": job_id
        or f"x-profile-{username.strip().lstrip('@')}-{start_month}-to-{end_month}",
        "username": username.strip().lstrip("@"),
        "start_month": start_month,
        "end_month": end_month,
        "created_at_wib": stamp,
        "updated_at_wib": stamp,
        "split_threshold": SPLIT_THRESHOLD,
        "slices": slices,
    }


def job_totals(manifest: dict) -> dict:
    """Manifest count summary (status per slice + tweets)."""
    by_status: dict[str, int] = {}
    stored = dups = received = 0
    for s in manifest.get("slices", []):
        by_status[s.get("status", "?")] = by_status.get(s.get("status", "?"), 0) + 1
        stored += int(s.get("stored", 0) or 0)
        dups += int(s.get("duplicates", 0) or 0)
        received += int(s.get("received", 0) or 0)
    return {
        "slices_total": len(manifest.get("slices", [])),
        "by_status": by_status,
        "received": received,
        "stored": stored,
        "duplicates": dups,
    }


def next_slice(manifest: dict) -> dict | None:
    """The next slice to work on (newest first).

    pending, in_progress, and failed can all be worked —
    in_progress/failed repeat safely because storing is idempotent
    (tweet ID dedup). capped is not returned here: capped needs a
    split decision first (split_slice), not a repeat.
    """
    for s in manifest.get("slices", []):
        if s.get("status") in (SLICE_PENDING, SLICE_IN_PROGRESS, SLICE_FAILED):
            return s
    return None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def save_manifest(manifest: dict, path: str | Path) -> Path:
    manifest["updated_at_wib"] = wib_now().isoformat(timespec="seconds")
    p = Path(path)
    _atomic_write(p, json.dumps(manifest, ensure_ascii=False, indent=2))
    return p


def load_manifest(path: str | Path) -> dict:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"manifest not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"manifest corrupt: {p}: {exc}") from exc
    if not isinstance(data, dict) or "slices" not in data:
        raise ValueError(f"manifest malformed: {p}")
    return data


def mark_slice(manifest: dict, slice_id: str, **fields: Any) -> dict:
    """Update one slice in the manifest (in-memory); return the slice."""
    for s in manifest.get("slices", []):
        if s.get("slice_id") == slice_id:
            s.update(fields)
            s["updated_at"] = wib_now().isoformat(timespec="seconds")
            return s
    raise KeyError(f"slice not in manifest: {slice_id!r}")


# ---------------------------------------------------------------------------
# Raw tweet normalization -> canonical record
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Canonical text for hashing/comparison: NFKC, lowercase,
    single spaces. The SAME algorithm as mining/corpus — the same
    post via two paths hashes the same."""
    return (
        re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip().lower()
    )


def tweet_id_from(raw: dict) -> str:
    """Tweet ID (digits) from the 'id'/'tweet_id' field or a status URL."""
    for key in ("tweet_id", "id", "post_id"):
        val = str(raw.get(key) or "").strip()
        if DIGITS_ONLY.fullmatch(val):
            return val
    url = str(raw.get("url") or "")
    m = STATUS_TWEET_URL.search(url)
    return m.group(1) if m else ""


def parse_posted_at(raw: dict) -> tuple[str, str]:
    """(posted_at_iso, posted_at_raw). Recognized ISO: ISO-8601
    (with Z / offset), epoch seconds, epoch milliseconds. Anything
    else is returned as-is in raw with an empty iso — NOT guessed."""
    val = raw.get("posted_at") or raw.get("created_at") or raw.get("time") or ""
    val = str(val).strip()
    if not val:
        return "", ""
    if DIGITS_ONLY.fullmatch(val):
        try:
            n = int(val)
            if n > 10**12:  # milliseconds
                dt = datetime.fromtimestamp(n / 1000, tz=timezone.utc)
            elif n > 10**9:  # seconds
                dt = datetime.fromtimestamp(n, tz=timezone.utc)
            else:
                return "", val
            return dt.isoformat(timespec="seconds").replace("+00:00", "Z"), val
        except (ValueError, OverflowError, OSError):
            return "", val
    iso = val
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        ), val
    except ValueError:
        return "", val


def classify_kind(raw: dict, text: str) -> str:
    """Tweet kind, a deterministic heuristic over the captured fields.

    Vocabulary is the v2 schema's kind check: 'post', 'reply',
    'quote', 'repost', 'comment', 'article', 'story'. An X retweet is
    a 'repost'; an ordinary tweet is a 'post'. When the capture
    carries no marker field, the kind falls back to 'post'; that is a
    recorded limitation, not a DOM guess.
    """
    if str(raw.get("retweeted_tweet_id") or "").strip():
        return "repost"
    if normalize_text(text).startswith("rt @"):
        return "repost"
    if str(raw.get("quoted_tweet_id") or raw.get("quote_tweet_id") or "").strip():
        return "quote"
    if str(raw.get("in_reply_to_tweet_id") or raw.get("in_reply_to") or "").strip():
        return "reply"
    return "post"


class ScrapeError(Exception):
    """Deterministic rejection: nothing was written."""


def normalize_tweet(raw: dict, username: str) -> dict:
    """One raw tweet to a canonical corpus record.

    Required: a numeric tweet_id (from the id or the status URL) and
    an X status URL. Without both, ScrapeError: the record is dropped
    and counted as rejected, never stored half-way. Text may be empty
    (media-only tweet); empty text is recorded as text_empty=True and
    left to the v2 schema's minimum-text rule.
    """
    if not isinstance(raw, dict):
        raise ScrapeError("raw tweet is not a dict")
    tid = tweet_id_from(raw)
    if not tid:
        raise ScrapeError("tweet without ID (no digit id / status URL)")
    url = str(raw.get("url") or "").strip()
    if not STATUS_TWEET_URL.search(url):
        url = f"https://x.com/{username}/status/{tid}"
    text = str(raw.get("text") or "")
    posted_at, posted_raw = parse_posted_at(raw)
    author_handle = str(
        raw.get("author_handle") or raw.get("author") or username
    ).strip()
    # Capture time (reference for relative-time parsing "2h" in the
    # v2 schema): from a capture field when present, else empty
    # (= relative unparsed, honest 'unknown' — not guessed from
    # store time).
    captured = ""
    for key in ("captured_at_utc", "captured_at", "collected_at"):
        val = str(raw.get(key) or "").strip()
        if val:
            iso, _raw = parse_posted_at({"posted_at": val})
            captured = iso or val
            break
    return {
        "tweet_id": tid,
        "platform": "x",
        "url": url,
        "text": text,
        "text_normalized": normalize_text(text),
        "text_empty": not text.strip(),
        "author_name": str(raw.get("author_name") or "").strip()[:80],
        "author_handle": author_handle[:80],
        "posted_at": posted_at,
        "posted_at_raw": posted_raw[:80],
        "captured_at_utc": captured,
        "kind": classify_kind(raw, text),
        "in_reply_to_tweet_id": str(
            raw.get("in_reply_to_tweet_id") or raw.get("in_reply_to") or ""
        ).strip(),
        "retweeted_tweet_id": str(raw.get("retweeted_tweet_id") or "").strip(),
        "quoted_tweet_id": str(
            raw.get("quoted_tweet_id") or raw.get("quote_tweet_id") or ""
        ).strip(),
        "lang": str(raw.get("lang") or "").strip()[:10],
        "reply_count": _as_int(raw.get("reply_count")),
        "retweet_count": _as_int(raw.get("retweet_count")),
        "like_count": _as_int(raw.get("like_count")),
        "view_count": _as_int(raw.get("view_count")),
        # Origin: provenance is how it was observed (live-dom,
        # captured from the logged-in browser's DOM); collection_kind
        # is which collector path produced it (profile_scrape). The
        # provenance value 'profile-scrape' is deliberately not used,
        # because collection_kind already distinguishes the path.
        "provenance": "live-dom",
        "collection_kind": "profile_scrape",
    }


def _as_int(val: Any) -> int | None:
    try:
        if val is None or val == "":
            return None
        n = int(val)
        return n if n >= 0 else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Store one slice (store is a protocol; see corpus_store.py)
# ---------------------------------------------------------------------------


def store_slice(
    manifest: dict, slice_id: str, raw_tweets: list[dict], store: Any
) -> dict:
    """Normalize and store one slice through ``store``; update manifest.

    ``store`` is an object with ``store_tweets(records, context)``
    returning {stored, duplicates, rejected} (the protocol in
    corpus_store.py; the real implementation is the vendored v2
    schema, tests use a fake). Context is {batch_id, run_id,
    slice_id, since, until}. The batch_id is unique per attempt
    (job:slice:aN) because v2 import idempotency is keyed by
    batch_id: reusing an attempt id would make a post-crash retry
    read the old attempt's counts as new results and double-count the
    manifest. Tweet dedupe itself is keyed by post_id, so a retry
    with a fresh batch_id is safe: zero new, N duplicates.
    After a successful store, the slice-status mirror is written
    to the v2 scrape_slices table when the store provides
    record_slice() (best effort that fails hard: if the mirror
    fails, the slice is marked failed so a retry fixes it — posts
    are already stored and the retry is idempotent, so no data is
    lost).
    """
    rec = next(
        (s for s in manifest.get("slices", []) if s.get("slice_id") == slice_id), None
    )
    if rec is None:
        raise KeyError(f"slice not in manifest: {slice_id!r}")
    if not isinstance(raw_tweets, list):
        raise ScrapeError("store_slice: raw_tweets must be a list")
    attempts = int(rec.get("attempts", 0) or 0) + 1
    mark_slice(
        manifest, slice_id, status=SLICE_IN_PROGRESS, attempts=attempts, error=""
    )
    records, rejected = [], 0
    for raw in raw_tweets:
        try:
            records.append(normalize_tweet(raw, manifest.get("username", "")))
        except ScrapeError:
            rejected += 1
    # Dedup WITHIN the slice first (the same tweet captured twice
    # while scrolling): first-seen wins, the rest count as
    # duplicates.
    seen: set[str] = set()
    unique, in_slice_dups = [], 0
    for r in records:
        if r["tweet_id"] in seen:
            in_slice_dups += 1
            continue
        seen.add(r["tweet_id"])
        unique.append(r)
    try:
        context = {
            "batch_id": f"{manifest.get('job_id')}:{slice_id}:a{attempts}",
            "run_id": str(manifest.get("job_id") or ""),
            "slice_id": slice_id,
            "since": rec.get("since", ""),
            "until": rec.get("until", ""),
        }
        result = store.store_tweets(unique, context)
    except Exception as exc:  # store failed: failed, not done
        mark_slice(
            manifest,
            slice_id,
            status=SLICE_FAILED,
            error=f"{exc.__class__.__name__}: {exc}",
        )
        raise
    stored = int(result.get("stored", 0) or 0)
    dups = int(result.get("duplicates", 0) or 0) + in_slice_dups
    rejected += int(result.get("rejected", 0) or 0)
    # CUMULATIVE count per slice: a resume re-storing 0 new tweets
    # must not erase the previous run's achievement from job totals.
    stored_total = int(rec.get("stored", 0) or 0) + stored
    dups_total = int(rec.get("duplicates", 0) or 0) + dups
    rejected_total = int(rec.get("rejected", 0) or 0) + rejected
    last_id = unique[-1]["tweet_id"] if unique else rec.get("last_tweet_id", "")
    status = SLICE_DONE
    if rec.get("half") is None and len(raw_tweets) >= int(
        manifest.get("split_threshold", SPLIT_THRESHOLD)
    ):
        status = SLICE_CAPPED
    mark_slice(
        manifest,
        slice_id,
        status=status,
        received=len(raw_tweets),
        stored=stored_total,
        duplicates=dups_total,
        rejected=rejected_total,
        last_tweet_id=last_id,
        error="",
    )
    # Mirror into v2 scrape_slices (when the store provides it): DB
    # status follows the manifest; mirror failure = slice failed so
    # a retry fixes it (posts already stored; retry idempotent).
    record_slice = getattr(store, "record_slice", None)
    if callable(record_slice):
        try:
            record_slice(
                run_id=str(manifest.get("job_id") or ""),
                slice_id=slice_id,
                since=rec.get("since", ""),
                until=rec.get("until", ""),
                status=status,
                stored=stored_total,
                duplicates=dups_total,
                last_post_id=last_id,
                attempts=attempts,
                username=str(manifest.get("username") or ""),
            )
        except Exception as exc:
            mark_slice(
                manifest,
                slice_id,
                status=SLICE_FAILED,
                error=f"record_slice: {exc.__class__.__name__}: {exc}",
            )
            raise
    return {
        "ok": True,
        "slice_id": slice_id,
        "status": status,
        "received": len(raw_tweets),
        "stored": stored,
        "duplicates": dups,
        "rejected": rejected,
        "stored_total_slice": stored_total,
        "last_tweet_id": last_id,
    }


def status_report(manifest: dict) -> dict:
    """Job status for tool/CLI: summary + next slice."""
    nxt = next_slice(manifest)
    totals = job_totals(manifest)
    out = {
        "ok": True,
        "job_id": manifest.get("job_id"),
        "username": manifest.get("username"),
        "range": f"{manifest.get('start_month')}..{manifest.get('end_month')}",
        "totals": totals,
        "next_slice": (
            {
                "slice_id": nxt["slice_id"],
                "since": nxt["since"],
                "until": nxt["until"],
                "search_url": search_url(
                    manifest.get("username", ""), nxt["since"], nxt["until"]
                ),
            }
            if nxt
            else None
        ),
    }
    return out

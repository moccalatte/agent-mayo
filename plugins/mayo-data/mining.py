"""Deterministic mining pipeline: collect > synthesize > store > recall.

Stdlib only, zero model calls. The pipeline reuses the existing stores
instead of building a second one: the vault claim store is the only
memory provider for personal facts, mined claims go to the corpus
SQLite, and dreaming/proposals stay in the memory plugin.

- raw:    vault/mining/raw/<YYYY-MM-DD>/<batch_id>.json
- synth:  vault/mining/synth/<YYYY-MM-DD>-<batch_id>.md + .drafts.json
- store:  corpus SQLite (``store_claims``, table ``mining_claims``).
          New mined claims go only to the corpus; the vault no longer
          stores ``mining:*`` claims and the vault destination is
          disabled. Council gate: with the gate on, a draft is stored
          only on council APPROVE; REJECT / REVISE / fork-pending /
          unreviewed drafts are refused and nothing is written for
          them. Recall and status read the same corpus, including
          migrated claims, with group/author attribution columns.
- recall: corpus SQLite (``search_claims`` over ``mining_claims``)
          plus a deterministic Asia/Jakarta date line built in code,
          so every mining answer carries a date the agent can quote
          instead of remembering one.

Content hashing is normalized before hashing (lowercase, whitespace
collapse, NFKC), so the same prose saved with different newlines
hashes identically and cannot slip past dedupe. Dates are
Asia/Jakarta (UTC+7) via zoneinfo, with a fixed-offset fallback when
tzdata is missing.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sys
import types
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

try:  # same dual import pattern as mayo-memory store.py
    from .platform_rules import check_action
except ImportError:
    from platform_rules import check_action

VERSION = "0.2.3"

MAX_ITEMS_PER_BATCH = 200
MAX_ITEM_CHARS = 4000
MAX_BATCH_BYTES = 512 * 1024
MAX_DRAFT_CHARS = 280
WIB = timezone(timedelta(hours=7))


def wib_now() -> datetime:
    """Current time in WIB. zoneinfo when available, else fixed +07:00."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Jakarta"))
    except Exception:
        return datetime.now(WIB)


def wib_date(dt: datetime | None = None) -> str:
    """'YYYY-MM-DD' (WIB) for dt, or now."""
    return (dt or wib_now()).strftime("%Y-%m-%d")


def normalize_text(text: str) -> str:
    """Canonical text for hashing/comparison: NFKC, lowercase, single spaces."""
    norm = unicodedata.normalize("NFKC", text or "")
    norm = norm.lower()
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm


def content_hash(text: str) -> str:
    """SHA-256 of normalised text — identical prose, different newlines
    or case, hashes identically (anti file-laundering)."""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def batch_id_for(items: list[dict]) -> str:
    """Deterministic batch id: <date>-<first-12-of-batch-hash>."""
    blob = "\n".join(
        content_hash((it.get("url") or "") + "\n" + (it.get("text") or ""))
        for it in items
    )
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
    return f"{wib_date()}-{digest}"


def _clean_item(raw: dict, idx: int) -> dict:
    url = str(raw.get("url") or "").strip()
    title = str(raw.get("title") or "").strip()[:200]
    text = str(raw.get("text") or "").strip()
    if len(text) > MAX_ITEM_CHARS:
        text = text[:MAX_ITEM_CHARS]
    host = ""
    if url:
        try:
            host = urlparse(url).netloc.lower()
        except Exception:
            host = ""
    # Safe-scrape provenance rides along when the caller supplies it
    # (browser_safe_collect stamps "live-dom"). Empty when unknown;
    # never invented here.
    provenance = str(raw.get("provenance") or "").strip()[:40]
    # Source attribution survives the whole pipeline: the posting
    # person, the Facebook group (group_name / group_slug), and
    # created_at. Without this, a group post captured from the live
    # DOM would lose its group context in collect() and never reach
    # the claim or synthesis. Empty when absent; never guessed here.
    # Linkage/score fields pass through from the raw item to the raw
    # batch for the v2 corpus import to interpret. No new logic and no
    # value validation or guessed defaults: only type normalization so
    # the batch stays tidy JSON (strings truncated, a non-int score
    # becomes None, non-list signals become []). Empty when the
    # capturer did not fill them.
    _score = raw.get("insight_score")
    insight_score = (
        _score if isinstance(_score, int) and not isinstance(_score, bool) else None
    )
    _signals = raw.get("insight_signals")
    insight_signals = (
        [str(s).strip()[:80] for s in _signals if isinstance(s, str) and s.strip()][:20]
        if isinstance(_signals, list)
        else []
    )
    posted = _posted_fields(raw)
    return {
        "n": idx + 1,
        "url": url,
        "host": host,
        "title": title,
        "text": text,
        "hash": content_hash(url + "\n" + text),
        "provenance": provenance,
        "author_name": str(raw.get("author_name") or raw.get("author") or "").strip()[
            :80
        ],
        "author_handle": str(raw.get("author_handle") or "").strip()[:80],
        "group_name": str(raw.get("group_name") or "").strip()[:120],
        "group_slug": str(raw.get("group_slug") or "").strip()[:120],
        "created_at": str(raw.get("created_at") or raw.get("time") or "").strip()[:80],
        "kind": str(raw.get("kind") or "").strip()[:20],
        "parent_post_url": str(raw.get("parent_post_url") or "").strip()[:500],
        "article_url": str(raw.get("article_url") or "").strip()[:500],
        "article_id": str(raw.get("article_id") or "").strip()[:80],
        "insight_score": insight_score,
        "insight_signals": insight_signals,
        "collection_method": str(raw.get("collection_method") or "").strip()[:40],
        # LinkedIn extractor fields (v1.5.0):
        # without this allowlist they were dropped before the raw
        # batch. Empty/False when absent; never guessed.
        "author_url": str(raw.get("author_url") or "").strip()[:500],
        "headline": str(raw.get("headline") or "").strip()[:200],
        "location": str(raw.get("location") or "").strip()[:120],
        "company": str(raw.get("company") or "").strip()[:120],
        "surface": str(raw.get("surface") or "").strip()[:40],
        "post_id": str(raw.get("post_id") or "").strip()[:80],
        "parent_post_id": str(raw.get("parent_post_id") or "").strip()[:80],
        "job_id": str(raw.get("job_id") or "").strip()[:80],
        "card_token": str(raw.get("card_token") or "").strip()[:120],
        "page_url": str(raw.get("page_url") or "").strip()[:500],
        "collected_at": str(raw.get("collected_at") or "").strip()[:40],
        "promoted": bool(raw.get("promoted")),
        "truncated_text": bool(raw.get("truncated_text")),
        "about": str(raw.get("about") or "").strip()[:2000],
        "experience": str(raw.get("experience") or "").strip()[:2000],
        "education": str(raw.get("education") or "").strip()[:2000],
        # Corpus v2 time shape, derived deterministically below.
        "posted_at_utc": posted["posted_at_utc"],
        "posted_at_precision": posted["posted_at_precision"],
        "posted_at_source": posted["posted_at_source"],
        "posted_at_raw": posted["posted_at_raw"],
    }


_REL_TIME_RE = re.compile(
    r"(\d+)\s*(m|h|d|w|mo|yr|menit|jam|hari|minggu|bulan|tahun|"
    r"minutes?|hours?|days?|weeks?|months?|years?)\b",
    re.IGNORECASE,
)
_REL_UNITS = {
    "m": ("minute", 60),
    "menit": ("minute", 60),
    "minute": ("minute", 60),
    "minutes": ("minute", 60),
    "h": ("hour", 3600),
    "jam": ("hour", 3600),
    "hour": ("hour", 3600),
    "hours": ("hour", 3600),
    "d": ("day", 86400),
    "hari": ("day", 86400),
    "day": ("day", 86400),
    "days": ("day", 86400),
    "w": ("week", 604800),
    "minggu": ("week", 604800),
    "week": ("week", 604800),
    "weeks": ("week", 604800),
    "mo": ("month", 2592000),
    "bulan": ("month", 2592000),
    "month": ("month", 2592000),
    "months": ("month", 2592000),
    "yr": ("year", 31536000),
    "tahun": ("year", 31536000),
    "year": ("year", 31536000),
    "years": ("year", 31536000),
}


def _posted_fields(raw: dict) -> dict:
    """Corpus v2 time shape from a raw collect item. Pure.

    Absolute ISO created_at -> second/platform_timestamp. Relative
    display time (LinkedIn SDUI shows only "4h"/"1d"/"2 days ago")
    minus collected_at -> posted_at_utc with the unit as precision
    and source "relative" (never fake second precision). Anything
    else -> unknown with empty utc; the raw string is preserved.
    """
    raw_time = str(raw.get("created_at") or raw.get("time") or "").strip()
    out = {
        "posted_at_utc": "",
        "posted_at_precision": "unknown",
        "posted_at_source": "unknown",
        "posted_at_raw": raw_time[:80],
    }
    if not raw_time:
        return out
    try:
        dt = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        out.update(
            posted_at_utc=dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            posted_at_precision="second",
            posted_at_source="platform_timestamp",
        )
        return out
    except ValueError:
        pass
    m = _REL_TIME_RE.search(raw_time)
    if not m:
        return out
    precision, seconds = _REL_UNITS[m.group(2).lower()]
    ref = None
    collected = str(raw.get("collected_at") or "").strip()
    if collected:
        try:
            ref = datetime.fromisoformat(collected.replace("Z", "+00:00"))
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=timezone.utc)
        except ValueError:
            ref = None
    if ref is None:
        ref = datetime.now(timezone.utc)
    posted = ref - timedelta(seconds=int(m.group(1)) * seconds)
    out.update(
        posted_at_utc=posted.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        posted_at_precision=precision,
        posted_at_source="relative",
    )
    return out


class MiningError(Exception):
    """Deterministic rejection: nothing was written."""


# ---------------------------------------------------------------------------
# Paths (vault layout; mining lives under vault/mayo/mining/)
# ---------------------------------------------------------------------------


def mining_dir(vault: Path) -> Path:
    return Path(vault) / "mining"


def raw_path(vault: Path, batch_id: str) -> Path:
    return mining_dir(vault) / "raw" / batch_id[:10] / f"{batch_id}.json"


def synth_path(vault: Path, batch_id: str) -> Path:
    return mining_dir(vault) / "synth" / f"{batch_id}.md"


def drafts_path(vault: Path, batch_id: str) -> Path:
    return mining_dir(vault) / "synth" / f"{batch_id}.drafts.json"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Step 1 — collect (raw)
# ---------------------------------------------------------------------------


def _dom_provenance_required(require_dom_provenance=None, platform: str = "") -> bool:
    """Pure: is the DOM-provenance gate on?

    An explicit argument wins, else the MINING_REQUIRE_DOM_PROVENANCE
    environment variable ("1" = on). The default is OFF, because
    existing pipelines ingest CSVs and older batches with no
    provenance stamp and turning the gate on by default would silently
    break them. Platform x is the exception: its default is ON,
    because an aggregator web_search batch for x (zero live-dom items)
    otherwise gets written, reviewed, and stored as a "mining:x" claim
    even though it never came from X. An explicit argument or a set
    environment variable still wins over the platform default. The MCP
    safe-scrape mode itself defaults ON; this gate is the mining
    side's opt-in half of the same mechanism."""
    if require_dom_provenance is not None:
        return bool(require_dom_provenance)
    env = os.environ.get("MINING_REQUIRE_DOM_PROVENANCE", "").strip()
    if env:
        return env in ("1", "true", "yes", "on")
    return (platform or "").strip().lower() == "x"


# X / Threads / Facebook / Shopee / LinkedIn (v1.5.0 extractor,
# owner mandate) are browser-first sources. The
# agent's default collect path for them is browser_safe_collect (live
# DOM, provenance "live-dom"); web_search is only a fallback when the
# browser cannot open, hits a login wall, or renders zero items, and
# the agent must say so. This is a default, not a gate: deterministic
# code cannot force the agent's tool choice, so collect() instead
# warns deterministically (see _browser_default_warning) whenever a
# browser-platform batch arrives with zero live-dom items. The warning
# is returned to the agent, which can re-collect via the browser in
# the same session. The require_dom_provenance gate stays OFF by
# default for threads/facebook/shopee so old CSV pipelines keep
# working, but it is ON by default for platform x, where an
# aggregator batch with zero live-dom items must not be stored as if
# seen on X. Safe-scrape mode on the MCP side stays ON by default.
BROWSER_PLATFORMS = ("x", "threads", "facebook", "shopee", "linkedin")


def _browser_default_warning(platform: str, prov_dom: int, total: int) -> str:
    """Warning when a browser-first platform batch has no live-dom item.

    Empty string = no warning (other platform, or at least one live-dom
    item). Non-empty = the batch was accepted (gate off) but did NOT come
    from the default browser path — the caller should re-collect via
    browser_safe_collect when the browser is available."""
    if (platform or "").strip().lower() not in BROWSER_PLATFORMS:
        return ""
    if prov_dom > 0:
        return ""
    return (
        "collection default: platform '%s' should be collected via "
        "browser_safe_collect (live DOM, provenance 'live-dom'); "
        "this batch has 0/%d live-dom items (likely web_search or "
        "another non-browser source). Re-collect via the browser when "
        "it is available; use web_search only as a fallback and say "
        "so." % ((platform or "").strip().lower(), total)
    )


def collect(
    vault: Path,
    platform: str,
    action: str,
    items: list[dict],
    topic: str = "",
    audience: str = "",
    require_dom_provenance=None,
) -> dict:
    """Validate the platform rule, dedupe, write the raw batch.

    Returns {"ok", "batch_id", "collected_on" (WIB date), "received",
    "stored", "duplicates", "path"}. A forbidden action returns
    {"ok": False, "error": ...} and writes NOTHING.

    Safe-scrape gate: with require_dom_provenance=True (or env
    MINING_REQUIRE_DOM_PROVENANCE=1) only items stamped
    provenance == "live-dom" (browser_safe_collect) are accepted; any
    other item fails the whole call with ok=False and nothing is
    written. The gate is also on by default for platform x (no arg,
    env unset): an x batch with zero live-dom items is the aggregator
    failure mode, where third-party items get stored as "mining:x".
    With the gate off (other platforms, or explicit False / env 0)
    provenance is still recorded per item and the result reports
    provenance_dom / provenance_other counts, so a caller can see what
    it got.

    For browser-first platforms the default collect path is
    browser_safe_collect. For threads/facebook/shopee a batch with
    zero live-dom items still succeeds (gate off, old pipelines keep
    working) but the result carries "collection_warning" telling the
    caller to re-collect via the browser, and the raw batch records
    "collection_default": "browser_safe_collect". For x the same batch
    fails; the warning only survives for x when the gate is explicitly
    off.
    """
    allowed, reason = check_action(platform, action, audience)
    if not allowed:
        return {
            "ok": False,
            "error": f"platform rule: {reason}",
            "platform": platform,
            "action": action,
        }
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": "collect: 'items' must be a non-empty list"}
    if len(items) > MAX_ITEMS_PER_BATCH:
        return {
            "ok": False,
            "error": (
                f"collect: max {MAX_ITEMS_PER_BATCH} items per batch, got {len(items)}"
            ),
        }
    gate_on = _dom_provenance_required(require_dom_provenance, platform)
    if gate_on:
        bad = [
            i
            for i, raw in enumerate(items)
            if not isinstance(raw, dict)
            or str(raw.get("provenance") or "").strip() != "live-dom"
        ]
        if bad:
            return {
                "ok": False,
                "error": (
                    f"collect: DOM-provenance gate on — "
                    f"{len(bad)}/{len(items)} items lack "
                    f"provenance 'live-dom' (first bad index "
                    f"{bad[0]}); collect only via "
                    f"browser_safe_collect, nothing written"
                ),
                "platform": platform,
                "action": action,
                "received": len(items),
                "rejected_no_provenance": len(bad),
                "dom_provenance_gate": True,
            }
    cleaned, seen, dups = [], set(), 0
    for _i, raw in enumerate(items):
        if not isinstance(raw, dict) or not str(raw.get("text") or "").strip():
            continue
        item = _clean_item(raw, len(cleaned))
        if item["hash"] in seen:
            dups += 1
            continue
        seen.add(item["hash"])
        cleaned.append(item)
    if not cleaned:
        return {"ok": False, "error": "collect: no usable items (empty text only)"}
    prov_dom = sum(1 for it in cleaned if it.get("provenance") == "live-dom")
    prov_other = len(cleaned) - prov_dom
    grouped = sum(1 for it in cleaned if it.get("group_name") or it.get("group_slug"))
    plat = platform.strip().lower()
    warn = _browser_default_warning(plat, prov_dom, len(cleaned))
    batch_id = batch_id_for(cleaned)
    date = wib_date()
    payload = {
        "batch_id": batch_id,
        "platform": platform.strip().lower(),
        "action": action.strip().lower(),
        "audience": audience or "",
        "topic": (topic or "").strip(),
        "collected_on": date,
        "collected_at_wib": wib_now().isoformat(timespec="seconds"),
        "collection_default": (
            "browser_safe_collect" if plat in BROWSER_PLATFORMS else ""
        ),
        "items": cleaned,
    }
    blob = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(blob.encode("utf-8")) > MAX_BATCH_BYTES:
        return {"ok": False, "error": f"collect: batch over {MAX_BATCH_BYTES} bytes"}
    path = raw_path(vault, batch_id)
    if path.exists():
        out = {
            "ok": True,
            "batch_id": batch_id,
            "collected_on": date,
            "received": len(items),
            "stored": len(cleaned),
            "duplicates": dups,
            "path": str(path),
            "provenance_dom": prov_dom,
            "provenance_other": prov_other,
            "grouped": grouped,
            "dom_provenance_gate": gate_on,
            "note": "batch already stored (same content hash)",
        }
        if warn:
            out["collection_warning"] = warn
        return out
    _atomic_write(path, blob)
    out = {
        "ok": True,
        "batch_id": batch_id,
        "collected_on": date,
        "received": len(items),
        "stored": len(cleaned),
        "duplicates": dups,
        "path": str(path),
        "provenance_dom": prov_dom,
        "provenance_other": prov_other,
        "grouped": grouped,
        "dom_provenance_gate": gate_on,
    }
    if warn:
        out["collection_warning"] = warn
    return out


def load_raw(vault: Path, batch_id: str) -> dict:
    path = raw_path(vault, batch_id)
    if not path.is_file():
        raise MiningError(f"synthesize: raw batch not found: {batch_id}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise MiningError(f"synthesize: raw batch corrupt: {batch_id}: {exc}") from exc
    if not isinstance(data, dict) or "items" not in data:
        raise MiningError(f"synthesize: raw batch malformed: {batch_id}")
    return data


# ---------------------------------------------------------------------------
# Step 2 — synthesize (deterministic: no model, no summarising away)
# ---------------------------------------------------------------------------


def _first_sentence(text: str) -> str:
    one = re.sub(r"\s+", " ", text).strip()
    m = re.search(r"[.!?]\s", one)
    head = one[: m.start() + 1] if m else one
    return head[:MAX_DRAFT_CHARS]


def synthesize(vault: Path, batch_id: str) -> dict:
    """Raw batch -> synthesis markdown + draft claims (JSON).

    One draft claim per unique raw item (subject = item title or
    host + #n, relation = 'has mined insight', object = first
    sentence). Nothing is summarised away: the synthesis file keeps
    every item's URL + full text pointer + hash, so completeness is
    checkable against the raw batch (V5 semantic-coverage gap: the
    synthesis is graded by item coverage, not by 'looks complete').
    """
    data = load_raw(vault, batch_id)
    items = data["items"]
    date = wib_date()
    drafts = []
    lines = [
        f"# Mining synthesis — {batch_id}",
        "",
        f"Collection date: {data.get('collected_on', '?')} (WIB)",
        f"Synthesis date: {date} (WIB)",
        (
            f"Platform: {data.get('platform', '?')} — topic: "
            f"{data.get('topic', '-') or '-'}"
        ),
        (
            f"Items: {len(items)} (raw stored in mining/raw/{batch_id[:10]}/"
            f"{batch_id}.json)"
        ),
        "",
        "## Findings",
        "",
    ]
    for it in items:
        subject = it["title"] or f"{it['host'] or 'item'} #{it['n']}"
        # Facebook group attribution: the claim subject is the
        # person's name (author), not the group name. The group is
        # recorded in the attribution line and evidence, so recall can
        # answer both "who posted" and "in which group" without
        # mixing the two.
        author = (it.get("author_name") or "").strip()
        group = (it.get("group_name") or "").strip()
        if author:
            subject = author
        obj = _first_sentence(it["text"])
        evidence = f"{batch_id}#{it['n']} {it['url']}".strip()
        if group:
            evidence += (
                f" [grup: {group}"
                + (f" / {it.get('group_slug')}" if it.get("group_slug") else "")
                + "]"
            )
        if author:
            evidence += f" [oleh: {author}]"
        # The source label records the actual host of the evidence
        # URL: a bare `mining:x:<batch>` would claim X even when the
        # item came from an aggregator. Format:
        # mining:<platform>:<batch>@<host>, with no suffix when the
        # item has no URL. The draft also carries `host` for the
        # mining_claims host column.
        host = (it.get("host") or "").strip()
        source = f"mining:{data.get('platform', '?')}:{batch_id}"
        if host:
            source += f"@{host}"
        drafts.append(
            {
                "subject": subject,
                "relation": "has mined insight",
                "object": obj,
                "scope": "semantic",
                "source": source,
                "host": host,
                "evidence": evidence,
                "url": it["url"],
                "hash": it["hash"],
                "author_name": author,
                "group_name": group,
                "group_slug": (it.get("group_slug") or ""),
                "created_at": (it.get("created_at") or ""),
            }
        )
        lines.append(f"- **{subject}** — {obj}")
        if group:
            lines.append(
                f"  Group: {group}"
                + (f" (slug: {it.get('group_slug')})" if it.get("group_slug") else "")
                + (f" — by {author}" if author else "")
            )
        elif author:
            lines.append(f"  By: {author}")
        if it["url"]:
            lines.append(f"  Source: {it['url']} (hash {it['hash'][:12]})")
    lines += [
        "",
        "## Coverage",
        "",
        f"{len(items)}/{len(items)} raw items covered in this synthesis "
        f"(1 draft claim per item; none dropped).",
        f"Date: {date} (WIB).",
        "",
    ]
    _atomic_write(synth_path(vault, batch_id), "\n".join(lines))
    _atomic_write(
        drafts_path(vault, batch_id),
        json.dumps(
            {"batch_id": batch_id, "synthesized_on": date, "drafts": drafts},
            ensure_ascii=False,
            indent=2,
        ),
    )
    return {
        "ok": True,
        "batch_id": batch_id,
        "synthesized_on": date,
        "items": len(items),
        "drafts": len(drafts),
        "synth_path": str(synth_path(vault, batch_id)),
        "drafts_path": str(drafts_path(vault, batch_id)),
        "coverage": f"{len(drafts)}/{len(items)}",
    }


# ---------------------------------------------------------------------------
# Step 3: store (to the corpus SQLite; vault path disabled)
# ---------------------------------------------------------------------------


def _load_corpus():
    """Load the corpus module, which now lives in this same plugin.

    Load order: (1) the host package name, (2) a top-level ``corpus``
    import (tests and the CLI load mining as a top-level module),
    (3) a relative package import, (4) this directory or a sibling
    plugin directory as a synthetic package, including the legacy
    corpus plugin name as a last fallback. None when everything
    fails; the store step then fails loud, never a second corpus."""
    for name in ("hermes_plugins.mayo_data.corpus",):
        try:
            return importlib.import_module(name)
        except Exception:
            pass
    try:
        return importlib.import_module("corpus")
    except Exception:
        pass
    try:
        from . import corpus as _corpus_mod  # type: ignore

        return _corpus_mod
    except Exception:
        pass
    for mdir, pkg_name in (
        (Path(__file__).resolve().parent, "mayo_data_bridge"),
        (Path(__file__).resolve().parent.parent / "mayo-data", "mayo_data_bridge"),
        (Path(__file__).resolve().parent.parent / "mayo-corpus", "mayo_corpus_bridge"),
    ):
        try:
            if pkg_name not in sys.modules:
                pkg = types.ModuleType(pkg_name)
                pkg.__path__ = [str(mdir)]
                pkg.__package__ = pkg_name
                sys.modules[pkg_name] = pkg
            return importlib.import_module(f"{pkg_name}.corpus")
        except Exception:
            continue
    try:
        return importlib.import_module("hermes_plugins.mayo_corpus.corpus")
    except Exception:
        return None


def resolve_corpus_db() -> Path:
    """Live corpus DB path.

    The MAYO_CORPUS_DB environment variable wins, else plugin_storage
    resolves the host path. Fail-loud: no silent fallback, no shadow
    DB. The data-dir name is frozen: plugin_data_dir("mayo-corpus")
    deliberately stays "mayo-corpus" because that is where the live
    corpus.db is, not the plugin name. Pointing it at "mayo-data"
    would open a different, empty DB; never change it without a DB
    migration plus count/hash verification."""
    env = os.environ.get("MAYO_CORPUS_DB", "").strip()
    if env:
        return Path(env).expanduser()
    try:
        from plugins.plugin_storage import plugin_data_dir

        return Path(plugin_data_dir("mayo-corpus")) / "corpus.db"
    except Exception as exc:
        raise MiningError(
            "mining_store: corpus DB cannot be determined without "
            f"the Hermes runtime ({exc.__class__.__name__}). Give an "
            "explicit corpus_db_path (CLI: --corpus-db) — there is "
            "no silent fallback."
        ) from exc


# ---------------------------------------------------------------------------
# Council gate: the store enforces the verdict
# ---------------------------------------------------------------------------


def _load_council():
    """mayo-council core module, same bridge pattern as
    _load_corpus: official Hermes package name first, sibling dir
    as a synthetic package second. None when mayo-council is
    absent (store step then fails LOUD when the gate is on — never a
    second verdict source, never fail-open)."""
    try:
        return importlib.import_module("hermes_plugins.mayo_council.council")
    except Exception:
        pass
    try:
        mdir = Path(__file__).resolve().parent.parent / "mayo-council"
        pkg_name = "mayo_council_bridge"
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(mdir)]
            pkg.__package__ = pkg_name
            sys.modules[pkg_name] = pkg
        return importlib.import_module(f"{pkg_name}.council")
    except Exception:
        return None


def resolve_council_data_dir(explicit: Path | None = None) -> Path | None:
    """Where the council ledger lives. Explicit param wins, then env
    MAYO_COUNCIL_DATA (same env the council plugin honours), then the
    sibling plugin dir (production layout: plugins/mayo-council/data).
    None when nothing resolves — the caller decides (gate on: loud
    refusal; gate off: irrelevant)."""
    if explicit is not None:
        return Path(explicit)
    env = os.environ.get("MAYO_COUNCIL_DATA", "").strip()
    if env:
        return Path(env).expanduser()
    sibling = Path(__file__).resolve().parent.parent / "mayo-council" / "data"
    if sibling.is_dir():
        return sibling
    return None


def _parse_verdicts(verdicts) -> dict[int, str]:
    """Normalize the mining_store `verdicts` param into
    {draft_number: verdict_id}. Accepts a dict, a list of
    {draft, verdict_id} / [draft, verdict_id], or a JSON string of
    either. Keys may be strings ("1") — draft numbers are ints."""
    if verdicts is None:
        return {}
    if isinstance(verdicts, str):
        try:
            verdicts = json.loads(verdicts)
        except ValueError as exc:
            raise MiningError(f"store: verdicts is not valid JSON: {exc}") from exc
    out: dict[int, str] = {}
    if isinstance(verdicts, dict):
        items = verdicts.items()
    elif isinstance(verdicts, list):
        items = []
        for entry in verdicts:
            if isinstance(entry, dict):
                items.append((entry.get("draft"), entry.get("verdict_id")))
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                items.append((entry[0], entry[1]))
            else:
                raise MiningError(f"store: unknown verdicts entry: {entry!r}")
    else:
        raise MiningError("store: verdicts must be a dict / list / JSON string")
    for draft, vid in items:
        try:
            n = int(draft)
        except (TypeError, ValueError):
            raise MiningError(
                f"store: verdicts draft number is not a number: {draft!r}"
            ) from None
        if not isinstance(vid, str) or not vid.strip():
            raise MiningError(f"store: empty verdict_id for draft {n}")
        out[n] = vid.strip()
    return out


def _resolve_draft_verdict(
    council_mod,
    council_data: Path,
    verdicts_map: dict[int, str],
    draft: dict,
    raw_item: dict | None,
) -> dict | None:
    """The governing verdict payload for one draft, or None when the
    draft was never reviewed. Resolution order (first hit wins):
    (1) explicit verdicts map (draft number -> verdict_id, from the
    agent's council_review calls); (2) claim hash of the raw item's
    full text (the agent usually reviews the post text verbatim);
    (3) claim hash of the draft object (first sentence)."""
    vid = verdicts_map.get(int(draft.get("_n", 0)))
    if vid:
        entry = council_mod.find_verdict(council_data, vid)
        if entry is not None:
            return entry["verdict_payload"]
    for candidate in (raw_item.get("text") if raw_item else None, draft.get("object")):
        if not candidate:
            continue
        payload = council_mod.latest_verdict(
            council_data, council_mod.claim_hash(candidate)
        )
        if payload is not None:
            return payload
    return None


def store(
    vault: Path,
    batch_id: str,
    db_path: Path | None = None,
    *,
    verdicts=None,
    council_gate: bool = True,
    council_data_dir: Path | None = None,
    destination: str = "corpus",
    corpus_db_path: Path | None = None,
) -> dict:
    """Write every draft claim to the corpus SQLite (mining_claims).

    The corpus is the source of truth for mining content; the vault no
    longer stores new ``mining:*`` claims. ``destination`` defaults to
    "corpus"; "vault" is refused fail-loud with a clear message, so
    there is no silent path back to the vault. ``db_path`` (the memory
    DB) stays in the signature for caller compatibility but is no
    longer used for writing; the corpus DB comes from
    ``corpus_db_path`` or ``resolve_corpus_db()`` (MAYO_CORPUS_DB env
    or plugin_storage, fail-loud with no fallback).

    Council gate: when ``council_gate`` is on (default), each draft is
    stored only when the council's governing verdict for it is
    APPROVE. REJECT / REVISE / fork-pending / unreviewed drafts are
    refused, listed in ``refused`` with the reason, and nothing is
    written for them. A batch whose claims were never reviewed is not
    ready to store. ``verdicts`` maps draft numbers to verdict ids
    from the agent's council_review calls ({1: "c-...", 2: "c-..."}, a
    list, or a JSON string); without it the store falls back to a
    claim-hash lookup in the council ledger (raw item text, then draft
    object). REVISE is refused as well: apply the noted fix, re-review
    the fixed text, then store the new APPROVE. When ``council_gate``
    is off (council disabled), the store behaves as before, with no
    verdict check.

    Claim ids are stable, "mining:<batch_id>#<n>" with a 1-based
    draft number, so re-storing the same batch yields duplicates
    (first seen wins), not new rows. Each claim records
    ``council_verdicts`` as "<verdict_id>:APPROVE" ("" when the gate
    is off, never fabricated) and ``memory_status`` "corpus-only".

    Returns counts per decision (stored/duplicate), the claim ids of
    stored drafts, and the refused list. ``ok`` is False when nothing
    was stored. Mining only adds facts; it never rewrites live claims.
    """
    if destination not in ("corpus", "vault"):
        raise MiningError(
            f"store: unknown destination: {destination!r} (choose 'corpus' / 'vault')"
        )
    if destination == "vault":
        raise MiningError(
            "store: mining_store to the vault is DISABLED — new "
            "mining claims are written only to the corpus SQLite "
            "(mining_claims table); the memory vault no longer "
            "stores 'mining:*' claims. Call mining_store without "
            "destination (default corpus)."
        )
    dpath = drafts_path(vault, batch_id)
    if not dpath.is_file():
        raise MiningError(
            f"store: no drafts for {batch_id} — run mining_synthesize first"
        )
    drafts = json.loads(dpath.read_text(encoding="utf-8"))["drafts"]

    # -- council gate: resolve verdicts BEFORE writing anything --------
    verdicts_map = _parse_verdicts(verdicts)
    gate: dict[int, dict | None] = {}
    if council_gate:
        council_mod = _load_council()
        if council_mod is None:
            raise MiningError(
                "store: council gate ON but mayo-council is "
                "unavailable — mining does NOT store without the "
                "council; enable mayo-council or turn the gate off "
                "(council_gate=false) and retry"
            )
        cdata = resolve_council_data_dir(council_data_dir)
        if cdata is None or not (cdata / council_mod.LEDGER_NAME).is_file():
            raise MiningError(
                "store: council gate ON but the council ledger was "
                "not found — no verdict to check; review first with "
                "council_review, then retry mining_store"
            )
        verify = council_mod.verify_ledger(cdata)
        if not verify.get("ok"):
            raise MiningError(
                "store: council gate ON but the council ledger is "
                f"INVALID ({verify.get('reason')}) — mining does NOT "
                "store until the ledger is repaired"
            )
        raw_items = {}
        try:
            raw_items = {it.get("n"): it for it in load_raw(vault, batch_id)["items"]}
        except MiningError:
            raw_items = {}
        # Drafts have no "n" of their own (synthesize keeps 1:1 order
        # with the raw items) — the draft number is its 1-based index,
        # the same number the agent sees as item #n in the synthesis.
        for i, d in enumerate(drafts, start=1):
            d = dict(d)
            d["_n"] = i
            gate[i] = _resolve_draft_verdict(
                council_mod, cdata, verdicts_map, d, raw_items.get(i)
            )

    # -- corpus: platform from the raw batch (honest rows need a
    # platform); raw MISSING after synthesize = fail-loud, not an
    # empty platform.
    try:
        raw_data = load_raw(vault, batch_id)
    except MiningError:
        raw_data = {}
    platform = str(raw_data.get("platform") or "").strip()
    if not platform:
        raise MiningError(
            f"store: raw batch {batch_id} not found — claim platform "
            "cannot be determined; do not delete mining/raw/ before "
            "mining_store"
        )
    corpus_mod = _load_corpus()
    if corpus_mod is None:
        raise MiningError(
            "store: mayo-data unavailable (plugin disabled / not "
            "installed) — mining does NOT store to a second store; "
            "enable mayo-data and retry mining_store"
        )
    cdb = Path(corpus_db_path) if corpus_db_path is not None else resolve_corpus_db()

    claims, results, decisions, refused = [], [], {}, []
    for i, d in enumerate(drafts, start=1):
        n = i
        if council_gate:
            payload = gate.get(n)
            if payload is None:
                refused.append(
                    {
                        "draft": n,
                        "subject": d["subject"],
                        "reason": (
                            "no council verdict — review first with "
                            "council_review, then retry mining_store"
                        ),
                        "verdict": None,
                        "verdict_id": None,
                    }
                )
                continue
            verdict = payload.get("verdict")
            vid = payload.get("verdict_id")
            if payload.get("fork_status") == "pending":
                refused.append(
                    {
                        "draft": n,
                        "subject": d["subject"],
                        "reason": (
                            "council verdict still PROVISIONAL "
                            "(independent fork running) — read "
                            f"council_verdict ({vid}) on a later turn, "
                            "then retry"
                        ),
                        "verdict": verdict,
                        "verdict_id": vid,
                    }
                )
                continue
            if verdict == "REJECT":
                refused.append(
                    {
                        "draft": n,
                        "subject": d["subject"],
                        "reason": (
                            "council REJECT: "
                            + "; ".join(payload.get("reasons", [])[:2])
                        ),
                        "verdict": verdict,
                        "verdict_id": vid,
                    }
                )
                continue
            if verdict == "REVISE":
                refused.append(
                    {
                        "draft": n,
                        "subject": d["subject"],
                        "reason": (
                            "council REVISE — apply the named fix, "
                            "re-review the fixed text, store when "
                            "APPROVE"
                        ),
                        "verdict": verdict,
                        "verdict_id": vid,
                    }
                )
                continue
            if verdict != "APPROVE":
                refused.append(
                    {
                        "draft": n,
                        "subject": d["subject"],
                        "reason": f"unknown council verdict: {verdict!r}",
                        "verdict": verdict,
                        "verdict_id": vid,
                    }
                )
                continue
        # Passed the gate (or gate off): a corpus claim. Host comes
        # from the draft, falling back to parsing the URL for older
        # drafts without one.
        host = (d.get("host") or "").strip()
        if not host and d.get("url"):
            try:
                host = urlparse(d["url"]).netloc.lower()
            except Exception:
                host = ""
        vid = (gate.get(n) or {}).get("verdict_id") if council_gate else None
        verdict = (gate.get(n) or {}).get("verdict") if council_gate else None
        claims.append(
            {
                "claim_id": f"mining:{batch_id}#{n}",
                "batch_id": batch_id,
                "platform": platform,
                "host": host,
                "subject": d["subject"],
                "body": d["object"],
                "evidence_url": d.get("url", ""),
                "confidence": 0.7,
                "council_verdicts": f"{vid}:{verdict}" if vid else "",
                "memory_status": "corpus-only",
                # Attribution from the synthesize draft, written
                # straight into the mining_claims columns.
                "group_name": d.get("group_name", ""),
                "author_name": d.get("author_name", ""),
            }
        )
        results.append(
            {
                "subject": d["subject"],
                "decision": "stored",
                "id": f"mining:{batch_id}#{n}",
                "url": d.get("url", ""),
                "host": host,
                "author_name": d.get("author_name", ""),
                "group_name": d.get("group_name", ""),
                "group_slug": d.get("group_slug", ""),
                "verdict_id": vid,
            }
        )
    if claims:
        conn = corpus_mod.connect(cdb)
        try:
            written = corpus_mod.store_claims(conn, claims)
        finally:
            conn.close()
        by_id = {o["claim_id"]: o["decision"] for o in written["outcomes"]}
        for r in results:
            r["decision"] = by_id.get(r["id"], "?")
        for decision in by_id.values():
            decisions[decision] = decisions.get(decision, 0) + 1
    out = {
        "ok": bool(results),
        "batch_id": batch_id,
        "stored_on": wib_date(),
        "drafts": len(drafts),
        "stored": len(results),
        "refused": len(refused),
        "decisions": decisions,
        "claims": results,
        "refused_claims": refused,
        "council_gate": council_gate,
        "destination": "corpus",
        "corpus_db": str(cdb),
    }
    if not results:
        out["error"] = "store: no claims stored — " + (
            "; ".join(f"draft {r['draft']}: {r['reason']}" for r in refused)
            if refused
            else "no drafts"
        )
    return out


# ---------------------------------------------------------------------------
# Step 4 — recall (with the date, deterministically)
# ---------------------------------------------------------------------------


def recall(
    vault: Path,
    query: str,
    db_path: Path | None = None,
    limit: int = 10,
    corpus_db_path: Path | None = None,
) -> dict:
    """Recall mined claims from the corpus SQLite, not the vault.

    ``corpus.search_claims`` over ``mining_claims``, so migrated
    claims are recallable too, with group/author attribution from the
    columns (backfilled from evidence markers for migrated rows).
    ``db_path`` (the memory DB) stays in the signature for caller
    compatibility but is no longer used. The corpus comes from
    ``corpus_db_path`` or ``resolve_corpus_db()`` (MAYO_CORPUS_DB env
    or plugin_storage, fail-loud with no fallback).

    The date line is built here in code (moved date per claim plus
    today's date), never left to the model to remember.
    """
    if not isinstance(query, str) or not query.strip():
        raise MiningError("recall: 'query' must be a non-empty string")
    corpus_mod = _load_corpus()
    if corpus_mod is None:
        raise MiningError(
            "recall: mayo-data unavailable (plugin disabled / not "
            "installed) — mining recall does NOT read a second "
            "store; enable mayo-data and retry"
        )
    cdb = Path(corpus_db_path) if corpus_db_path is not None else resolve_corpus_db()
    conn = corpus_mod.connect(cdb)
    try:
        rows = corpus_mod.search_claims(conn, query, limit=limit)
    finally:
        conn.close()
    today = wib_date()
    out = []
    for r in rows:
        moved = str(r.get("moved_at_wib") or "")
        date = moved[:10] if len(moved) >= 10 and moved[4:5] == "-" else "?"
        source = f"mining:{r.get('platform', '')}:{r.get('batch_id', '')}"
        if r.get("host"):
            source += f"@{r['host']}"
        out.append(
            {
                "id": r.get("claim_id"),
                "subject": r.get("subject"),
                "relation": "has mined insight",
                "object": (r.get("body") or "").strip(),
                "source": source,
                "stored_on": date,
                "platform": r.get("platform", ""),
                "batch_id": r.get("batch_id", ""),
                "host": r.get("host", ""),
                "evidence_url": r.get("evidence_url", ""),
                "group_name": r.get("group_name") or "",
                "author_name": r.get("author_name") or "",
            }
        )
    header = (
        f"Mining results as of {today} (WIB) — {len(out)} claims for '{query}':"
        if out
        else f"No mining results for '{query}' as of {today} (WIB)."
    )
    return {
        "ok": True,
        "query": query,
        "as_of": today,
        "count": len(out),
        "header": header,
        "results": out,
    }


def status(vault: Path, corpus_db_path: Path | None = None) -> dict:
    """Counts across the pipeline stages (raw / synth / stored).

    ``stored_mining_claims`` is the corpus table count
    (``claims_stats``: total, per platform, per memory_status, and
    attribution coverage), not a scan of vault claim files, because
    the vault no longer stores mined claims. The corpus comes from
    ``corpus_db_path``, the environment, or plugin_storage; when it
    cannot be resolved or read, status still answers (it is a report,
    not a write) with ``stored_mining_claims: null`` plus
    ``corpus_error`` instead of raising.
    """
    mdir = mining_dir(vault)
    raw_files = list((mdir / "raw").rglob("*.json")) if (mdir / "raw").exists() else []
    synth_files = (
        list((mdir / "synth").glob("*.md")) if (mdir / "synth").exists() else []
    )
    corpus_info = None
    corpus_error = None
    cdb = None
    try:
        cdb = (
            Path(corpus_db_path) if corpus_db_path is not None else resolve_corpus_db()
        )
    except MiningError as exc:
        corpus_error = str(exc)
    if cdb is not None:
        corpus_mod = _load_corpus()
        if corpus_mod is None:
            corpus_error = "status: mayo-data unavailable"
        else:
            try:
                conn = corpus_mod.connect(cdb)
                try:
                    corpus_info = corpus_mod.claims_stats(conn)
                finally:
                    conn.close()
            except Exception as exc:  # status must not fail
                corpus_error = f"status: corpus cannot be read: {exc}"
    out: dict = {
        "ok": True,
        "as_of": wib_date(),
        "raw_batches": len(raw_files),
        "syntheses": len(synth_files),
        "stored_mining_claims": (
            corpus_info["total_claims"] if corpus_info is not None else None
        ),
        "corpus": corpus_info,
        "corpus_db": str(cdb) if cdb is not None else None,
        "vault": str(vault),
    }
    if corpus_error:
        out["corpus_error"] = corpus_error
    return out

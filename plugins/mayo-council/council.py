"""mayo-council core: deterministic consensus verifier.

Stdlib only, zero model calls, no host imports: every function here
is unit-testable without a gateway.

What this is
------------
The validator layer of the on-demand council:

- one insight/claim in, one verdict out: APPROVE / REVISE / REJECT;
- three roles vote (pragmatist / skeptic / contrarian);
- an external verifier checks the claim against evidence that is not
  the agent's own word: quote overlap, URL vs platform, date,
  attribution;
- every verdict is written to a hash-chained JSONL ledger
  (tamper-evident) and review is idempotent by claim hash.

Honest limits
-------------
- The three roles are computed by deterministic rules from the
  verifier checks, not by three independent model calls, for the
  synchronous verdict. The model council runs as a fork: one
  ``ctx.fork_session`` per turn, because one side-question lease buys
  exactly one fork, so the single fork deliberates as all three roles
  and returns JSON votes, tallied by the same ``decide()``. The fork
  runs after the turn ends, in the ``post_llm_call`` hook, and its
  verdict amends the ledger entry (same verdict_id, kind="fork").
  Until it lands the verdict is provisional and ``mining_store``
  refuses the claim.
- The cross-check against stored memory claims (duplicate detection)
  runs in the review handler through ``ctx.dispatch_tool`` to
  ``memory_recall`` and is fail-soft: skipped when dispatch is
  unavailable and noted in the payload. Contradiction detection is
  not deterministic; the fork sees the memory note and judges it.
- The verdict is advisory to the agent but enforced at the store:
  ``mining_store`` refuses REJECT / REVISE / fork-pending /
  unreviewed claims when the council gate is on.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

VERSION = "0.2.6"
LEDGER_NAME = "council_ledger.jsonl"

# Fork verdicts: a fork amendment is a new ledger entry with the same
# verdict_id (kind="fork"). The verdict is one verdict that matures
# (deterministic provisional to fork final), not two verdicts. Lookups
# return the latest entry per id/hash, so council_verdict for a
# review id always shows the current state.
KIND_DETERMINISTIC = "deterministic"
KIND_FORK = "fork"

WIB = timezone(timedelta(hours=7))

# Hosts accepted per platform (evidence URL must live on the platform it
# claims to come from). Keep the list tight: a facebook URL for an "x"
# claim is a mismatch, not a pass.
PLATFORM_HOSTS = {
    "facebook": ("facebook.com", "www.facebook.com", "m.facebook.com", "fb.com"),
    "x": ("x.com", "twitter.com", "mobile.twitter.com"),
    "threads": ("threads.com", "www.threads.com", "threads.net", "www.threads.net"),
    "reddit": ("reddit.com", "www.reddit.com", "old.reddit.com"),
    "linkedin": ("linkedin.com", "www.linkedin.com"),
    "instagram": ("instagram.com", "www.instagram.com"),
}

# Small stopword sets (ID + EN) so overlap measures content words, not glue.
STOPWORDS = frozenset(
    set(
        [
            "yang",
            "dan",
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
            "saya",
            "aku",
            "kamu",
            "dia",
            "mereka",
            "kita",
            "kami",
            "atau",
            "tapi",
            "kalau",
            "jika",
            "sebagai",
            "dalam",
            "oleh",
            "nya",
            "mu",
            "ku",
        ]
    )
    | set(
        [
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
            "is",
            "are",
            "was",
            "were",
            "it",
            "its",
            "this",
            "that",
            "with",
            "by",
            "as",
            "at",
            "from",
            "not",
            "but",
            "be",
            "have",
            "has",
            "had",
            "i",
            "you",
            "he",
            "she",
            "we",
            "they",
        ]
    )
)

# Red-flag markers for the contrarian role: hearsay / gossip / bare hype.
HEARSAY_RE = re.compile(r"\b(katanya|konon|kabarnya|diduga|isunya)\b", re.IGNORECASE)
GOSSIP_RE = re.compile(r"\b(gosip|drama|viral|heboh|skandal|sensasi)\b", re.IGNORECASE)

# Verifier thresholds.
QUOTE_OVERLAP_MIN = 0.30  # claim content-words covered by the quote
DATE_MAX_AGE_DAYS = 365  # evidence date must be within the last year
USEFUL_MIN_CHARS = 20  # pragmatist: below this a claim is "too thin"
BARE_QUESTION_MAX_CHARS = 140


class CouncilError(Exception):
    """Fail-loud error: never silently pass a verdict."""


# ---------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------


def wib_today() -> date:
    return datetime.now(WIB).date()


def wib_now_iso() -> str:
    return datetime.now(WIB).isoformat(timespec="seconds")


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def content_words(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", normalize_text(text))
    return {w for w in words if len(w) >= 3 and w not in STOPWORDS}


def claim_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def _overlap(claim_text: str, quote: str) -> float:
    claim_words = content_words(claim_text)
    if not claim_words:
        return 0.0
    quote_words = content_words(quote)
    if not quote_words:
        return 0.0
    return len(claim_words & quote_words) / len(claim_words)


def _parse_date(raw: str):
    """Parse YYYY-MM-DD (tolerates a datetime prefix); None when unparseable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# External verifier — deterministic evidence gate (code, not agent opinion)
# ---------------------------------------------------------------------------


def check_evidence(
    *,
    claim_text: str,
    quote: str,
    url: str,
    platform: str,
    author: str,
    date_str: str,
    today: date | None = None,
) -> dict:
    """V1..V4. Each check: {pass: bool, detail: str}. Never raises."""
    today = today or wib_today()
    checks: dict[str, dict] = {}

    overlap = _overlap(claim_text, quote) if quote.strip() else 0.0
    if not quote.strip():
        checks["v1_quote"] = {
            "pass": False,
            "detail": "no evidence quote (empty quote)",
        }
    elif overlap >= QUOTE_OVERLAP_MIN:
        checks["v1_quote"] = {
            "pass": True,
            "detail": f"quote supports the claim (overlap {overlap:.2f})",
        }
    else:
        checks["v1_quote"] = {
            "pass": False,
            "detail": (
                f"quote does not support the claim (overlap {overlap:.2f} "
                f"< {QUOTE_OVERLAP_MIN})"
            ),
        }

    parsed = urlparse((url or "").strip())
    hosts = PLATFORM_HOSTS.get((platform or "").strip().lower())
    if not (url or "").strip():
        checks["v2_url"] = {"pass": False, "detail": "no evidence URL"}
    elif parsed.scheme != "https" or not parsed.netloc:
        checks["v2_url"] = {"pass": False, "detail": f"invalid URL: {url!r}"}
    elif hosts is None:
        checks["v2_url"] = {
            "pass": False,
            "detail": f"unknown platform: {platform!r}",
        }
    elif parsed.netloc.lower() not in hosts:
        checks["v2_url"] = {
            "pass": False,
            "detail": f"host {parsed.netloc} is not {platform} ({', '.join(hosts)})",
        }
    else:
        checks["v2_url"] = {"pass": True, "detail": f"URL matches platform {platform}"}

    d = _parse_date(date_str)
    if d is None:
        checks["v3_date"] = {
            "pass": False,
            "detail": "no evidence date (format YYYY-MM-DD)",
        }
    elif d > today:
        checks["v3_date"] = {
            "pass": False,
            "detail": f"date in the future: {d.isoformat()}",
        }
    elif (today - d).days > DATE_MAX_AGE_DAYS:
        checks["v3_date"] = {
            "pass": False,
            "detail": (f"date too old: {d.isoformat()} ({(today - d).days} days)"),
        }
    else:
        checks["v3_date"] = {"pass": True, "detail": f"evidence date {d.isoformat()}"}

    if not (platform or "").strip():
        checks["v4_source"] = {"pass": False, "detail": "no source platform"}
    elif hosts is None:
        checks["v4_source"] = {
            "pass": False,
            "detail": f"unknown platform: {platform!r}",
        }
    elif not (author or "").strip():
        checks["v4_source"] = {
            "pass": False,
            "detail": "no author name (unattributed)",
        }
    else:
        checks["v4_source"] = {
            "pass": True,
            "detail": f"attributed source: {author.strip()} @ {platform.strip()}",
        }
    return checks


# ---------------------------------------------------------------------------
# The three roles (deterministic; see the module docstring)
# ---------------------------------------------------------------------------


def _is_bare_question(text: str) -> bool:
    t = (text or "").strip()
    # Ignore a trailing parenthetical annotation: an annotated claim
    # is still a question. Without this, one parenthetical suffix
    # would flip a REVISE verdict to APPROVE.
    t = re.sub(r"\s*\([^)]*\)\s*$", "", t)
    return t.endswith("?") and len(t) <= BARE_QUESTION_MAX_CHARS


def role_votes(
    *, claim_text: str, checks: dict, verifier_on: bool, duplicate_of: str | None
) -> dict:
    """Each role: {vote: approve|revise|reject, reasons: [...]}."""
    roles: dict[str, dict] = {}

    # Pragmatist — is this worth keeping? Usefulness, not truth.
    text = (claim_text or "").strip()
    if len(text) < USEFUL_MIN_CHARS:
        roles["pragmatist"] = {
            "vote": "revise",
            "reasons": [
                (
                    f"claim too thin ({len(text)} chars < {USEFUL_MIN_CHARS}"
                    ") — not worth storing as-is"
                )
            ],
        }
    elif _is_bare_question(text):
        roles["pragmatist"] = {
            "vote": "revise",
            "reasons": [
                (
                    "claim is a question without an answer — store only if "
                    "the problem itself is valuable, recorded as an open "
                    "question"
                )
            ],
        }
    else:
        roles["pragmatist"] = {
            "vote": "approve",
            "reasons": ["concrete, attributed claim — worth storing as an insight"],
        }

    # Skeptic — is the evidence sufficient? Veto on evidence.
    if not verifier_on:
        roles["skeptic"] = {
            "vote": "revise",
            "reasons": ["verifier OFF — evidence unchecked, verdict capped at REVISE"],
        }
    else:
        v1, v2, v3 = (
            checks["v1_quote"]["pass"],
            checks["v2_url"]["pass"],
            checks["v3_date"]["pass"],
        )
        failed = [
            k for k, v in (("v1_quote", v1), ("v2_url", v2), ("v3_date", v3)) if not v
        ]
        if v1 and v2 and v3:
            roles["skeptic"] = {
                "vote": "approve",
                "reasons": ["complete evidence: quote + URL + date pass"],
            }
        elif not v2:
            # v2_url veto: an evidence URL that does not match the
            # claimed platform (for example an aggregator cited for
            # an "x" claim) must not pass on a 2/3 quorum. Treating
            # this lone failure as a mere "revise" would let the
            # pragmatist and contrarian approve the claim even when
            # every verdict fails v2_url. A skeptic reject here makes
            # decide() return REJECT outright. A lone v3 failure stays
            # a revise, not a veto.
            roles["skeptic"] = {
                "vote": "reject",
                "reasons": [
                    (
                        "veto v2_url: "
                        f"{checks['v2_url']['detail']} — fix the evidence URL "
                        "first (host must be the claimed platform)"
                    )
                ],
            }
        elif v1 and len(failed) == 1:
            roles["skeptic"] = {
                "vote": "revise",
                "reasons": [
                    f"one evidence item missing: {checks[failed[0]]['detail']}"
                ],
            }
        else:
            roles["skeptic"] = {
                "vote": "reject",
                "reasons": [
                    (
                        "insufficient evidence: "
                        f"{'; '.join(checks[k]['detail'] for k in failed)}"
                    )
                ],
            }

    # Contrarian — what could be wrong? Duplicates, hearsay, gossip.
    flags: list[str] = []
    if duplicate_of:
        flags.append(f"duplicate of an earlier verdict ({duplicate_of})")
    if _is_bare_question(text):
        flags.append("bare question without an answer")
    if HEARSAY_RE.search(text):
        flags.append("contains hearsay words (katanya/konon/diduga)")
    if GOSSIP_RE.search(text):
        flags.append("contains gossip/drama markers")
    if not checks.get("v4_source", {}).get("pass", False):
        flags.append("unattributed source")
    if duplicate_of or len(flags) >= 2:
        roles["contrarian"] = {"vote": "reject", "reasons": flags or ["duplicate"]}
    elif len(flags) == 1:
        roles["contrarian"] = {"vote": "revise", "reasons": flags}
    else:
        roles["contrarian"] = {
            "vote": "approve",
            "reasons": ["no contrarian markers"],
        }
    return roles


def decide(
    roles: dict, *, quorum: int, verifier_on: bool = True
) -> tuple[str, list[str]]:
    """Tally votes. Skeptic reject = evidence veto -> REJECT outright.
    Verifier off caps the verdict at REVISE: an APPROVE without checked
    evidence would be a rubber stamp."""
    if roles["skeptic"]["vote"] == "reject":
        return "REJECT", ["skeptic veto: evidence insufficient to store this claim"]
    if roles["contrarian"]["vote"] == "reject":
        return "REJECT", [
            "contrarian veto: " + "; ".join(roles["contrarian"]["reasons"])
        ]
    approves = sum(1 for r in roles.values() if r["vote"] == "approve")
    if approves >= quorum:
        if not verifier_on:
            return "REVISE", [
                "verifier OFF — evidence unchecked, verdict capped at REVISE"
            ]
        return "APPROVE", [f"{approves}/3 roles approve (quorum {quorum})"]
    if approves == 1:
        return "REVISE", ["only 1/3 roles approve — fix first per the role notes"]
    return "REJECT", ["0/3 roles approve"]


# ---------------------------------------------------------------------------
# Review — one claim in, one verdict out (idempotent by claim hash)
# ---------------------------------------------------------------------------


def review(
    *,
    data_dir: str | Path,
    text: str,
    quote: str = "",
    url: str = "",
    platform: str = "",
    author: str = "",
    date_str: str = "",
    source_ref: str = "",
    quorum: int = 2,
    verifier_on: bool = True,
    ledger_on: bool = True,
    require_evidence: bool = True,
    today: date | None = None,
    fork_status: str = "off",
    fork_note: str = "",
    vault_duplicate_of: str | None = None,
) -> dict:
    """Run the council on one claim. Returns the verdict dict.

    Idempotent: a claim hash already in the ledger returns the previous
    verdict (``duplicate: true``) and appends nothing. The returned
    verdict is the LATEST one for the claim — after a fork amendment,
    a re-review returns the fork verdict, not the deterministic one.

    ``fork_status``: "pending" when the handler queued an
    independent model fork for this claim — the verdict in this payload
    is then PROVISIONAL (``verdict_final: false``) and mining_store
    refuses the claim until the fork lands (``council_verdict`` shows
    "done"/"failed"); "skipped" when no fork runs for this claim (e.g.
    auto-REJECT without evidence — the model cannot invent it);
    "off" when the fork module is disabled / capability not granted.
    ``vault_duplicate_of``: id of a stored vault claim this claim
    duplicates (memory cross-check); the contrarian
    rejects on it, like a ledger duplicate.
    """
    text = (text or "").strip()
    if not text:
        raise CouncilError("empty claim — the council does not judge nothing")
    if quorum not in (1, 2, 3):
        raise CouncilError(f"quorum must be 1/2/3, not {quorum}")

    data = Path(data_dir)
    chash = claim_hash(text)
    prev = find_by_hash(data, chash)
    if prev is not None:
        out = dict(prev["verdict_payload"])
        out["duplicate"] = True
        out["duplicate_of"] = prev["id"]
        return out

    has_evidence = bool((quote or "").strip() or (url or "").strip())
    if require_evidence and not has_evidence:
        roles = {
            "pragmatist": {"vote": "reject", "reasons": ["no evidence at all"]},
            "skeptic": {
                "vote": "reject",
                "reasons": ["no quote and no URL — claim without evidence"],
            },
            "contrarian": {
                "vote": "reject",
                "reasons": ["nothing that can be checked"],
            },
        }
        checks = check_evidence(
            claim_text=text,
            quote=quote,
            url=url,
            platform=platform,
            author=author,
            date_str=date_str,
            today=today,
        )
        verdict, why = (
            "REJECT",
            ["claim without evidence: a quote or URL is required before storing"],
        )
    else:
        checks = check_evidence(
            claim_text=text,
            quote=quote,
            url=url,
            platform=platform,
            author=author,
            date_str=date_str,
            today=today,
        )
        roles = role_votes(
            claim_text=text,
            checks=checks,
            verifier_on=verifier_on,
            duplicate_of=vault_duplicate_of,
        )
        verdict, why = decide(roles, quorum=quorum, verifier_on=verifier_on)

    verdict_id = (
        "c-" + datetime.now(WIB).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4)
    )
    payload = {
        "ok": True,
        "verdict": verdict,
        "verdict_id": verdict_id,
        "kind": KIND_DETERMINISTIC,
        "fork_status": fork_status,
        "fork_verdict": None,
        "fork_note": fork_note or "",
        "verdict_final": fork_status != "pending",
        "vault_duplicate_of": vault_duplicate_of or "",
        "claim": text[:500],
        "claim_hash": chash,
        "evidence_url": url or "",
        "platform": platform or "",
        "author": author or "",
        "date": date_str or "",
        "source_ref": source_ref or "",
        "checks": checks,
        "roles": roles,
        "reasons": why,
        "quorum": quorum,
        "verifier_on": verifier_on,
        "ledger_on": ledger_on,
        "duplicate": False,
        "ts_wib": wib_now_iso(),
    }
    if ledger_on:
        entry = append_ledger(data, payload)
        payload["ledger_seq"] = entry["seq"]
    else:
        payload["ledger_seq"] = None
        payload["ledger_note"] = "ledger OFF — this verdict is NOT recorded"
    return payload


# ---------------------------------------------------------------------------
# Ledger — append-only JSONL, hash-chained (tamper-evident, not tamper-proof)
# ---------------------------------------------------------------------------


def ledger_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / LEDGER_NAME


def read_ledger(data_dir: str | Path) -> list[dict]:
    p = ledger_path(data_dir)
    if not p.exists():
        return []
    entries = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            entries.append(json.loads(line))
    return entries


def _entry_hash(prev_hash: str, payload: dict) -> str:
    canon = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256((prev_hash + canon).encode("utf-8")).hexdigest()


def append_ledger(data_dir: str | Path, payload: dict) -> dict:
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    entries = read_ledger(data)
    prev_hash = entries[-1]["event_hash"] if entries else "GENESIS"
    entry = {
        "seq": len(entries) + 1,
        "id": payload["verdict_id"],
        "kind": payload.get("kind", KIND_DETERMINISTIC),
        "ts_wib": payload["ts_wib"],
        "prev_hash": prev_hash,
        "event_hash": _entry_hash(prev_hash, payload),
        "claim_hash": payload["claim_hash"],
        "verdict_payload": payload,
    }
    p = ledger_path(data)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    # Watermark: the entry count and last hash go in a separate meta
    # file so ledger tail truncation is detectable; a hash chain
    # alone is blind to a silently cut tail.
    meta = {
        "entries": entry["seq"],
        "last_hash": entry["event_hash"],
        "last_id": entry["id"],
    }
    (data / "council_ledger.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
    )
    return entry


def find_by_hash(data_dir: str | Path, chash: str) -> dict | None:
    """Latest entry for a claim hash (a fork amendment supersedes the
    deterministic entry — same verdict maturing, not a second verdict)."""
    found = None
    for e in read_ledger(data_dir):
        if e.get("claim_hash") == chash:
            found = e
    return found


def find_verdict(data_dir: str | Path, verdict_id: str) -> dict | None:
    """Latest entry for a verdict id (same rule as find_by_hash)."""
    found = None
    for e in read_ledger(data_dir):
        if e.get("id") == verdict_id:
            found = e
    return found


def latest_verdict(data_dir: str | Path, chash: str) -> dict | None:
    """The governing verdict payload for a claim hash, or None when the
    claim was never reviewed. This is what mining_store enforces."""
    entry = find_by_hash(data_dir, chash)
    return entry["verdict_payload"] if entry is not None else None


# ---------------------------------------------------------------------------
# Fork amendments: the verdict matures in the ledger
# ---------------------------------------------------------------------------


def amend_fork(
    data_dir: str | Path,
    verdict_id: str,
    *,
    fork_status: str,
    fork_verdict: str | None = None,
    fork_roles: dict | None = None,
    fork_outcome: str = "",
    fork_note: str = "",
) -> dict:
    """Append a fork amendment for an existing verdict: a new ledger
    entry with the SAME verdict_id (kind="fork"). The governing verdict
    becomes ``fork_verdict`` when status is "done"; on "failed" /
    "skipped" the deterministic verdict stands and ``fork_verdict``
    stays None. Returns the new entry. Raises CouncilError when the
    verdict id is unknown.
    """
    entry = find_verdict(data_dir, verdict_id)
    if entry is None:
        raise CouncilError(
            f"unknown verdict for fork amendment: {verdict_id!r}"
            " — recovery: check the verdict_id from council_status"
        )
    payload = dict(entry["verdict_payload"])
    payload["kind"] = KIND_FORK
    payload["fork_status"] = fork_status
    payload["fork_outcome"] = fork_outcome
    payload["fork_note"] = fork_note or ""
    payload["fork_ts_wib"] = wib_now_iso()
    payload["duplicate"] = False
    if fork_status == "done" and fork_verdict in ("APPROVE", "REVISE", "REJECT"):
        payload["fork_verdict"] = fork_verdict
        payload["verdict"] = fork_verdict
        if fork_roles is not None:
            payload["roles"] = fork_roles
            payload["reasons"] = [
                f"fork {fork_verdict}: "
                + "; ".join(
                    f"{r}={fork_roles[r]['vote']}"
                    for r in ("pragmatist", "skeptic", "contrarian")
                    if r in fork_roles
                )
            ]
    payload["verdict_final"] = fork_status != "pending"
    return append_ledger(data_dir, payload)


def reconcile_stale_pending(data_dir: str | Path, *, max_age_seconds: int = 600) -> int:
    """Amend stale "pending" ledger entries to failed (deterministic
    verdict governs). Only the LATEST entry per verdict id is eligible:
    an older pending entry that a fork amendment already superseded
    must NOT be re-amended — amending it would append a NEW latest
    entry carrying the deterministic verdict and silently overturn the
    fork's verdict (observed live: reconcile re-amended a verdict at
    seq 15 that was already final via seq 10; the verdict happened to
    stay REJECT, but the mechanism could overturn a fork verdict).
    Returns how many were amended. Never raises."""
    try:
        entries = read_ledger(data_dir)
        latest_seq = {}
        for e in entries:
            latest_seq[e["id"]] = e["seq"]
        now = time.time()
        amended = 0
        for e in entries:
            if e["seq"] != latest_seq.get(e["id"]):
                continue  # superseded — a later entry already governs
            payload = e.get("verdict_payload", {})
            if payload.get("fork_status") != "pending":
                continue
            try:
                ts = datetime.fromisoformat(payload.get("ts_wib", "")).timestamp()
            except (ValueError, TypeError):
                ts = 0
            if now - ts < max_age_seconds:
                continue
            try:
                amend_fork(
                    data_dir,
                    e["id"],
                    fork_status="failed",
                    fork_outcome="stale",
                    fork_note=(
                        "fork never finished (process ended / no token "
                        "arrived) — the deterministic verdict stands"
                    ),
                )
                amended += 1
            except CouncilError:
                continue
        return amended
    except Exception:  # reconciliation is best-effort
        return 0


# ---------------------------------------------------------------------------
# Fork prompt and result parsing: pure, unit-testable
# ---------------------------------------------------------------------------

FORK_PROMPT_MAX_CHARS = 8192
FORK_QUOTE_MAX_CHARS = 1500

ROLE_NAMES = ("pragmatist", "skeptic", "contrarian")


def fork_prompt(
    *,
    text: str,
    quote: str = "",
    url: str = "",
    platform: str = "",
    author: str = "",
    date_str: str = "",
    checks: dict | None = None,
    vault_note: str = "",
) -> str:
    """The one prompt a session fork gets: judge ONE claim as three
    independent roles and return strict JSON votes. No tools, no
    transcript writes — the fork is a second mind, not a second agent.
    Same vote rules as the deterministic tally (skeptic veto on
    evidence, contrarian veto on duplicate/hearsay/gossip, quorum 2).
    """
    lines = [
        (
            "You are an independent judging council. Judge this ONE claim "
            "as three roles — without seeing any other judgement and "
            "without calling any tool."
        ),
        "",
        f"Claim: {text.strip()[:2000]}",
        f"Evidence quote: {(quote or '-').strip()[:FORK_QUOTE_MAX_CHARS]}",
        (
            f"URL: {url or '-'} | Platform: {platform or '-'} | Author: "
            f"{author or '-'} | Date: {date_str or '-'}"
        ),
    ]
    if checks:
        lines.append(
            "Deterministic evidence gate results: "
            + "; ".join(
                f"{k}="
                f"{'pass' if v.get('pass') else 'FAIL: ' + str(v.get('detail', ''))}"
                for k, v in checks.items()
            )
        )
    if vault_note:
        lines.append(f"Cross-check vault: {vault_note}")
    lines += [
        "",
        ("Roles and voting rules (match the gate above — do not invent new evidence):"),
        (
            "- pragmatist: approve when the claim is concrete and worth "
            "storing; revise when too thin or a question without an "
            "answer; reject when there is no storing value."
        ),
        (
            "- skeptic (evidence VETO): reject when the quote does not "
            "support the claim, the URL does not match the platform, or "
            "the date is missing/future/too old; approve only with "
            "complete evidence."
        ),
        (
            "- contrarian (contrarian VETO): reject on a duplicate of a "
            "stored claim, hearsay (katanya/konon/diduga), gossip/drama, "
            "or an unattributed source; revise on a single marker."
        ),
        (
            "Tally: skeptic reject OR contrarian reject = REJECT. "
            "Otherwise 2+ approve = APPROVE, 1 approve = REVISE, "
            "0 = REJECT."
        ),
        "",
        "Answer ONLY with this JSON (no other text, no code fence):",
        '{"pragmatist": {"vote": "approve|revise|reject", "reasons": ["..."]}, '
        '"skeptic": {"vote": "...", "reasons": ["..."]}, '
        '"contrarian": {"vote": "...", "reasons": ["..."]}}',
    ]
    prompt = "\n".join(lines)
    return prompt[:FORK_PROMPT_MAX_CHARS]


def parse_fork_result(text: str) -> dict | None:
    """Parse a fork's final text into {role: {vote, reasons}}. None on
    any deviation (not JSON, missing role, bad vote) — the caller then
    falls back to the deterministic verdict and records the failure."""
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    roles: dict[str, dict] = {}
    for name in ROLE_NAMES:
        role = data.get(name)
        if not isinstance(role, dict):
            return None
        vote = str(role.get("vote", "")).strip().lower()
        if vote not in ("approve", "revise", "reject"):
            return None
        reasons = role.get("reasons") or []
        if not isinstance(reasons, list):
            return None
        roles[name] = {"vote": vote, "reasons": [str(r)[:300] for r in reasons][:5]}
    return roles


def tally_fork_votes(roles: dict, *, quorum: int = 2) -> tuple[str, list[str]]:
    """Same tally as decide(): skeptic veto, contrarian veto, quorum."""
    return decide(roles, quorum=quorum, verifier_on=True)


def vault_overlap(claim_text: str, stored_text: str) -> float:
    """Content-word overlap between a claim and one stored vault claim
    (same measure as the V1 quote gate). Used by the vault cross-check:
    a stored claim covering most of the new claim's content words is a
    duplicate candidate."""
    return _overlap(claim_text, stored_text)


VAULT_DUPLICATE_MIN = 0.60  # overlap >= this vs a stored claim = duplicate


def verify_ledger(data_dir: str | Path) -> dict:
    entries = read_ledger(data_dir)
    prev = "GENESIS"
    for i, e in enumerate(entries):
        if e.get("prev_hash") != prev:
            return {
                "ok": False,
                "entries": len(entries),
                "first_bad_seq": e.get("seq", i + 1),
                "reason": "prev_hash broken — ledger modified/truncated",
            }
        if e.get("event_hash") != _entry_hash(prev, e.get("verdict_payload", {})):
            return {
                "ok": False,
                "entries": len(entries),
                "first_bad_seq": e.get("seq", i + 1),
                "reason": "event_hash mismatch — entry content modified",
            }
        if e.get("seq") != i + 1:
            return {
                "ok": False,
                "entries": len(entries),
                "first_bad_seq": e.get("seq", i + 1),
                "reason": "sequence number broken",
            }
        prev = e["event_hash"]
    meta_path = Path(data_dir) / "council_ledger.meta.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {
                "ok": False,
                "entries": len(entries),
                "first_bad_seq": None,
                "reason": (
                    "watermark file corrupt — cannot confirm the ledger tail is intact"
                ),
            }
        if meta.get("entries") != len(entries):
            return {
                "ok": False,
                "entries": len(entries),
                "first_bad_seq": len(entries) + 1,
                "reason": (
                    f"ledger tail truncated: watermark records "
                    f"{meta.get('entries')} entries, file has only "
                    f"{len(entries)}"
                ),
            }
        if entries and meta.get("last_hash") != entries[-1]["event_hash"]:
            return {
                "ok": False,
                "entries": len(entries),
                "first_bad_seq": len(entries),
                "reason": "watermark does not match the last entry",
            }
    return {"ok": True, "entries": len(entries), "first_bad_seq": None, "reason": ""}


def ledger_stats(data_dir: str | Path) -> dict:
    entries = read_ledger(data_dir)
    # Counts are per VERDICT (latest entry per verdict_id wins): a fork
    # amendment is the same verdict maturing, not a second verdict.
    latest: dict[str, dict] = {}
    for e in entries:
        latest[e.get("id", e.get("seq"))] = e
    counts = {"APPROVE": 0, "REVISE": 0, "REJECT": 0}
    fork_counts = {"done": 0, "failed": 0, "skipped": 0, "pending": 0}
    for e in latest.values():
        payload = e.get("verdict_payload", {})
        v = payload.get("verdict")
        if v in counts:
            counts[v] += 1
        fs = payload.get("fork_status")
        if fs in fork_counts:
            fork_counts[fs] += 1
    verify = verify_ledger(data_dir)
    last = entries[-1] if entries else None
    return {
        "entries": len(entries),
        "verdicts": len(latest),
        "counts": counts,
        # Batch D (C18): fork value measurement. The ledger carries
        # no token/cost fields, so council cost is explicitly
        # unknown — never reported as zero.
        "fork_counts": fork_counts,
        "fork_pending": fork_counts["pending"],
        "cost_status": "unknown (no token/cost fields in ledger)",
        "verify_ok": verify["ok"],
        "verify_reason": verify["reason"],
        "last_id": last["id"] if last else None,
        "last_verdict": last["verdict_payload"]["verdict"] if last else None,
        "last_kind": last.get("kind") if last else None,
    }

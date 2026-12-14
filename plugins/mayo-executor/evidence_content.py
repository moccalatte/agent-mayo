"""Deterministic evidence-CONTENT scoring for mayo-executor.

An "evidence exists: <path>" gate that only runs ``test -s`` is not
enough:
a file passed when it was non-empty, whatever it contained. A
whitespace-only file, a one-word "done", a TODO placeholder, or a file
copied from another task all passed. This module scores the CONTENT:

- empty (0 byte) / whitespace-only -> reject
- too short to be substantive (< 20 non-space chars, e.g. "done") -> reject
- placeholder (TODO / TBD / lorem ipsum /...) as the whole content -> reject
- repeated junk (one word dominating > 60% of words) -> reject
- byte-identical to another task's evidence -> reject (cross-task copy)

What this does NOT do (honest limit): it cannot judge whether the
content is TRUE or on-topic for the objective — that still needs a
human or model judge. It closes the structural fakes deterministically.

Binary files (null bytes in the first 1 KiB) are NOT content-scored:
they pass the structural rules with a note, and the freshness rule
(mtime >= task start) still applies to them.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path

# A real summary/report/artifact is longer than a shrug. One-word
# "done"/"selesai"/"ok" (4-7 chars) must never count as evidence.
MIN_NON_WS_CHARS = 20

# Placeholder markers: only fatal when the marker IS (almost) the whole
# content, or leads a short file. A real document may mention "todo"
# inside a longer text — that is not a placeholder.
PLACEHOLDER_MARKERS = (
    "lorem ipsum",
    "todo",
    "tbd",
    "placeholder",
    "[isi",
    "isi di sini",
    "coming soon",
    "xxx",
)
PLACEHOLDER_MAX_CHARS = 200

# One word dominating the file means the content was padded, not written.
REPEAT_MIN_WORDS = 4
REPEAT_MAX_SHARE = 0.6

_BINARY_PROBE = 1024


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# CANONICAL content hash.
#
# Gap found live: the agent dodged the prose-copy
# rejection by writing the same prose to a file —
# same text + trailing newline -> different byte hash -> the copy rule
# was blind, and the task passed verified_completion with laundered
# evidence. Root cause: the hash was over raw bytes, not content.
#
# Canonical rule: text (UTF-8, no null byte) is normalised first —
# every whitespace run (space, tab, newline, CRLF) folds to one
# space, then strip the ends — only then hashed. The prose "coffee
# costs 25 thousand", a file holding that prose + a trailing newline,
# the same file with CRLF, or a file with extra blank lines now hash
# the SAME: that is the same content, and must be caught as a copy.
# Two texts with a different word order still hash differently
# (normalisation does not touch word order). Binary files (null byte)
# are still hashed raw; text normalisation does not apply to them.
_WS_RUN_RE = re.compile(r"\s+")


def canonical_text_hash(text):
    """SHA-256 over normalised text (whitespace folded)."""
    norm = _WS_RUN_RE.sub(" ", (text or "")).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def canonical_content_hash(data):
    """Canonical SHA-256 over bytes: text -> normalise first; binary ->
    raw hash."""
    if not isinstance(data, (bytes, bytearray)):
        return canonical_text_hash(str(data))
    raw = bytes(data)
    if b"\x00" in raw[:_BINARY_PROBE]:
        return hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return hashlib.sha256(raw).hexdigest()
    return canonical_text_hash(text)


def canonical_file_sha256(path):
    """Canonical SHA-256 of a file's content (see canonical_content_hash)."""
    return canonical_content_hash(Path(path).read_bytes())


def evidence_file_path(evidence, workspace=None):
    """Path of the file an evidence string refers to, or None if the
    evidence is not an existing file path. A relative path is tried
    against the process CWD first, then ``workspace`` if given."""
    text = (evidence or "").strip()
    if not text:
        return None
    p = Path(text)
    try:
        if p.is_file():
            return p
        if workspace and not p.is_absolute():
            candidate = Path(workspace) / text
            if candidate.is_file():
                return candidate
    except OSError:
        return None
    return None


def evidence_sha256(evidence, workspace=None):
    """SHA-256 for one checkpoint / complete evidence string.

    Previously only evidence that was exactly an existing file path
    was hashed — the live agent always filled evidence with
    descriptive prose ("File … (3680 bytes, …)"), so the historical
    hash registry was EMPTY and the copy rule could never fire.
    Now:
    - evidence that is an existing file path (relative paths resolve
      against ``workspace`` if given) -> hash of the FILE CONTENT
      (old behaviour).
    - any other non-empty prose evidence -> hash of the evidence TEXT
      itself (strip, utf-8). Identical prose across tasks yields
      the same hash -> detected as a copy.
    - empty / whitespace-only evidence -> "" (not evidence at all).

    BOTH paths now use the
    CANONICAL hash (``canonical_content_hash`` / ``canonical_text_hash``)
    — prose "X" and a file holding "X\\n" hash the SAME, so writing
    the same prose to a file no longer fools the rule.
    """
    text = (evidence or "").strip()
    if not text:
        return ""
    p = evidence_file_path(evidence, workspace=workspace)
    if p is not None:
        try:
            return canonical_file_sha256(p)
        except OSError:
            pass
    return canonical_text_hash(text)


def score_evidence_file(path, min_chars=MIN_NON_WS_CHARS, other_task_hashes=None):
    """Score one evidence file. Returns a dict:

    {ok, reason, metrics: {bytes, non_ws_chars, lines, words,
    sha256, binary, note}}

    ``other_task_hashes``: {sha256: task_id} of OTHER tasks' evidence
    files (built by gates.build_evidence_context). A byte-identical
    match means the file was copied from another task's evidence.
    """
    p = Path(path)
    metrics = {
        "bytes": 0,
        "non_ws_chars": 0,
        "lines": 0,
        "words": 0,
        "sha256": "",
        "binary": False,
        "note": "",
    }
    try:
        data = p.read_bytes()
    except OSError as exc:
        return {
            "ok": False,
            "reason": f"evidence missing / unreadable: {path} ({exc})",
            "metrics": metrics,
        }
    metrics["bytes"] = len(data)
    if not data:
        return {
            "ok": False,
            "reason": "empty evidence (0 bytes) — not evidence",
            "metrics": metrics,
        }
    try:
        # the METRICS sha is the canonical hash, the same
        # one the registry uses (evidence_sha256) — prose "X" and
        # a file "X\\n" must match as a copy here.
        digest = canonical_content_hash(data)
    except OSError:
        digest = ""
    metrics["sha256"] = digest
    if other_task_hashes and digest and digest in other_task_hashes:
        return {
            "ok": False,
            "reason": (
                "evidence from another task: content identical "
                f"(sha256 {digest[:12]}…) to evidence of task "
                f"{other_task_hashes[digest]} — a copy of another "
                "task's file cannot be this task's evidence"
            ),
            "metrics": metrics,
        }
    if b"\x00" in data[:_BINARY_PROBE]:
        metrics["binary"] = True
        metrics["note"] = "binary — content not scored (structure + freshness only)"
        return {"ok": True, "reason": "", "metrics": metrics}
    text = data.decode("utf-8", errors="replace")
    stripped = text.strip()
    if not stripped:
        return {
            "ok": False,
            "reason": "empty evidence: whitespace / blank lines only — not evidence",
            "metrics": metrics,
        }
    non_ws = sum(1 for c in text if not c.isspace())
    metrics["non_ws_chars"] = non_ws
    metrics["lines"] = sum(1 for ln in text.splitlines() if ln.strip())
    words = [w for w in stripped.split() if w.strip(".,;:!?()[]{}\"'`")]
    metrics["words"] = len(words)
    if non_ws < min_chars:
        return {
            "ok": False,
            "reason": (
                f"evidence too short / not substantive: only "
                f"{non_ws} non-space characters (need >= {min_chars}) — "
                f"content sample: {stripped[:60]!r}"
            ),
            "metrics": metrics,
        }
    lowered = stripped.casefold()
    if non_ws < PLACEHOLDER_MAX_CHARS:
        for marker in PLACEHOLDER_MARKERS:
            if lowered.startswith(marker) or lowered == marker:
                return {
                    "ok": False,
                    "reason": (
                        f"placeholder evidence: content starts with / is only "
                        f"{marker!r} — not evidence of work"
                    ),
                    "metrics": metrics,
                }
    if len(words) >= REPEAT_MIN_WORDS:
        most, count = Counter(w.casefold() for w in words).most_common(1)[0]
        if count / len(words) > REPEAT_MAX_SHARE:
            return {
                "ok": False,
                "reason": (
                    f"repeated evidence: the word {most!r} dominates "
                    f"({count}/{len(words)} words) — the content looks "
                    "repeated, not evidence of work"
                ),
                "metrics": metrics,
            }
    return {"ok": True, "reason": "", "metrics": metrics}

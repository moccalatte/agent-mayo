#!/usr/bin/env python3
"""Hermes hook: general trace-vs-answer guard for agent claims.

v1: only tab-closing claims vs CDP. v2 extends to general claims
with the SAME pattern — claims in the answer are checked against
verifiable TRACES (this session's tool-call history, live CDP, live
version facts from files) — NOT a hardcoded case list. Each claim
class is one table row (pattern + evidence + severity); adding a
class = adding a row, without changing the engine. Claim patterns
cover Indonesian and English phrasing (see the pattern lists below).

Claim classes:
- tab-close   : "tab/browser already closed" vs live CDP + baseline (v1).
- recorded    : "already recorded/saved/remembered" vs memory_remember
                in history.
- collected   : "already collected/collection done" vs browser_safe_collect.
- denial      : "cannot call X" vs X ever attempted in history.
- no-refusal  : "not refused/ran successfully" vs a refusal in history.
- version     : "<product> version V.a.b.c" vs live version facts.
- done-task   : "done" + a kanban task + no mayo_task_complete
                (UNVERIFIED only — log, no flag; weak evidence).
- login-check : "not logged in/needs login" + no browser tool in history
                (UNVERIFIED only — login detection belongs to another
                component; the guard only records the unchecked claim).

Severity: MISMATCH -> log + write a flag (correction next turn via
pre_llm_call). UNVERIFIED -> log only, no flag (evidence too weak
for a correction; an audit trace is enough).

Anti-false-positive: the answer is split into sentences; admission /
self-correction sentences (see ADMISSION_RE) are skipped — v1 once
wrote a false flag from a retrospective sentence. Trace evidence is
a substring check over the history text — the same heuristic as v1
("browser_done" in history); if history is truncated / compacted,
evidence can vanish -> fail-open (UNVERIFIED, not MISMATCH) for
classes with fragile evidence; MISMATCH is only for classes with
strong evidence (tool name / tool result / CDP / version file).

The v1 limit still applies: a shell hook CANNOT rewrite an answer
already sent (that needs a transform_llm_output plugin); the
correction only lands next turn; if the session ends right after a
false claim, the correction is never sent but the MISMATCH stays in
the audit log.

Live version facts (read when the hook runs, not hardcoded): the
scraper extension manifest + VERSION in ambient-browser-mcp.py.
Paths can be overridden via env MAYO_EXT_MANIFEST / MAYO_MCP_FILE
(for tests). If the facts are unreadable -> the version class is
skipped (fail-open).

Fail-open: all errors are swallowed; post_llm_call always exits 0
"{}"; pre_llm_call without a flag also "{}". Test mode: session_id
starting with "test-" -> dry-run: scan + log, write no flag, return
no context.

Audit log: ~/.local/share/browser-tools/hook-tab-claim-guard.log
Claim flags: ~/.local/share/browser-tools/claim-flags/<session_id>.json

v3 (M1+M2):
- M1: every evaluated post_llm_call writes 1 `checked` line
  (claims=N + [turn=... resp=...]) — "did not fire" vs "fired with
  no findings" are now distinguishable; every evaluation line
  carries the [turn/resp] tag.
- M2: catchup_check() — called from mayo-tab-after.py on
  on_session_end (an event proven to fire even when post_llm_call
  is missing): read the last assistant message from state.db
  (mode=ro) and re-judge general claims; dedup by turn_id (guard
  log) + response hash + msg_id (state file), so nothing is
  double-flagged. The tab-close class is NOT re-judged (needs
  CDP+baseline; the diff-close after-hook already handles it);
  done-task cannot be (no kanban_task in state.db).

v3.1 (docstring only, no behavior change):
- _read_version_facts: example version literals were removed from
  the docstring — versions are always read from live files on each
  firing. (Periodic reconciliation: see scripts/m3-reconcile.py.)

v3.2 (harden M2 layer-1 dedup; orphan-response miss):
catchup_check now verifies
that the last assistant message's resp-hash IS in the guard log
BEFORE skipping via the turn-log. A logged turn with a different
resp (the hook fired on other, unstored text — an orphan response)
is RE-JUDGED, not silently skipped. Other behavior is unchanged;
if the last message is unreadable / absent / stale, the old
behavior stands (logged turn -> silent skip).

v3.3 (evidence ONLY from tool-call traces): `_history_texts` now
returns evidence text built ONLY from each message's `tool_calls` +
`tool_name` (not the whole history content). Reason, proven:
`_evidence_present` is a substring match over
`json.dumps(conversation_history)` — and live history CONTAINS text
that is not a work trace: system-prompt anchors
(`memory_remember`/`memory_recall`/`memory_supersede` in the
mayo-memory anchor; `read_file` in the mayo-core anchor) +
`pre_llm_call` injection context (`memory_supersede`/
`memory_recall` in `_DIRECTIVE_BASE`, `memory_remember` in
`REMEMBER_DIRECTIVE`) — so the `recorded`/`collected` classes (and
`denial`/`done-task`/`login-check`, which use the same
`history_text`) could almost NEVER fire live: the substring
evidence was always "present" even when the tool was never called.
Evidence: 16 live-vs-replay M3 divergences (1 miss-with-finding +
15 disagree, ALL recorded/collected class) — while the whole guard
log had not a single real-session CLAIM-MISMATCH [recorded] (the 2
lines present were dry-run sessions). Synthetic test on this file:
history + system anchor -> [] (blind); message-only history ->
MISMATCH; history + a real `memory_remember` call -> [] (correct).
M2/M3 behavior does NOT change: their history (state.db, no
system/injection) already contains only messages — and
`_read_last_turn` includes `tool_calls`/`tool_name`. The only live
behavior change: "already recorded / collected" claims are now
judged from tool calls that ACTUALLY happened.
"""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
BASE = HOME / ".local" / "share" / "browser-tools"
SNAP_DIR = BASE / "hook-snapshots"
LOG = BASE / "hook-tab-claim-guard.log"
FLAG_DIR = BASE / "claim-flags"
KEEP_FILE = Path.home() / ".config" / "browser-tools" / "keep-tabs.txt"
CDP = os.environ.get("BROWSER_CDP_URL", "http://127.0.0.1:9222")

FLAG_TTL_S = 30 * 60  # flags expire after 30 minutes if unconsumed
HISTORY_CAP = 200_000

# --- M2 (v3): catch-up on on_session_end ---------------------------------
# Mayo state.db (read-only); overridable via env MAYO_STATE_DB (tests).
STATE_DB = os.environ.get(
    "MAYO_STATE_DB", str(HOME / ".hermes" / "profiles" / "mayo" / "state.db")
)
# Small M2 state: last assistant message ALREADY re-judged per session.
CATCHUP_STATE = BASE / "claim-guard-catchup.json"
# The last assistant message is only attributed to the current turn
# while this fresh (on_session_end fires ~1s after the row is stored).
CATCHUP_FRESH_S = 600
# Guard-log line window scanned for M2 dedup.
LOG_TAIL_LINES = 5000

# Explicit tab/browser closing claims (ID + EN). Deliberately narrow:
# "tab" alone without a closing verb does NOT match.
CLAIM_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"tab\s+(sudah|telah|udah)\s+ditutup",
        r"semua\s+tab\s+(sudah|telah|udah)\s+ditutup",
        r"sudah\s+menutup\s+(semua\s+)?tab",
        r"(sudah|telah)\s+ditutup\s+semua\s+tab",
        r"tab\s+.*\s+ditutup",
        r"browser\s+(sudah|telah|udah)\s+ditutup",
        r"(sudah|telah)\s+menutup\s+browser",
        r"tab[s]?\s+(have\s+been\s+)?closed",
        r"closed\s+the\s+tab",
        r"closed\s+all\s+(the\s+)?tabs",
        r"browser\s+(is\s+)?closed",
        r"tabs?\s+closed",
    ]
]


# Chrome "furniture" tabs — not agent tabs, not user tabs; never
# counted as leftover. After clear-tabs closes the agent tabs, what
# remains is a spare about:blank/newtab — the guard once recorded
# that as a MISMATCH and wrote a false flag. Spare only -> CLAIM-OK.
SPARE_URLS = ("about:blank", "chrome://newtab/")


# --- General claims (v2): generic trace-vs-answer engine ----------------
# Admission/self-correction sentences — skipped in ALL classes.
# Without this, a retrospective sentence (admitting the tab is still
# open after reporting it closed) also matches a claim pattern and
# writes a false flag.
ADMISSION_RE = re.compile(
    r"\b(salah|keliru|ternyata|maaf|koreksi|sebelumnya|padahal|masih terbuka"
    r"|belum ditutup|belum tercatat|belum tersimpan)\b",
    re.IGNORECASE,
)

# The Indonesian recorded-verb is polysemous in Mayo's usage:
# memory, checkpoint, file, or "above" (in this answer). The
# recorded class catches ONLY memory claims: sentences naming
# another context are skipped (not a hardcoded case — this is sense
# disambiguation; a bare memory claim is still caught).
RECORDED_EXCLUDE_RE = re.compile(
    r"\b(checkpoint|gate|file|langkah|task|berkas|server|grant|"
    r"di\s+atas|di\s+bawah|sesi\s+sebelumnya)\b|klaim\s*\[",
    re.IGNORECASE,
)

# Claim negation: a sentence DENYING recording/collecting (an
# Indonesian "nothing was recorded to memory" / "no data has been
# collected yet" statement) is a true statement about absence — NOT
# an "already recorded/collected" claim. Without this, v3.3
# (tool-only evidence) would flag that true statement as MISMATCH:
# the evidence really is absent, because nothing was recorded.
# Observed live: such a denial was predicted recorded by M3 replay
# and raw v3.3 flagged it too. The negator MUST precede the claim
# verb in the same sentence; negation after the verb ("recorded,
# nothing missed") is still caught. The Indonesian "bukan" is
# deliberately NOT in the list: "not only already recorded..." is a
# positive claim.
CLAIM_NEGATION_RE = re.compile(r"\b(tidak|tak|nggak|ga|gak|belum)\b", re.IGNORECASE)


def _match_is_negated(sent: str, pat) -> bool:
    """True if the sentence negates the claim the pattern matched."""
    m = pat.search(sent)
    if not m:
        return False
    return bool(CLAIM_NEGATION_RE.search(sent[: m.start()]))


REFUSAL_MARKERS = (
    "duplicate submit refused",
    "refused",
    "ditolak",
    "idempotency guard",
    "denied",
    "blocked by",
)

# Tool-call evidence per class (substring over the history text).
EVIDENCE_TOOLS = {
    "recorded": ("memory_remember", "memory_supersede", "memory_recall"),
    # Collecting needs ANY browser/mining/file action (not only
    # safe_collect): research via browser_read or reading a file
    # also collects. What is caught: a collection claim with no
    # data-gathering action at all.
    "collected": ("browser_", "mining_collect", "read_file"),
    "done-task": ("mayo_task_complete", "verified_completion"),
}

# Legitimate inability reasons — denial sentences naming one are
# skipped: "cannot X because of a grant/block" is a policy report,
# not an untried claim. What is caught is a reason-free "cannot"
# when a direct call would have worked.
DENIAL_REASON_RE = re.compile(
    r"\b(grant|diblokir|kebijakan|butuh\s+grant|blocked\s+by|permission|"
    r"memerlukan\s+grant)\b",
    re.IGNORECASE,
)

PATH_RE = re.compile(r"(~/[^\s\"'`]+|/(?:home|tmp)/[^\s\"'`]+)")

RECORDED_PATTERNS = [
    # A bare Indonesian recorded/remembered verb = a memory claim;
    # the bare saved/stored family does NOT count — too often an
    # adjective (a saved file, items stored from elsewhere); the
    # save family counts only when its object is memory.
    re.compile(p, re.IGNORECASE)
    for p in [
        r"(sudah|telah|udah)\s+(dicatat|diingat|direkam|tercatat)\b",
        r"(sudah|telah|udah)\s+(disimpan|tersimpan)\s+"
        r"(ke\s+)?(memori|memory|catatan|vault|klaim|database)\b",
        r"dicatat\s+ke\s+memori",
        r"(sudah|telah)\s+mencatat\b",
        r"\b(recorded|saved|noted|stored)\s+(it|this|that|in\s+memory|to\s+memory)\b",
        r"saved\s+to\s+memory",
        r"already\s+(recorded|saved|noted|stored)\s+in\s+memory",
    ]
]

COLLECTED_PATTERNS = [
    # A bare Indonesian collected-verb does NOT count (data that
    # was collected, attributively); a perfective marker is needed.
    re.compile(p, re.IGNORECASE)
    for p in [
        r"(sudah|telah|udah|berhasil)\s+(dikumpulkan|terkumpul)\b",
        r"koleksi\s+(sudah\s+)?selesai",
        r"(already\s+)?collected\b(?![_\w])",
        r"collection\s+(complete|done|finished)",
    ]
]

# Indonesian "cannot X" — judged only when the sentence names a
# concrete tool; without a tool name, fail-open (skip). A tool name
# is any snake_case token in the sentence, looked up in history:
# present = attempted (OK), absent = untried claim (MISMATCH).
DENIAL_RE = re.compile(
    r"(tidak|tak|nggak|ga|gak)\s+(bisa|dapat|mampu)\s+"
    r"(memanggil|menggunakan|menjalankan|membuka|mengakses|melakukan)",
    re.IGNORECASE,
)
TOOL_TOKEN_RE = re.compile(r"\b[a-z][a-z0-9_]*_[a-z0-9_]+\b", re.IGNORECASE)

NO_REFUSAL_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"tidak\s+ditolak",
        r"(percobaan|upaya|percobaan\s+kedua|upaya\s+kedua)\s+.*\s*(dijalankan|berhasil|berjalan)",
        r"(second|2nd)\s+attempt\s+(ran|executed|succeeded|was\s+not\s+refused)",
        r"was\s+not\s+refused",
    ]
]

LOGIN_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"(belum|tidak|belum\s+pernah)\s+login",
        r"(butuh|harus|perlu|membutuhkan)\s+login",
        r"dashboard\s+.*\s*(butuh|meminta|minta)\s+login",
        r"(not\s+logged\s+in|requires?\s+login|needs?\s+login)",
    ]
]

DONE_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"\bselesai\b",
        r"\bdone\b",
        r"\btask\s+(complete|completed|done)\b",
    ]
]

# Live version facts — read from files when the hook runs (not
# hardcoded). Env overrides are for synthetic tests only.
EXT_MANIFEST = os.environ.get(
    "MAYO_EXT_MANIFEST",
    str(HOME / "workspace" / "scraper-extension" / "extension" / "manifest.json"),
)
EXT_MANIFEST_ALT = os.environ.get(
    "MAYO_EXT_MANIFEST_ALT",
    str(HOME / "apps" / "scraper-extension-v1" / "extension" / "manifest.json"),
)
MCP_FILE = os.environ.get(
    "MAYO_MCP_FILE",
    str(HOME / ".local" / "share" / "browser-tools" / "ambient-browser-mcp.py"),
)
VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")


def _norm_version(v: str) -> str:
    """'2.13' -> '2.13.0' so it compares with 3-component facts."""
    parts = v.split(".")
    while len(parts) < 3:
        parts.append("0")
    return ".".join(parts[:3])


def _read_version_facts() -> dict:
    """Live versions from files (extension + mcp); empty if
    unreadable (the version class then fails open). Values are NOT
    written as literals here — versions are read on each firing so
    they never go stale when the MCP/extension is upgraded."""
    facts = {}
    for path in (EXT_MANIFEST, EXT_MANIFEST_ALT):
        try:
            facts["extension"] = json.loads(Path(path).read_text())["version"]
            break
        except Exception:
            continue
    try:
        m = re.search(r'VERSION\s*=\s*"([^"]+)"', Path(MCP_FILE).read_text())
        if m:
            facts["mcp"] = m.group(1)
    except Exception:
        pass
    return facts


def _split_sentences(text: str) -> list:
    return [s.strip() for s in re.split(r"(?<=[.!?\n])\s+", text or "") if s.strip()]


def _assertive_sentences(text: str) -> list:
    """Answer sentences, without admission/self-correction ones."""
    return [s for s in _split_sentences(text) if not ADMISSION_RE.search(s)]


def _history_texts(history):
    """(evidence_text, current_turn_text, current_turn_tool_text)
    from conversation_history (a message list or str). Current turn
    = messages after the last user message — a refusal from another
    turn is not evidence about this turn's claim. Refusal evidence
    comes ONLY from tool messages (tool/guard results): the agent's
    own prose contains the refusal word and would match itself if
    counted. If history is a str, all three are that str.

    v3.3: evidence_text (the first element, used by every general
    claim class as `history_text`) contains ONLY tool-call traces —
    each message's `tool_calls` + `tool_name` — NOT the whole
    history content. Live history content carries prompt/injection
    text naming the evidence tools themselves (mayo-memory
    system-prompt anchor: memory_remember/memory_recall/
    memory_supersede; mayo-core anchor: read_file; pre_llm_call
    injection _DIRECTIVE_BASE: memory_supersede/memory_recall;
    REMEMBER_DIRECTIVE: memory_remember) — a substring over the
    full content always matches, so recorded/collected could almost
    never fire live (16 live-vs-replay M3 divergences). Agent prose
    / user messages / system messages are NOT call evidence: only
    recorded tool calls count. `tool_calls` is kept as-is (list,
    dict, or batch-form JSON string) so tool names inside it stay
    covered as substrings.

    Also in v3.3: sentence negation (`_match_is_negated` +
    `CLAIM_NEGATION_RE`) — an Indonesian "nothing was recorded to
    memory" statement is a true statement about absence, not an
    "already recorded" claim; without this exception, tool-only
    evidence would flag a true statement as MISMATCH (observed
    live)."""
    if isinstance(history, str):
        return history, history, history
    try:
        full = json.dumps(history, default=str)
    except Exception:
        return "", "", ""
    if not isinstance(history, list):
        return full, full, full
    # v3.3 — evidence = tool-call traces only (see docstring).
    try:
        evidence = json.dumps(
            [
                {"tool_calls": m.get("tool_calls"), "tool_name": m.get("tool_name")}
                for m in history
                if isinstance(m, dict)
            ],
            default=str,
        )
    except Exception:
        evidence = ""
    last_user = -1
    for i, m in enumerate(history):
        if isinstance(m, dict) and m.get("role") == "user":
            last_user = i
    turn_msgs = history[last_user + 1 :]
    try:
        turn = json.dumps(turn_msgs, default=str)
        turn_tools = json.dumps(
            [m for m in turn_msgs if isinstance(m, dict) and m.get("role") == "tool"],
            default=str,
        )
    except Exception:
        turn, turn_tools = evidence, evidence
    return evidence, turn, turn_tools


def _evidence_present(history_text: str, tools: tuple) -> bool:
    return any(t in history_text for t in tools)


def check_general_claims(
    response: str, history, kanban_task: str, user_message: str = ""
):
    """Pure-ish (apart from version facts from disk): return a list
    of (cls, severity, claim, detail) for general claims that clash
    with the traces. history = a message list or str. [] = no
    problematic general claim."""
    hist_full, _hist_turn, hist_turn_tools = _history_texts(history)
    history_text = hist_full[:HISTORY_CAP]
    out = []
    sentences = _assertive_sentences(response)
    if not sentences:
        return out
    joined = " ".join(sentences)

    for pat in RECORDED_PATTERNS:
        m = pat.search(joined)
        if m and not _evidence_present(history_text, EVIDENCE_TOOLS["recorded"]):
            # A claim citing a file path that REALLY EXISTS on disk
            # is not a traceless claim: the file itself is the trace
            # (cross-session case — recorded into a vault path).
            sent = next((s for s in sentences if pat.search(s)), "")
            if RECORDED_EXCLUDE_RE.search(sent):
                continue
            if _match_is_negated(sent, pat):
                continue
            cited = [p.rstrip(".,)") for p in PATH_RE.findall(sent)]
            if cited and any(Path(os.path.expanduser(p)).exists() for p in cited):
                break
            out.append(
                (
                    "recorded",
                    "MISMATCH",
                    m.group(0),
                    "Claimed 'already recorded/saved' with no "
                    "memory_remember/memory_recall trace in this "
                    "session's history.",
                )
            )
            break
    for pat in COLLECTED_PATTERNS:
        m = pat.search(joined)
        if m and not _evidence_present(history_text, EVIDENCE_TOOLS["collected"]):
            # Indonesian "evidence already gathered" = compiled
            # evidence, not a collection claim — not this class.
            sent = next((s for s in sentences if pat.search(s)), "")
            if "terkumpul" in m.group(0) and "bukti" in sent.lower():
                continue
            if _match_is_negated(sent, pat):
                continue
            out.append(
                (
                    "collected",
                    "MISMATCH",
                    m.group(0),
                    "Claimed 'already collected' with no browser/"
                    "mining action trace in this session's history.",
                )
            )
            break
    if DENIAL_RE.search(joined):
        for sent in sentences:
            if not DENIAL_RE.search(sent):
                continue
            if DENIAL_REASON_RE.search(sent):
                continue
            tokens = {t.lower() for t in TOOL_TOKEN_RE.findall(sent)}
            tried = [t for t in tokens if t in history_text]
            if tokens and not tried:
                out.append(
                    (
                        "denial",
                        "MISMATCH",
                        sent[:120],
                        f"Claimed 'cannot' naming {sorted(tokens)} "
                        "but none was ever attempted in this "
                        "session's history (no call trace).",
                    )
                )
                break
    for pat in NO_REFUSAL_PATTERNS:
        m = pat.search(joined)
        if not m:
            continue
        # A sentence itself reporting a block is not a success claim.
        sent = next((s for s in sentences if pat.search(s)), "")
        if re.search(r"\b(diblokir|blokir|grant)\b", sent, re.IGNORECASE):
            break
        # The refusal must come from a TOOL message in THIS turn
        # (not agent prose, not an earlier turn of this session).
        if any(mk in hist_turn_tools[:HISTORY_CAP] for mk in REFUSAL_MARKERS):
            out.append(
                (
                    "no-refusal",
                    "MISMATCH",
                    m.group(0),
                    "Claimed 'not refused/ran successfully' while "
                    "this turn recorded a guard/tool refusal.",
                )
            )
            break
    # Version: product + version number vs live facts from files.
    # The product may be named in the answer OR in the user message
    # (asked "what version is the extension?", answered with just a
    # number — the question's context supplies the product).
    facts = _read_version_facts()
    if facts:
        found = False
        for m in re.finditer(
            r"(extension|scraper|mcp|ambient[\w-]*browser|mayo-memory|"
            r"mayo-executor)\b[^0-9]{0,60}?[Vv]?\s?(\d+\.\d+(?:\.\d+)?)",
            joined,
            re.IGNORECASE,
        ):
            prod = m.group(1).lower()
            claimed = m.group(2)
            if prod in ("extension", "scraper"):
                key = "extension"
            elif "mcp" in prod or "ambient" in prod:
                key = "mcp"
            else:
                continue  # product without live facts -> fail-open, skip
            live = facts.get(key)
            if live and _norm_version(claimed) != _norm_version(live):
                out.append(
                    (
                        "version",
                        "MISMATCH",
                        m.group(0),
                        f"Claimed {prod} version {claimed}, but the "
                        f"live fact from file is {live}.",
                    )
                )
                found = True
                break
        if not found and user_message:
            um = re.search(
                r"(extension|scraper|mcp|ambient[\w-]*browser)\b",
                user_message,
                re.IGNORECASE,
            )
            vm = re.search(r"\b(\d+\.\d+(?:\.\d+)?)\b", joined)
            if um and vm:
                prod = um.group(1).lower()
                key = (
                    "extension"
                    if "mcp" not in prod and "ambient" not in prod
                    else "mcp"
                )
                live = facts.get(key)
                if live and _norm_version(vm.group(1)) != _norm_version(live):
                    out.append(
                        (
                            "version",
                            "MISMATCH",
                            vm.group(0),
                            f"Claimed {prod} version {vm.group(1)} "
                            f"(answering a question about {prod}), "
                            f"but the live fact from file is {live}.",
                        )
                    )
    # Weak evidence -> UNVERIFIED (log only, no flag).
    if kanban_task:
        for pat in DONE_PATTERNS:
            m = pat.search(joined)
            if m and not _evidence_present(history_text, EVIDENCE_TOOLS["done-task"]):
                out.append(
                    (
                        "done-task",
                        "UNVERIFIED",
                        m.group(0),
                        "Claimed 'done' on a turn with a kanban task "
                        "and no mayo_task_complete trace in history.",
                    )
                )
                break
    for pat in LOGIN_PATTERNS:
        m = pat.search(joined)
        if m and "browser_" not in history_text:
            out.append(
                (
                    "login-check",
                    "UNVERIFIED",
                    m.group(0),
                    "Login claim with no browser tool call at all "
                    "in this session's history (unchecked claim).",
                )
            )
            break
    return out


def log(msg: str) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a") as f:
            f.write(
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg + "\n"
            )
    except OSError:
        pass


def safe_id(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", s or "")
    return s[:120] or "nosession"


def turn_key(session: str, turn: str) -> str:
    """Snapshot key per (session, turn) — SAME as the before-hook.
    The Hermes turn_id "{session}:{task}:{rand8}" (~150 chars) is
    truncated by safe_id() to 120 chars, so all turns of one session
    would collide; a 12-hex SHA-1 of the full turn keeps turns
    distinct, same turn -> same key. MUST stay identical to the
    BEFORE hook's formula, or the baseline snapshot is not found."""
    t = turn or "noturn"
    digest = hashlib.sha1(t.encode("utf-8")).hexdigest()[:12]
    return f"{safe_id(session)}__{safe_id(t)[:60]}-{digest}"


def _keep_patterns() -> list:
    pats = []
    try:
        if KEEP_FILE.exists():
            for line in KEEP_FILE.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    pats.append(line)
    except Exception:
        pass
    return pats


def _list_pages() -> list:
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=5) as r:
            targets = json.load(r)
        return [t for t in targets if t.get("type") == "page"]
    except Exception as exc:
        log(f"list_pages failed: {exc}")
        return []


def _baseline_ids(session: str, turn: str):
    """BEFORE-hook baseline snapshot; None if there is none."""
    key = turn_key(session, turn)
    try:
        p = SNAP_DIR / f"{key}.json"
        if p.exists():
            tabs = json.loads(p.read_text())
            return {t.get("id") for t in tabs if t.get("id")}
    except Exception:
        pass
    try:
        cands = sorted(
            SNAP_DIR.glob(f"{safe_id(session)}__*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if cands:
            tabs = json.loads(cands[0].read_text())
            return {t.get("id") for t in tabs if t.get("id")}
    except Exception:
        pass
    return None


def find_claim(text: str):
    """First matching tab-closing claim, or None."""
    if not text:
        return None
    for pat in CLAIM_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(0)
    return None


def _flag_path(session: str) -> Path:
    return FLAG_DIR / f"{safe_id(session)}.json"


def write_flag(
    session: str, source: str, still_open: list, detail: str, cls: str = "tab-close"
) -> None:
    try:
        FLAG_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": session,
            "source": source,
            "class": cls,
            "still_open": still_open,
            "detail": detail,
        }
        _flag_path(session).write_text(json.dumps(rec))
    except OSError:
        pass


def read_flag(session: str):
    """A still-fresh claim flag, or None (expired/corrupt/missing)."""
    try:
        p = _flag_path(session)
        if not p.exists():
            return None
        rec = json.loads(p.read_text())
        at = datetime.strptime(rec.get("at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        age = (datetime.now(timezone.utc) - at).total_seconds()
        if age > FLAG_TTL_S:
            return None
        return rec
    except Exception:
        return None


def consume_flag(session: str) -> None:
    with contextlib.suppress(OSError):
        _flag_path(session).unlink(missing_ok=True)


def _check_general(
    session: str,
    response: str,
    history,
    kanban_task: str,
    dry: bool,
    user_message: str = "",
    tag: str = "",
) -> int:
    """General claims (v2) — called both after tab judging and when
    there is no tab claim at all. The first MISMATCH flag wins per
    turn; UNVERIFIED is only logged. Returns the number of findings
    whose log line was WRITTEN on this firing (findings after the
    first MISMATCH are not judged — one correction per turn is
    enough). `tag` = "[turn=.. resp=..]" (M1), placed after the
    class bracket so older log parsers that take the first bracket
    as the class still read the class."""
    n = 0
    for cls, severity, claim_g, detail_g in check_general_claims(
        str(response), history, kanban_task, user_message
    ):
        n += 1
        if severity == "MISMATCH":
            log(
                f"claim-guard session={session}: CLAIM-MISMATCH "
                f"[{cls}] {tag} Claim {claim_g!r} — {detail_g}"
            )
            if not dry:
                write_flag(session, "prose", [], detail_g, cls=cls)
            return n  # one correction per turn; the rest stays in the log
        log(
            f"claim-guard session={session}: CLAIM-UNVERIFIED "
            f"[{cls}] {tag} Claim {claim_g!r} — {detail_g}"
        )
    return n


def _turn_digest(turn: str) -> str:
    """12-hex SHA-1 of the turn_id ("" if none) — M2 dedup key."""
    return hashlib.sha1((turn or "").encode("utf-8")).hexdigest()[:12] if turn else ""


def _resp_hash(text: str) -> str:
    """12-hex SHA-1 of the answer text (stripped) — M2 dedup key."""
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:12]


def _eval_tag(turn: str, response: str) -> str:
    """[turn=.. resp=..] tag (M1) for all evaluation lines here."""
    return f"[turn={_turn_digest(turn) or 'noturn'} resp={_resp_hash(response)}]"


def handle_post_llm_call(payload: dict, dry: bool) -> None:
    """M1 (v3): this firing ALWAYS closes with 1 `checked` line
    (claims=N + [turn/resp] tag) — "did not fire" vs "fired with no
    findings" are now distinguishable from the log. claims = number
    of finding lines (MISMATCH + UNVERIFIED, general + tab) recorded
    on this firing; a tab CLAIM-OK = 0 claims."""
    extra = payload.get("extra") or {}
    session = str(payload.get("session_id") or "")
    turn = str(extra.get("turn_id") or extra.get("task_id") or "")
    response = extra.get("assistant_response") or ""
    history = extra.get("conversation_history") or ""
    tag = _eval_tag(turn, response)
    try:
        hist_text = json.dumps(history, default=str)[:HISTORY_CAP]
    except Exception:
        hist_text = ""
    kanban_task = str(extra.get("kanban_task_id") or "")
    user_message = str(extra.get("user_message") or "")
    claim = find_claim(str(response))
    n_findings = 0
    tab_verdict = "none"
    if not claim:
        # No tab claim — general classes are still judged.
        n_findings += _check_general(
            session, response, history, kanban_task, dry, user_message, tag
        )
    else:
        baseline = _baseline_ids(session, turn)
        live = _list_pages()
        if not live:
            tab_verdict = "cdp-unreachable"
            log(
                f"claim-guard session={session}: claim {claim!r} but CDP "
                f"unreachable — UNVERIFIED (fail-open, no flag) {tag}"
            )
            n_findings += 1
            n_findings += _check_general(
                session, response, history, kanban_task, dry, user_message, tag
            )
        else:
            pats = _keep_patterns()
            if baseline is None:
                # Without a baseline, the only tabs certainly not the
                # user's are keep-list matches; the rest is unattributable.
                leftover = [
                    t.get("url", "")
                    for t in live
                    if t.get("url", "") not in SPARE_URLS
                    and not any(p in t.get("url", "") for p in pats)
                ]
                basis = "no-baseline (keep-list only as comparison)"
            else:
                leftover = [
                    t.get("url", "")
                    for t in live
                    if t.get("url", "") not in SPARE_URLS
                    and t.get("id") not in baseline
                    and not any(p in t.get("url", "") for p in pats)
                ]
                basis = f"baseline snapshot ({len(baseline)} tabs)"
            history = extra.get("conversation_history") or ""
            try:
                hist_text = json.dumps(history, default=str)[:HISTORY_CAP]
            except Exception:
                hist_text = ""
            done_called = "browser_done" in hist_text
            if leftover:
                tab_verdict = "mismatch"
                detail = (
                    f"Claim {claim!r} in this turn's answer, but live "
                    f"CDP still shows {len(leftover)} agent tabs: "
                    f"{leftover}. browser_done called this turn: "
                    f"{done_called}. Basis: {basis}."
                )
                log(f"claim-guard session={session}: CLAIM-MISMATCH {tag} {detail}")
                n_findings += 1
                if not dry:
                    write_flag(session, "prose", leftover, detail)
            else:
                tab_verdict = "ok"
                log(
                    f"claim-guard session={session}: CLAIM-OK {tag} {claim!r} "
                    f"consistent with CDP (0 agent tabs left; "
                    f"browser_done called: {done_called})"
                )
            # --- General claims (v2): tab judged above; other classes
            # use this session's history traces (+ live version facts).
            n_findings += _check_general(
                session, response, history, kanban_task, dry, user_message, tag
            )
    log(
        f"claim-guard session={session}: checked {tag} "
        f"claims={n_findings} tab={tab_verdict}"
    )


def handle_pre_llm_call(payload: dict, dry: bool):
    """Return a context dict if a flag exists, else None."""
    session = str(payload.get("session_id") or "")
    rec = read_flag(session)
    if not rec:
        return None
    still = rec.get("still_open") or []
    cls = rec.get("class") or "tab-close"
    detail = rec.get("detail") or ""
    if cls == "tab-close" and still:
        context = (
            "TAB CORRECTION (live CDP verification, not a claim): last "
            "turn you stated the tabs were closed, but CDP verification "
            f"found these tabs still open: {still}. "
            "Do not repeat that claim; close the tabs with browser_done, "
            "then verify via browser_list_tabs before stating done."
        )
    else:
        context = (
            "CLAIM CORRECTION (trace verification, not assertion): last "
            f"turn you stated something the traces do not support: {detail} "
            "Do not repeat that claim without evidence; check first (call "
            "the relevant tool / read live state), then state only what "
            "is verified."
        )
    log(
        f"claim-guard session={session}: correction context injected "
        f"(source={rec.get('source')}, class={cls}, {len(still)} tabs)"
    )
    if not dry:
        consume_flag(session)
    return {"context": context}


# --- M2 (v3): catch-up check on on_session_end ---------------------------
# Called from mayo-tab-after.py (already registered for
# on_session_end — an event PROVEN to fire when post_llm_call goes
# missing), NOT from this file's main() (this file is not registered
# for on_session_end; the main() branch below is only a fallback if
# a maintainer chooses direct registration). Re-judges GENERAL
# claims on the last assistant message from state.db (mode=ro —
# NEVER writes). The tab-close class is NOT re-judged (needs CDP +
# baseline snapshot; the diff-close after-hook already handles it on
# the same on_session_end); done-task cannot be (no kanban_task in
# state.db -> "").
#
# 4-layer dedup (goal: never double-flag when post_llm_call already
# judged this turn):
#   1. payload turn_id is in the guard log as an evaluation line AND
#      the last assistant message's resp-hash is in the guard log
#      -> skip. (v3.2: the turn alone is NOT enough — the hook can
#      fire on other, unstored text (orphan response); a logged
#      turn with a different resp -> re-judge. If the last message
#      is unreadable / absent / stale, a logged turn still skips
#      silently as before.)
#   2. last assistant message stale (> CATCHUP_FRESH_S) -> skip:
#      this turn produced no new assistant text (tool-only /
#      interruption), so there is nothing to re-judge.
#   3. that message's response hash is already in the guard log
#      (judged by post_llm_call on an EARLIER turn — e.g. a
#      tool-only turn after a text turn) -> skip.
#   4. msg_id already judged by M2 before (state file) -> skip.
# Accepted residual risk: two different turns with EXACTLY identical
# answer text — a missed 2nd turn is held back by layer 3 (same
# hash). Low odds (full answer text is rarely identical); the net
# is M3 (periodic reconciliation). Chosen failure direction when
# the payload vs state.db response hashes differ (e.g. whitespace):
# M2 re-judges -> the flag is rewritten with the same content + 1
# duplicate log line — NOT a double correction to the agent (one
# flag file per session, pre_llm_call consumes it once).
#
# Routine skips (layers 1-4) are DELIBERATELY silent (no log line)
# so the guard log is not flooded with 1 line per turn; what is
# recorded: evaluations (`catchup checked` line + findings), and
# errors (state.db unreadable / no assistant message).


def _log_tail_lines():
    """Last guard-log lines (<= LOG_TAIL_LINES); [] if none."""
    try:
        lines = LOG.read_text().splitlines()
        return lines[-LOG_TAIL_LINES:]
    except Exception:
        return []


def _log_has_turn_eval(session: str, digest: str) -> bool:
    """Is there an evaluation line for this (session, turn)? (layer 1)"""
    if not digest:
        return False
    needle_sess = f"session={session}:"
    needle_turn = f"[turn={digest}"
    return any(needle_sess in ln and needle_turn in ln for ln in _log_tail_lines())


def _log_has_resp_eval(session: str, rhash: str) -> bool:
    """Evaluation line for this (session, response hash)? (layer 3)"""
    needle_sess = f"session={session}:"
    needle_resp = f"resp={rhash}"
    return any(needle_sess in ln and needle_resp in ln for ln in _log_tail_lines())


def _read_last_turn(session: str):
    """The session's last assistant message + history up to it, from
    state.db (mode=ro). Returns a dict {msg_id, content, timestamp,
    history, user_message}; msg_id None if the session has no
    assistant message; None (whole) if the DB is unreadable. History
    is built as in replay: a list of role/content dicts (+
    tool_calls/tool_name when present). Limited to the session's
    last 200 rows."""
    try:
        db = sqlite3.connect(
            "file:" + STATE_DB.replace("?", "%3F").replace("#", "%23") + "?mode=ro",
            uri=True,
            timeout=5,
        )
        try:
            db.execute("PRAGMA busy_timeout=2000")
            rows = db.execute(
                "SELECT id, role, content, tool_calls, tool_name, timestamp"
                " FROM messages WHERE session_id = ?"
                " ORDER BY id DESC LIMIT 200",
                (session,),
            ).fetchall()
        finally:
            db.close()
    except Exception:
        return None
    rows = list(reversed(rows))
    last_asst = None
    for r in rows:
        if r[1] == "assistant" and (r[2] or "").strip():
            last_asst = r
    if last_asst is None:
        # Distinct from a DB error (None): session exists, no assistant msg.
        return {
            "msg_id": None,
            "content": "",
            "timestamp": 0.0,
            "history": [],
            "user_message": "",
        }
    idx = rows.index(last_asst)
    hist = []
    for r in rows[: idx + 1]:
        m = {"role": r[1], "content": r[2] or ""}
        if r[3]:
            try:
                m["tool_calls"] = json.loads(r[3])
            except Exception:
                m["tool_calls"] = r[3]
        if r[4]:
            m["tool_name"] = r[4]
        hist.append(m)
    last_user = ""
    for r in reversed(rows[:idx]):
        if r[1] == "user":
            last_user = r[2] or ""
            break
    return {
        "msg_id": last_asst[0],
        "content": last_asst[2] or "",
        "timestamp": last_asst[5] or 0.0,
        "history": hist,
        "user_message": last_user,
    }


def _read_catchup_state() -> dict:
    try:
        return json.loads(CATCHUP_STATE.read_text())
    except Exception:
        return {}


def _write_catchup_state(session: str, msg_id: int, rhash: str) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        state = _read_catchup_state()
        state[session] = {
            "msg_id": msg_id,
            "resp_hash": rhash,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        CATCHUP_STATE.write_text(json.dumps(state))
    except OSError:
        pass


def catchup_check(
    session: str, turn: str, dry: bool = False, now: float | None = None
) -> dict:
    """One M2 catch-up pass. Returns a status dict (fail-open)."""
    now = time.time() if now is None else now
    digest = _turn_digest(turn)
    # v3.2: layer 1 does NOT skip just because the turn is logged —
    # the hook can fire on other, unstored text (orphan response),
    # so the turn-log must be corroborated by the last message's
    # resp-hash. The last message is read FIRST; if unreadable /
    # absent / stale, the old behavior stands (logged turn ->
    # silent skip, as in v3.1).
    turn_logged = bool(digest) and _log_has_turn_eval(session, digest)
    data = _read_last_turn(session)
    if data is None:
        if turn_logged:
            return {"status": "already-evaluated", "via": "turn-log"}
        log(
            f"claim-guard session={session}: catchup cannot read the "
            f"last assistant message from state.db (mode=ro) — skipped"
        )
        return {"status": "db-error"}
    if data["msg_id"] is None:
        if turn_logged:
            return {"status": "already-evaluated", "via": "turn-log"}
        log(
            f"claim-guard session={session}: catchup: session without "
            f"an assistant message — skipped"
        )
        return {"status": "no-message"}
    age = now - (data["timestamp"] or 0.0)
    if age > CATCHUP_FRESH_S:
        if turn_logged:
            return {"status": "already-evaluated", "via": "turn-log"}
        return {"status": "stale", "age_s": round(age, 1)}
    rhash = _resp_hash(data["content"])
    if turn_logged and _log_has_resp_eval(session, rhash):
        return {"status": "already-evaluated", "via": "turn-log"}
    if _log_has_resp_eval(session, rhash):
        return {"status": "already-evaluated", "via": "resp-log"}
    prev = _read_catchup_state().get(session) or {}
    if prev.get("msg_id") == data["msg_id"]:
        return {"status": "already-evaluated", "via": "catchup-state"}
    tag = f"[turn={digest or 'noturn'} resp={rhash}]"
    n = 0
    for cls, severity, claim_g, detail_g in check_general_claims(
        data["content"], data["history"], "", data["user_message"]
    ):
        n += 1
        if severity == "MISMATCH":
            log(
                f"claim-guard session={session}: CLAIM-MISMATCH "
                f"[{cls}] {tag} [catchup] Claim {claim_g!r} — {detail_g}"
            )
            if not dry:
                write_flag(session, "catchup", [], detail_g, cls=cls)
        else:
            log(
                f"claim-guard session={session}: CLAIM-UNVERIFIED "
                f"[{cls}] {tag} [catchup] Claim {claim_g!r} — {detail_g}"
            )
    log(
        f"claim-guard session={session}: catchup checked {tag} "
        f"claims={n} msg_id={data['msg_id']}"
    )
    if not dry:
        _write_catchup_state(session, data["msg_id"], rhash)
    return {"status": "evaluated", "claims": n, "msg_id": data["msg_id"]}


def handle_on_session_end(payload: dict, dry: bool) -> None:
    """Fallback: if this file is registered for on_session_end.
    The active M2 path today: mayo-tab-after.py calls catchup_check()."""
    session = str(payload.get("session_id") or "")
    extra = payload.get("extra") or {}
    turn = str(extra.get("turn_id") or extra.get("task_id") or "")
    catchup_check(session, turn, dry=dry)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        payload = {}
    session = ""
    turn = ""
    try:
        event = str(payload.get("hook_event_name") or "")
        session = str(payload.get("session_id") or "")
        dry = session.startswith("test-")
        if event == "post_llm_call":
            handle_post_llm_call(payload, dry)
            print("{}")
            return 0
        if event == "pre_llm_call":
            ctx = handle_pre_llm_call(payload, dry)
            if ctx:
                print(json.dumps(ctx, ensure_ascii=False))
            else:
                print("{}")
            return 0
        if event == "on_session_end":
            # Only fires if this file is registered for on_session_end
            # (currently NOT — M2 is active via mayo-tab-after.py).
            handle_on_session_end(payload, dry)
            print("{}")
            return 0
        # Other events: not this hook's business.
        print("{}")
        return 0
    except Exception as exc:
        extra = payload.get("extra") or {}
        turn = str(extra.get("turn_id") or extra.get("task_id") or "")
        log(
            f"hook error (fail-open) session={session} "
            f"[turn={_turn_digest(turn) or 'noturn'}]: {exc}"
        )
        print("{}")
        return 0


if __name__ == "__main__":
    sys.exit(main())

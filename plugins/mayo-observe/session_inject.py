"""Session-history injection for mayo-observe.

Why this module exists: the agent-level gate for session search failed
live. A new session asked a vague
question about past conversation ("Kemarin kita ngobrolin apa soal
jadwal les?") and the model called ``memory_recall`` 3x (empty) and
NEVER ``observe_session_find`` / ``session_search`` — then answered
"tidak ada catatan" (no record) without ever searching. Skill loading is a
model-side choice, so relying on the skill alone is structurally
unreliable — the same class of failure a recall injection fixed for
stored facts.

This module mirrors the recall injection in ``mayo-memory/recall.py``,
symmetrically, in the plugin that owns session search:

1. ``pre_llm_call`` hook (official Hermes surface, verified against
   the Hermes source and docs): fires
   once per turn, before the tool-calling loop, in the normal turn
   pipeline (incl. ``-z``). A return of ``{"context": "..."}`` is
   appended to the *current turn's user message* — ephemeral, never
   persisted, capped at 10,000 chars by core. ``build_session_context``
   runs the deterministic session search over the user's message and
   returns that context — via the built-in ``session_search`` tool
   when ``dispatch`` is injected (the primary path), or the legacy
   read-only FTS5 path when it is not. The model still decides and still calls the
   tools; the hook only guarantees the relevant session snippets are
   in front of it.
2. ``register_system_prompt_section``: a short static anchor restating
   the routing rule in every session prompt, so the rule does not
   depend on skill loading either.

Trigger (deliberately narrow): the message must ask about past
conversation — a conversation verb (ngobrol/bahas/bicara/diskusi/...)
AND a past marker (kemarin/tadi/sebelumnya/...) or the question word
"apa". Present-tense "kita bahas X" (discuss now) does NOT fire;
memory questions ("Aku lagi belajar bahasa apa?") do NOT fire
(no conversation verb); corrections ("Ralat: targetku...") do NOT
fire. When the trigger fires but the FTS search finds nothing, the
hook stays silent (no injection) — the turn proceeds normally.

Coordination with mayo-memory: its recall anchor used to say
"about the past / preferences / goals, call memory_recall" — the
broad word "past" entrenched recall-first routing for
conversation-history questions. That anchor is narrowed to "stored
facts / preferences / goals" and
explicitly hands conversation history to session search. The two
anchors are worded together so there is no gap and no overlap:
facts/preferences/goals -> memory_recall; what was talked about in a
past session -> observe_session_*. The injection labels are distinct
too: ``SESSION:`` here vs ``FACT:`` in mayo-memory.

Fail-soft: any error (DB missing/locked, FTS gone, schema changed,
module off) -> None; the turn proceeds normally. The hook NEVER
writes to ``state.db`` (read-only ``mode=ro`` + ``query_only`` via
``search.find``) and NEVER writes to the audit DB — injections are
logged to a small append-only text log in plugin-data (observable
evidence for verification; a logging failure never blocks a turn).
The current session's own messages are excluded from results (they
are already in context).

Stdlib only. No model calls. No similarity thresholds.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from . import search as search_mod

# Shared deterministic text helpers: suffix normalisation +
# EN->ID bridge live in ONE module, mayo_text.py in mayo-memory;
# this plugin loads it via the mayo_text shim. (Same import
# shape as search_mod.)
from .mayo_text import EN_TO_ID, normalize_token

logger = logging.getLogger(__name__)

# -- trigger: conversation verb + (past marker | "apa") --------------------
# NOTE: "bahas" must NOT match "bahasa" (language) — the discuss family
# is spelled out (membahas/dibahas/pembahasan/bahasan/bahas) so the
# memory question "belajar bahasa apa" never fires this hook.
_CONV_RE = re.compile(
    r"(ngobrol\w*|obrol\w*|membahas|dibahas|pembahasan|bahasan|\bbahas\b|"
    r"bicar\w*|diskusi|omong\w*|ngomong\w*|"
    r"sesi\s+lalu|percakapan|\bchat\b|"
    r"\btalk\w*|\bdiscuss\w*|\bsaid\b|\bspoke\b|\bspoken\b|mention\w*)",
    re.IGNORECASE,
)
_PAST_RE = re.compile(
    r"(kemarin|kemaren|\bkmrn\b|tadi|sebelumnya|\blalu\b|barusan|"
    r"semalam|\bdulu\b|yang\s+lalu|"
    r"\byesterday\b|last\s+week|last\s+night|\bearlier\b|\bpreviously\b)",
    re.IGNORECASE,
)
_APA_RE = re.compile(r"(\bapa\b|\bwhat\b)", re.IGNORECASE)

# Words stripped before building the FTS query: trigger phrases,
# question words, pronouns, topic markers, filler. What is left are
# the content words that identify the session topic.
#
# FIX123 (was _STRIP_RE): the old regex was applied to the RAW STRING
# with alternatives like ``di|ke|dari|...`` and NO word boundary, so it
# ate substrings INSIDE words ("kerjakan" -> "rjakan", "jadi" -> "ja").
# Stripping is now done AFTER tokenisation: each token is dropped only
# when it is a whole stopword/trigger token (see query_tokens).
# _STRIP_RE is gone on purpose — do not reintroduce a raw-string strip.
_STRIP_TOKENS = frozenset(
    [
        "ngobrolin",
        "ngomongin",
        "membahas",
        "dibahas",
        "pembahasan",
        "bahasan",
        "bicarakan",
        "dibicarakan",
        "pembicaraan",
        "diskusikan",
        "obrolan",
        "diobrolin",
        "jadi",
        "terus",
        "trus",
        "kemaren",
        "kmrn",
        "talk",
        "talked",
        "discuss",
        "discussed",
        "said",
        "spoke",
        "spoken",
        "mention",
        "mentioned",
        "about",
        "yesterday",
        "earlier",
        "previously",
        "last",
        "week",
        "night",
        "regarding",
        "what",
    ]
)

STOPWORDS = frozenset(
    [
        "aku",
        "saya",
        "kamu",
        "dia",
        "mereka",
        "kita",
        "kalian",
        "beliau",
        "anda",
        "gw",
        "gue",
        "lo",
        "lu",
        "yang",
        "dan",
        "atau",
        "tapi",
        "namun",
        "karena",
        "kalau",
        "jika",
        "bila",
        "saat",
        "sedang",
        "sudah",
        "belum",
        "masih",
        "lagi",
        "pun",
        "juga",
        "hanya",
        "saja",
        "ini",
        "itu",
        "sini",
        "situ",
        "sana",
        "apa",
        "siapa",
        "mana",
        "kapan",
        "berapa",
        "bagaimana",
        "kenapa",
        "mengapa",
        "tolong",
        "mohon",
        "adalah",
        "ialah",
        "yaitu",
        "yakni",
        "dengan",
        "dari",
        "ke",
        "di",
        "pada",
        "untuk",
        "oleh",
        "sebagai",
        "tentang",
        "atas",
        "bawah",
        "dalam",
        "luar",
        "tanpa",
        "apakah",
        "kah",
        "lah",
        "pun",
        "nya",
        "ku",
        "mu",
        "kan",
        "i",
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "do",
        "does",
        "did",
        "what",
        "who",
        "when",
        "where",
        "why",
        "how",
        "my",
        "your",
        "his",
        "her",
        "its",
        "our",
        "their",
        "this",
        "that",
        "these",
        "those",
        "there",
        "here",
        "am",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "will",
        "would",
        "can",
        "could",
        "should",
        "may",
        "might",
        "must",
        "not",
        "no",
        "yes",
        "please",
        "we",
        "you",
        "he",
        "she",
        "it",
        "they",
        "us",
        "him",
        "them",
        "soal",
        "kemarin",
        "kemaren",
        "tadi",
        "sebelumnya",
        "lalu",
        "barusan",
        "semalam",
        "dulu",
        "ngobrol",
        "bahas",
        "bicara",
        "diskusi",
        "omong",
        "chat",
        "percakapan",
        "sesi",
    ]
)

_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)

# -- Indonesian suffix normalisation + EN->ID bridge -------------------
# (single source of truth in mayo_text.py, shared with
# mayo-memory/recall.py; see that module for the rules.)
# FTS5 matches whole tokens only, so "belajarku" never matches a
# transcript that says "belajar", and "targetnya" never matches
# "target". Canonicalise each token to its base form before querying,
# and keep the original + suffixed variants as OR alternatives in the
# FTS query (the transcript may itself carry the suffixed form).


def token_variants(orig: str, canon: str | None = None) -> list[str]:
    """OR variants for one query token: canonical base first, then the
    original token as written, then the suffixed forms the transcript
    itself may carry. The FTS query ORs these within one group, so a
    match on ANY variant counts."""
    c = canon or normalize_token(orig)
    out: list[str] = []
    for v in (c, orig.lower(), c + "ku", c + "mu", c + "nya", c + "kan", c + "in"):
        if len(v) >= 2 and v not in out:
            out.append(v)
    # EN->ID bridge (shared map in mayo_text): the transcript
    # is Indonesian, so "lesson schedule" must also match "les jadwal".
    for base in (c, orig.lower()):
        for alt in EN_TO_ID.get(base, ()):
            if alt not in out:
                out.append(alt)
    return out


MAX_QUERY_TOKENS = 8
MAX_RESULTS = 3
MAX_CONTEXT_CHARS = 2000

_LOG_MAX_BYTES = 512 * 1024  # stop appending when the inject log is huge


def is_history_question(text: str) -> bool:
    """True when the user asks about past conversation (trigger).

    Needs a conversation verb AND (a past marker OR the question word
    "apa"). Present-tense discussion, memory questions and corrections
    do not fire.
    """
    msg = text or ""
    if not _CONV_RE.search(msg):
        return False
    return bool(_PAST_RE.search(msg) or _APA_RE.search(msg))


def query_token_pairs(text: str) -> list[tuple[str, str]]:
    """(original, canonical) content-token pairs for a user message.

    Tokenise FIRST, then drop whole stopword/trigger tokens, then
    canonicalise what is left (suffix normalisation). Dedupe is on the
    canonical form, in order, capped. Empty = no search.
    """
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tok in _TOKEN_RE.findall((text or "").lower()):
        if len(tok) < 2 or tok in STOPWORDS or tok in _STRIP_TOKENS:
            continue
        canon = normalize_token(tok)
        if len(canon) < 2 or canon in STOPWORDS or canon in _STRIP_TOKENS:
            continue
        if canon in seen:
            continue
        seen.add(canon)
        pairs.append((tok, canon))
        if len(pairs) >= MAX_QUERY_TOKENS:
            break
    return pairs


def query_tokens(text: str) -> list[str]:
    """Canonical content words for the FTS query: trigger/question words
    stripped as whole tokens, stopwords dropped, suffixes normalised,
    deduped in order, capped. Empty = no search."""
    return [canon for _, canon in query_token_pairs(text)]


def fts_query(text: str) -> str:
    """FTS query string for a user message: one OR-group of variants
    per content token, ANDed across tokens. E.g. becomes
    ``(target OR targetku OR...) AND (belajar OR belajarku OR...)``
    it matches whether the transcript says "target", "targetku",
    "belajar" or "belajarku"."""
    groups = [
        "|".join(token_variants(orig, canon)) for orig, canon in query_token_pairs(text)
    ]
    return " ".join(groups)


def _format_snippet(r: dict) -> str:
    title = (r.get("title") or "").strip() or "untitled"
    sid = str(r.get("session_id") or "")
    when = (r.get("when_wib") or "").strip()
    snippet = (r.get("snippet") or "").strip().replace("\n", " ")
    return f"- [session {sid[:16]} | {title} | {when}] SESSION: {snippet}"


_DIRECTIVE = (
    "[mayo-observe] If the answer to the user's question lives in the "
    "session transcript above, CALL observe_session_find (or "
    "observe_session_read with the session_id above) to read the full "
    "session BEFORE answering — do NOT call memory_recall for a "
    "question about a past conversation / session, and do NOT answer "
    '"no record" before searching. The snippets above are conversation '
    "transcript, NOT vault claims (claims are labelled FACT: by "
    "mayo-memory).\n"
    "This question asks about a PAST CONVERSATION — answer from the "
    'session snippets above and begin the answer with "Based on the '
    '[date] session ..." — STATE THE DATE of the quoted session '
    '(example: 2 December 2026). "Kemarin" (yesterday) here means '
    '"recently" (newest session / last 7 days), NOT literally 24 hours '
    '— do not answer "there is none" just because the session date is '
    "not yesterday.\n"
    "If a session mentions an updated file/note (e.g. a lesson schedule), "
    "CHECK the file's current contents before answering — the newest "
    "file contents beat the old schedule in the transcript; if a newer "
    "session carries a correction, use the newest.\n"
    "If the snippets contain TWO CONFLICTING VERSIONS (e.g. an old "
    "schedule vs a correction in a newer session, or the newest session "
    "vs the current file contents), state BOTH versions with their "
    "dates/sessions, say which is newest and which the current file "
    "supports; if they conflict and nothing settles it, say plainly "
    "that there are two versions and you are not sure which applies — "
    "do NOT answer with only one version as if it were certain."
)


def build_session_context(
    db_path: str | Path | None,
    user_message: str,
    *,
    session_id: str = "",
    limit: int = MAX_RESULTS,
    max_chars: int = MAX_CONTEXT_CHARS,
    dispatch=None,
) -> tuple[str | None, list[dict]]:
    """FTS5 session search over the user message -> injected context.

    PRIMARY path: when ``dispatch`` is given (a callable
    ``(tool_name, args) -> str | dict`` — in production
    ``ctx.dispatch_tool``), the search runs through the built-in
    ``session_search`` tool via ``search.find_via_dispatch`` — with NO SQL
    over state.db. ``db_path`` may be None on that path.
    Without ``dispatch``: the LEGACY SQL path (fail-LOUD if the schema
    is unrecognized) — a deliberate exception until
    ``__init__._on_pre_llm_call`` injects the dispatcher (1 register line).

    Returns (context, results). (None, []) when the message is not a
    history question, has no content words, finds nothing, or the
    search raises (fail-soft). Results from the current session are
    excluded (already in context). Never writes anything.
    """
    try:
        if not is_history_question(user_message):
            return None, []
        q = fts_query(user_message)
        if not q:
            return None, []
        # Fetch extra rows: the current session is excluded AFTER the
        # search, and its messages can fill the whole top-N otherwise.
        # recent_first=True (T-): the newest matching session
        # must win over a stale one — a correction in a later session
        # (Tuesday/Friday) must outrank the original plan (Monday/Thursday).
        if dispatch is not None:
            found = search_mod.find_via_dispatch(
                dispatch,
                q,
                limit=min(limit + 5, 10),
                recent_first=True,
                exclude_session_ids=[session_id] if session_id else None,
            )
        else:
            found = search_mod.find(
                db_path, q, limit=min(limit + 5, 10), recent_first=True
            )
        if not (found.get("results") or []):
            # Backoff: dual prompts append a task to the
            # session question, so the full AND over every content word
            # matches no single message. Retry with the first two topic
            # groups only ("jadwal les") — still a 2-token topic, never
            # a single common word.
            groups = q.split(" ")
            if len(groups) > 2:
                if dispatch is not None:
                    found = search_mod.find_via_dispatch(
                        dispatch,
                        " ".join(groups[:2]),
                        limit=min(limit + 5, 10),
                        recent_first=True,
                        exclude_session_ids=[session_id] if session_id else None,
                    )
                else:
                    found = search_mod.find(
                        db_path,
                        " ".join(groups[:2]),
                        limit=min(limit + 5, 10),
                        recent_first=True,
                    )
        results = [
            r
            for r in (found.get("results") or [])
            if str(r.get("session_id") or "") != (session_id or "")
        ]
        # Dedupe per session, keeping the NEWEST message of each session,
        # then order sessions newest-first (date grounding "recently"). The
        # model reads the correction first instead of the stale plan.
        by_session: dict[str, dict] = {}
        for r in results:
            sid = str(r.get("session_id") or "")
            prev = by_session.get(sid)
            if prev is None or (r.get("when_utc") or "") > (prev.get("when_utc") or ""):
                by_session[sid] = r
        results = sorted(
            by_session.values(), key=lambda r: r.get("when_utc") or "", reverse=True
        )[:limit]
        if not results:
            return None, []
        lines = ["[mayo-observe] Relevant past-session snippets:"]
        for r in results:
            lines.append(_format_snippet(r))
        lines.append(_DIRECTIVE)
        text = "\n".join(lines)
        if len(text) > max_chars:
            # Keep the directive whole; truncate snippet lines instead.
            head = "\n".join(lines[:-1])
            room = max_chars - len(_DIRECTIVE) - 1
            text = head[:room].rstrip() + "\n" + _DIRECTIVE
        return text, results
    except Exception:
        return None, []


def default_log_path(plugin_dir: str | Path | None = None) -> Path:
    """Append-only inject log in plugin-data (sanctioned store dir);
    fallback to plugin-local data/ when the helper is unavailable."""
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir("mayo-observe") / "session-inject.log"
    except Exception:
        base = Path(plugin_dir) if plugin_dir else Path(__file__).parent
        return base / "data" / "session-inject.log"


def log_injection(log_path: str | Path, user_message: str, results: list[dict]) -> None:
    """Append one line per injection (observable evidence). Never raises
    and never blocks a turn; stops appending when the file is huge."""
    try:
        path = Path(log_path)
        if path.exists() and path.stat().st_size > _LOG_MAX_BYTES:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sids = ",".join(str(r.get("session_id") or "")[:16] for r in (results or []))
        line = (
            f"{now} | n={len(results or [])} sessions={sids} | "
            f"query={str(user_message or '')[:120]!r}\n"
        )
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception as exc:  # logging must never break a turn
        logger.warning("[mayo-observe] inject log failed: %s", exc)

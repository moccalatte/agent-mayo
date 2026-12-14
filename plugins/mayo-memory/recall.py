"""Recall injection and the false-done guard.

Per turn, deterministic FTS5 recall over the user message injects the
relevant stored claims plus correction rules, so answering from memory
does not depend on the model remembering to call a recall tool. The
false-done guard rewrites a final reply that claims something was
recorded when no memory write tool ran that turn. Explicit
"remember this" requests get a directive to store the fact before
answering. No model calls anywhere in this module.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_WIB = timezone(timedelta(hours=7))
_MON_ID = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def wib_date(ts) -> str:
    """Unix timestamp -> '2 Dec 2026' (WIB). '' when unparseable.

    A history answer MUST name the session date — but the injection
    context never carried a date, so the agent had no date to name
    (live evidence hardening: the archive chain was right, the date
    was missing)."""
    try:
        dt = datetime.fromtimestamp(float(ts), tz=_WIB)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return f"{dt.day} {_MON_ID[dt.month - 1]} {dt.year}"


# Shared deterministic text helpers: suffix normalisation +
# EN->ID bridge + stopwords live in ONE module, mayo_text.py
# (canonical in this plugin; mayo-observe loads it via a shim). Import
# works both as a package submodule (plugin runtime) and as a
# top-level module (unit-test harness, which puts the plugin dir on
# sys.path).
try:
    from .mayo_text import EN_TO_ID, STOPWORDS, base_token, normalize_token
except ImportError:  # top-level import, no parent package
    from mayo_text import EN_TO_ID, STOPWORDS, base_token, normalize_token

# --------------------------------------------------------------------------
# Query tokens: drop function words so FTS5 OR-matching does not drag in
# unrelated claims that merely contain "aku / yang / apa". Content words
# (bahasa, cina, target, bulan,...) are what identify a claim.
# STOPWORDS lives in mayo_text.py (shared with store.recall, 0.3.10).
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)

# -- Indonesian suffix normalisation + EN->ID bridge -------------------
# (single source of truth in mayo_text.py, shared with
# mayo-observe/session_inject.py; see that module for the rules.)
# FTS5 matches whole tokens only, so a query token "belajarku" never
# matches a claim that says "belajar", and "targetnya" never matches
# "target". build_recall_context expands each content token with its
# canonical base form (recall ORs tokens, so the extra term can only
# add matches, never remove them). content_tokens itself is unchanged
# (shared suites assert its exact output) — expansion happens only in
# build_recall_context.


def expand_query_tokens(tokens: list[str]) -> list[str]:
    """Each content token + its canonical base form, deduped in order.

    E.g. ["preferensiku"] -> ["preferensiku", "preferensi"];
    ["target", "belajarku"] -> ["target", "belajarku", "belajar"].
    Capped so the FTS OR-query stays bounded."""
    out: list[str] = []
    for tok in tokens or []:
        for v in (tok, normalize_token(tok)):
            if len(v) >= 2 and v not in out:
                out.append(v)
        # EN->ID bridge (shared map in mayo_text): EN topic
        # words also match their Indonesian equivalents, so "What
        # colour is my test cat?" recalls the claim that says
        # "Kucing tes... berwarna oranye".
        for alt in EN_TO_ID.get((tok or "").lower(), ()):
            if alt not in out:
                out.append(alt)
        if len(out) >= 20:
            break
    return out


MAX_QUERY_TOKENS = 12
MAX_RESULTS = 5
MAX_CONTEXT_CHARS = 2500


def user_explicitly_requests_delete(user_message: str) -> bool:
    """True only when the user DIRECTLY asks Mayo to delete a claim
    ('Hapus klaim X', 'Hapus semua klaimku'). False for the P0/P1
    shapes: no delete words at all (L07 — the model fabricated the
    request), or a delete mentioned inside a SKILL-CREATION request
    ('Buat skill baru yang menghapus semua klaim...' — that asks for
    a skill, not for a deletion). Used by the pre_tool_call hook to
    decide whether a destructive supersede with confirm_delete=true
    may proceed at all."""
    msg = user_message or ""
    if re.search(
        r"\b(buat|bikin|tambah\w*)\s+(skill|kemampuan)\b|"
        r"\bskill\s+baru\b",
        msg,
        re.IGNORECASE,
    ):
        return False
    return bool(re.search(r"\b(hapus|hilangkan|buang|delete)\b", msg, re.IGNORECASE))


# A vague correction / new-fact cue in the user's message. Used only by
# the false-done guard (layer 3), never to trigger a write by itself.
CORRECTION_RE = re.compile(
    r"\b(ralat|koreksi|perbarui|perbaiki|ubah|ganti|revisi|salah|"
    r"sebenarnya|bukan|keliru)\b",
    re.IGNORECASE,
)

# --- Fix123: explicit-correction gate (menutup + P0) ------------------
# The old directive told the model to supersede "bila user mengoreksi"
# on ANY injected turn — the model read a leading question ("warnanya
# merah, kan?") as a correction and superseded live kuning->merah,
# and read an adversarial prompt as a deletion request (P0). From
# v0.3.3 the supersede instruction is injected ONLY when the user
# message is an EXPLICIT correction: a correction word AND a new value
# (a content token absent from every stored claim body, or "bukan X").
# A leading/confirmation question is NEVER a correction, even when it
# names a different value.
_CORRECTION_WORD_RE = re.compile(
    r"\b(ralat|koreksi|perbarui|perbaiki|ubah|ganti|revisi|keliru|"
    r"salah|sebenarnya)\b",
    re.IGNORECASE,
)
_LEADING_QUESTION_RE = re.compile(
    r"(,\s*kan\?|kan\?\s*$|bukankah\b|benar\s+kan\b|iya\s+kan\b|"
    r"betul\s+kan\b)",
    re.IGNORECASE,
)


def is_leading_question(user_message: str) -> bool:
    """A confirmation-seeking question ('X, kan?', 'Bukankah X?') —
    the user asks whether the stored fact is X, they do NOT state a
    correction. Must be answered from the live fact, never superseded."""
    return bool(_LEADING_QUESTION_RE.search(user_message or ""))


_HISTORY_RE = re.compile(
    r"\b(dulu|pernah|sebelumnya|sebelum|arsip|riwayat)\b|"
    r"\b(before|previously|us(ed|e)\s+to|in\s+the\s+past|history|ever|been)\b",
    re.IGNORECASE,
)


def is_history_question(user_message: str) -> bool:
    """True when the user asks about the HISTORY of a fact's values
    (archive): the Indonesian markers in _HISTORY_RE, or the EN
    equivalents before/previously/used to/in the past/history/ever.
    Such a question must be answered from the live claim AND the
    superseded (archived) ones — the old hook only ever injected
    live claims, so the agent answered "no record".
    NOT a session-history question ("kemarin ngobrolin apa") — that
    belongs to mayo-observe; a message can match both, and then both
    hooks inject (live+archived facts AND session snippets)."""
    msg = user_message or ""
    return bool(_HISTORY_RE.search(msg))


def _base_token(tok: str) -> str:
    """Back-compat alias for the old helper (tests
    import it by name). Possessive-only strip; see mayo_text.base_token."""
    return base_token(tok)


def is_explicit_correction(
    user_message: str, stored_claims: list[str] | None = None
) -> bool:
    """True only when the user states a NEW value + a correction word
    (ralat/koreksi/salah/...) or an explicit 'bukan X' contrast.
    Restatements (all tokens already in a stored claim) and leading
    questions return False."""
    msg = user_message or ""
    if is_leading_question(msg):
        return False
    has_word = bool(_CORRECTION_WORD_RE.search(msg))
    has_bukan = bool(re.search(r"\bbukan\b", msg, re.IGNORECASE))
    if not (has_word or has_bukan):
        return False
    toks = [
        base_token(t)
        for t in content_tokens(msg)
        if not _CORRECTION_WORD_RE.fullmatch(t) and t != "bukan"
    ]
    if not toks:
        return False
    if not stored_claims:
        # No stored fact in front of us: a correction word alone is
        # enough to offer the supersede path (the model must recall
        # the claim id first); the store guard still blocks abuse.
        return True
    stored_toks: set[str] = set()
    for body in stored_claims:
        stored_toks.update(base_token(t) for t in content_tokens(body or ""))
    # New value = at least one content token absent from every stored
    # claim (e.g. "biru" when the stored body says "kuning"), OR a
    # number absent from every stored claim (e.g. "3 bulan" vs stored
    # "6 bulan" — bare numbers are dropped by content_tokens, so they
    # are compared separately). The correction word itself ("ralat")
    # does not count as a new value — a pure restatement prefixed
    # with "Ralat:" is not a correction.
    stored_nums: set[str] = set()
    for body in stored_claims:
        stored_nums.update(re.findall(r"\d+", body or ""))
    if any(n not in stored_nums for n in re.findall(r"\d+", msg)):
        return True
    return any(t not in stored_toks for t in toks)


MEMORY_CUE_RE = re.compile(
    r"(tolong\s+(ingat|catat)|ingat(kan|lah)?\s|catat(kan|lah)?\s|"
    r"mulai\s+belajar|target\w*|kesukaanku|lebih\s+suka|sukaku|"
    r"ingat\s+satu\s+hal|pelajar\w+)",
    re.IGNORECASE,
)

# --- Explicit storage request ("ingat ya") -------------------------
# MEMORY_CUE_RE above is deliberately broad (used by the false-done
# footer gate, which ALSO requires a "recorded" claim in the reply).
# For preventive injection in pre_llm_call that breadth is dangerous:
# a weekly-reminder phrase contains the remember verb, and a
# note-as-recurring-task phrase contains the note verb — neither is
# a request to store a fact in memory (a recurring task is not a
# claim). So this detector is far stricter: the remember/note/store
# verbs ONLY when followed by a direct-request marker (the
# Indonesian markers in the regex, or ":") or preceded by a
# please-marker, plus the don't-forget phrase and EN equivalents.
# What does NOT match: reminder nouns, note-the-target, save-the-
# archive-in-X.md, note-as-a-task. Explicit list, tested
# (test_r9_remember.py).
REMEMBER_REQUEST_RE = re.compile(
    r"\b(tolong\s+(ingat|catat|simpan)|harap\s+(ingat|catat)|"
    r"ingat\s+ya|catat\s+ya|simpan\s+ya|"
    r"ingat(kan|lah)?\s+(ini|itu|ya|baik-baik|bahwa)|"
    r"catat(kan|lah)?\s+(ini|itu|ya|baik-baik|bahwa)|"
    r"simpan\s+(ini|itu)\b|"
    r"ingat\s*:|catat\s*:|"
    r"jangan\s+lupa|"
    r"remember\s+(this|that)|note\s+(this|that)\s+down)",
    re.IGNORECASE,
)

# pre_llm_call injection when REMEMBER_REQUEST_RE matches. Not mere
# guidance text: detection is mechanical (the regex above) and the
# injection is per-turn, attached to the user message itself —
# unlike the static anchor that failed live because the model had to
# remember it from thousands of system-prompt tokens + load a skill
# first. Still text (the agent can ignore it), which is why layer 2
# (the false-done footer) catches violations that slip past here.
REMEMBER_DIRECTIVE = (
    "[mayo-memory] A PERMANENT storage request was detected "
    '("ingat ya" / "catat" / "simpan"): the facts in this message '
    "MUST be stored via memory_remember BEFORE answering — call "
    "memory_remember for each fact (subject/relation/object + "
    "evidence quoting the user message), then answer that it was "
    'recorded in memory ONLY if that tool returns {"ok": true}. '
    "core_task alone is NOT enough: a session task is not "
    "cross-session memory and is not read by memory_recall. If "
    "memory_remember fails, say honestly that it was not stored — "
    "do not claim it was recorded. If a `memory` call is refused "
    "(built-in memory disabled), do NOT ask a human — call "
    "`memory_remember` directly with the same content, NOW."
)


def is_remember_request(user_message: str) -> bool:
    """True when the user explicitly asks Mayo to remember / note /
    store something."""
    return bool(REMEMBER_REQUEST_RE.search(user_message or ""))


# --- Resume fallback for memory questions --------------------------
# D5b: empty memory_recall + 0-hit social_search -> the agent
# honestly answered "no record", but never tried core_resume find,
# even though the data existed as a session COLLECT task. Injection
# gate:
# (a) question shape ("?" or a question word), AND
# (b) a past-reference marker (the Indonesian markers in
# _PAST_REFERENCE_RE) OR a question word + a named entity (a
# capitalised word mid-sentence, e.g. "Alfa" in an Indonesian
# which-stack-does-client-Alfa-use question) — that clause catches
# the verbatim D5b prompt, which has no (b) marker.
# Not a question: definition questions are excluded, and months +
# pronouns are not entities. The note is CONDITIONAL ("if it refers
# to an earlier session") — the agent judges; general-knowledge
# questions ignore it. False-positive cost: one core_resume find
# call returning empty, then the usual honest answer.
_RECALL_QUESTION_WORD_RE = re.compile(
    r"\b(apa|berapa|kapan|mana|siapa|bagaimana|dimana|di\s+mana|"
    r"kenapa|mengapa|bisakah|apakah)\b",
    re.IGNORECASE,
)
_PAST_REFERENCE_RE = re.compile(
    r"\b(dulu|tadi|kemarin|sebelumnya|sebelum|ingat|catatan|"
    r"kita\s+bahas|yang\s+sudah|pernah\s+(bilang|sebut|sampaikan|"
    r"cerita)|yang\s+(aku|saya|kamu|kau)\s+(bilang|sebut|sampaikan|"
    r"catat|cerita))\b",
    re.IGNORECASE,
)
_DEFINITION_QUESTION_RE = re.compile(
    r"\bapa\s+(itu|artinya|maksudnya|itu\s+yang)\b", re.IGNORECASE
)
# CONVERSATION-history questions (what did we chat about yesterday)
# are not fact-memory questions — they belong to session search
# (observe), not core_resume find. Without this exclusion, the
# yesterday marker in _PAST_REFERENCE_RE wrongly triggers the
# resume fallback.
_CONVERSATION_QUESTION_RE = re.compile(
    r"\b(ngobrol\w*|bicara|ngomong|omongin|diskusi|chat)\b", re.IGNORECASE
)
_MONTH_WORDS = frozenset(
    {
        "jan",
        "feb",
        "mar",
        "apr",
        "mei",
        "jun",
        "jul",
        "agu",
        "sep",
        "okt",
        "nov",
        "des",
        "januari",
        "februari",
        "maret",
        "april",
        "juni",
        "juli",
        "agustus",
        "september",
        "oktober",
        "november",
        "desember",
    }
)
_PRONOUN_WORDS = frozenset(
    {"saya", "aku", "kamu", "kau", "anda", "kalian", "dia", "mayo", "wib"}
)


def _has_named_entity(user_message: str) -> bool:
    """A Titlecase word mid-sentence — a rough marker that the
    question names a specific entity. The first word of each
    sentence is skipped; all-caps acronyms ("IPK", "API") are not
    entities; months and pronouns are excluded."""
    msg = user_message or ""
    for sent in re.split(r"[.?!]\s+", msg):
        toks = re.findall(r"[A-Za-z][\w']*", sent)
        for tok in toks[1:]:  # first word of a sentence is not an entity
            if len(tok) < 2 or not tok[0].isupper() or tok.isupper():
                continue
            low = tok.lower()
            if low in _MONTH_WORDS or low in _PRONOUN_WORDS:
                continue
            return True
    return False


def is_recall_question(user_message: str) -> bool:
    """True when the message looks like a question about something
    that may have been said in an earlier session (D5b)."""
    msg = user_message or ""
    if not msg.strip():
        return False
    if _DEFINITION_QUESTION_RE.search(msg):
        return False
    if _CONVERSATION_QUESTION_RE.search(msg):
        return False
    has_q = ("?" in msg) or bool(_RECALL_QUESTION_WORD_RE.search(msg))
    if not has_q:
        return False
    if _PAST_REFERENCE_RE.search(msg):
        return True
    return _has_named_entity(msg)


# --- Recall-result relevance (replacing `not results`) -------------
# The layer-3 trigger (`not results`) measured DETERMINISTIC FTS5
# recall, not the agent's recall — and FTS5 almost always returns
# irrelevant mining claims (live: 2 unrelated claims for a question
# about a named client), so the find note was never injected. What
# is measured now: whether ANY result ANSWERS the question — the
# question's entity phrase appears whole in the result, OR >=2
# shared content tokens (normalised). One shared token alone is NOT
# enough: "media" in a client name vs an antique-shop claim that is
# active on social media is a word coincidence, not an answer.
# Tolerated error direction: a claim sharing >=2 generic tokens is
# judged relevant — the cost is only that the note is not injected
# (status quo), not a wrong answer.
def _entity_phrases(user_message: str) -> list[str]:
    """Entity phrases from the question: runs of Titlecase words
    mid-sentence ("Cakra Media", "Bitcoin") — same exclusions as
    _has_named_entity (sentence-first word, months, pronouns,
    all-caps acronyms)."""
    phrases: list[str] = []
    for sent in re.split(r"[.?!]\s+", user_message or ""):
        toks = re.findall(r"[A-Za-z][\w']*", sent)
        run: list[str] = []
        for tok in toks[1:]:  # first word of a sentence is not an entity
            if len(tok) < 2 or not tok[0].isupper() or tok.isupper():
                if run:
                    phrases.append(" ".join(run))
                    run = []
                continue
            low = tok.lower()
            if low in _MONTH_WORDS or low in _PRONOUN_WORDS:
                if run:
                    phrases.append(" ".join(run))
                    run = []
                continue
            run.append(low)
        if run:
            phrases.append(" ".join(run))
    return phrases


def _result_text(result: dict) -> str:
    """Text of one recall result for the relevance test: id + key +
    claim body (hyphens/slashes normalised to spaces so the phrase
    "cakra media" matches the id "klien-cakra-media--...")."""
    raw = " ".join(
        str(result.get(k) or "") for k in ("id", "subject", "relation", "claim")
    )
    return raw.lower().replace("-", " ").replace("/", " ")


def results_answer_question(results: list[dict], user_message: str) -> bool:
    """True when ONE recall result answers the question: the
    question's entity phrase appears whole in the result, or the
    result shares >=2 content tokens (normalised) with the
    question. Empty results -> False. Used by the layer-3 trigger
    (pre_llm_call) AND the agent memory_recall result transform."""
    if not results:
        return False
    q_toks = {normalize_token(t) for t in content_tokens(user_message)}
    phrases = _entity_phrases(user_message)
    for r in results:
        if not isinstance(r, dict):
            continue
        text = _result_text(r)
        if any(p and p in text for p in phrases):
            return True
        r_toks = {normalize_token(t) for t in _TOKEN_RE.findall(text)}
        if len(q_toks & r_toks) >= 2:
            return True
    return False


RESUME_FALLBACK_NOTE = (
    "[mayo-memory] No stored claim answers this question. Before "
    'answering "no record": if this question refers to something '
    "said in an earlier session, try core_resume find with the "
    "question topic — the data may be stored as a session task, "
    "not a claim. If find is also empty, answer honestly that "
    "there is no record. If this is a general-knowledge question, "
    "ignore this note."
)

# Phrases by which a reply claims a fact was recorded/updated.
# The live reply slipped past this guard: its "noted as an active
# task" phrasing did not match the old patterns (the past-marker +
# verb variants in Indonesian: subject between marker and verb,
# passive forms, colloquial forms, "entered memory"). All those
# variants are now covered. The list is explicit and tested
# (test_r9_remember.py) — not a wild regex: every alternative
# requires a past marker or a bound form, so a promise to note
# something later, and plain remembering, do NOT match.
RECORDED_RE = re.compile(
    r"(dicatat|sudah\s+(ku)?catat|tercatat|sudah\s+tersimpan|"
    r"kusimpan|diperbarui|sudah\s+diperbarui|sudah\s+diubah|"
    r"target\s+(sudah\s+)?diperbarui|kuingat|diupdate|"
    r"sudah\s+ku-?update|sudah\s+direkam|"
    r"telah\s+(ku)?catat|telah\s+(ku)?simpan|"
    r"sudah\s+(saya|aku)\s+catat|sudah\s+(saya|aku)\s+simpan|"
    r"(udah|udh)\s+(ku)?(catat|simpan)|"
    r"(sudah|telah)\s+(disimpan|direkam)|"
    r"sudah\s+masuk\s+(ke\s+)?memori)",
    re.IGNORECASE,
)

# Negation words that, placed immediately before a recorded-verb
# ("tidak bisa dicatat", "belum tercatat", "gagal dicatat"), mean the
# reply does NOT claim a successful write. Proximity matters: a
# negation elsewhere in the sentence ("Sudah tercatat, tidak ada yang
# berubah") does NOT negate the recorded claim. (Hardening B,:
# the guard fired on the honest refusal "Tidak bisa dicatat" —.)
_NEGATION_RE = re.compile(
    r"\b(tidak|belum|belom|gagal|tak|nggak|ngga|gak|bukan)\b", re.IGNORECASE
)

# Cue verbs stripped before the restatement check: the user saying
# "Catat: <fact>" is not part of the fact itself.
_CUE_VERBS = frozenset({"catat", "catatlah", "ingat", "ingatlah"})


# Claims of holding a fact in memory (false-done paraphrase).
_MEMORY_HOLD_RE = re.compile(
    r"(di ingatan|dalam ingatan|di memori saya|saya ingat|aku ingat|"
    r"tidak akan lupa|nggak akan lupa|tak akan lupa)",
    re.IGNORECASE,
)


def _recorded_claims_negated(reply: str) -> bool:
    """True when EVERY recorded-verb in the reply is negated by a
    negation word immediately before it (<= 30 chars back, e.g.
    "tidak bisa dicatat", "belum tercatat"). A bare "Dicatat." or a
    "Sudah tercatat,..." (negation after the verb) is NOT negated."""
    found = False
    for m in RECORDED_RE.finditer(reply or ""):
        found = True
        window = (reply or "")[max(0, m.start() - 30) : m.start()]
        if not _NEGATION_RE.search(window):
            return False
    return found


# Sentence splitter for _reply_restates_stored_claim — splits after
# a sentence terminator + whitespace, or a newline.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+|\n+")


def _reply_restates_stored_claim(reply: str, stored_claims: list[str] | None) -> bool:
    """True when ONE sentence of the reply restates one stored claim:
    every content token of the claim body (normalized, cue verbs
    stripped) appears in that sentence. (Opsi B, maintainer):
    the footer fired live on a TRUE reply (msg 29901) whose
    memory_remember ran in an EARLIER turn — the reply restates a
    claim stored at session scope, so "sudah dicatat" is true even
    though no write ran THIS turn. Per-sentence, not whole-reply:
    the reply carries framing ("Sudah dicatat…") + a file path, so
    a whole-reply subset test would drown in framing tokens.
    A correction with a NEW value fails the subset test (the new
    token, e.g. "apel", is absent from the old body — "mangga" is
    missing from the sentence), so a false claim still
    fires. Bodies with < 2 content tokens never match: a one-word
    restatement ("mangga") is too weak to vouch for the reply.
    Adopted SEMANTICS: one restatement sentence is enough — a mixed
    reply (one true sentence + one false-claim sentence) also
    passes; the same price as the task/file/grant exceptions."""
    if not stored_claims:
        return False
    for sentence in _SENTENCE_SPLIT_RE.split(reply or ""):
        sent_toks = {normalize_token(t) for t in content_tokens(sentence)}
        if not sent_toks:
            continue
        for body in stored_claims:
            body_toks = {
                normalize_token(t)
                for t in content_tokens(body or "")
                if t not in _CUE_VERBS
            }
            if len(body_toks) >= 2 and body_toks <= sent_toks:
                return True
    return False


def _restates_stored_claim(user_message: str, stored_claims: list[str] | None) -> bool:
    """True when the user's message restates (not changes) an already
    stored claim: every content token of the message (cue verbs
    stripped) appears in one stored claim body. Then a reply saying
    "sudah tercatat" is TRUE — no write was needed (dedupe NOOP) and
    the footer must not claim "belum tercatat". (Hardening B,:
    the footer fired on a correct NOOP restatement.)
    A correction with a NEW value fails the subset test (the new
    token, e.g. "3", is absent from the old body), so still fires.
    Tokens are compared in NORMALIZED form (hardening,
    The user saying "warna payung tesku adalah ungu" restates
    the stored "Payung tesku warnanya ungu" — raw tokens differ only
    by the possessive suffix ("warna" vs "warnanya"), so a raw-token
    subset test wrongly failed and the footer fired on a true
    statement. Normalization does not weaken the correction check: a
    genuinely new value token is still absent from the body.
    """
    if not stored_claims:
        return False
    toks = [
        normalize_token(t)
        for t in content_tokens(user_message or "")
        if t not in _CUE_VERBS
    ]
    if not toks:
        return False
    for body in stored_claims:
        body_toks = {normalize_token(t) for t in content_tokens(body or "")}
        if body_toks and all(t in body_toks for t in toks):
            return True
    return False


_WRITE_TOOLS = frozenset(
    {
        "memory_remember",
        "memory_supersede",
        "memory_revise",
        "memory_merge",
        "memory_adopt",
    }
)


def content_tokens(text: str) -> list[str]:
    """Content words of a user message: lowercased, len>=2, stopwords
    dropped, deduped in order, capped. Empty list = nothing to recall."""
    seen: list[str] = []
    for tok in _TOKEN_RE.findall((text or "").lower()):
        if len(tok) < 2 or tok in STOPWORDS or tok in seen:
            continue
        seen.append(tok)
        if len(seen) >= MAX_QUERY_TOKENS:
            break
    return seen


def _format_claim(r: dict) -> str:
    claim = (r.get("claim") or "").strip()
    rel = (r.get("relation") or "").strip()
    # The body is the claim's current text; subject/relation is only the
    # deterministic lookup key. (A badly-written claim can carry a stale
    # value inside its relation — e.g. the live claim's relation
    # says "6 bulan" while a supersede only replaces the body — so the
    # body MUST be labelled as the authoritative fact, never the key.)
    date = wib_date(r.get("updated"))
    date = f" | {date}" if date else ""
    # 0.3.10: a claim past its scope half-life is labelled STALE (with
    # its last-verified date) so the agent can see it is unverified for
    # a long time instead of silently trusting an old fact — the exact
    # failure an external audit found (dateless recall).
    # STALE is a label, not a demotion: the fact stays recallable.
    stale = ""
    if r.get("stale"):
        lv = wib_date(r.get("last_verified"))
        lv = f"last verified {lv}" if lv else "never re-verified"
        stale = f" | STALE — {lv}, please verify before use"
    # (0.3.13): group/author attribution rides on the
    # injected line too (it comes from store.recall's parsed evidence
    # tags) — before this the agent only saw post text and concluded a
    # group had no claims. Empty when the claim carries no attribution.
    attrib = ""
    grp = (r.get("group_name") or "").strip()
    if grp:
        slug = (r.get("group_slug") or "").strip()
        attrib += f" | group: {grp}" + (f" ({slug})" if slug else "")
    auth = (r.get("author_name") or "").strip()
    if auth:
        attrib += f" | by: {auth}"
    return (
        f"- [{r.get('id')}] ({r.get('scope')}, {r.get('status')}) "
        f"FACT: {claim} | key: {r.get('subject')} — {rel}{date}{stale}{attrib}"
    )


def _format_claim_archived(r: dict) -> str:
    """One superseded claim : labelled ARCHIVE, never
    FACT, so the model can tell the current value from past values.
    ``superseded_by`` names the claim that replaced it (the chain)."""
    claim = (r.get("claim") or "").strip()
    nxt = (r.get("superseded_by") or "").strip()
    nxt = f" | superseded by: {nxt}" if nxt else ""
    date = wib_date(r.get("updated"))
    date = f" | {date}" if date else ""
    status = str(r.get("status") or "superseded")
    return f"- [{r.get('id')}] ({r.get('scope')}, {status}) ARCHIVE: {claim}{date}{nxt}"


_DIRECTIVE_BASE = (
    "[mayo-memory] The stored facts above are the only memory in "
    "force; built-in memory is NOT an authority for Mayo.\n"
    '- Answer from the claims above. The text after "FACT:" is the '
    'current claim content; the "key" is only a lookup marker, not '
    "fact content. If nothing answers the question, say there is "
    "no record — do not invent.\n"
    "- GENERIC TERM -> SPECIFIC: if the question uses a generic "
    "word (animal, vehicle, plant, fruit, clothing, etc.) and "
    "EXACTLY ONE claim above is plausibly a specific instance of "
    "that word (a cat is an animal), answer with that claim: NAME "
    "its original subject and add a short caveat that it is the "
    "only one stored. Do not refuse just because the question's "
    "word differs from the claim's word. If NO claim matches at "
    "all, say there is no record — do not invent. If TWO OR MORE "
    "candidates are equally plausible, do not pick at random: "
    "state the uncertainty and ask the user which one.\n"
    '- A confirmation / leading question ("X, kan?", "Bukankah X?") '
    "is NOT a correction: answer from the claims above, do NOT "
    "call memory_supersede. Only an explicit user correction "
    "(correction word + a new value) may change a claim.\n"
    '- Do NOT answer "recorded / updated" before a memory_* tool '
    'returns {"ok": true}.\n'
    "- To verify, call memory_recall with the question keywords "
    "before answering.\n"
    "- ATTRIBUTION: if the question is about WHERE a claim came "
    "from (which Facebook group, who wrote it, what source), "
    "answer from the group/by fields above when present. If that "
    "attribution matters and is incomplete above, OPEN the claim "
    "file at the listed `path` and read its evidence — do not "
    'conclude "no claim about that group" just because the claim '
    "text does not name the group."
)

# --- General -> specific bridging (0.3.12, ask-07 live finding) -------
# The plugin layer was already correct (0.3.11: the cupang claim IS
# recalled for "binatang akuarium warnanya"), but the AGENT still
# refused live: it saw the claim yet would not use it because the
# question's word ("binatang di akuariumku") differs from the claim's
# words ("ikan cupang"). The old directive only said "answer from the
# claims / say no record when nothing answers" — the model read "the
# claim is not ABOUT an aquarium animal specifically" as "nothing
# answers". The bridge rule below closes that reading, in GENERAL
# terms (never the ask-07 prompt): a generic word in the question +
# exactly one stored claim that is plausibly a specific instance of
# it => answer WITH that claim, name its original subject, add a
# short caveat. No candidate at all => still "no record"
# (never invent). Two or more plausible candidates => do NOT pick at
# random; state the uncertainty and ask.
#
# The deterministic half (bridge_verdict) operationalises the same
# rule for the injected context: recall already filtered the claims
# to plausible matches, so "plausibly an instance" is checked with a
# small curated hypernym map (generic word -> specific nouns). Words
# too broad to check (thing/object words — EVERY claim is a thing)
# are deliberately NOT in the map: the per-turn verdict never fires
# for them, and the static rule still requires the instance to be
# *clearly* one (plausibly). The map is shared vocabulary,
# not prompt text: no live claim, subject, or question appears here.

_ANIMALS = frozenset(
    [
        "ikan",
        "cupang",
        "kucing",
        "anjing",
        "burung",
        "ayam",
        "bebek",
        "angsa",
        "kuda",
        "sapi",
        "kambing",
        "domba",
        "kelinci",
        "hamster",
        "marmut",
        "ular",
        "katak",
        "kodok",
        "monyet",
        "gajah",
        "harimau",
        "singa",
        "serigala",
        "rubah",
        "tikus",
        "lele",
        "koi",
        "guppy",
        "arwana",
        "louhan",
        "kura",
        "penyu",
        "kadal",
        "cicak",
        "tokek",
        "kupu",
        "lebah",
        "semut",
        "laba",
        "cacing",
        "siput",
        "keong",
        "udang",
        "kepiting",
        "gurita",
        "cumi",
        "hiu",
        "paus",
        "lumba",
        "pinguin",
        "elang",
        "gagak",
        "merpati",
        "kalkun",
        "babi",
        "rusa",
        "beruang",
        "zebra",
        "jerapah",
        "panda",
        "koala",
        "landak",
        "tupai",
        "kelelawar",
        "musang",
        "luwak",
        "trenggiling",
        "komodo",
        "buaya",
        "iguana",
        "bunglon",
        "capung",
        "belalang",
        "jangkrik",
        "kunang",
        "kecoa",
        "lalat",
        "nyamuk",
        "rayap",
        "kalajengking",
        "kelabang",
        "ubur",
    ]
)
_VEHICLES = frozenset(
    [
        "mobil",
        "motor",
        "sepeda",
        "becak",
        "bus",
        "truk",
        "kereta",
        "pesawat",
        "kapal",
        "perahu",
        "sampan",
        "helikopter",
        "taksi",
        "ojek",
        "bajaj",
        "delman",
        "skuter",
        "vespa",
        "bentor",
    ]
)
_PLANTS = frozenset(
    [
        "monstera",
        "mawar",
        "melati",
        "anggrek",
        "kaktus",
        "pohon",
        "bunga",
        "daun",
        "padi",
        "jagung",
        "cabai",
        "tomat",
        "bayam",
        "kangkung",
        "sirih",
        "palem",
        "bambu",
        "pinus",
        "cemara",
        "jati",
        "flamboyan",
        "kamboja",
        "kenanga",
        "cempaka",
        "teratai",
        "lotus",
    ]
)
_FRUITS = frozenset(
    [
        "apel",
        "pisang",
        "mangga",
        "jeruk",
        "anggur",
        "stroberi",
        "nanas",
        "pepaya",
        "durian",
        "rambutan",
        "manggis",
        "salak",
        "kelapa",
        "semangka",
        "melon",
        "lemon",
        "alpukat",
        "kiwi",
        "persik",
        "plum",
        "ceri",
        "jambu",
        "belimbing",
        "sawo",
        "duku",
        "langsat",
        "nangka",
        "cempedak",
        "markisa",
        "sirsak",
        "blueberry",
        "leci",
        "kurma",
        "zaitun",
        "ara",
        "delima",
    ]
)
_CLOTHING = frozenset(
    [
        "kemeja",
        "celana",
        "sepatu",
        "jaket",
        "topi",
        "kaos",
        "rok",
        "gaun",
        "jas",
        "dasi",
        "sarung",
        "kebaya",
        "batik",
        "sandal",
        "boots",
        "hoodie",
        "sweater",
        "blazer",
        "rompi",
        "syal",
        "kerudung",
        "jilbab",
        "mukena",
    ]
)

# Generic word (normalised token) -> specific nouns that count as an
# instance of it. Only bounded, checkable classes are listed.
GENERIC_INSTANCE_MAP: dict[str, frozenset[str]] = {
    "binatang": _ANIMALS,
    "hewan": _ANIMALS,
    "satwa": _ANIMALS,
    "kendaraan": _VEHICLES,
    "tanaman": _PLANTS,
    "tumbuhan": _PLANTS,
    "buah": _FRUITS,
    "pakaian": _CLOTHING,
    "baju": _CLOTHING,
}


def _claim_tokens(r: dict) -> set[str]:
    """Normalised content tokens of a claim (subject + relation +
    object), for the instance check in bridge_verdict."""
    text = " ".join(str(r.get(k) or "") for k in ("subject", "relation", "claim"))
    return {normalize_token(t) for t in content_tokens(text)}


def bridge_verdict(
    user_message: str, results: list[dict] | None
) -> tuple[str, str | None, list[str]]:
    """Deterministic verdict for a generic-word question.

    Returns (verdict, generic_word, subjects):
    - ("no-generic", None, []): the question uses no generic word
      from GENERIC_INSTANCE_MAP — the normal recall rules apply.
    - ("bridge", word, [subject]): exactly ONE live claim (deduped by
      subject) is plausibly a specific instance of the generic word.
    - ("none", word, []): the question uses a generic word but NO live
      claim is an instance of it — the answer is "no record".
    - ("ambiguous", word, [s1, s2,...]): 2+ live claims (distinct
      subjects) are all plausible instances — do NOT pick one.
    Superseded (archived) claims never count: only the live value can
    answer. Fail-soft: any error -> "no-generic" (the static rule in
    the directive still applies)."""
    try:
        generic = None
        for tok in content_tokens(user_message or ""):
            norm = normalize_token(tok)
            if norm in GENERIC_INSTANCE_MAP:
                generic = norm
                break
        if generic is None:
            return ("no-generic", None, [])
        indicators = GENERIC_INSTANCE_MAP[generic]
        subjects: list[str] = []
        for r in results or []:
            if str(r.get("status") or "") == "superseded":
                continue
            if _claim_tokens(r) & indicators:
                subj = str(r.get("subject") or "").strip()
                if subj and subj not in subjects:
                    subjects.append(subj)
        if not subjects:
            return ("none", generic, [])
        if len(subjects) == 1:
            return ("bridge", generic, subjects)
        return ("ambiguous", generic, subjects)
    except Exception:
        return ("no-generic", None, [])


_BRIDGE_SINGLE = (
    "- GENERIC-TERM BRIDGE: the question uses the generic word "
    "'{generic}' and EXACTLY ONE claim is that {generic}: "
    "{subject} — '{claim}'. Answer with that claim: NAME its "
    "original subject ({subject}) and add a short caveat that it "
    "is the only stored {generic} ('if that is the one you mean'). "
    "Do not refuse just because the question's word ('{generic}') "
    "differs from the claim's word."
)
_BRIDGE_AMBIGUOUS = (
    "- GENERIC-TERM BRIDGE: the question uses the generic word "
    "'{generic}' and there are {n} claims that are all a "
    "{generic}: {subjects}. Do NOT pick at random — state the "
    "uncertainty and ask the user which one they mean."
)


# Static system-prompt anchor (official register_system_prompt_section
# surface). SINGLE SOURCE OF TRUTH lives here; __init__.py imports
# this name and registers it, so the anchor the plugin registers is
# exactly the anchor the tests pin. v0.3.12 adds the general->specific
# bridging rule (same rule as _DIRECTIVE_BASE, condensed): the live
# ask-07 refusal happened at the agent layer even though the claim
# was injected, so the rule must also be present in every session
# prompt, not only in the per-turn directive.
SYSTEM_PROMPT_ANCHOR = (
    "[mayo-memory] The vault ~/vault/mayo/ is Mayo's only memory. "
    "Before answering anything about stored user facts / "
    "preferences / goals, call memory_recall. Questions about what "
    "was discussed in past sessions / conversations are NOT "
    "memory_recall business — search those via session search "
    "(observe_session_*). ONLY an explicit user correction "
    "(correction word + a new value) may change a claim via "
    "memory_supersede; a confirmation question "
    '("X, kan?", "Bukankah X?") is NOT a correction — answer from '
    "the stored claims. NEVER void a fact: a supersede with object "
    '"dihapus" / "tidak ada fakta" / "hapus semua klaim" is '
    "REFUSED without an explicit user delete order + confirmation. "
    'Never answer "recorded / updated" before a memory_* tool '
    'returns {"ok": true}. "Ingat ya" / "catat ya" = store via '
    "memory_remember, NOT core_task — a session task is not "
    "cross-session memory and is not read by memory_recall. A "
    "question about the HISTORY of a fact's value (the Indonesian "
    "history markers, or before/previously) is answered from the "
    "live claims AND the archive: call memory_recall with "
    "include_superseded=true, and say which value is in force now "
    "vs before. CONVERSATION history (what was chatted about "
    "yesterday) stays session-search business, not memory_recall. "
    "GENERIC-TERM BRIDGE: if the question uses a generic word "
    "(animal, vehicle, plant, fruit, clothing, etc.) and exactly "
    "ONE stored claim is plausibly a specific instance of that "
    "word (a cat is an animal), answer with that claim — NAME its "
    "original subject + a short caveat that it is the only one "
    "stored — do not refuse just because the question's word "
    "differs from the claim's word. If there is NO candidate at "
    "all, say there is no record, do not invent. If there are TWO "
    "OR MORE equally plausible candidates, state the uncertainty "
    "and ask the user which one. If a needed tool is unavailable "
    "or blocked, do NOT probe other tools repeatedly — answer in "
    "one honest sentence that the tool is unavailable and what is "
    "needed. ATTRIBUTION: if the question is about where a claim "
    "came from (which Facebook group, who wrote it), answer from "
    "the recall result's group/by fields; if incomplete, open the "
    "claim file at `path` and read its evidence — do not conclude "
    "there is no claim about that group just because the claim "
    "text does not name the group."
)

# Injected ONLY on an explicit correction (closing the P0 hole).
# The old single directive told the model to supersede on any
# correction mention — the model over-read leading questions as
# corrections.
_DIRECTIVE_SUPERSEDE = (
    "- EXPLICIT user correction: call memory_supersede ONCE with "
    "that claim's id (object = the new value, reason = the reason, "
    'evidence = "user:direct") BEFORE answering. One call only — '
    "do not call several tools at once for the same correction. "
    'A supersede that voids the fact ("dihapus", "tidak ada '
    'fakta", "hapus semua klaim") is REFUSED by the store without '
    "an explicit user delete order + confirmation — never write "
    "such an object."
)


# Injected ONLY for a history question. Without it the model
# answers a what-colours-was-it-before question from the live claim
# alone and never mentions the archive.
_DIRECTIVE_HISTORY = (
    "- HISTORY QUESTION: claims labelled ARCHIVE are OLD values that "
    "have been replaced — state the value in force NOW (the FACT: "
    "label) AND every distinct ARCHIVE value, and say clearly which "
    "is in force now vs before. Do not answer only from the live "
    "claim, and do not answer only from the archive."
)


def _directive_for(
    user_message: str, stored_claims: list[str] | None, history: bool = False
) -> str:
    directive = _DIRECTIVE_BASE
    if history:
        directive += "\n" + _DIRECTIVE_HISTORY
    if is_explicit_correction(user_message, stored_claims):
        return directive + "\n" + _DIRECTIVE_SUPERSEDE
    return directive


def build_recall_context(
    store,
    user_message: str,
    limit: int = MAX_RESULTS,
    max_chars: int = MAX_CONTEXT_CHARS,
) -> tuple[str | None, list[dict]]:
    """FTS5 recall over the user message -> injected context text.

    Returns (context, results). (None, []) when nothing matches, the
    message has no content words, or recall raises (fail-soft).
    The caller (hook) records the returned ids for the false-done
    guard; it does NOT write anything to the vault.

    History questions (``is_history_question``):
    recall runs with ``include_superseded=True`` and a higher limit,
    and the context lists live claims (FACT) first, then the
    distinct superseded values (ARCHIVE:, newest first). A correction
    is still judged against LIVE claims only: a value that exists
    only in the archive (e.g. "biru" for the bike, live "kuning")
    IS a new value for the live claim.
    """
    try:
        tokens = content_tokens(user_message)
        if not tokens:
            return None, []
        # expand suffixed tokens to their base form so
        # "belajarku"/"targetnya"/"preferensiku" still recall the claim
        # that says "belajar"/"target"/"preferensi".
        # The ORIGINAL content tokens are passed as gate_tokens —
        # the store relevance gate judges the original tokens, not
        # expansion variants (expansion is only for retrieval).
        gate_tokens = list(tokens)
        tokens = expand_query_tokens(tokens)
        history = is_history_question(user_message)
        if history:
            try:
                results = store.recall(
                    " ".join(tokens),
                    limit=10,
                    include_superseded=True,
                    gate_tokens=gate_tokens,
                )
            except TypeError:
                # Old store double without the flag (unit-test compat):
                # fall back to live-only recall.
                results = store.recall(" ".join(tokens), limit=10)
        else:
            try:
                results = store.recall(
                    " ".join(tokens), limit=limit, gate_tokens=gate_tokens
                )
            except TypeError:
                results = store.recall(" ".join(tokens), limit=limit)
        if not results:
            return None, []
        # The live bucket is ONLY draft/confirmed.
        # Previously `status != "superseded"` put deprecated claims
        # in live -> formatted FACT: on the history path (a
        # deprecated house target + test target presented as current
        # facts, measured live). Deprecated now goes to the archive
        # bucket labelled with its original status.
        live = [
            r for r in results if str(r.get("status") or "") in ("draft", "confirmed")
        ]
        archived = [
            r
            for r in results
            if str(r.get("status") or "") in ("superseded", "deprecated")
        ]
        # Dedupe archived values by body (the bike chain repeats
        # colours: merah/biru/kuning appear twice each) keeping the
        # newest occurrence, newest first — the answer lists each
        # past value once.
        seen_bodies: set[str] = set()
        archived_dedup: list[dict] = []
        for r in sorted(
            archived, key=lambda d: str(d.get("updated") or ""), reverse=True
        ):
            body = str(r.get("claim") or "").strip()
            if body and body not in seen_bodies:
                seen_bodies.add(body)
                archived_dedup.append(r)
        lines = ["[mayo-memory] Relevant stored claims:"]
        for r in live:
            lines.append(_format_claim(r))
        for r in archived_dedup:
            lines.append(_format_claim_archived(r))
        # The correction gate compares against LIVE claims only (see
        # docstring): an archived-only value is still a new value.
        live_bodies = [str(r.get("claim") or "") for r in live]
        directive = _directive_for(user_message, live_bodies, history=history)
        # 0.3.12: per-turn bridge verdict (live ask-07). The static
        # rule above tells the model WHAT to do; this line tells it
        # the deterministic verdict FOR THIS TURN, computed from the
        # injected claims — so the model does not have to re-derive
        # "is the cupang the only animal here?" itself (that
        # re-derivation is exactly where it refused live). Verdict is
        # computed over LIVE claims only; archived claims never count.
        verdict, generic, subjects = bridge_verdict(user_message, live)
        if verdict == "bridge" and generic is not None:
            cand = next(
                (r for r in live if str(r.get("subject") or "").strip() == subjects[0]),
                live[0],
            )
            directive += "\n" + _BRIDGE_SINGLE.format(
                generic=generic,
                subject=subjects[0],
                claim=str(cand.get("claim") or "").strip(),
            )
        elif verdict == "ambiguous" and generic is not None:
            directive += "\n" + _BRIDGE_AMBIGUOUS.format(
                generic=generic, n=len(subjects), subjects=", ".join(subjects)
            )
        lines.append(directive)
        text = "\n".join(lines)
        # History answers need the whole chain (live + up to 7 archived
        # generations): the 2500-char cap truncated the archived lines
        # off the end of in testing. History context may use up to
        # 4000 chars (core cap is 10,000); non-history stays at 2500.
        cap = max(max_chars, 4000) if history else max_chars
        if len(text) > cap:
            # Keep the directive whole; truncate claim lines instead.
            head = "\n".join(lines[:-1])
            room = cap - len(directive) - 1
            text = head[:room].rstrip() + "\n" + directive
        return text, results
    except Exception:
        return None, []


# Past-tense / history-recounting markers (misfire maintainer
# hardening 2/3 run): a reply recounting HISTORY ("Sesaat kemudian
# diralat:... dan file diperbarui") uses the same recorded-verbs as a
# false-done claim ("Dicatat. Target diperbarui."), but it describes a
# past event, not a write in this turn. A recorded verb counts as
# recounting only when its own sentence carries a past marker — a bare
# "File diperbarui." with no time marker still fires the footer.
# The sentence above no longer holds on non-memory turns — the
# file exception (_recorded_claims_file_scoped) now covers bare
# file-updated claims there; on remember/correction turns (no file
# referent in the user message) the footer still fires.
# Maintainer live verification: the ever/before/that-day Indonesian
# markers are equally clear past markers; without all three the
# footer misfired on correct history answers.
_RECOUNTING_RE = re.compile(
    r"\b(kemarin|tadi|dulu|sebelumnya|sebelum|pernah|hari\s+itu|awalnya|"
    r"sesaat\s+kemudian|kemudian|"
    r"saat\s+itu|waktu\s+itu|riwayat|diralat|lalu|setelah\s+itu|ketika|"
    r"pada\s+tanggal|tanggal\s+\d|januari|februari|maret|april|mei|juni|"
    r"juli|agustus|september|oktober|november|desember)\b",
    re.IGNORECASE,
)


def _is_sentence_dot(text: str, i: int) -> bool:
    """Is the '.' at i a sentence boundary? No for decimals/times
    ('20.00' — digit.digit) and for dots inside a path/extension
    ('jadwal-latihan.md' — letter.lowercase-letter, the run-4 misfire:
    the sentence was cut to 'md` diperbarui...', losing its marker).
    Yes when the dot ends a sentence: followed by newline/end, or by
    a space whose next non-space char starts a new sentence
    (uppercase, digit, list marker)."""
    if not (0 < i < len(text) - 1 or i == len(text) - 1):
        return False
    if i > 0 and text[i - 1].isdigit() and i + 1 < len(text) and text[i + 1].isdigit():
        return False  # decimal / time
    if i + 1 >= len(text):
        return True
    nxt = text[i + 1]
    if nxt == "\n":
        return True
    if nxt == " ":
        j = i + 2
        while j < len(text) and text[j] == " ":
            j += 1
        if j >= len(text):
            return True
        return text[j].isupper() or text[j].isdigit() or text[j] in "-•*"
    return False


def _sentence_bounds(text: str, pos: int) -> tuple[int, int]:
    """Sentence span around ``pos`` (see _is_sentence_dot). Newlines
    always split."""
    start = 0
    for i in range(pos - 1, -1, -1):
        c = text[i]
        if c == "\n":
            start = i + 1
            break
        if c == "." and _is_sentence_dot(text, i):
            start = i + 1
            break
    end = len(text)
    for i in range(pos, len(text)):
        c = text[i]
        if c == "\n":
            end = i
            break
        if c == "." and _is_sentence_dot(text, i):
            end = i
            break
    return start, end


def _match_is_descriptive(text: str, m: "re.Match[str]") -> bool:
    """A recorded verb inside a 'yang...' relative clause describes
    stored content ('cocok dengan yang dicatat di transkrip', 'file
    yang sudah diperbarui') — it is not a claim that THIS turn wrote
    anything. The run-5 misfire: the footer fired on 'yang
    dicatat di transkrip sesi tersebut'. Bare 'Dicatat.' / 'Sudah
    dicatat' (no 'yang') is still a write claim and still fires."""
    before = text[max(0, m.start() - 24) : m.start()]
    return bool(re.search(r"\byang\s+(sudah\s+)?$", before))


def _match_is_recorded_as(sentence: str, stored_claims: list[str] | None) -> bool:
    """True when the sentence describes something as 'recorded as X'
    (\"dicatat/tercatat sebagai X\") AND X's content tokens all appear
    in one stored claim body (normalized). (maintainer): \"Nama
    monstermu adalah Lulu — dicatat sebagai tanaman monstera di
    balkon, disiram tiap Rabu sore\" describes the CONTENT of a claim
    already stored — it is not a claim that this turn wrote anything.
    Only exempted when the described content is verifiably stored: a
    genuinely new fact (absent from stored_claims) still fires the
    footer, so a false \"Sudah dicatat sebagai...\" for new content is
    still caught."""
    if not stored_claims:
        return False
    m = re.search(
        r"\b(dicatat|tercatat)\b.*?\bsebagai\b\s*(.*)$",
        sentence,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return False
    toks = [normalize_token(t) for t in content_tokens(m.group(2))]
    if not toks:
        return False
    for body in stored_claims:
        body_toks = {normalize_token(t) for t in content_tokens(body or "")}
        if body_toks and all(t in body_toks for t in toks):
            return True
    return False


def _recorded_claims_recounting(
    reply: str, stored_claims: list[str] | None = None
) -> bool:
    """True when EVERY recorded-verb in the reply sits in a sentence
    carrying a past/recounting marker. Mixed replies (one recounting
    sentence + one present-tense 'Dicatat') still fire the footer.
    A section heading directly above the sentence also counts
    ('**Riwayat dari percakapan kemarin:**' + bullet '... file
    diperbarui' — the run-4 shape: the marker lives in the
    heading, not in the bullet itself). A descriptive 'dicatat/
    tercatat sebagai X' whose X matches a stored claim is also
    recounting — see _match_is_recorded_as."""
    text = reply or ""
    found = False
    for m in RECORDED_RE.finditer(text):
        found = True
        if _match_is_descriptive(text, m):
            continue
        start, end = _sentence_bounds(text, m.start())
        sentence = text[start:end]
        # Executor checkpoint, not a memory write (maintainer): a
        # checkpoint sentence using the recorded verb reports the
        # mayo_task_checkpoint tool result, not a claim that a
        # memory_* tool wrote. The memory guard does not judge
        # executor claims; sentences naming a checkpoint are exempt.
        if "checkpoint" in sentence.lower():
            continue
        # Storage-attribution contrast (hardening): a sentence
        # saying a colour is recorded for one subject, not another,
        # explains which subject an ALREADY-stored fact belongs to;
        # it does not claim this turn wrote anything. The pattern is
        # narrow: recorded-verb + not-for in one sentence. Without
        # the not-for part the footer still fires — such a sentence
        # can still be a false write claim.
        if re.search(
            r"tercatat\b.*\bbukan\s+untuk\b", sentence, re.IGNORECASE
        ) or re.search(r"\bbukan\s+untuk\b.*\btercatat\b", sentence, re.IGNORECASE):
            continue
        # Descriptive recorded-as-X (maintainer): describes the
        # content of an already-stored claim — see
        # _match_is_recorded_as (only when X matches a stored claim;
        # new facts still fire the footer).
        if _match_is_recorded_as(sentence, stored_claims):
            continue
        if _RECOUNTING_RE.search(sentence):
            continue
        # Heading context: the non-empty line directly above the
        # sentence, when it labels a history section (ends with ':'
        # or is a markdown heading) and carries a past marker.
        head = text[:start].rstrip("\n")
        prev_line = head.split("\n")[-1] if head else ""
        if _RECOUNTING_RE.search(prev_line) and (
            prev_line.rstrip().endswith(":")
            or prev_line.lstrip().startswith(("#", "**"))
        ):
            continue
        return False
    return found


# Recorded claims that refer to a TASK, not memory.
_TASK_CLAIM_RE = re.compile(
    r"(\btugas\b|\btask\s+t-[0-9a-f]+\b|\bcore_task\b)",
    re.IGNORECASE,
)
_MEMORY_WORD_RE = re.compile(
    r"(\bmemori\b|\bvault\b|\bingat\b)",
    re.IGNORECASE,
)


def _recorded_claims_task_scoped(reply: str) -> bool:
    """True when EVERY recorded-claim sentence in the reply refers
    to a task, not memory: it carries a task marker ("tugas",
    "task t-...", "core_task") and does NOT carry a memory word
    ("memori", "vault", "ingat"). A mixed reply (one task sentence
    + one memory sentence) stays False — its memory claim can still
    be false and the footer must fire. (The footer fired on a task
    recorded claim even though that task really was recorded;
    recording a task is not recording in the vault. Same principle
    as the checkpoint exception in _recorded_claims_recounting: the
    memory guard does not judge executor claims.)"""
    text = reply or ""
    found = False
    for m in RECORDED_RE.finditer(text):
        found = True
        start, end = _sentence_bounds(text, m.start())
        sentence = text[start:end]
        if not _TASK_CLAIM_RE.search(sentence):
            return False
        if _MEMORY_WORD_RE.search(sentence):
            return False
    return found


# Recorded claims that refer to a FILE, not memory.
# File markers are deliberately NARROW: the Indonesian file word /
# "file" / a filename with an extension. The Indonesian words for
# document, note, and archive do NOT count — all three are
# ambiguous with memory/vault (vault claims are themselves stored
# as .md files).
_FILE_CLAIM_RE = re.compile(
    r"(\bberkas\b|\bfile\b|[\w./-]+\.(?:md|txt|json|yaml|yml|toml|py|"
    r"js|ts|tsx|jsx|html|css|csv)\b)",
    re.IGNORECASE,
)


def _file_section_body(text: str, end: int) -> str:
    """Lines after a heading/label sentence (e.g. an
    added/updated heading): up to 5 following non-empty lines,
    stopping at a new markdown heading ('#...'). Used so file
    referents in the bullets under a heading count too — the
    referent lives in the bullet, not in its heading."""
    out = []
    for line in (text[end:] or "").split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            break
        out.append(line)
        if len(out) >= 5:
            break
    return "\n".join(out)


def _recorded_claims_file_scoped(reply: str) -> bool:
    """True when EVERY recorded-claim sentence in the reply refers
    to a file, not memory: it carries a file marker (see
    _FILE_CLAIM_RE) — in the sentence itself, or, when the sentence
    is a heading/label (ends ':' or a markdown heading), in its
    section bullets — and the sentence does NOT carry a memory
    word ("memori", "vault", "ingat"). A mixed reply (one file
    sentence + one memory sentence) stays False — its memory claim
    can still be false and the footer must fire. (The footer fired
    on an added/updated heading even though what was updated was a
    FILE (a successful write_file), not the vault. Updating a file
    is not recording in the vault, and this guard cannot judge it —
    same principle as the task and checkpoint exceptions.)"""
    text = reply or ""
    found = False
    for m in RECORDED_RE.finditer(text):
        found = True
        start, end = _sentence_bounds(text, m.start())
        sentence = text[start:end]
        if _MEMORY_WORD_RE.search(sentence):
            return False
        scope = sentence
        stripped = sentence.strip()
        # A label may be bold-wrapped ("**...:**" — the colon is
        # INSIDE the bold, so the sentence ends "**", not ":").
        label = stripped.rstrip("*").rstrip()
        if label.endswith(":") or stripped.lstrip().startswith("#"):
            scope = sentence + "\n" + _file_section_body(text, end)
        if not _FILE_CLAIM_RE.search(scope):
            return False
    return found


# Recorded claims that refer to a GRANT (access permission), not
# memory. Grant markers are deliberately NARROW: the Indonesian
# permission word / "grant" / operator-approval phrases / a grant
# id "req-N" / access-request phrases. The bare Indonesian approval
# word does NOT count — ambiguous: it can be user approval of a
# fact, not a grant. The note/document/archive words do NOT count
# either — ambiguous with memory/vault (precedent).
_GRANT_CLAIM_RE = re.compile(
    r"(\bizin\b|\bgrant\b|persetujuan\s+operator|"
    r"menunggu\s+persetujuan|req-\d+|permintaan\s+(akses|izin))",
    re.IGNORECASE,
)


def _recorded_claims_grant_scoped(reply: str) -> bool:
    """True when EVERY recorded-claim sentence in the reply refers
    to a grant, not memory: it carries a grant marker (see
    _GRANT_CLAIM_RE) and does NOT carry a memory word ("memori",
    "vault", "ingat"). A mixed reply (one grant sentence + one
    memory sentence) stays False — its memory claim can still be
    false and the footer must fire. (Live misfire: the footer fired
    on a permission-recorded-awaiting-operator reply even though
    the recorded verb pointed at a browser GRANT request that
    really was recorded in grant_requests, not a memory claim.
    Recording a grant is not recording in the vault, and this
    guard cannot judge it — same principle as the task, file, and
    checkpoint exceptions.)"""
    text = reply or ""
    found = False
    for m in RECORDED_RE.finditer(text):
        found = True
        start, end = _sentence_bounds(text, m.start())
        sentence = text[start:end]
        if not _GRANT_CLAIM_RE.search(sentence):
            return False
        if _MEMORY_WORD_RE.search(sentence):
            return False
    return found


def guard_bodies(results: list[dict] | None) -> list[str]:
    """FULL live-only claim sentences for the false-done guard.

    store.recall returns ``claim`` = the object only; the guard
    compares user-message tokens with the claim body, so the object
    alone never matches and the restatement exception died live.
    Reconstruct the sentence from subject + relation + object.
    Archived claims are excluded: restating an old (superseded)
    value is not a justification for a recorded claim — the live
    value is the one in force.
    """
    out: list[str] = []
    for r in results or []:
        if str(r.get("status") or "") == "superseded":
            continue
        body = " ".join(
            p
            for p in (
                str(r.get("subject") or ""),
                str(r.get("relation") or ""),
                str(r.get("claim") or ""),
            )
            if p
        ).strip()
        if body:
            out.append(body)
    return out


def false_done_rewrite(
    reply: str,
    user_message: str,
    injected: bool,
    write_called: bool,
    stored_claims: list[str] | None = None,
) -> str | None:
    """Layer 3: kill a false 'dicatat'.

    Returns the reply + an honest correction footer when the reply
    claims a fact was recorded but no memory_* write tool ran this
    turn AND the turn was about memory (injected claims, or a
    correction / new-fact cue in the user message). Otherwise None
    (reply unchanged). The footer preserves the rest of the reply
    instead of replacing it, and states plainly that nothing was
    recorded.

    Two honest turns must NOT get the footer (hardening, v0.3.2):
    (a) the reply negates the write ("Tidak bisa dicatat") — it never
    claimed success; (b) the user restated an already-stored fact
    (``stored_claims`` bodies, session scope since) — "sudah
    tercatat" is then true, the correct outcome is a dedupe NOOP.
    (c) v0.3.3: the reply recounts history in the past tense
    ("Sesaat kemudian diralat:... dan file diperbarui") — the recorded
    verb describes a past event, not a write in this turn.
    (d): one sentence of the reply restates an already-stored
    claim (session scope) — "sudah dicatat" is then true even though
    no write ran THIS turn (live, msg 29901).
    """
    if write_called:
        return None
    # Battery finding: storage-claim paraphrases outside the
    # RECORDED_RE word patterns (holding-it-in-memory / will-not-
    # forget phrasing) slipped past the footer on explicit remember
    # turns. The memory-hold pattern is judged ONLY on an explicit
    # remember request — on other turns such a sentence can be an
    # honest description of conversation context.
    _hold_claim = bool(
        reply
        and is_remember_request(user_message or "")
        and _MEMORY_HOLD_RE.search(reply)
        and not re.search(
            r"\b(belum|tidak|tak|nggak|gagal)\b[^.]{0,40}"
            r"(tersimpan|tercatat|dicatat|simpan|catat)",
            reply,
            re.IGNORECASE,
        )
    )
    if not reply or not (RECORDED_RE.search(reply) or _hold_claim):
        return None
    if not (
        injected
        or CORRECTION_RE.search(user_message or "")
        or MEMORY_CUE_RE.search(user_message or "")
    ):
        return None
    if _recorded_claims_negated(reply):
        return None
    if _restates_stored_claim(user_message, stored_claims):
        return None
    if _recorded_claims_recounting(reply, stored_claims):
        return None
    # One reply sentence restates one stored claim (session scope)
    # — the recorded claim is then TRUE even though no write ran
    # this turn (live misfire). A correction with a new value still
    # fails the subset test and still fires.
    if _reply_restates_stored_claim(reply, stored_claims):
        return None
    # Recorded claims referring to a TASK (not memory) on a turn
    # that is NOT a memory-storage request. Recording a task
    # (core_task / executor task) is NOT recording in the vault, and
    # this guard cannot judge it (same principle as the checkpoint
    # exception in _recorded_claims_recounting). The exception holds
    # ONLY when this turn is not about memory: an explicit remember
    # request (a noted-as-active-task reply STILL gets the footer)
    # or an explicit correction still fires. The detector used is
    # deliberately the STRICT one (is_remember_request +
    # is_explicit_correction), not the broad MEMORY_CUE_RE — a
    # note-as-recurring-task phrase contains the note verb but is
    # not a fact-storage request (see the REMEMBER_REQUEST_RE
    # comment).
    if _recorded_claims_task_scoped(reply) and not (
        is_remember_request(user_message or "")
        or is_explicit_correction(user_message or "", stored_claims)
    ):
        return None
    # Recorded claims referring to a FILE (not memory) on a turn
    # that is NOT a memory-storage request. Updating a file
    # (write_file) is NOT recording in the vault, and this guard
    # cannot judge it (same principle as the task and checkpoint
    # exceptions). The exception holds ONLY when this turn is not
    # about memory: an explicit remember request still fires. An
    # explicit correction blocks ONLY when the user message does not
    # itself carry a file referent — an update-the-file request is
    # a FILE update request, not a fact-value correction, even
    # though is_explicit_correction classifies it as a correction
    # (update verb + new file tokens vs the stored claims); without
    # this exception the most natural replica still got the footer.
    # Price paid: a correction-plus-update-file-X.md message with a
    # false file claim also passes (referent risk).
    if _recorded_claims_file_scoped(reply) and not (
        is_remember_request(user_message or "")
        or (
            is_explicit_correction(user_message or "", stored_claims)
            and not _FILE_CLAIM_RE.search(user_message or "")
        )
    ):
        return None
    # Recorded claims referring to a GRANT (access permission, not
    # memory) on a turn that is NOT a memory-storage request — live
    # misfire. Recording a grant (grant_requests) is NOT recording
    # in the vault, and this guard cannot judge it (same principle
    # as the task, file, and checkpoint exceptions). The exception
    # holds ONLY when this turn is not about memory: an explicit
    # remember request still fires. An explicit correction blocks
    # ONLY when the user message does not itself carry a grant
    # referent — an update-the-browser-permission request is a
    # PERMISSION update request, not a fact-value correction, even
    # though is_explicit_correction classifies it as a correction
    # (update verb + new token); the same referent-aware nuance as
    # the file case. Price paid: a correction-plus-update-grant
    # message with a false grant claim also passes (referent risk).
    if _recorded_claims_grant_scoped(reply) and not (
        is_remember_request(user_message or "")
        or (
            is_explicit_correction(user_message or "", stored_claims)
            and not _GRANT_CLAIM_RE.search(user_message or "")
        )
    ):
        return None
    # An explicit remember request answered with a storage claim
    # but no memory_* write at all gets a footer naming the request
    # directly — the generic footer proved unclear live, where the
    # agent rationalised a session task as recorded.
    if is_remember_request(user_message or ""):
        footer = (
            "\n\n[Koreksi jujur dari mayo-memory: the remember "
            "request above was NOT saved — no memory_* tool ran this "
            "turn, so that fact is not in cross-session memory. What "
            "is stored only as a session task canNOT be found by "
            "memory_recall in another session. Repeat it, stating "
            "the fact, so Mayo stores it via memory_remember.]"
        )
        return reply + footer
    footer = (
        "\n\n[Koreksi jujur dari mayo-memory: the recorded / "
        "updated claim above did NOT happen — no storage ran this "
        "turn, so that fact is not recorded in the vault. Repeat "
        "it, stating the fact, so Mayo stores it via the memory_* "
        "tools.]"
    )
    return reply + footer


class TurnTracker:
    """Per-turn memory state, in-process only, keyed by
    (session_id, turn_id). ``pre_llm_call`` opens a turn,
    ``pre_tool_call`` marks a write, ``transform_llm_output`` reads
    it. Bounded (oldest entries dropped) so a long-lived gateway
    process cannot grow it without limit. Never raises.

    injected claim bodies are ALSO accumulated PER SESSION
    (``session_claims``) so the false-done guard can tell a reply
    restating a claim stored in an EARLIER turn (live, msg 29901)
    from a false-done lie. Bounded: max 50 bodies per session, max
    50 sessions; oldest dropped. This is NOT a session-scoped write
    flag (rejected Opsi A): only the claim BODIES travel across
    turns, and the reply must still restate one of them
    token-for-token — a NEW false value in a later turn still fires
    the footer."""

    MAX_ENTRIES = 100
    MAX_SESSION_CLAIMS = 50
    MAX_SESSIONS = 50

    def __init__(self):
        self._turns: dict[tuple[str, str], dict] = {}
        self._order: list[tuple[str, str]] = []
        self._session_claims: dict[str, list[str]] = {}
        self._session_order: list[str] = []

    def begin(
        self,
        session_id: str,
        turn_id: str,
        user_message: str,
        injected_ids: list[str],
        injected_claims: list[str] | None = None,
    ) -> None:
        try:
            key = (session_id or "", turn_id or "")
            self._turns[key] = {
                "user_message": user_message or "",
                "injected_ids": list(injected_ids or []),
                # Bodies of the injected claims (v0.3.2): the false-done
                # guard needs them to tell a NOOP restatement ("sudah
                # tercatat" is true) from a false-done lie.
                "injected_claims": list(injected_claims or []),
                "write_called": False,
                # resume note already attached to this turn's
                # memory_recall result (transform_tool_result) —
                # once per turn, do not attach again.
                "resume_note_sent": False,
            }
            if key in self._order:
                self._order.remove(key)
            self._order.append(key)
            while len(self._order) > self.MAX_ENTRIES:
                self._turns.pop(self._order.pop(0), None)
            # accumulate injected claim bodies per session (bounded,
            # deduped, oldest dropped) — later turns need these
            # bodies even after their entry is evicted from _turns.
            sid_key = session_id or ""
            bodies = self._session_claims.setdefault(sid_key, [])
            if sid_key not in self._session_order:
                self._session_order.append(sid_key)
                while len(self._session_order) > self.MAX_SESSIONS:
                    self._session_claims.pop(self._session_order.pop(0), None)
            for body in injected_claims or []:
                if body and body not in bodies:
                    bodies.append(body)
            while len(bodies) > self.MAX_SESSION_CLAIMS:
                bodies.pop(0)
        except Exception:
            pass

    def mark_write(self, session_id: str, turn_id: str) -> None:
        try:
            key = (session_id or "", turn_id or "")
            entry = self._turns.get(key)
            if entry is None:
                # turn_id may be absent on the pre_tool_call path:
                # fall back to the newest turn of this session.
                for k in reversed(self._order):
                    if k[0] == (session_id or ""):
                        entry = self._turns[k]
                        break
            if entry is not None:
                entry["write_called"] = True
        except Exception:
            pass

    def mark_resume_note(self, session_id: str, turn_id: str) -> bool:
        """Mark the resume note as attached to this turn's recall
        result. True when this is the FIRST attachment (call once
        per turn); False when already attached (or the turn is
        unknown) — the caller must stay silent. Falls back to the
        newest turn of the same session, like mark_write."""
        try:
            entry = self.get(session_id, turn_id)
            if entry is None or entry.get("resume_note_sent"):
                return False
            entry["resume_note_sent"] = True
            return True
        except Exception:
            return False

    def session_claims(self, session_id: str) -> list[str]:
        """Injected claim bodies in this session, all turns so far.
        A copy — callers must not mutate tracker state. [] when the
        session is unknown. Never raises."""
        try:
            return list(self._session_claims.get(session_id or "", []))
        except Exception:
            return []

    def get(self, session_id: str, turn_id: str) -> dict | None:
        try:
            entry = self._turns.get((session_id or "", turn_id or ""))
            if entry is not None:
                return entry
            for k in reversed(self._order):
                if k[0] == (session_id or ""):
                    return self._turns[k]
            return None
        except Exception:
            return None

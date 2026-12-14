"""Cross-session resume: pure, reads state only.

Recovery is keyed by topic first; "last session" is used only when
explicitly requested, because defaulting to it targets the wrong task
whenever sessions interleave. Candidates older than 24 hours are
stale. There is no automatic resume: the agent or the user asks, and
the objective is matched before anything is adopted or closed.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from . import store

# Resume staleness limit: 24 hours. Reasoning in module docstring.
RESUME_MAX_AGE_S = 24 * 3600

# Topic key length (characters) — enough to tell topics apart.
MAX_TOPIC_CHARS = 120

# Minimum token-coverage threshold for find. Reasoning (evidence in
# tests/test_r10_resume.py + REPORT): 0.5 REJECTED — a cooking-
# schedule query (1/2) and a Bali family-holiday query with no Bali
# task (2/3) would resume wrongly; 1.0 REJECTED — one new agent
# word (6/7) would fail pointlessly. 0.75 accepts 3/4, 6/7, 1.0 and
# rejects 1/2, 2/3. Rejection is fail-safe: the agent asks instead
# of resuming the wrong task.
TOKEN_MIN_COVERAGE = 0.75

# Fresh near-miss rescue floor (see module docstring). NOT a new
# threshold: a candidate below 0.75 may only win IF a winner >= 0.75
# already exists (a collision). The 0.5 coverage floor + >= 2
# matched tokens blocks the fail-safe cases (1/2, and 2/3 without
# the distinguishing token when alone); the one-token margin is
# computed in ``_pick_winner`` from matched counts (integers), not
# from coverage floats.
RESCUE_MIN_COVERAGE = 0.5
RESCUE_MIN_MATCHED = 2

# Resume SUGGESTION gate (pre_llm_call nudge, NOT the find
# threshold). Reasoning (evidence in tests/test_r12_resume.py +
# REPORT): a RAW user message is far longer + noisier than the
# agent's own distilled topic — test session vs task only
# 10/21 = 0.476, test-session follow-up vs task only 11/16 = 0.688
# — both below the 0.75 find decision threshold, even though the
# agent-distilled topic scores 1.0. A suggestion using the find
# threshold would never fire for messages like the test session's —
# exactly the case it must help. A suggestion is NOT a decision: it
# is one line of text naming a candidate; the agent still verifies
# via its own ``core_resume find`` (0.75) before resuming. So its
# gate may be looser — BUT the >= 3 matched content-token floor
# blocks the fail-safe cases (1/2 and 2/3 — only 1-2 matched tokens
# each) so the suggestion does not name the wrong session. Ranking
# is the SAME as find (coverage, matched, substring, newest).
NUDGE_MIN_COVERAGE = 0.40
NUDGE_MIN_MATCHED = 3

# Words with no topic load: Indonesian function words + resume
# filler. The Indonesian word for "plan" is on the list on purpose
# — it appears in many task summaries, so as a content token it is
# not topic evidence; the word for "task" is also generic in this
# corpus (with no other topic -> nothing to match, the agent asks).
# Topic nouns (day, week, work, user, in Indonesian) are
# DELIBERATELY not stopwords: "day" is part of a duration, and
# dropping "work" would make a work schedule match a running
# schedule (1/1).
STOPWORDS = frozenset(
    {
        "yang",
        "di",
        "ke",
        "dari",
        "dan",
        "atau",
        "untuk",
        "dengan",
        "pada",
        "dalam",
        "sampai",
        "selesai",
        "selesaikan",
        "tadi",
        "kemarin",
        "nanti",
        "lagi",
        "sudah",
        "belum",
        "mau",
        "minta",
        "tolong",
        "coba",
        "lanjutkan",
        "lanjut",
        "teruskan",
        "rencana",
        "tugas",
        "ini",
        "itu",
        "ada",
        "saya",
        "aku",
        "gw",
        "gue",
        "kamu",
        "dia",
        "mereka",
        "kita",
        "kami",
        "dong",
        "sih",
        "aja",
        "saja",
        "banget",
        "sekali",
        "bisa",
        "akan",
        "kalau",
        "jika",
        "biar",
        "supaya",
        "agar",
        "tentang",
        "soal",
        "selama",
        "sebelum",
        "sesudah",
        "setelah",
        "ketika",
        "saat",
        "oleh",
        "antara",
        "juga",
        "hanya",
        "sangat",
        "lebih",
        "kurang",
        "paling",
        "semua",
        "setiap",
        "tiap",
        "para",
        "sang",
        "si",
        "kah",
        "lah",
        "pun",
        "kok",
        "nih",
        "deh",
        "ya",
        "nggak",
        "tidak",
        "bukan",
        "jangan",
        "harus",
        "perlu",
        "masih",
        "baru",
        "lama",
        "dulu",
        "sekarang",
        "besok",
    }
)

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


def normalize_topic(text: str) -> str:
    """Normalize a topic key: lowercase, no punctuation, single spaces,
    cut to 120 characters. Deterministic; two writings of the same
    topic ("Research X", " research x!") become one key."""
    text = (text or "").strip().lower()
    text = _PUNCT_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    return text[:MAX_TOPIC_CHARS]


def _normalized_full(text: str) -> str:
    """Like ``normalize_topic`` but WITHOUT the 120-character cut —
    for tokenization. A long task would be beheaded mid-way by the
    120-character key (the task tail would vanish from its tokens)."""
    text = (text or "").strip().lower()
    text = _PUNCT_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def _stem_token(tok: str) -> str:
    """Strip Indonesian possessive suffixes -ku/-mu/-nya (my/your/the
    forms). Only when the remaining stem is >= 4 letters — short
    words stay whole. No verb stemming (me-/di-/ber- prefixes) —
    beyond live-evidence needs; prefixed vs bare verb forms still
    do not match (a known limit)."""
    for suf in ("nya", "ku", "mu"):
        if tok.endswith(suf) and len(tok) - len(suf) >= 4:
            return tok[: -len(suf)]
    return tok


def tokenize_topic(text: str) -> list[str]:
    """Content tokens of a topic/task: full normalization, possessive
    stemming, stopwords dropped, dedup preserving order. Numbers
    are kept ("4" distinguishes a 4-day holiday from 3-day
    camping). A stopword-only query -> [] (nothing to match —
    ``find`` returns None; do not guess)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in _normalized_full(text).split():
        tok = _stem_token(raw)
        if not tok or tok in STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
    return out


def token_match(query_tokens, task_tokens) -> tuple[int, int, float]:
    """Query-token coverage inside task tokens: (matched, query total,
    coverage). Empty query -> (0, 0, 0.0). Not Jaccard: the task is
    far longer than the query, so the denominator is the query — a
    long task must not be punished for having many other words."""
    query = set(query_tokens)
    if not query:
        return 0, 0, 0.0
    matched = len(query & set(task_tokens))
    return matched, len(query), matched / len(query)


def _resumable_shape(state: dict[str, Any]) -> bool:
    """Resume-candidate shape (ignoring age): non-empty task + a
    running phase, OR waiting-IDLE.

    Reasoning: IDLE alone cannot distinguish "waiting for the
    user's answer" (task ACTIVE, must be resumable) from "no work"
    (finished session, must not be resurrected). The marker is
    ``waiting_for_user``, maintained by ``core._persist`` and
    ``core.set_task``: True when a session enters IDLE from a work
    phase with a non-empty task, OR the first task is recorded
    while already IDLE (a gap case). Used by ``_eligible`` and
    ``list_stale`` so both agree on the same shape.
    """
    if not str(state.get("task", "")).strip():
        return False
    if str(state.get("phase", "IDLE")) != "IDLE":
        return True
    return bool(state.get("waiting_for_user", False))


def _eligible(state: dict[str, Any], now: float, max_age_s: int) -> bool:
    """Resume candidate: resumable shape + not yet stale."""
    if not _resumable_shape(state):
        return False
    updated = state.get("updated_at")
    if not isinstance(updated, (int, float)):
        return False
    return 0 <= now - float(updated) <= max_age_s


def _row(session_id: str, state: dict[str, Any], now: float) -> dict[str, Any]:
    """One candidate row (same shape for eligible and stale).

    The row carries ``work_files`` (absolute paths of the source
    session's work files, from its own state): find/resume/list now
    return those paths to the agent, so session B continues the
    SAME files instead of writing new ones. No files -> [].
    """
    return {
        "session_id": session_id,
        "phase": str(state.get("phase", "IDLE")),
        "waiting_for_user": bool(state.get("waiting_for_user", False)),
        "task": str(state.get("task", "")),
        "lessons": str(state.get("lessons", "")),
        "work_files": store.clean_work_files(state.get("work_files")),
        "updated_at": float(state.get("updated_at", 0.0)),
        "age_s": now - float(state.get("updated_at", 0.0)),
    }


def list_candidates(
    base: Path,
    now: float | None = None,
    max_age_s: int = RESUME_MAX_AGE_S,
    exclude_session_id: str = "",
) -> list[dict[str, Any]]:
    """All qualifying resume candidates, newest first.

    W-A/14 (live finding): ``exclude_session_id`` removes one
    session from the list — the caller must not find ITSELF as a
    candidate (find returned its own session at 1.0 because it was
    newest, then "resumed" from itself — a dead end wasting a
    round). Default "" = no exclusion (old callers unchanged).
    """
    now = time.time() if now is None else now
    out: list[dict[str, Any]] = []
    for session_id, state in store.list_states(base):
        if exclude_session_id and session_id == exclude_session_id:
            continue
        if not _eligible(state, now, max_age_s):
            continue
        out.append(_row(session_id, state, now))
    out.sort(key=lambda c: c["updated_at"], reverse=True)
    return out


def list_stale(
    base: Path, now: float | None = None, max_age_s: int = RESUME_MAX_AGE_S
) -> list[dict[str, Any]]:
    """Candidates that are ALREADY stale: resumable shape + non-empty
    task, but age past the staleness limit (``age_s > max_age_s``).

    Reasoning: ``find`` returns the same None whether there is no
    candidate at all or a candidate exists but is stale — the
    maintainer cannot tell the two apart from ``find`` alone. This
    list makes stale candidates OBSERVABLE: a session seen here
    AFTER previously being seen in ``list_candidates`` (aging
    naturally past 24 hours), with ``find`` for its topic returning
    None. Read-only — writes no state, changes no ``updated_at``.
    """
    now = time.time() if now is None else now
    out: list[dict[str, Any]] = []
    for session_id, state in store.list_states(base):
        if not _resumable_shape(state):
            continue
        updated = state.get("updated_at")
        if not isinstance(updated, (int, float)):
            continue
        if now - float(updated) <= max_age_s:
            continue
        out.append(_row(session_id, state, now))
    out.sort(key=lambda c: c["updated_at"], reverse=True)
    return out


# DETAIL tokens (W-A/15): numbers + money/size units — measurement,
# not topic identity. Only tokens like these may be trimmed from a
# query tail by ``_find_trimmed``; object nouns (city, ingredient,
# activity) must NOT be trimmed.
DETAIL_TOKENS = frozenset(
    {
        "juta",
        "ribu",
        "rupiah",
        "rp",
        "meter",
        "cm",
        "mm",
        "km",
        "kg",
        "gram",
        "liter",
        "ml",
        "pcs",
    }
)


def _is_detail_token(tok: str) -> bool:
    """True if the token is a measurement detail (number / unit)."""
    if any(ch.isdigit() for ch in tok):
        return True
    return tok in DETAIL_TOKENS


def _find_trimmed(candidates, query_tokens, max_drop: int = 2):
    """Find a winner over a trimmed query (W-A/15, see module docstring).

    Tries dropping 1 then 2 query-TAIL tokens (fewest first) — ONLY
    when those tail tokens are detail (``_is_detail_token``); a
    non-detail tail stops the attempt (a bigger drop would include
    that token too). Each variant must pass the find gate (coverage
    >= ``TOKEN_MIN_COVERAGE``) AND the >= 3 matched content-token
    floor (fail-safe guard — see module docstring). Returns
    ``(best_tuple, rescued, dropped_tokens)`` like ``_pick_winner``
    plus the dropped-token list, or None if no variant passes.
    ``candidates`` = ``list_candidates`` rows.
    """
    for drop in range(1, max_drop + 1):
        dropped = query_tokens[len(query_tokens) - drop :]
        if not all(_is_detail_token(t) for t in dropped):
            break
        trimmed = query_tokens[:-drop]
        if len(trimmed) < 3:
            continue
        key = normalize_topic(" ".join(trimmed))
        scored: list[tuple[float, int, int, float, dict[str, Any]]] = []
        for cand in candidates:
            matched, _total, coverage = token_match(
                trimmed, tokenize_topic(cand["task"])
            )
            task_key = normalize_topic(cand["task"])
            substring = 1 if (key in task_key or task_key in key) else 0
            scored.append((coverage, matched, substring, cand["updated_at"], cand))
        passed = [s for s in scored if s[0] >= TOKEN_MIN_COVERAGE and s[1] >= 3]
        if not passed:
            continue
        best, rescued = _pick_winner(scored, passed)
        return best, rescued, query_tokens[len(trimmed) :]
    return None


def _pick_winner(scored, passed):
    """Pick the winner from already-scored candidates.

    ``scored`` = all eligible candidates, each entry ``(coverage,
    matched, substring, updated_at, row)``; ``passed`` = the subset
    that passed the gate (find: coverage >= ``TOKEN_MIN_COVERAGE``;
    suggest: coverage >= ``NUDGE_MIN_COVERAGE`` and matched >=
    ``NUDGE_MIN_MATCHED``). Returns ``(winner, rescued)``.

    Normal: winner = max(``passed``) with the old key (coverage,
    matched, substring, newest). Fresh near-miss rescue: if a
    candidate in ``scored`` has coverage >= ``RESCUE_MIN_COVERAGE``,
    matched >= ``RESCUE_MIN_MATCHED``, loses by EXACTLY ONE token
    to the winner (``winner_matched - 1 <= matched <
    winner_matched`` — strictly below, so a 1.0-vs-1.0 tie is still
    decided by substring, not seized by freshness), AND is strictly
    newer than the winner — the newest such candidate seizes the
    win (``rescued=True``). Reasoning + limits in module docstring.
    The rescue pool is ONLY waiting-IDLE sessions (``phase ==
    "IDLE"`` AND ``waiting_for_user`` — carried by candidate row
    ``s[4]``): a badly summarized work-phase session (COLLECT/...)
    is NOT a waiting session, so promoting it as "the one to
    resume" contradicts waiting semantics (a stale COLLECT seized
    over a 1.0 waiting-IDLE in one control case). The NORMAL win
    path is untouched by this filter: work-phase sessions can
    still win on their own merit (gate + ranking); they just
    cannot SEIZE via token-fresh.
    Rescue NEVER seizes from a 1.0 winner: if ``best[0] >= 1.0``,
    return ``(best, False)`` immediately, before building the pool
    (live misfire: a 0.857 token-fresh candidate seized from a 1.0
    one because it lost by exactly 1 token — the task-DISTINGUISHING
    token, not a paraphrase trace). Reasoning: if one candidate
    matches ALL query tokens, the query is already fully answered.
    Conscious casualty: the original trigger case (0.667 seizing
    from 1.0 because a word was paraphrased) will not happen again
    — it was offline analysis only, never observed seizing
    correctly live, while EVERY correct live seizure had a winner
    < 1.0 and is preserved. Without ``passed`` the caller must
    already have returned None — rescue never creates a match from
    nothing.
    """
    best = max(passed, key=lambda s: (s[0], s[1], s[2], s[3]))
    #  a 1.0 winner is NEVER seized from — return
    # immediately, before building the rescue pool.
    if best[0] >= 1.0:
        return best, False
    pool = [
        s
        for s in scored
        if s[0] >= RESCUE_MIN_COVERAGE
        and s[1] >= RESCUE_MIN_MATCHED
        and s[1] >= best[1] - 1
        and s[1] < best[1]
        and s[3] > best[3]
        #  rescue pool is ONLY waiting-IDLE.
        # s[4] = the _row candidate row (phase + waiting_for_user).
        and s[4]["phase"] == "IDLE"
        and s[4]["waiting_for_user"]
    ]
    if not pool:
        return best, False
    rescued = max(pool, key=lambda s: (s[3], s[0], s[1], s[2]))
    return rescued, True


def find_resume(
    base: Path,
    topic: str = "",
    mode: str = "topic",
    now: float | None = None,
    max_age_s: int = RESUME_MAX_AGE_S,
    exclude_session_id: str = "",
) -> dict[str, Any] | None:
    """Find a resume candidate.

    - ``mode="topic"`` (default): (1) exact (same normalized key) —
      the old path, kept; (2) token-based: query content-token
      coverage in the task >= ``TOKEN_MIN_COVERAGE``; ranking:
      coverage, then matched-token count, then substring
      (tie-breaker — every substring implies 1.0 coverage, so this
      is not a fallback), then newest — WITH fresh near-miss
      rescue: if a winner >= 0.75 AND < 1.0 already exists (a 1.0
      winner is never seized from), a fresh candidate losing by
      only one token may seize (``_pick_winner``); its
      ``match_method`` is "token-fresh". No topic / no content
      tokens -> None (do not guess). The result carries
      ``match_score`` + ``match_method`` ("exact" / "token" /
      "token-fresh").
    - ``mode="latest"``: newest candidate whatever the topic
      (explicit); ``match_score`` None, ``match_method`` "latest".
    - Anything else -> None.
    - ``exclude_session_id`` (W-A/14): this session is removed from
      the candidates — the caller must not find itself (live
      finding: find returned its own session at 1.0 because it was
      newest). Default "" = no exclusion.
    """
    now = time.time() if now is None else now
    candidates = list_candidates(
        base, now=now, max_age_s=max_age_s, exclude_session_id=exclude_session_id
    )
    if not candidates:
        return None
    if mode == "latest":
        row = dict(candidates[0])
        row["match_score"] = None
        row["match_method"] = "latest"
        return row
    if mode != "topic":
        return None
    key = normalize_topic(topic)
    if not key:
        return None
    for cand in candidates:
        if normalize_topic(cand["task"]) == key:
            row = dict(cand)
            row["match_score"] = 1.0
            row["match_method"] = "exact"
            return row
    query_tokens = tokenize_topic(topic)
    if not query_tokens:
        return None
    scored: list[tuple[float, int, int, float, dict[str, Any]]] = []
    for cand in candidates:
        matched, _total, coverage = token_match(
            query_tokens, tokenize_topic(cand["task"])
        )
        task_key = normalize_topic(cand["task"])
        substring = 1 if (key in task_key or task_key in key) else 0
        scored.append((coverage, matched, substring, cand["updated_at"], cand))
    passed = [s for s in scored if s[0] >= TOKEN_MIN_COVERAGE]
    if not passed:
        # W-A/15 — detail-tail trimming: normal path empty -> try
        # dropping up to 2 DETAIL tail tokens (numbers / units);
        # passes only with the 0.75 gate + matched >= 3 (fail-safe
        # intact). No passing variant -> None as before (no closest
        # here — closest is handled by the caller in tools.py).
        trim = _find_trimmed(candidates, query_tokens)
        if trim is None:
            return None
        (coverage, _matched, _substring, _updated, best), _rescued, dropped = trim
        row = dict(best)
        row["match_score"] = round(coverage, 3)
        row["match_method"] = "token-trimmed"
        row["dropped_tokens"] = list(dropped)
        return row
    (coverage, _matched, _substring, _updated, best), rescued = _pick_winner(
        scored, passed
    )
    row = dict(best)
    row["match_score"] = round(coverage, 3)
    row["match_method"] = "token-fresh" if rescued else "token"
    return row


def suggest_resume(
    base: Path,
    topic: str = "",
    now: float | None = None,
    max_age_s: int = RESUME_MAX_AGE_S,
    exclude_session_id: str = "",
) -> dict[str, Any] | None:
    """SUGGESTED resume candidate for the pre_llm_call nudge.

    Same candidates as ``find_resume`` (resumable shape + not stale
    — ``list_candidates``), but the looser SUGGESTION gate: coverage
    >= ``NUDGE_MIN_COVERAGE`` AND matched >= ``NUDGE_MIN_MATCHED``
    content tokens; ranking same as find (coverage, matched,
    substring, newest). The result carries ``match_score``
    (coverage) + ``match_method="suggest"`` — not "token", so traces
    distinguish a suggestion from a find decision. Ranking is the
    SAME as find, including fresh near-miss rescue
    (``match_method="suggest-fresh"`` when rescue fires).

    A suggestion is NOT a decision: a raw user message (long,
    noisy, containing answer choices + verbs + file names) never
    reaches the 0.75 find threshold for the right task (test
    session: 0.476; test-session follow-up: 0.688 — both below
    0.75, even though the agent-distilled topic scores 1.0). A
    nudge using the find threshold would never fire for such
    messages. Only the nudge hook uses the suggestion — the agent
    still verifies via its own ``core_resume find`` before
    resuming. No topic / no content tokens -> None (do not guess).
    """
    now = time.time() if now is None else now
    candidates = list_candidates(
        base, now=now, max_age_s=max_age_s, exclude_session_id=exclude_session_id
    )
    if not candidates:
        return None
    query_tokens = tokenize_topic(topic)
    if not query_tokens:
        return None
    key = normalize_topic(topic)
    scored: list[tuple[float, int, int, float, dict[str, Any]]] = []
    for cand in candidates:
        matched, _total, coverage = token_match(
            query_tokens, tokenize_topic(cand["task"])
        )
        task_key = normalize_topic(cand["task"])
        substring = 1 if (key in task_key or task_key in key) else 0
        scored.append((coverage, matched, substring, cand["updated_at"], cand))
    passed = [
        s for s in scored if s[0] >= NUDGE_MIN_COVERAGE and s[1] >= NUDGE_MIN_MATCHED
    ]
    if not passed:
        return None
    (coverage, _matched, _substring, _updated, best), rescued = _pick_winner(
        scored, passed
    )
    row = dict(best)
    row["match_score"] = round(coverage, 3)
    row["match_method"] = "suggest-fresh" if rescued else "suggest"
    return row


__all__ = [
    "RESUME_MAX_AGE_S",
    "MAX_TOPIC_CHARS",
    "TOKEN_MIN_COVERAGE",
    "RESCUE_MIN_COVERAGE",
    "RESCUE_MIN_MATCHED",
    "NUDGE_MIN_COVERAGE",
    "NUDGE_MIN_MATCHED",
    "STOPWORDS",
    "normalize_topic",
    "tokenize_topic",
    "token_match",
    "list_candidates",
    "list_stale",
    "find_resume",
    "suggest_resume",
]

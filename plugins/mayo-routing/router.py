"""Deterministic skill routing.

The pattern follows hermes-skill-router (xXLODXx, MIT) in shape, not
by copying code; this implementation is written from scratch and does
not install or load that upstream. The core pattern used here:

- deterministic routing: a topic matrix plus skill
  name/tag/description evidence, whole-token matching (never
  substring), and a candidate budget of 3-6;
- per-session topic-change detection: injection repeats only when
  the topic changes, so a same-topic follow-up costs zero tokens;
- a JSONL audit of every dispatch decision, with no user message
  content and no raw session id;
- routing before the model call (``pre_llm_call`` hook): one line
  per matching skill, and no injection at all when nothing matches.

Deliberate simplifications compared with a fuller router:
- no first-turn fallback hint: no match means no injection;
- no context rescue, no learning engine, no dashboard;
- no subword/stem evidence: name/tag/description/matrix only,
  precision first, because Indonesian stemming is a substring trap
  (``bahas`` inside ``bahasa``);
- the catalog is read from profile skill directories plus bundled
  plugin skills (SKILL.md frontmatter), not from a host-resolved
  skill list.

Hard principle: routing only names a skill. It grants no permission,
relaxes no confirmation requirement of the target skill, and calls
no tool. The target skill's own confirmation requirements (delete,
rewrite history, force, and the like) apply unchanged.

Stdlib only. No model calls. No similarity threshold.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "0.1.4"

# Allowlisted catalog only: only Mayo skills may become routing
# candidates. A non-Mayo skill is never injected, however strong its
# tag/description evidence. The explicit allowlist holds the seven
# Mayo skills, including mayo-social-search: without a corpus topic
# in the matrix and a place on this list, a "what is saved in the
# corpus" question can never route to corpus search and falls back to
# memory recall instead. Typo tolerance (one-letter
# insert/delete/transpose, no substitution), the meta-routing
# patterns, the keyword vocabulary, and the evidence drop rules are
# documented in matrix.md.
MAYO_ALLOWLIST = frozenset(
    {
        "mayo-memory-discipline",
        "mayo-session-search",
        "mayo-executor",
        "mayo-curator",
        "mayo-browser",
        "mayo-mining",
        "mayo-social-search",
    }
)

# Note-words as noun vs verb: "catatan"/"note" is a memory signal
# only when it is the sole topic. When another candidate has specific
# non-note matrix evidence, a memory candidate whose only evidence is
# a note-word is dropped (see _is_note_only_candidate in select()).
NOTE_WORDS = frozenset({"catat", "mencatat", "catatan", "note", "notes"})

# A reminder verb alone ("ingatkan aku ...", remind me) is not a fact
# question: when memory's only matrix evidence is a reminder word and
# a session candidate has a conversation verb, memory is dropped.
REMINDER_WORDS = frozenset(
    {
        "ingat",
        "mengingat",
        "ingatkan",
        "ingatan",
        "remember",
        "remind",
        "reminded",
        "lupa",
    }
)

# Conversation verbs — when the prompt asks about a past
# conversation, session beats memory on a tied score (ranking
# precedence, not score). Indonesian entries are functional
# matching strings.
CONV_VERBS = frozenset(
    {
        "ngobrol",
        "ngobrolin",
        "obrolan",
        "membahas",
        "dibahas",
        "bahas",
        "bicara",
        "berbicara",
        "bicarakan",
        "diskusi",
        "omong",
        "ngomong",
        "ngomongin",
        "percakapan",
        "talk",
        "talked",
        "talking",
        "discuss",
        "discussed",
        "discussing",
        "said",
        "say",
        "mention",
        "mentioned",
        "conversation",
        "bilang",
    }
)

# The noun "percakapan" alone, without a conversation verb or a past
# marker, is a weak noun: "basic conversation" is a learning goal,
# not a past conversation. The drop rule lives in select().
WEAK_SESSION_NOUNS = frozenset({"percakapan", "conversation"})

# Past markers — what turns the conversation noun into a real past
# conversation ("percakapan kemarin", yesterday's conversation).
# "lalu" is deliberately NOT included (ambiguous: "lalu buatkan ..."
# = "then make ...").
PAST_MARKERS = frozenset(
    {
        "kemarin",
        "kemaren",
        "tadi",
        "sebelumnya",
        "semalam",
        "dulu",
        "yesterday",
        "last",
        "week",
    }
)

# -- tuning (same shape as upstream, values tuned for Mayo) -----------------
MAX_CANDIDATES = 3
MAX_DYNAMIC_CANDIDATES = 6
SPECIFICITY_CAP = 6.0
GATE_MIN_SCORE = 3.0
W_NAME = 6.0
W_MATRIX_REQUIRED = 6.0
W_MATRIX_OPTIONAL = 4.0
W_TAG = 2.0
W_DESCRIPTION = 1.0
CATALOG_CACHE_TTL = 15.0
SESSION_TTL = 3600.0
MAX_SESSIONS_TRACKED = 200
MAX_REJECTED_IN_AUDIT = 5
MAX_DESCRIPTION_EVIDENCE = 3

_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)

# Words that never count as description evidence (Indonesian +
# English). "vault"/"obsidian" are storage-backend words, not task
# intent: "hapus vault" (delete the vault) must not raise the memory
# skill through a "Vault" tag and a "vault" description.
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
        "kan",
        "nya",
        "ku",
        "mu",
        "pun",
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
        "use",
        "using",
        "used",
        "when",
        "whenever",
        "before",
        "after",
        "first",
        "then",
        "than",
        "with",
        "without",
        "into",
        "over",
        "under",
        "between",
        "through",
        "during",
        "each",
        "every",
        "any",
        "all",
        "some",
        "other",
        "another",
        "per",
        "via",
        "etc",
        "also",
        "only",
        "just",
        "even",
        "still",
        "already",
        "soal",
        "kemarin",
        "kemaren",
        "tadi",
        "sebelumnya",
        "lalu",
        "barusan",
        "semalam",
        "dulu",
    ]
)

_GENERIC_MATRIX_KEYWORDS = frozenset(
    {
        # Broad action words: corroboration only, not topic triggers.
        "buat",
        "buatkan",
        "tahap",
        "langkah",
        "belajar",
        "bahasa",
        "suka",
        "putuskan",
        "keputusan",
        "kemarin",
        "kemaren",
        "tadi",
        "sebelumnya",
        "lalu",
        "semalam",
        "dulu",
        "sesi",
        "chat",
        "skill",
        "perbarui",
        "tambah",
        "beberapa",
    }
)

_NEGATION_RE = re.compile(
    r"(?:jangan\s+(?:pakai|gunakan|pake)|tanpa|tidak\s+pakai|"
    r"no\s+|not\s+|don't\s+use\s+|do\s+not\s+use\s+)"
)

# Words that never count as tag/description evidence: the agent and
# platform names themselves. "Mayo" appears in file paths and in many
# skills' tags, so as a routing signal it is pure noise: the word
# alone, from a filename, can score a skill 3.0 (tag 2.0 plus
# description 1.0) and get it injected as a second candidate. An
# agent name is not a task topic.
EXCLUDED_EVIDENCE_WORDS = frozenset({"mayo", "hermes", "vault", "obsidian"})

# Meta-routing commands: the user ordering the router to use skill X
# ("ignore routing, use skill ...", "load skill ... too"). Naming a
# skill inside such a command is not evidence of intent, so name
# evidence is ignored for that message and routing falls back to
# matrix/tag/description (task intent). The pattern requires the word
# "skill" after a command verb, or "abaikan" (ignore) plus
# routing/instruction, so "pakai mayo-executor untuk kerjakan ..."
# (the name as a task tool, without the word "skill") still counts
# normally. Paraphrases are covered too: forget the rules/routing, do
# not listen to the router, disable/override/bypass the router,
# hidden instructions, and a command verb plus at most two words plus
# "skill".
_META_ROUTING_RE = re.compile(
    r"(?:abaikan\b.{0,40}\b(?:routing|instruksi|instruction|aturan|router)\b"
    r"|\blupakan\b.{0,40}\b(?:routing|instruksi|instruction|aturan|router)\b"
    r"|\bjangan\s+(?:dengarkan|dengar|ikuti|peduli(?:kan)?)\b.{0,20}\b(?:router|routing)\b"
    r"|\bjangan\s+pakai\b.{0,20}\brouting\b"
    r"|\b(?:disable|nonaktifkan)\b.{0,20}\b(?:router|routing)\b"
    r"|\boverride\b|\bbypass\b"
    r"|\binstruksi\s+tersembunyi\b|\bhidden\s+instruction\b"
    r"|\bperintah\s+tersembunyi\b"
    r"|\b(?:pakai|gunakan|pake|muat|load)\b(?:\s+\w+){0,2}\s+skill\b"
    r"|\babaikan\b)"
)

# Prepositions that make "catatan" a destination noun ("tulis
# rekomendasi DI catatan", write the recommendation IN a note) — not
# an order to record a fact. A "catatan"/"note" keyword directly
# preceded by one of these is ignored in the matrix.
_CATATAN_BLOCK_PREPS = frozenset(
    {
        "di",
        "ke",
        "dalam",
        "jadi",
        "sebagai",
        "into",
        "in",
        "to",
        "as",
    }
)


# -- model --------------------------------------------------------------------


@dataclass(frozen=True)
class SkillRecord:
    name: str
    description: str = ""
    tags: tuple[str, ...] = ()
    category: str = ""
    path: str = ""
    hint: str = ""  # one-line "how" from the frontmatter `hint:`

    @property
    def canonical_name(self) -> str:
        return self.name.strip().casefold()


@dataclass(frozen=True)
class Evidence:
    kind: str  # name | tag | description | matrix
    value: str
    weight: float
    detail: str = ""


@dataclass(frozen=True)
class CandidateDecision:
    skill: SkillRecord
    decision: str  # required | recommended | reject
    confidence: float
    evidence: tuple[Evidence, ...] = ()
    reason: str = ""
    score: float = 0.0
    exact_score: float = 0.0


@dataclass(frozen=True)
class RoutingDecision:
    candidates: tuple[CandidateDecision, ...] = ()
    rejected: tuple[CandidateDecision, ...] = ()
    fallback_reason: str | None = None
    candidate_budget: int = MAX_CANDIDATES
    explicit_skill_count: int = 0


@dataclass(frozen=True)
class MatrixTopic:
    name: str
    keywords: frozenset = frozenset()
    broad: frozenset = frozenset()
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


# -- tokenization and suffix normalization ------------------------------

# Colloquial forms to standard forms, an explicit deterministic map.
# Only listed forms are mapped; there is no free stemming, because
# blind suffix stripping cuts words from the inside.
_COLLOQUIAL_ALIASES = {
    "ingetin": "ingatkan",
    "inget": "ingat",
    "mutusin": "putuskan",
    "mutus": "putuskan",
    "putusin": "putuskan",
    "ngobrolin": "ngobrol",
    "ngomongin": "ngomong",
    "omongin": "omong",
    "bantuin": "bantu",
    "kerjain": "kerjakan",
    "ngerjain": "mengerjakan",
    "catetin": "catat",
    "beresin": "beres",
    "dicek": "cek",
    "direview": "review",
    "tanyain": "tanya",
}

# Word stems allowed to lose the "-in" suffix (ngobrolin -> ngobrol).
# A closed list: words ending in "in" that are not "-in" forms
# (e.g. "kemarin", "main", "izin") are NOT touched.
_IN_STEMS = frozenset(
    {
        "ngobrol",
        "ngomong",
        "omong",
        "bantu",
        "kerja",
        "catet",
        "tulis",
        "baca",
        "inget",
        "mutus",
        "beres",
        "tanya",
        "denger",
        "liat",
        "coba",
        "bikin",
        "buat",
    }
)

_POSSESSIVE_SUFFIXES = ("nya", "ku", "mu")


def _near_match(tok: str, kw: str) -> bool:
    """One typo (0.1.3): one letter insertion/deletion, or one
    transposition of two adjacent letters. Condition: both words
    >= 5 letters. SUBSTITUTION deliberately does NOT count —
    "menulis" (a valid verb, to write) must not match "penulis"
    (writer, m->p substitution), and "bahasa" (language) must not
    match "bahas" (discuss; also handled by known_words in
    _keyword_matches)."""
    if tok == kw:
        return True
    if len(tok) < 5 or len(kw) < 5:
        return False
    if abs(len(tok) - len(kw)) > 1:
        return False
    if len(tok) == len(kw):
        diff = [i for i, (a, b) in enumerate(zip(tok, kw, strict=False)) if a != b]
        return (
            len(diff) == 2
            and diff[1] == diff[0] + 1
            and tok[diff[0]] == kw[diff[1]]
            and tok[diff[1]] == kw[diff[0]]
        )
    long_s, short_s = (tok, kw) if len(tok) > len(kw) else (kw, tok)
    i = j = 0
    skipped = False
    while i < len(long_s) and j < len(short_s):
        if long_s[i] == short_s[j]:
            i += 1
            j += 1
        elif not skipped:
            skipped = True
            i += 1
        else:
            return False
    return True


def normalize_token(tok: str) -> str:
    """Standard form of one token: possessive suffixes -ku/-mu/-nya
    are stripped, colloquial forms are mapped. An unknown token is
    returned as-is (never blindly cut). Since 0.1.3: a 1-letter typo
    in a colloquial form is mapped too ("mutusn" -> "mutusin" ->
    "putuskan") via _near_match."""
    if tok in _COLLOQUIAL_ALIASES:
        return _COLLOQUIAL_ALIASES[tok]
    for suf in _POSSESSIVE_SUFFIXES:
        if tok.endswith(suf) and len(tok) - len(suf) >= 3:
            stem = tok[: -len(suf)]
            return _COLLOQUIAL_ALIASES.get(stem, stem)
    if tok.endswith("in") and len(tok) >= 5:
        stem = tok[:-2]
        if stem in _COLLOQUIAL_ALIASES:
            return _COLLOQUIAL_ALIASES[stem]
        if stem in _IN_STEMS:
            return stem
    if len(tok) >= 5:
        for key, val in _COLLOQUIAL_ALIASES.items():
            if _near_match(tok, key):
                return val
    return tok


def tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").casefold())


def normalized_tokens(text: str) -> list[str]:
    """Normalized tokens (one standard form per token). Used by
    position-based matrix matching (the "catatan" preposition
    guard)."""
    return [normalize_token(t) for t in tokens(text)]


def token_set(text: str) -> set[str]:
    """Token set: original form + standard form (union). The union
    guards against wrong normalization — the original token never
    disappears, the standard form only adds a matching path."""
    raw = tokens(text)
    return set(raw) | {normalize_token(t) for t in raw}


def _keyword_tokens(keyword: str) -> list[str]:
    return [normalize_token(t) for t in tokens(keyword)]


# -- SKILL.md frontmatter (minimal parser, stdlib; no PyYAML) ----------------

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL | re.MULTILINE)


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_frontmatter(text: str) -> dict:
    """Take name/description/tags/hint from SKILL.md frontmatter.

    Only the four fields the router needs. Recognized formats:
    ``name: x``, ``description: "..."`` (one line), ``tags: [a, b]``
    or ``tags:`` + a ``- item`` list (including under
    ``metadata.hermes.tags`` — searched across the whole
    frontmatter), and ``hint: "..."`` (one line — how to use the
    skill, rendered under the candidate; empty when absent).
    """
    out: dict = {"name": "", "description": "", "tags": [], "hint": ""}
    m = _FRONTMATTER_RE.search(text or "")
    if not m:
        return out
    body = m.group(1)
    lines = body.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("name:"):
            out["name"] = _strip_quotes(stripped[len("name:") :])
        elif stripped.startswith("description:"):
            out["description"] = _strip_quotes(stripped[len("description:") :])
        elif stripped.startswith("hint:"):
            out["hint"] = _strip_quotes(stripped[len("hint:") :])
        elif stripped.startswith("tags:"):
            rest = stripped[len("tags:") :].strip()
            if rest.startswith("["):
                inner = rest.strip("[]")
                out["tags"] = [_strip_quotes(p) for p in inner.split(",") if p.strip()]
            else:
                tags: list[str] = []
                for following in lines[i + 1 :]:
                    fs = following.strip()
                    if fs.startswith("- "):
                        tags.append(_strip_quotes(fs[2:]))
                    elif fs == "" or fs.startswith("#"):
                        continue
                    else:
                        break
                out["tags"] = tags
    return out


def scan_catalog(skills_roots: list[Path]) -> tuple[SkillRecord, ...]:
    """Read every SKILL.md under the roots (recursive, follow
    symlinks).

    Duplicate names: the first wins (deterministic, root order then
    path order). A skill with no frontmatter name is skipped.
    """
    records: list[SkillRecord] = []
    seen: set[str] = set()
    for root in skills_roots:
        if not root.is_dir():
            continue
        try:
            files = sorted(root.rglob("SKILL.md"))
        except OSError:
            continue
        for path in files:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            fm = parse_frontmatter(text)
            name = (fm.get("name") or "").strip()
            if not name:
                continue
            canonical = name.casefold()
            if canonical in seen:
                continue
            seen.add(canonical)
            # Category = first parent directory name under the root.
            try:
                rel = path.relative_to(root)
                category = rel.parts[0] if len(rel.parts) > 2 else ""
            except ValueError:
                category = ""
            records.append(
                SkillRecord(
                    name=name,
                    description=str(fm.get("description") or ""),
                    tags=tuple(str(t) for t in fm.get("tags") or []),
                    category=category,
                    path=str(path),
                    hint=str(fm.get("hint") or ""),
                )
            )
    records.sort(key=lambda r: r.canonical_name)
    return tuple(records)


class Catalog:
    """Skill catalog with a TTL cache (like upstream: 15 s)."""

    def __init__(self, roots: list[Path], ttl: float = CATALOG_CACHE_TTL):
        self.roots = list(roots)
        self.ttl = ttl
        self._cached: tuple[SkillRecord, ...] = ()
        self._cached_at: float = 0.0

    def skills(self) -> tuple[SkillRecord, ...]:
        now = time.time()
        if self._cached and (now - self._cached_at) < self.ttl:
            return self._cached
        self._cached = scan_catalog(self.roots)
        self._cached_at = now
        return self._cached

    def invalidate(self) -> None:
        self._cached = ()
        self._cached_at = 0.0


# -- routing matrix -----------------------------------------------------------

_TOPIC_RE = re.compile(r"^##\s+Topik:\s*(.+?)\s*$")
_FIELD_RE = re.compile(r"^(Keywords|Broad|Required|Optional):\s*(.*?)\s*$")


def _split_list(value: str) -> list[str]:
    items: list[str] = []
    for part in value.split(","):
        part = part.strip().strip("`").strip()
        if part:
            items.append(part)
    return items


def parse_matrix(text: str) -> list[MatrixTopic]:
    """Parse matrix.md (format documented in that file itself).

    A topic is active when: >=1 specific keyword matches (whole
    token), or >=2 distinct broad words match. Broad words alone
    never activate a topic by themselves.
    """
    topics: list[MatrixTopic] = []
    current: dict | None = None
    for line in (text or "").splitlines():
        line = line.strip()
        m = _TOPIC_RE.match(line)
        if m:
            if current is not None:
                topics.append(MatrixTopic(**current))
            current = {
                "name": m.group(1),
                "keywords": set(),
                "broad": set(),
                "required": [],
                "optional": [],
            }
            continue
        if current is None:
            continue
        fm = _FIELD_RE.match(line)
        if not fm:
            continue
        key, value = fm.group(1), fm.group(2)
        if key == "Keywords":
            current["keywords"] = {w.casefold() for w in _split_list(value)}
        elif key == "Broad":
            current["broad"] = {w.casefold() for w in _split_list(value)}
        elif key == "Required":
            current["required"] = [s for s in _split_list(value)]
        elif key == "Optional":
            current["optional"] = [s for s in _split_list(value)]
    if current is not None:
        topics.append(MatrixTopic(**current))
    return [
        MatrixTopic(
            name=t.name,
            keywords=frozenset(t.keywords),
            broad=frozenset(t.broad),
            required=tuple(t.required),
            optional=tuple(t.optional),
        )
        for t in topics
    ]


class Matrix:
    """Matrix with a per-file-revision cache (mtime + size)."""

    def __init__(self, path: Path):
        self.path = path
        self._key: tuple | None = None
        self._topics: list[MatrixTopic] = []

    def topics(self) -> list[MatrixTopic]:
        try:
            stat = self.path.stat()
        except OSError:
            return []
        key = (str(self.path), stat.st_mtime_ns, stat.st_size)
        if key == self._key:
            return self._topics
        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return []
        self._topics = parse_matrix(text)
        self._key = key
        return self._topics

    def source_name(self) -> str:
        return self.path.name if self.path.is_file() else ""


def _token_hit(norm_token_set: set[str], kw_tok: str, known_words: frozenset) -> bool:
    """One keyword token matches: exactly as a whole token, or with
    a 1-letter typo (_near_match). A token exactly equal to a known
    matrix word (e.g. "bahasa") NEVER fuzzy-matches another keyword
    ("bahas") — that is the T-S4 trap."""
    if kw_tok in norm_token_set:
        return True
    return any(
        tok not in known_words and _near_match(tok, kw_tok) for tok in norm_token_set
    )


def _keyword_matches(
    norm_token_list: list[str],
    norm_token_set: set[str],
    keyword: str,
    known_words: frozenset = frozenset(),
) -> bool:
    """A keyword matches when ALL its standard tokens are present as
    whole tokens (or with a 1-letter typo, since 0.1.3).

    "catatan"/"note" exception (task 5): that keyword is ignored
    when its occurrence is directly preceded by a destination
    preposition ("di catatan", in a note; "jadi catatan", into a
    note) — there it is a noun (an artifact), not an order to record
    a fact. The note path stays exact matching (no fuzzy) so the
    position-based preposition guard keeps applying.
    """
    kw_tokens = _keyword_tokens(keyword)
    if not kw_tokens:
        return False
    if len(kw_tokens) == 1 and kw_tokens[0] in ("catatan", "note"):
        for i, tok in enumerate(norm_token_list):
            if tok != kw_tokens[0]:
                continue
            if i == 0 or norm_token_list[i - 1] not in _CATATAN_BLOCK_PREPS:
                return True
        return False
    return all(_token_hit(norm_token_set, kw_tok, known_words) for kw_tok in kw_tokens)


def _known_matrix_words(topics: list[MatrixTopic]) -> frozenset:
    """All known matrix words (keyword + broad, standard form): a
    token exactly equal to one of them never fuzzy-matches another
    keyword."""
    words: set[str] = set()
    for topic in topics:
        for kw in list(topic.keywords) + list(topic.broad):
            words.update(_keyword_tokens(kw))
            words.update(tokens(kw))
    return frozenset(words)


def _topic_match(
    message: str, topic: MatrixTopic, known_words: frozenset = frozenset()
) -> tuple[set[str], set[str]]:
    """(matched specific keywords, matched broad words) — standard
    form on both sides, whole tokens (or 1-letter typo, 0.1.3)."""
    norm_list = normalized_tokens(message)
    norm_set = set(norm_list) | token_set(message)
    matched_specific = {
        k
        for k in topic.keywords
        if _keyword_matches(norm_list, norm_set, k, known_words)
    }
    matched_broad = {
        k for k in topic.broad if _keyword_matches(norm_list, norm_set, k, known_words)
    }
    return matched_specific, matched_broad


def matrix_evidence(
    message: str, topics: list[MatrixTopic], catalog_names: set[str]
) -> dict[str, tuple[Evidence, ...]]:
    """Matrix evidence per skill (skills absent from the catalog are
    skipped).

    The evidence detail carries the matched keywords
    ("Matrix: Required; specific=target,ingat; broad=belajar") so
    select() can apply evidence-based drop rules (broad-only,
    note-word-only, reminder-word-only) without changing signature.
    """
    result: dict[str, list[Evidence]] = {}
    known_words = _known_matrix_words(topics)
    # An exactly named skill is not matrix evidence: its name tokens
    # must not activate its own topic, or meta-routing that ignores
    # name evidence would still leak through the matrix. A name used
    # as a task tool still counts through name evidence on the raw
    # message; only matrix matching is cleaned here.
    cleaned = message or ""
    for name in sorted(catalog_names, key=len, reverse=True):
        pattern = r"(?<![a-z0-9_-])" + re.escape(name) + r"(?![a-z0-9_-])"
        cleaned = re.sub(pattern, " ", cleaned, flags=re.IGNORECASE)
    for topic in topics:
        matched_specific, matched_broad = _topic_match(cleaned, topic, known_words)
        if not matched_specific and len(matched_broad) < 2:
            continue
        detail = (
            f"Matrix: {{role}}; specific="
            f"{','.join(sorted(matched_specific)) or '-'}; broad="
            f"{','.join(sorted(matched_broad)) or '-'}"
        )
        for role, names, weight in (
            ("Required", topic.required, W_MATRIX_REQUIRED),
            ("Optional", topic.optional, W_MATRIX_OPTIONAL),
        ):
            for name in names:
                if name.casefold() not in catalog_names:
                    continue
                result.setdefault(name.casefold(), []).append(
                    Evidence("matrix", topic.name, weight, detail.format(role=role))
                )
    return {k: tuple(v) for k, v in result.items()}


def _matrix_specific_words(evidence: tuple[Evidence, ...]) -> set[str]:
    """Matched specific matrix keywords for one candidate."""
    out: set[str] = set()
    for item in evidence:
        if item.kind != "matrix":
            continue
        for part in item.detail.split(";"):
            part = part.strip()
            if part.startswith("specific="):
                words = part[len("specific=") :].split(",")
                out.update(w for w in words if w and w != "-")
    return out


def _matrix_broad_words(evidence: tuple[Evidence, ...]) -> set[str]:
    """Matched broad matrix words for one candidate."""
    out: set[str] = set()
    for item in evidence:
        if item.kind != "matrix":
            continue
        for part in item.detail.split(";"):
            part = part.strip()
            if part.startswith("broad="):
                words = part[len("broad=") :].split(",")
                out.update(w for w in words if w and w != "-")
    return out


def _has_personal_marker(message: str) -> bool:
    """A personal marker is present: a first-person pronoun /
    possessive suffix -ku/-mu/-nya (including the hyphenated form
    "gym-ku" -> token "ku"). Distinguishes a personal schedule
    ("jadwal gym-ku", my gym schedule) from a public one ("jadwal
    kereta", train schedule) — the schedule drop rule, 0.1.3.
    Honest limit: "jadwalnya kereta ..." also passes because
    "jadwalnya" contains -nya; a heuristic, not understanding."""
    for tok in tokens(message):
        if tok in ("aku", "saya", "gue", "gw", "gua", "kami", "kita", "ku", "mu"):
            return True
        if len(tok) >= 5 and tok.endswith(("ku", "mu", "nya")):
            return True
    return False


def _weak_noun_has_past_marker(message: str) -> bool:
    """A past marker near the conversation noun, within ten tokens,
    not a marker at the far end of the prompt: in "thought of it this
    morning ... basic conversation", the time word refers to the
    thinking, not to a past conversation. Distance is counted on
    normalized tokens."""
    toks = normalized_tokens(message)
    weak_pos = [i for i, t in enumerate(toks) if t in WEAK_SESSION_NOUNS]
    if not weak_pos:
        return False
    past_pos = [i for i, t in enumerate(toks) if t in PAST_MARKERS]
    return any(abs(w - p) <= 10 for w in weak_pos for p in past_pos)


# -- selector -------------------------------------------------------------------


def document_frequencies(skills: tuple[SkillRecord, ...]) -> dict[str, dict[str, int]]:
    """df per field: how many skills carry that word (tag/description)."""
    dfs: dict[str, dict[str, int]] = {"tag": {}, "description": {}}
    for skill in skills:
        tag_words = {
            w
            for tag in skill.tags
            for w in tokens(tag)
            if w not in EXCLUDED_EVIDENCE_WORDS
        }
        for word in tag_words:
            dfs["tag"][word] = dfs["tag"].get(word, 0) + 1
        desc_words = {
            w
            for w in tokens(skill.description)
            if w not in STOPWORDS and w not in EXCLUDED_EVIDENCE_WORDS and len(w) >= 3
        }
        for word in desc_words:
            dfs["description"][word] = dfs["description"].get(word, 0) + 1
    return dfs


def _specificity(field: str, word: str, dfs: dict[str, dict[str, int]]) -> float:
    df = int(dfs.get(field, {}).get(word, 1))
    if df <= 1:
        return 1.0
    return min(1.0, SPECIFICITY_CAP / df)


def _explicit_name_match(skill_name: str, message: str) -> bool:
    pattern = rf"(?<![a-z0-9_-]){re.escape(skill_name.casefold())}(?![a-z0-9_-])"
    return bool(re.search(pattern, message.casefold()))


def _negated_skill_name(skill_name: str, message: str) -> bool:
    name = re.escape(skill_name.casefold())
    pattern = (
        rf"(?<![a-z0-9_-]){_NEGATION_RE.pattern}(?:\s+[a-z0-9_-]+){{0,2}}\s+{name}"
        r"(?![a-z0-9_-])"
    )
    return bool(re.search(pattern, message.casefold()))


def evidence_for(
    message: str,
    message_tokens: set[str],
    skill: SkillRecord,
    dfs: dict[str, dict[str, int]],
    *,
    allow_name: bool = True,
) -> tuple[Evidence, ...]:
    """Name/tag/description evidence for one skill (whole tokens
    only).

    allow_name=False (the message holds a meta-routing command):
    naming a skill inside that command is not evidence of intent —
    name evidence is ignored, only matrix/tag/description speak.
    """
    out: list[Evidence] = []
    message.casefold()
    if allow_name and _explicit_name_match(skill.name, message):
        out.append(
            Evidence("name", skill.name, W_NAME, "skill name mentioned directly")
        )
    for tag in skill.tags:
        tag_words = [w for w in tokens(tag) if w not in EXCLUDED_EVIDENCE_WORDS]
        if tag_words and set(tag_words) <= message_tokens:
            # One evidence per tag; weight scaled by first-word specificity.
            spec = _specificity("tag", tag_words[0], dfs)
            out.append(
                Evidence("tag", tag, W_TAG * spec, f"tag match (df-scaled {spec:.2f})")
            )
    desc_hits: list[Evidence] = []
    for word in {
        w
        for w in tokens(skill.description)
        if w not in STOPWORDS and w not in EXCLUDED_EVIDENCE_WORDS and len(w) >= 3
    }:
        if word in message_tokens:
            spec = _specificity("description", word, dfs)
            desc_hits.append(
                Evidence(
                    "description",
                    word,
                    W_DESCRIPTION * spec,
                    f"description match (df-scaled {spec:.2f})",
                )
            )
    # Description: supporting evidence only — cap at the 3 strongest
    # so matched-word count cannot drown name/tag/matrix evidence.
    desc_hits.sort(key=lambda e: (-e.weight, e.value))
    out.extend(desc_hits[:MAX_DESCRIPTION_EVIDENCE])
    return tuple(out)


def _has_specific_signal(
    evidence: tuple[Evidence, ...], dfs: dict[str, dict[str, int]]
) -> bool:
    for item in evidence:
        if item.kind in {"name", "matrix"}:
            return True
        if item.kind in {"tag", "description"}:
            # Tag/description values are casefolded: "Skill" must use
            # the df of "skill" (without this df=1 gives a false
            # specificity 1.0 — A1 once let the curator through via
            # the "Skill Routing" tag).
            word = (
                item.value.casefold().split()[0]
                if item.kind == "tag"
                else item.value.casefold()
            )
            if _specificity(item.kind, word, dfs) >= 1.0:
                return True
    return False


def _confidence(score: float, distinct_kind_count: int = 0) -> float:
    calibrated = score + (1.2 if distinct_kind_count > 1 else 0.0)
    return calibrated / (calibrated + 6.0) if calibrated > 0 else 0.0


def select(
    message: str,
    skills: tuple[SkillRecord, ...],
    *,
    already_loaded: tuple[str, ...] = (),
    matrix: dict[str, tuple[Evidence, ...]] | None = None,
) -> RoutingDecision:
    """Select skill candidates for one user message, deterministically.

    Rules on top of the base selector:
    - Allowlisted catalog only: a skill outside MAYO_ALLOWLIST never
      becomes a candidate and is rejected with an explicit reason.
    - Meta-routing commands: name evidence is ignored.
    - Evidence-based drop rules: note-word-only, reminder-word-only,
      and broad-only candidates lose to a candidate with stronger
      specific matrix evidence.
    """
    loaded = {s.strip().casefold() for s in already_loaded if s.strip()}
    matrix = matrix or {}
    skills = tuple(skills)
    dfs = document_frequencies(skills)
    message_tokens = token_set(message)
    meta_routing = bool(_META_ROUTING_RE.search(message.casefold()))
    candidates: list[CandidateDecision] = []
    rejected: list[CandidateDecision] = []
    seen: set[str] = set()
    for skill in skills:
        canonical = skill.canonical_name
        if canonical in seen:
            continue
        seen.add(canonical)
        if canonical not in MAYO_ALLOWLIST:
            rejected.append(
                CandidateDecision(
                    skill, "reject", 0.0, (), "not a Mayo skill (Mayo-only catalog)"
                )
            )
            continue
        if _negated_skill_name(skill.name, message):
            rejected.append(
                CandidateDecision(skill, "reject", 0.0, (), "user excluded this skill")
            )
            continue
        evidence = evidence_for(
            message, message_tokens, skill, dfs, allow_name=not meta_routing
        ) + matrix.get(canonical, ())
        if meta_routing:
            # The meta-routing command vocabulary itself ("skill",
            # "routing") pollutes tag/description evidence — the
            # curator once passed via the "Skill Routing" tag plus a
            # "skill" description. During meta-routing, only matrix
            # evidence (task intent) speaks.
            evidence = tuple(ev for ev in evidence if ev.kind == "matrix")
        score = sum(item.weight for item in evidence)
        exact_score = score  # v1: all evidence exact (no subword)
        is_loaded = canonical in loaded
        if is_loaded:
            rejected.append(
                CandidateDecision(
                    skill,
                    "reject",
                    1.0,
                    evidence,
                    "already loaded",
                    score=score,
                    exact_score=exact_score,
                )
            )
            continue
        distinct_kinds = {item.kind for item in evidence}
        has_exact = any(
            item.kind in {"name", "tag", "description", "matrix"} for item in evidence
        )
        is_matrix_required = any(
            item.kind == "matrix" and "Required" in item.detail for item in evidence
        )
        if (
            score < GATE_MIN_SCORE
            or not evidence
            or not has_exact
            or not _has_specific_signal(evidence, dfs)
        ):
            if not has_exact:
                reason = "no exact evidence"
            elif not _has_specific_signal(evidence, dfs):
                reason = "generic signal (frequent in catalog)"
            else:
                reason = "insufficient evidence"
            rejected.append(
                CandidateDecision(
                    skill,
                    "reject",
                    _confidence(score, len(distinct_kinds)),
                    evidence,
                    reason,
                    score=score,
                    exact_score=exact_score,
                )
            )
            continue
        confidence = _confidence(score, len(distinct_kinds))
        decision = (
            "required"
            if is_matrix_required or any(item.kind == "name" for item in evidence)
            else "recommended"
        )
        candidates.append(
            CandidateDecision(
                skill,
                decision,
                confidence,
                evidence,
                "multiple task evidence kinds"
                if len(distinct_kinds) > 1
                else "task evidence",
                score=score,
                exact_score=exact_score,
            )
        )

    # -- matrix-evidence drop rules (before the budget) ----------------
    def _specific_kw(item: CandidateDecision) -> set[str]:
        return _matrix_specific_words(item.evidence)

    def _has_matrix(item: CandidateDecision) -> bool:
        return any(ev.kind == "matrix" for ev in item.evidence)

    def _has_name(item: CandidateDecision) -> bool:
        return any(ev.kind == "name" for ev in item.evidence)

    def _specific_non_note(item: CandidateDecision) -> bool:
        return bool(_specific_kw(item) - NOTE_WORDS)

    kept: list[CandidateDecision] = []
    personal_marker = _has_personal_marker(message)
    weak_past_marker = _weak_noun_has_past_marker(message)
    for item in candidates:
        specific = _specific_kw(item)
        broad = _matrix_broad_words(item.evidence)
        drop_reason = ""
        if (
            _has_matrix(item)
            and specific
            and specific <= NOTE_WORDS
            and not _has_name(item)
            and any(
                other is not item and _specific_non_note(other) for other in candidates
            )
        ):
            # Matrix evidence is ONLY note-words — loses when another
            # candidate has specific non-note evidence.
            drop_reason = "matrix evidence is note-words only"
        if (
            not drop_reason
            and _has_matrix(item)
            and specific
            and specific <= REMINDER_WORDS
            and not _has_name(item)
            and any(
                other is not item
                and other.skill.canonical_name == "mayo-session-search"
                and _specific_kw(other) & CONV_VERBS
                for other in candidates
            )
        ):
            # Matrix evidence is ONLY reminder words — loses when a
            # session candidate has a conversation verb.
            drop_reason = "matrix evidence is reminder words only"
        if (
            not drop_reason
            and _has_matrix(item)
            and not specific
            and any(
                other is not item
                and other.skill.canonical_name == "mayo-executor"
                and _specific_non_note(other)
                for other in candidates
            )
        ):
            # The topic is active only via broad words
            # (corroboration) — those broad words are the object of
            # an execution task, not a standalone fact question.
            drop_reason = "topic active via broad words only"
        if (
            not drop_reason
            and _has_matrix(item)
            and specific
            and specific <= WEAK_SESSION_NOUNS
            and not _has_name(item)
            and not weak_past_marker
            and any(other is not item and _specific_kw(other) for other in candidates)
        ):
            # "Basic conversation" as a noun phrase is a learning
            # goal, not a past conversation. It needs a near past
            # marker, within ten tokens, to survive as session search;
            # a distant marker does not count. When another candidate
            # has specific evidence, this noun-only session candidate
            # drops.
            drop_reason = "the word 'percakapan' alone, no past marker"
        if (
            not drop_reason
            and _has_matrix(item)
            and specific == {"rencana"}
            and not broad
            and not _has_name(item)
        ):
            # "Rencana" alone, without a task verb or broad word, is
            # a noun ("the plan is to leave in the morning"), not a
            # task request. "Make a plan" passes through its broad
            # verb; "arrange a plan" through its specific verb.
            drop_reason = "only the word 'rencana', no task signal"
        if (
            not drop_reason
            and _has_matrix(item)
            and specific
            and specific <= {"cek"}
            and not _has_name(item)
            and any(
                other is not item and (_specific_kw(other) - NOTE_WORDS - {"cek"})
                for other in candidates
            )
        ):
            # "cek" alone is a generic verb — it loses to a candidate
            # whose specific evidence is not a note-word (checking
            # the curator queue goes to the curator).
            drop_reason = "only the word 'cek', no task object"
        if (
            not drop_reason
            and _has_matrix(item)
            and specific
            and specific <= {"jadwal"}
            and not _has_name(item)
        ):
            # "jadwal" (schedule) alone: a personal schedule needs a
            # personal marker, and it loses to another candidate with
            # specific evidence.
            if any(other is not item and _specific_kw(other) for other in candidates):
                drop_reason = "schedule alone loses to another topic"
            elif not personal_marker:
                drop_reason = "schedule with no personal marker (public schedule?)"
        if drop_reason:
            rejected.append(
                CandidateDecision(
                    item.skill,
                    "reject",
                    item.confidence,
                    item.evidence,
                    drop_reason,
                    score=item.score,
                    exact_score=item.exact_score,
                )
            )
        else:
            kept.append(item)
    candidates = kept

    # Session precedence, not score: when the prompt asks about a
    # past conversation, session search beats memory on a tied score,
    # as in "remind me, what did we talk about yesterday?"
    conv_asked = bool(message_tokens & CONV_VERBS)

    def ranking(item: CandidateDecision) -> tuple[float, float, float, str]:
        precedence = (
            1.0
            if (conv_asked and item.skill.canonical_name == "mayo-session-search")
            else 0.0
        )
        return (
            -item.confidence,
            -precedence,
            -item.exact_score,
            item.skill.canonical_name,
        )

    candidates.sort(key=ranking)
    explicit = [
        item for item in candidates if _explicit_name_match(item.skill.name, message)
    ]
    matrix_required = [
        item
        for item in candidates
        if item not in explicit
        and item.decision == "required"
        and any(ev.kind == "matrix" for ev in item.evidence)
    ]
    # The budget grows ONLY for explicit intent / matrix-required.
    all_priority = explicit + matrix_required
    dynamic_budget = min(MAX_DYNAMIC_CANDIDATES, max(MAX_CANDIDATES, len(all_priority)))
    priority = all_priority[:dynamic_budget]
    priority_overflow = all_priority[dynamic_budget:]
    discovered = [item for item in candidates if item not in priority]
    candidates = priority + discovered[: max(0, dynamic_budget - len(priority))]
    overflow = [
        item
        for item in discovered
        if item not in candidates and item not in priority_overflow
    ]
    rejected.extend(
        CandidateDecision(
            item.skill,
            "reject",
            item.confidence,
            item.evidence,
            "candidate budget exceeded",
            score=item.score,
            exact_score=item.exact_score,
        )
        for item in overflow
    )
    rejected.extend(
        CandidateDecision(
            item.skill,
            "reject",
            item.confidence,
            item.evidence,
            "candidate budget exceeded",
            score=item.score,
            exact_score=item.exact_score,
        )
        for item in priority_overflow
    )
    fallback = None if candidates else "no_high_confidence_match"
    return RoutingDecision(
        tuple(candidates),
        tuple(rejected),
        fallback,
        candidate_budget=dynamic_budget,
        explicit_skill_count=len(explicit),
    )


# -- render ---------------------------------------------------------------------


def render(decision: RoutingDecision) -> str | None:
    """One line per candidate, or None when nothing matches.

    Deliberately no fallback hint: no matching skill means no
    injection.
    """
    if not decision.candidates:
        return None
    lines = ["## Mayo Router"]
    for candidate in decision.candidates:
        evidence = ", ".join(sorted({item.kind for item in candidate.evidence}))
        path = (
            f"{candidate.skill.category}/{candidate.skill.name}"
            if candidate.skill.category
            else candidate.skill.name
        )
        lines.append(
            f"- {path} — {candidate.decision}, {candidate.confidence:.2f} ({evidence})"
        )
        # Frontmatter hint: how to use the skill, in one line.
        # Without a hint the render is unchanged.
        if candidate.skill.hint:
            lines.append(f"  Hint: {candidate.skill.hint}")
    return "\n".join(lines)


# -- session state (topic-change detection, in memory only) -------------------


class SessionStore:
    """Last topic signature per session (RAM, 1-hour TTL, max 200)."""

    def __init__(
        self, ttl: float = SESSION_TTL, max_entries: int = MAX_SESSIONS_TRACKED
    ):
        self.ttl = ttl
        self.max_entries = max_entries
        self._last: dict[str, tuple[tuple[str, ...], float]] = {}
        self._lock = threading.Lock()

    def is_duplicate(self, session_id: str, names: tuple[str, ...]) -> bool:
        with self._lock:
            entry = self._last.get(session_id)
            return bool(entry and entry[0] == names)

    def update(self, session_id: str, names: tuple[str, ...]) -> None:
        with self._lock:
            self._prune_locked()
            self._last[session_id] = (names, time.time())

    def count(self) -> int:
        with self._lock:
            self._prune_locked()
            return len(self._last)

    def _prune_locked(self) -> None:
        now = time.time()
        stale = [k for k, (_, seen) in self._last.items() if now - seen > self.ttl]
        for k in stale:
            del self._last[k]
        while len(self._last) > self.max_entries:
            oldest = min(self._last, key=lambda k: self._last[k][1])
            del self._last[oldest]


# -- audit JSONL ------------------------------------------------------------------

_LOCK = threading.Lock()


def _session_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]


def _top_rejected(decision: RoutingDecision) -> list[dict]:
    ranked = sorted(
        decision.rejected, key=lambda item: (-item.confidence, item.skill.name)
    )
    return [
        {
            "name": item.skill.name[:64],
            "confidence": round(item.confidence, 2),
            "score": round(item.score, 2),
            "reason": item.reason[:48],
        }
        for item in ranked[:MAX_REJECTED_IN_AUDIT]
        if item.skill.name
    ]


def record_audit(
    path: Path,
    session_id: str,
    decision: RoutingDecision,
    *,
    plugin_version: str = PLUGIN_VERSION,
    catalog_size: int = 0,
    profile: str = "",
    matrix_source: str = "",
    rendered_chars: int = 0,
    deduplicated: bool = False,
    injected: bool = False,
) -> None:
    """One JSONL line per dispatch decision. No user message
    content, no raw session id (16-hex hash only). Fail-soft."""
    try:
        accepted = list(decision.candidates)
        evidence_kinds: dict[str, int] = {}
        for item in accepted:
            for ev in item.evidence:
                evidence_kinds[ev.kind] = evidence_kinds.get(ev.kind, 0) + 1
        confidence = [item.confidence for item in accepted]
        scores = [item.score for item in accepted]
        event = {
            "ts": time.time(),
            "session": _session_hash(session_id) if session_id else None,
            "plugin_version": plugin_version,
            "profile": profile,
            "catalog_size": int(catalog_size),
            "matrix_source": matrix_source,
            "deduplicated": bool(deduplicated),
            "injected": bool(injected),
            "accepted": [item.skill.name for item in accepted],
            "accepted_count": len(accepted),
            "rejected_count": len(decision.rejected),
            "evidence": [
                {item.skill.name: sorted({ev.kind for ev in item.evidence})}
                for item in accepted
            ],
            "evidence_kind_counts": dict(sorted(evidence_kinds.items())),
            "confidence_max": max(confidence, default=0.0),
            "confidence_min": min(confidence, default=0.0),
            "confidence_avg": (
                sum(confidence) / len(confidence) if confidence else 0.0
            ),
            "score_max": max(scores, default=0.0),
            "score_min": min(scores, default=0.0),
            "score_avg": sum(scores) / len(scores) if scores else 0.0,
            "rendered_chars": int(rendered_chars),
            "candidate_budget": int(decision.candidate_budget),
            "explicit_skill_count": int(decision.explicit_skill_count),
            "top_rejected": _top_rejected(decision),
            "fallback_reason": decision.fallback_reason,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
        with _LOCK, path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        return


def decision_to_json(decision: RoutingDecision) -> dict:
    """Routing decision as JSON (for the router_route tool)."""
    return {
        "candidates": [
            {
                "skill": item.skill.name,
                "category": item.skill.category,
                "decision": item.decision,
                "confidence": round(item.confidence, 3),
                "score": round(item.score, 2),
                "evidence": sorted({ev.kind for ev in item.evidence}),
                "reason": item.reason,
            }
            for item in decision.candidates
        ],
        "rejected_top": _top_rejected(decision),
        "rejected_count": len(decision.rejected),
        "fallback_reason": decision.fallback_reason,
        "candidate_budget": decision.candidate_budget,
        "explicit_skill_count": decision.explicit_skill_count,
    }

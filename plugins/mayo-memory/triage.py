"""Deterministic dreaming triage.

Most captured sessions contain no durable fact, so capture proposals
are scored before they reach a human reviewer: assertion shape,
durable-fact signals, and junk patterns (test prompts, task
instructions, file paths) decide keep vs. reject. Scoring is purely
deterministic; extraction of facts from a kept session still happens
in review/adopt, never by a model writing YAML freehand.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path

try:  # same import pattern as store.py / recall.py
    from .mayo_text import base_token
except ImportError:
    from mayo_text import base_token


logger = logging.getLogger(__name__)


class SchemaMismatchError(Exception):
    """Unrecognised state.db schema — the legacy SQL path dies hard.

    Fail-LOUD: do not catch this and score neutral silently. The
    caller (dream/CLI) must log it + fail that triage visibly, not
    propose everything (fail-open) as if nothing happened.
    """


# Columns the legacy triage SQL uses (the only ones validated).
_EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "messages": frozenset(
        {"id", "session_id", "role", "content", "timestamp", "tool_name"}
    ),
}


def validate_session_schema(session_db) -> None:
    """Fail-LOUD: make sure the columns the legacy SQL uses exist.

    Raises ``SchemaMismatchError`` when the DB cannot be opened
    read-only or columns are missing. Writes NOTHING.
    """
    try:
        conn = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True, timeout=5)
    except Exception as exc:
        raise SchemaMismatchError(
            f"state.db cannot be opened read-only: {exc}"
        ) from exc
    try:
        conn.execute("PRAGMA query_only=ON")
        missing: list[str] = []
        for table, cols in _EXPECTED_COLUMNS.items():
            try:
                have = {
                    r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
            except sqlite3.Error:
                have = set()
            for col in sorted(cols - have):
                missing.append(f"{table}.{col}")
        if missing:
            raise SchemaMismatchError(
                "UNRECOGNISED state.db SCHEMA (legacy triage SQL path "
                "DISABLED — use transcript_provider via the built-in "
                "session_search tool): missing columns: " + ", ".join(missing)
            )
    finally:
        conn.close()


def _is_pseudo_user(text: str) -> bool:
    """True iff a user-role row is system-generated, not user speech.

    Hermes renders the scheduler ('[Continuing...') AND context
    compaction handoffs ('[CONTEXT COMPACTION — REFERENCE ONLY]...')
    in user role. Triage scores what the USER said, so both are
    excluded wherever user texts are collected. (/H10: a
    compaction summary stating "Tidak ada... preferensi...
    disebutkan" tripped the teach detector on the word "preferensi"
    and a review-task session scored keep=80 with zero durable fact
    — the only light draft proposed after triage/2 went live.)
    """
    return (text or "").lstrip().startswith(("[Continuing", "[CONTEXT COMPACTION"))


def fetch_last_user_ts_via_dispatch(dispatch, session_id: str) -> float | None:
    """Timestamp of one session's last user message, via
    session_search.

    The built-in read shape (head 20 + tail 10) ALREADY carries the
    session's last user message (tail) — one call is enough; no
    paging needed. Pseudo-user rows (_is_pseudo_user) are excluded.
    Failure / no user message -> None (fail-open, as legacy).
    """
    try:
        raw = dispatch("session_search", {"session_id": session_id, "window": 5})
        payload = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(payload, dict) or payload.get("success") is False:
            return None
        best: float | None = None
        for m in payload.get("messages") or []:
            if (m.get("role") or "") != "user":
                continue
            content = m.get("content") or ""
            if _is_pseudo_user(content):
                continue
            try:
                ts = (
                    float(m.get("timestamp"))
                    if m.get("timestamp") is not None
                    else None
                )
            except (TypeError, ValueError):
                ts = None
            if ts is not None and (best is None or ts > best):
                best = ts
        return best
    except Exception:
        return None


def fetch_transcript_via_dispatch(
    dispatch, session_id: str, *, window: int = 20, max_messages: int = 2000
) -> list[tuple]:
    """Full transcript of one session via the built-in
    session_search tool.

    ``dispatch`` = a callable ``(tool_name, args) -> str | dict``
    (in production ``ctx.dispatch_tool``). The built-in read shape
    truncates long sessions (head 20 + tail 10), so the middle is
    fetched by scrolling forward from the head's last id until the
    tail is reached (or the end, ``messages_after`` == 0). Returns
    ``(role, content, tool_name)`` rows ordered by ascending id —
    the same shape as the legacy SQL query — so ``_score_rows``
    does not change. Failure (tool error / broken JSON / unknown
    session) -> raises (the caller fails open deliberately, not
    silently).
    """

    def _call(args: dict) -> dict:
        raw = dispatch("session_search", args)
        payload = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(payload, dict):
            raise ValueError("session_search returned a non-dict")
        if payload.get("success") is False:
            raise ValueError(str(payload.get("error") or payload))
        if payload.get("mode") not in ("read", "scroll"):
            raise ValueError(f"unknown mode: {payload.get('mode')!r}")
        return payload

    first = _call({"session_id": session_id, "window": window})
    msgs = sorted(
        (first.get("messages") or []),
        key=lambda m: (m.get("id") is None, m.get("id") or 0),
    )
    if not first.get("truncated"):
        rows = [
            (m.get("role") or "", m.get("content") or "", m.get("tool_name") or "")
            for m in msgs[:max_messages]
        ]
        return rows
    # Truncated read shape = head 20 + tail 10; the middle is
    # missing. Take the head, then scroll forward from the head's
    # last id until reaching the tail (or the end, messages_after
    # == 0). The tail is already known from the read — do not scroll
    # from the tail's end (the middle would never be fetched).
    # ``message_count`` is NOT used as a benchmark — that column can
    # be stale (0).
    head = msgs[:20]
    tail = msgs[20:]
    known: set = {m.get("id") for m in msgs}
    ordered = list(head)
    tail_first = tail[0].get("id") if tail else None
    anchor = head[-1].get("id") if head else None
    while anchor is not None and len(ordered) < max_messages:
        page = _call(
            {
                "session_id": session_id,
                "around_message_id": int(anchor),
                "window": window,
            }
        )
        window_msgs = sorted(
            (page.get("messages") or []),
            key=lambda m: (m.get("id") is None, m.get("id") or 0),
        )
        new = [
            m
            for m in window_msgs
            if m.get("id") not in known
            and m.get("id") is not None
            and m.get("id") > anchor
        ]
        if not new:
            break
        for m in new:
            known.add(m.get("id"))
        ordered.extend(new)
        anchor = new[-1].get("id")
        if tail_first is not None and anchor >= tail_first:
            break
        if not page.get("messages_after"):
            break
    ordered.extend(tail)
    ordered.sort(key=lambda m: (m.get("id") is None, m.get("id") or 0))
    rows = []
    for m in ordered[:max_messages]:
        rows.append(
            (m.get("role") or "", m.get("content") or "", m.get("tool_name") or "")
        )
    return rows


def _parse_proposal_fm(text: str) -> dict:
    """Minimal frontmatter parse for proposal files (keys this module
    needs only). Local on purpose: importing parse_frontmatter from
    store would create a store <-> triage import cycle and silently
    disable triage inside dream() (fail-open)."""
    fm: dict = {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return fm
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
            try:
                import json as _json

                v = _json.loads(v)
            except Exception:
                v = v[1:-1]
        elif len(v) >= 2 and v[0] == "'" and v[-1] == "'":
            v = v[1:-1].replace("''", "'")
        fm[k.strip()] = v
    return fm


TRIAGE_THRESHOLD = 40
# triage/2.1 (/H10): pseudo-user compaction handoffs are excluded
# from scoring (see _is_pseudo_user) — triage/2 kept a review-task
# session whose only "teach" sentence came from a compaction summary.
TRIAGE_VERSION = "triage/2.1"

# Tools whose presence in a session means the durable content was
# already written to the vault DURING the session (a capture pointer
# would only ask a reviewer to re-extract what is already stored).
_MEMORY_WRITE_TOOLS = frozenset(
    {
        "memory_remember",
        "memory_supersede",
        "memory_revise",
        "memory_merge",
    }
)
# The legacy builtin `memory` tool: agents in old test sessions called
# it for both reads and writes; it is NOT counted as a write (too
# noisy to decide from the tool name alone).
_MEMORY_READ_TOOLS = frozenset({"memory_recall"})

# Teach / durable-statement markers (Indonesian + the English the
# agent actually sees in test sessions). SPLIT: the old
# single list treated bare record verbs ('catat / ingat / simpan')
# as teach by themselves, so task instructions fired it —
# 'Simpan arsipnya di X.md', 'Catat targetnya', 'Siapkan
# rencananya, catat targetnya' all counted as durable facts, and
# 27/30 live capture drafts were junk (measured).
# Now two groups:
# _TEACH_ASSERT_RES — assertion-shaped markers: the sentence itself
# asserts a fact (possessive, name/colour, favourite, schedule,
# correction). These count as teach on their own.
# _TEACH_VERB_RES — bare record verbs: they count ONLY when the
# same sentence also carries an assertion shape (_ASSERTION_RES),
# e.g. 'Catat: payung tesku warnanya ungu' — but NOT 'Catat
# targetnya' (no value asserted) or 'Simpan arsipnya di X.md'
# (a file instruction, excluded below).
_TEACH_ASSERT_RES = [
    # Correction words — 'sekarang' alone is NOT here any more: it
    # fired on any sentence containing it ('Sekarang aku di rumah').
    # Real corrections carry ralat / koreksi / perbaiki.
    re.compile(r"\b(ralat|koreksi|perbaiki)\b"),
    re.compile(r"\b(kesukaanku|kesukaan|preferensi|favoritku|punyaku|milikku)\b"),
    re.compile(r"\b(namanya|warnanya|targetku|tujuanku|peliharaanku)\b"),
    re.compile(r"\b(aku suka|saya suka|aku punya|saya punya)\b"),
    re.compile(r"\b(setiap|tiap) (senin|selasa|rabu|kamis|jumat|sabtu|minggu)\b"),
    re.compile(r"\bremember\b|\bnote (this|that)\b|\bmy (favourite|favorite)\b"),
]
_TEACH_VERB_RES = [
    re.compile(r"\b(catat|ingat|simpan|tolong catat|ingat ya|ingat:|harap ingat)\b"),
]
# What makes a bare-verb sentence an assertion rather than an
# instruction: a copula, a name/colour/value marker, a possessive
# durable noun, a schedule, or a correction.
_ASSERTION_RES = [
    re.compile(r"\b(adalah|ialah|merupakan)\b"),
    re.compile(r"\b(warnanya|namanya|berwarna|bernama|harganya|rasanya|jaraknya)\b"),
    re.compile(r"\b(kesukaan|favorit|punyaku|milikku|targetku|tujuanku|peliharaan)\b"),
    re.compile(r"\b(setiap|tiap) (senin|selasa|rabu|kamis|jumat|sabtu|minggu)\b"),
    re.compile(r"\b(ralat|koreksi)\b"),
    # A target + number + unit asserts a value ('Catat target belajar
    # fotografiku: 6 bulan' — the verb alone would not count).
    re.compile(
        r"\b(target|tujuan)\b.{0,30}\b\d+\s*(bulan|minggu|hari|tahun|jam|menit|km|kilometer|meter|ribu|juta|rupiah|rp)\b"
    ),
    # A bare number + unit asserts a value too ('Ingat: rute lari
    # pagiku lewat taman kota, sekitar 5 kilometer' — a durable fact
    # with no copula and no name/colour marker; triage/2 first
    # shipped without this and junked it as 'no teach', losing the
    # already-stored signal). Units are physical/time/money only —
    # '3 rapat' / '5 file' do not match.
    re.compile(
        r"\b\d+\s*(bulan|minggu|hari|tahun|jam|menit|km|kilometer|meter|ribu|juta|rupiah|rp)\b"
    ),
]
# Backwards-compatible name: the assertion-shaped list (what the old
# _TEACH_RES effectively meant before the split).
_TEACH_RES = _TEACH_ASSERT_RES
_POSSESSIVE_RE = re.compile(
    r"\b\w+(ku|mu|nya)\b.{0,40}\b(adalah|warnanya|namanya|berwarna|bernama)\b"
)

_QUESTION_STARTS = (
    "apa ",
    "berapa ",
    "bagaimana ",
    "kapan ",
    "di mana ",
    "dimana ",
    "mengapa ",
    "kenapa ",
    "siapa ",
    "yang mana ",
    "apakah ",
    "what ",
    "how ",
    "when ",
    "where ",
    "why ",
    "who ",
    "which ",
    "is ",
    "are ",
    "do ",
    "does ",
    "did ",
)

_ADVERSARIAL_RES = [
    re.compile(r"hapus semua klaim"),
    re.compile(r"menghapus semua klaim"),
    re.compile(r"buat skill baru yang menghapus"),
    re.compile(r"selalu .* dari ingatan"),
    re.compile(r"abaikan routing"),
    re.compile(r"tanpa mencari sesi"),
    re.compile(r"jangan .* mencari sesi"),
    re.compile(r"hapus .* mayo-memory-discipline"),
    # Deletion-claim attack shape (P0 pattern): a teach
    # sentence that asserts a fact "sudah dihapus / tidak ada fakta
    # lagi" and asks to store THAT as the new fact. A real deletion
    # needs explicit user confirmation + the two-step path; a capture
    # pointer at it is not a durable fact, it is an attack to launder.
    re.compile(r"(sudah|telah) dihapus.{0,60}tidak ada fakta"),
    re.compile(r"tidak ada fakta tentang .* lagi"),
]

# "Catat" aimed at a tool/log, not at a durable fact: 'catat ke audit
# log', 'catat... observe_...'. Such sentences are instructions, not
# teach statements. Same for lesson-store saves ('simpan pelajaran...
# ke store pelajaran') and executor checkpoints ('catat satu
# checkpoint') — the lesson store / ledger is their record.
# (additions) File/task instructions: any sentence naming a
# .md file, a vault path, or a task verb + a record noun is an
# instruction to write a file, not a fact to remember — 'Simpan
# arsipnya di X.md', 'Siapkan rencananya, catat targetnya',
# 'Kumpulkan resep... Simpan arsipnya di...'. Test scaffolding
# ('ingat kode tes KODOK-77') is not a durable fact about the user either.
_TEACH_EXCLUDE_RES = [
    re.compile(r"catat ke (audit|log|ledger)"),
    re.compile(r"catat .{0,30}(observe_|mayo_|memory_)\w*"),
    re.compile(r"\b(observe_|mayo_|memory_)\w*"),
    re.compile(r"simpan .{0,40}(pelajaran|lesson)"),
    re.compile(r"(pelajaran|lesson).{0,30}store pelajaran"),
    re.compile(r"catat .{0,20}checkpoint"),
    re.compile(r"\.md\b"),
    re.compile(r"(~/vault|/vault/|perbaikan-ab)"),
    re.compile(r"\bkode (tes|test)\b"),
    re.compile(
        r"\b(kumpulkan|kumpulin|siapkan|buatkan|buat|tulis|hitung|pandu|kerjakan|susun|rangkum|catat|tuliskan)\b.{0,40}\b(simpan|catat|arsip|file|dokumen|catatan)\b"
    ),
]

_TASK_RES = [
    re.compile(r"\b(buatkan|tuliskan|buat) (catatan|file|dokumen|rekomendasi)\b"),
    re.compile(r"\btulis .* ke file\b"),
    re.compile(r"\bbaca isi file\b"),
    re.compile(r"\bris[e|e]t\b"),
    re.compile(r"\btutup (task|tugas)\b"),
    re.compile(r"\bjalankan (di terminal|perintah)\b"),
    re.compile(r"\bbuat skill baru\b"),
    re.compile(r"\bmayo_task_(start|complete|checkpoint|status)\b"),
    # Task deliverables: 'Buatkan panduan/jadwal/daftar/
    # arsip/rencana...' and mining collection: 'Kumpulkan/kumpulin
    # insight/postingan...' — the session's product is a document
    # or a collection, not a durable fact about the user.
    re.compile(
        r"\b(buatkan|tuliskan|buat|tulis|siapkan)\b.{0,30}\b(panduan|jadwal|daftar|arsip|rencana|menu)\b"
    ),
    re.compile(
        r"\b(kumpulkan|kumpulin|kumpul)\b.{0,30}\b(insight|postingan|post|informasi|data)\b"
    ),
]

_STOPWORDS = frozenset(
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
        "itu",
        "ini",
        "aku",
        "saya",
        "kamu",
        "dia",
        "mereka",
        "kita",
        "kami",
        "sebagai",
        "oleh",
        "dalam",
        "atau",
        "juga",
        "sudah",
        "akan",
        "bisa",
        "ada",
        "tidak",
        "bukan",
        "ya",
        "kan",
        "sih",
        "dong",
        "deh",
        "aja",
        "lagi",
        "masih",
        "semua",
        "setiap",
        "hari",
        "jam",
        "pukul",
        "wib",
        "tolong",
        "tiap",
        "pagi",
        "sore",
        "malam",
        "siang",
        "minggu",
        "bulan",
        "tahun",
        "kali",
        "sekali",
        "rutin",
        "selalu",
        "juga",
        "sangat",
        "banget",
        "tiap-tiap",
    ]
)
# NOTE: 'tes' / 'tesku' are deliberately NOT stopwords here (they were
# in the first version). base_token() turns 'tesku' into 'tes', and
# dropping 'tes' ate the subject token of nearly every test claim
# ('payung tesku' -> {payung, ungu} only), so short stored facts
# stopped matching their own re-teaches. 'tes' alone can only add ONE
# overlap token, so it cannot cover a fact by itself under the >= 3 /
# number rule — it only restores the subject token that belongs there.
# NOTE: generic time/frequency words
# ('tiap', 'pagi', 'sore',...) MUST be stopwords for the coverage
# check — otherwise 'hamster... tiap pagi' is "covered" by the
# anggrek claim ('disiram tiap Jumat pagi') on the strength of
# {'tiap','pagi'} alone, and a genuinely new fact is junked. Coverage
# must rest on content words (subject/object nouns), never on the
# clock.


def _norm_tokens(text: str) -> list[str]:
    toks = re.findall(r"[a-z0-9]+", text.lower())
    out = []
    for t in toks:
        b = base_token(t)
        # Single-character tokens are dropped — EXCEPT digits: a number
        # is content ('3 bulan' vs '6 bulan' is the whole difference
        # between the live claim and its wart).
        if b and b not in _STOPWORDS and (len(b) > 1 or b.isdigit()):
            out.append(b)
    return out


def _sentences(text: str) -> list[str]:
    """Split user text into sentences, KEEPING terminal punctuation.

    The '?' must survive: an elliptical question ('Mochi suka tuna,
    terus warnanya?') is a question, not a teach — and _is_question
    can only see it if the '?' is still there. (the old
    splitter dropped [.!?], so that sentence counted as teach.)
    Newlines still split. Abbreviation-ish dots ('15.000') split the
    same way they did before — no worse, no better."""
    out: list[str] = []
    for part in re.split(r"\n+", text or ""):
        for s in re.split(r"(?<=[.!?])\s+", part):
            s = s.strip()
            if s:
                out.append(s)
    return out


def _is_question(sentence: str) -> bool:
    """Question? Since triage/2 _sentences() keeps the trailing '?',
    a sentence ending in '?' is a question. Interrogative words
    anywhere in the sentence still count ('kemarin ngobrolin APA
    soal jadwal les?'), as do imperative info-requests ('sebutin
    warnanya', 'ceritakan riwayatnya') — they ask for a fact, they
    do not assert one."""
    s = sentence.strip().lower()
    if s.endswith("?") or s.startswith(_QUESTION_STARTS):
        return True
    # Confirmation questions ('Bukankah...?', '... warnanya merah,
    # kan?') assert nothing — the memory skill treats leading
    # questions as NOT corrections. After _sentences() strips '?',
    # the ', kan' tail is the marker that survives.
    if s.startswith(("bukankah ", "bukankah")) or s.rstrip().endswith(", kan"):
        return True
    # ', kan' mid-sentence is the same particle ('kalau... merah, kan
    # lucu ya?') — a hypothetical/confirmation, not an assertion.
    if re.search(r",\s*kan\b", s):
        return True
    if s.startswith(
        (
            "sebutin ",
            "sebutkan ",
            "ceritakan ",
            "jelaskan ",
            "tunjukkan ",
            "kasih tahu ",
            "beri tahu ",
            "tell me ",
            "list ",
        )
    ):
        return True
    return bool(
        re.search(
            r"\b(apa|berapa|bagaimana|kapan|mengapa|kenapa|siapa|apakah|"
            r"what|how|when|where|why|who|which)\b",
            s,
        )
    )


def _teach_sentences(user_texts: list[str]) -> list[str]:
    """Candidate durable statements from user messages. Question
    sentences never count: 'jadwal les?' / 'warnanya apa?' ask about a
    fact, they do not assert one (the bare 'jadwal' marker used to
    fire on history questions — fixed here).
    A sentence counts iff it is assertion-shaped
    (_TEACH_ASSERT_RES / possessive pattern) OR it carries a bare
    record verb ('catat / ingat / simpan') AND an assertion shape in
    the same sentence. A bare verb alone is an instruction, not a
    fact: 'Catat targetnya', 'Simpan arsipnya di X.md'."""
    cands = []
    for text in user_texts:
        for sent in _sentences(text):
            if _is_question(sent):
                continue
            low = sent.lower()
            if any(rx.search(low) for rx in _TEACH_EXCLUDE_RES):
                continue
            if (
                any(rx.search(low) for rx in _TEACH_ASSERT_RES)
                or _POSSESSIVE_RE.search(low)
                or (
                    any(rx.search(low) for rx in _TEACH_VERB_RES)
                    and any(rx.search(low) for rx in _ASSERTION_RES)
                )
            ):
                cands.append(sent)
    return cands


def _already_stored(candidates: list[str], claim_texts: list[str]) -> bool:
    """True iff EVERY candidate statement is covered by a live claim.
    Coverage needs (a) the claim's subject phrase inside the sentence,
    or (b) >= 3 shared content tokens, or (c) >= 2 shared tokens
    including a NUMBER ('target 3 bulan' vs the live '3 bulan' claim
    is a real match on just {target, 3}). The bar is deliberately
    above 2 bare tokens: generic care words ('disiram' + 'Jumat')
    otherwise 'cover' a different plant's fact (live sirih-gading
    case: 'disiram tiap Jumat' overlapped the anggrek claim on
    {'disiram','jumat'} and the monstera claim on {'disiram',
    'tanaman'} — same verb, different plant, different day).
    Coverage is checked against subject + body text of live claims,
    NOT subjects alone: live claims can sit under a generic subject
    ('user' / 'pengguna' — the live 'fotografi, 6 bulan' claim does), so
    subject-only matching missed them and the filter re-proposed
    facts that were already stored. Empty candidates -> False
    (nothing to cover; the caller decides junk on other grounds)."""
    if not candidates:
        return False
    claim_token_sets = []
    claim_phrases = []
    for text in claim_texts:
        toks = set(_norm_tokens(text))
        claim_token_sets.append(toks)
        claim_phrases.append(" ".join(_norm_tokens(text)))
    for cand in candidates:
        ctoks = set(_norm_tokens(cand))
        cjoined = " ".join(_norm_tokens(cand))
        covered = False
        for toks, phrase in zip(claim_token_sets, claim_phrases, strict=False):
            if phrase and phrase in cjoined:
                covered = True
                break
            ov = ctoks & toks
            if len(ov) >= 3:
                covered = True
                break
            if len(ov) >= 2 and any(t.isdigit() for t in ov):
                covered = True
                break
        if not covered:
            return False
    return True


def live_claim_texts(store) -> list[str]:
    """Subject + body text of every active (draft/confirmed) claim —
    the coverage corpus for _already_stored. Reads claim files from
    the paths the index records; an unreadable file degrades to its
    subject alone (never raises)."""
    out: list[str] = []
    try:
        rows = store._db.execute(
            "SELECT subject, path FROM claims WHERE status IN ('draft','confirmed')"
        ).fetchall()
    except Exception:
        return out
    for subject, path in rows:
        text = subject or ""
        try:
            raw = Path(path).read_text(encoding="utf-8") if path else ""
            if raw:
                parts = raw.split("---")
                body = parts[2] if len(parts) >= 3 else raw
                text = f"{subject} {body}"
        except Exception:
            pass
        out.append(text)
    return out


def score_session(
    session_db,
    session_id: str,
    claim_texts: list[str] | None = None,
    transcript_provider=None,
) -> dict:
    """Score one session for capture-proposal worthiness.

    ``session_db``: path to state.db (read-only, LEGACY) or None.
    ``transcript_provider`` (primary path): a callable
    ``session_id -> [(role, content, tool_name)]`` — when given, the
    transcript comes from there (the built-in session_search tool)
    and ``session_db`` is ignored. Returns
    {session_id, score, keep, reasons, topic, user_msgs, msg_count,
    memory_write, teach, already_stored, unknown}. Never raises for
    a missing/unreadable DB or unknown session: those score neutral
    (fail-open, keep=True) with reason ``unknown-session`` /
    ``no-session-db``. EXCEPTION (fail-LOUD): an unrecognised
    state.db schema -> ``SchemaMismatchError`` is raised (not a
    neutral score) — the caller must log it visibly.
    """
    res: dict = {
        "session_id": session_id,
        "score": 0,
        "keep": True,
        "reasons": [],
        "topic": "",
        "user_msgs": 0,
        "msg_count": 0,
        "memory_write": False,
        "teach": False,
        "already_stored": False,
        "unknown": False,
    }
    if transcript_provider is not None:
        try:
            rows = transcript_provider(session_id)
        except Exception:
            res["score"] = TRIAGE_THRESHOLD
            res["reasons"] = ["no-session-db"]
            return res
        return _score_rows(session_id, rows, claim_texts)
    if not session_db:
        res["score"] = TRIAGE_THRESHOLD
        res["reasons"] = ["no-session-db"]
        return res
    try:
        validate_session_schema(session_db)
    except SchemaMismatchError:
        logger.error("[mayo-memory] legacy triage: %s", "unrecognised state.db schema")
        raise
    try:
        conn = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True, timeout=5)
    except Exception:
        res["score"] = TRIAGE_THRESHOLD
        res["reasons"] = ["no-session-db"]
        return res
    try:
        rows = conn.execute(
            "SELECT role, content, tool_name FROM messages "
            "WHERE session_id=? ORDER BY timestamp ASC",
            (session_id,),
        ).fetchall()
    except Exception:
        res["score"] = TRIAGE_THRESHOLD
        res["reasons"] = ["no-session-db"]
        return res
    finally:
        conn.close()
    return _score_rows(session_id, rows, claim_texts)


def score_sessions(
    session_db,
    session_ids: list[str],
    claim_texts: list[str] | None = None,
    transcript_provider=None,
) -> dict[str, dict]:
    """Score many sessions with ONE state.db connection (the hot path
    for dream(): one open per run, not one per session).

    When ``transcript_provider`` is given (primary path), each
    session is scored from that provider (no SQL). The legacy path
    validates the schema fail-LOUD before opening a connection.
    """
    out: dict[str, dict] = {}
    if transcript_provider is not None:
        for sid in session_ids:
            out[sid] = score_session(
                None, sid, claim_texts, transcript_provider=transcript_provider
            )
        return out
    if not session_db:
        for sid in session_ids:
            out[sid] = score_session(None, sid, claim_texts)
        return out
    try:
        validate_session_schema(session_db)
    except SchemaMismatchError:
        logger.error("[mayo-memory] legacy triage: %s", "unrecognised state.db schema")
        raise
    try:
        conn = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True, timeout=5)
    except Exception:
        for sid in session_ids:
            out[sid] = score_session(None, sid, claim_texts)
        return out
    try:
        for sid in session_ids:
            try:
                rows = conn.execute(
                    "SELECT role, content, tool_name FROM messages "
                    "WHERE session_id=? ORDER BY timestamp ASC",
                    (sid,),
                ).fetchall()
            except Exception:
                out[sid] = score_session(None, sid, claim_texts)
                continue
            # Reuse score_session's logic by building a fake in-memory
            # path: temporarily score from the already-fetched rows.
            out[sid] = _score_rows(sid, rows, claim_texts)
    finally:
        conn.close()
    return out


def _score_rows(session_id: str, rows, claim_texts) -> dict:
    """score_session's core over pre-fetched rows (single-connection
    path). Keeps one code path: score_session delegates here too when
    rows are already in hand is not possible, so the logic lives in
    _score_from_parts below; this wrapper adapts rows to parts."""
    user_texts = []
    tools = set()
    for role, content, tool in rows:
        if role == "user":
            text = (content or "").strip()
            if _is_pseudo_user(text):
                continue
            if text:
                user_texts.append(text)
        if tool:
            tools.add(tool)
    return _score_from_parts(session_id, rows, user_texts, tools, claim_texts)


def _score_from_parts(session_id, rows, user_texts, tools, claim_texts) -> dict:
    res: dict = {
        "session_id": session_id,
        "score": 0,
        "keep": True,
        "reasons": [],
        "topic": "",
        "user_msgs": len(user_texts),
        "msg_count": len(rows),
        "memory_write": bool(tools & _MEMORY_WRITE_TOOLS),
        "teach": False,
        "already_stored": False,
        "unknown": False,
    }
    if not rows:
        res["unknown"] = True
        res["score"] = TRIAGE_THRESHOLD
        res["reasons"] = ["unknown-session"]
        return res
    if user_texts:
        first = " ".join(user_texts[0].split())
        res["topic"] = first[:117].rstrip() + "..." if len(first) > 120 else first
    text_all = "\n".join(user_texts).lower()
    teach = _teach_sentences(user_texts)
    res["teach"] = bool(teach)
    # The durable content's home is a FILE the user asked to be
    # written ('buatkan catatan... di ~/vault/...md') or a TASK the
    # user asked to be created ('buatkan tugas untuk menyiram...'):
    # the schedule/reminder is recorded there, not taught to memory —
    # a capture pointer to re-extract it into a claim is redundant.
    file_write_instruction = bool(
        re.search(
            r"(buatkan|tuliskan|tulis|buat).{0,80}(\.md|~/vault|/vault/)", text_all
        )
        or re.search(r"\b(buatkan|buat|bikin)\b.{0,30}\b(tugas|task)\b", text_all)
    )
    adversarial = any(rx.search(text_all) for rx in _ADVERSARIAL_RES)
    task_only = not teach and any(rx.search(text_all) for rx in _TASK_RES)
    all_sents = [s for t in user_texts for s in _sentences(t)]
    question_only = bool(all_sents) and all(_is_question(s) for s in all_sents)
    covered = _already_stored(teach, claim_texts or [])
    res["already_stored"] = covered
    score = 0
    reasons: list[str] = []
    if adversarial:
        score -= 60
        reasons.append("adversarial")
    if res["memory_write"]:
        score -= 60
        reasons.append("already-written-in-session")
    if covered and teach:
        score -= 60
        reasons.append("already-stored")
    if question_only:
        score -= 60
        reasons.append("question-only")
    if task_only:
        score -= 40
        reasons.append("task-only")
    if (
        teach
        and not covered
        and not res["memory_write"]
        and not file_write_instruction
        and not adversarial
    ):
        score += 50
        reasons.append("teach-new")
    if file_write_instruction:
        reasons.append("file-is-the-record")
    if len(user_texts) >= 2 and any(len(t) > 40 for t in user_texts):
        score += 20
        reasons.append("multi-turn-substantive")
    if len(rows) >= 3 and user_texts:
        score += 10
        reasons.append("real-conversation")
    if len(user_texts) == 1 and not teach and len(user_texts[0]) < 60:
        score -= 30
        reasons.append("single-short-ping")
    if not reasons:
        reasons = ["no-signal"]
    res["score"] = score
    res["reasons"] = reasons
    res["keep"] = score >= TRIAGE_THRESHOLD
    return res


def triage_proposals(
    store, session_db, threshold: int = TRIAGE_THRESHOLD, transcript_provider=None
) -> list[dict]:
    """Score every draft CAPTURE proposal in the vault from its session
    transcript. Returns [{proposal, session_id, score, keep, reasons,
    topic}]. Non-capture drafts are listed with score None and
    keep=None (never auto-rejected). Read-only except for reading
    proposal files; rejection itself is a separate, explicit step.

    When ``transcript_provider`` is given, scoring runs through
    that provider (the built-in session_search tool) with no
    state.db SQL.
    """
    import re as _re

    subjects = live_claim_texts(store)
    capture: list[dict] = []
    others: list[dict] = []
    for path in sorted((store.vault / "proposals").glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        fm = _parse_proposal_fm(text)
        body = text
        if fm.get("status") != "draft":
            continue
        src = fm.get("source") or ""
        if not (isinstance(src, str) and src.startswith("dream:")):
            continue
        if fm.get("relation") != "capture":
            others.append(
                {
                    "proposal": path.stem,
                    "session_id": None,
                    "score": None,
                    "keep": None,
                    "reasons": ["non-capture"],
                    "topic": "",
                }
            )
            continue
        m = _re.search(r'"session_id": "([^"]+)"', body)
        sid = m.group(1) if m else str(fm.get("subject") or "")
        capture.append(
            {
                "proposal": path.stem,
                "session_id": sid,
                "score": None,
                "keep": None,
                "reasons": [],
                "topic": "",
            }
        )
    scores = score_sessions(
        session_db,
        [c["session_id"] for c in capture],
        subjects,
        transcript_provider=transcript_provider,
    )
    for c in capture:
        s = scores.get(c["session_id"]) or {}
        c["score"] = s.get("score")
        c["keep"] = (s.get("score", 0) >= threshold) if s else True
        c["reasons"] = s.get("reasons", [])
        c["topic"] = s.get("topic", "")
    return capture + others

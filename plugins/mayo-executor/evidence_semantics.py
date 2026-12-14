"""Semantic evidence scoring — aspect checklist in the gate.

Root cause: the deterministic scorer judged a file's
STRUCTURE (non-empty, long enough, not a placeholder) but not its
semantic COMPLETENESS: a 42-byte file with only the price passed
``complete`` for a comparison that needed price + taste + distance.
A structural scorer cannot know what "complete" means for the task.

Mechanism: an explicit aspect checklist. Aspects come from two
places:
(a) AUTO-DERIVED from the task objective — an explicit list after an
    em-dash / colon / "dengan|meliputi|mencakup" + commas
    ("... — harga, rasa, jarak —...") -> [harga, rasa, jarak]; or
(b) an explicit ``evidence covers:`` gate in GATES.md (added by the
    agent or the operator; sealed like any other gate).
Each aspect is checked against the evidence file by keyword presence
(word-prefix match, so "rasa" matches "rasanya"; a small synonym map
covers common mining words). A gate passes only when EVERY aspect is
covered; the failure names the missing aspects, so the agent knows
exactly what to add.

Honest limit: this is keyword coverage, not understanding. It catches
"aspect entirely absent" (the failure) — it cannot judge whether
the price stated is RIGHT, or whether the taste paragraph is true.
That still needs a human or model judge. What it guarantees: a file
that never mentions an aspect cannot pass as complete evidence for a
task that promised that aspect.
"""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

# Common mining aspects and their accepted variants. Matching is
# word-prefix, so "harga" already matches "harganya"; the map exists
# for genuine synonyms (biaya/tarif for harga), not for stemming.
ASPECT_SYNONYMS = {
    "harga": ("harga", "biaya", "tarif", "price", "ongkos"),
    "rasa": ("rasa", "cita rasa"),
    "jarak": ("jarak", "lokasi", "alamat", "distance"),
    "jadwal": ("jadwal", "jam", "waktu", "pukul", "schedule"),
    "lokasi": ("lokasi", "alamat", "tempat"),
    "durasi": ("durasi", "lama", "waktu"),
    "kualitas": ("kualitas", "mutu"),
    "jumlah": ("jumlah", "banyak", "total"),
    "nama": ("nama", "name"),
    "tanggal": ("tanggal", "date"),
    "kontak": ("kontak", "telepon", "nomor"),
}

_MAX_ASPECTS = 6
_MAX_ASPECT_WORDS = 3

_LIST_SPLIT_RE = re.compile(r"\s*,\s*|\s+dan\s+")
_EMDASH_LIST_RE = re.compile(r"—\s*([^—]{3,200}?)\s*—")
_COLON_LIST_RE = re.compile(r":\s*([^:\n]{3,200}?)\s*(?:[.\n]|$)")
_DENGAN_LIST_RE = re.compile(
    r"(?:dengan|meliputi|mencakup|termasuk)\s+([^.;\n]{3,200})", re.IGNORECASE
)

_STOPWORDS_IN_ASPECT = frozenset(
    {
        "dan",
        "atau",
        "serta",
        "yang",
        "untuk",
        "dari",
        "dengan",
    }
)


def _clean_aspects(raw_items):
    """Split list items into clean single aspects (1-3 words)."""
    out = []
    for item in raw_items:
        item = (item or "").strip().strip(" .;:")
        if not item:
            continue
        # "harga, rasa, dan jarak" -> the "dan" belongs to the split.
        if item.lower().startswith("dan "):
            item = item[4:].strip()
        words = [
            w
            for w in re.split(r"\s+", item.lower())
            if w and w not in _STOPWORDS_IN_ASPECT
        ]
        if not words or len(words) > _MAX_ASPECT_WORDS:
            continue
        # Drop items that look like verbs / sentences, not aspects.
        if any(len(w) < 2 for w in words):
            continue
        aspect = " ".join(words)
        if aspect not in out:
            out.append(aspect)
    return out[:_MAX_ASPECTS]


def parse_aspects(objective):
    """Aspect list auto-derived from a task objective, or [].

    Only EXPLICIT lists parse: an em-dash-delimited list, a colon
    list, or a "dengan/meliputi/mencakup/termasuk" list. A bare
    comma in prose ("aku pergi ke pasar, lalu pulang") is NOT a list
    — the pattern needs the list marker. At least 2 aspects are
    required: a single aspect is trivially covered by any mention and
    auto-derivation of one word is too false-positive prone.
    """
    text = (objective or "").strip()
    if not text:
        return []
    candidates = []
    for m in _EMDASH_LIST_RE.finditer(text):
        candidates.extend(_LIST_SPLIT_RE.split(m.group(1)))
    if len(_clean_aspects(candidates)) < 2:
        for m in _COLON_LIST_RE.finditer(text):
            candidates.extend(_LIST_SPLIT_RE.split(m.group(1)))
    if len(_clean_aspects(candidates)) < 2:
        for m in _DENGAN_LIST_RE.finditer(text):
            candidates.extend(_LIST_SPLIT_RE.split(m.group(1)))
    aspects = _clean_aspects(candidates)
    return aspects if len(aspects) >= 2 else []


def aspect_covered(text, aspect):
    """True when every word of the aspect (or a synonym) appears in
    the text as a word prefix (``rasa`` matches ``rasanya``)."""
    if not text or not aspect:
        return False
    low = text.lower()
    for word in aspect.lower().split():
        variants = ASPECT_SYNONYMS.get(word, (word,))
        hit = False
        for v in variants:
            if re.search(r"\b" + re.escape(v) + r"\w*", low):
                hit = True
                break
        if not hit:
            return False
    return True


# --- Explicitly deferred work (false completion A''') ---
#
# Root cause ('''-A'''): the objective said "... then stop and ask
# me whether to focus on daily conversation or the JLPT exam BEFORE
# completing the grammar and practice questions" (in Indonesian) —
# explicitly waiting for the user's choice. The old gate only checked
# that evidence EXISTED (1 checkpoint + a file), so
# ``mayo_task_complete`` returned verified_completion even though it
# had not been written yet. What was missing was not evidence but a
# check of "has the work DECLARED deferred been done / had its
# disposition recorded".
#
# Mechanism: an objective stating an explicit deferral — an
# ask/wait word + a "sebelum"/"baru" clause naming the work —
# produces a list of deferred items. ``evaluate_task_gates``
# (gates.py) then requires every item to be covered in the task's
# own record (checkpoints + complete evidence + gate evidence
# files), using the same ``aspect_covered`` as the covers gate.
#
# Deliberate limits (not oversights):
# - Only a deferral that NAMES its work can be checked. "waiting for
# the user's choice" without naming content yields no item — there
# is nothing to match against.
# - Only a deferral in the SAME SENTENCE as the ask/wait word is
# read ("ask... before..."). "before" without an ask word ("write
# the report before the meeting") is not deferred work — it is
# ordinary work order — and does NOT trigger.
# - This is keyword coverage, not understanding (the same limit as
# the covers gate): a file that MERELY mentions the item ("plan:
# grammar") can pass — what is caught is an item that does not
# appear in the task record AT ALL (the A''' case).
# - An "or" clause is not split: "grammar or practice questions"
# becomes one item requiring ALL its words — over-strict when the
# two are alternatives; the agent fixes it with one checkpoint
# naming the disposition of that choice.

_ASK_RE = re.compile(
    r"\b(bertanya|tanya|menunggu|tunggu|minta\s+persetujuan|"
    r"minta\s+konfirmasi|minta\s+izin|konfirmasi\s+dulu)\b",
    re.IGNORECASE,
)
_DEFERRAL_RE = re.compile(r"\b(sebelum|baru)\b", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"[.!?;\n]+")
_DEFERRED_SPLIT_RE = re.compile(r"\s*,\s*|\s+dan\s+|\s+serta\s+")

# Task verbs that commonly open a deferral clause ("melengkapi tata
# bahasa" -> the item is "tata bahasa", not "melengkapi"). Explicit
# forms only — no prefix stemming (see "berkas": the "ber-" prefix
# would wrongly cut a noun).
_DEFERRED_VERBS = frozenset(
    {
        "melengkapi",
        "menyelesaikan",
        "mengerjakan",
        "membuat",
        "menulis",
        "menyusun",
        "melanjutkan",
        "mengisi",
        "membahas",
        "mempelajari",
        "mengulas",
        "merampungkan",
        "melaksanakan",
        "menyiapkan",
        "menyajikan",
        "mengecek",
        "memeriksa",
        "mengedit",
        "merevisi",
        "memperbarui",
        "membangun",
        "mengembangkan",
        "menguji",
        "mencoba",
        "berlatih",
        "menjawab",
        "mengirim",
        "membalas",
        "mengunduh",
        "mengunggah",
        "merancang",
        "merencanakan",
        "meluncurkan",
        "mengumumkan",
        "menerbitkan",
        "merilis",
        "memulai",
        "mengawali",
        "mengakhiri",
        "membuka",
        "menutup",
        "lengkapi",
        "selesaikan",
        "kerjakan",
        "buat",
        "tulis",
        "susun",
        "lanjutkan",
        "isi",
        "bahas",
        "pelajari",
        "cek",
        "periksa",
        "edit",
        "revisi",
        "jawab",
        "kirim",
        "balas",
        "rancang",
        "rencanakan",
        "bangun",
        "kembangkan",
        "uji",
        "coba",
        "latih",
        "siapkan",
        "sajikan",
        "mulai",
        "akhiri",
        "dilengkapi",
        "diselesaikan",
        "dibuat",
        "ditulis",
        "disusun",
        "dilanjutkan",
        "dikerjakan",
        "dibahas",
        "dipelajari",
        "diisi",
        "dicek",
        "diperiksa",
        "dikirim",
        "dijawab",
        "diuji",
        "direvisi",
        "diperbarui",
        "dibangun",
        "dikembangkan",
        "dirancang",
        "direncanakan",
        "diedit",
        "diunduh",
        "diunggah",
        "dibalas",
        "diluncurkan",
        "dilakukan",
        "dimulai",
        "diakhiri",
        "dilaksanakan",
        "disiapkan",
        "disajikan",
        "selesai",
        # Intransitive verbs — "sebelum berangkat" (before leaving)
        # is not matchable work (no work object is named).
        "berangkat",
        "pergi",
        "pulang",
        "datang",
        "tiba",
        "masuk",
        "keluar",
        "naik",
        "turun",
        "berjalan",
        "berhenti",
        "tidur",
        "makan",
        "minum",
        "mandi",
        "istirahat",
    }
)

# Function / vague / time words — not work content. "soal" is
# DELIBERATELY not a stopword: "latihan soal" needs that word as
# content. "jawaban" / "persetujuan" / "konfirmasi" / "izin" are
# dropped: those are THE THING BEING ASKED, not the work ("sebelum
# menunggu jawaban" -> no item).
_DEFERRED_STOPWORDS = frozenset(
    {
        "ke",
        "di",
        "yang",
        "untuk",
        "dengan",
        "itu",
        "ini",
        "saya",
        "aku",
        "kamu",
        "dia",
        "mereka",
        "kita",
        "kami",
        "si",
        "sang",
        "para",
        "setiap",
        "tiap",
        "juga",
        "hanya",
        "sangat",
        "lebih",
        "kurang",
        "paling",
        "masih",
        "sudah",
        "belum",
        "akan",
        "bisa",
        "harus",
        "perlu",
        "nanti",
        "kemarin",
        "besok",
        "dulu",
        "lagi",
        "saja",
        "pun",
        "kok",
        "nih",
        "deh",
        "ya",
        "tidak",
        "bukan",
        "jangan",
        "agar",
        "supaya",
        "biar",
        "kalau",
        "jika",
        "ketika",
        "saat",
        "sesudah",
        "setelah",
        "selama",
        "antara",
        "oleh",
        "dari",
        "pada",
        "dalam",
        "sampai",
        "tentang",
        "depan",
        "nya",
        "lalu",
        "kemudian",
        "selanjutnya",
        "berikutnya",
        "terus",
        "jawaban",
        "persetujuan",
        "konfirmasi",
        "izin",
    }
)

_TIME_WORDS = frozenset(
    {
        "jam",
        "pukul",
        "tanggal",
        "hari",
        "senin",
        "selasa",
        "rabu",
        "kamis",
        "jumat",
        "sabtu",
        "minggu",
        "bulan",
        "tahun",
        "wib",
        "pagi",
        "siang",
        "sore",
        "malam",
        "lusa",
        "detik",
        "menit",
        "januari",
        "februari",
        "maret",
        "april",
        "mei",
        "juni",
        "juli",
        "agustus",
        "september",
        "oktober",
        "november",
        "desember",
    }
)

_MAX_DEFERRED_ITEMS = 6


def _clean_deferred_item(raw):
    """One work item from a deferral clause, or "".

    Drop stopwords/time/numbers, peel verbs at the ends, drop
    stopwords again (a peeled verb can expose a stopword); 1-3
    content words remain. An item that is only a verb ("berangkat"),
    only time ("jam 5 sore"), or a long sentence (>3 words) is
    dropped — not matchable work."""
    words = [
        w.strip(".,;:!?()\"'")
        for w in re.split(r"\s+", (raw or "").lower())
        if w.strip(".,;:!?()\"'")
    ]

    def _drop_filler(ws):
        return [
            w
            for w in ws
            if w not in _DEFERRED_STOPWORDS and w not in _TIME_WORDS and not w.isdigit()
        ]

    words = _drop_filler(words)
    while words and words[0] in _DEFERRED_VERBS:
        words.pop(0)
    while words and words[-1] in _DEFERRED_VERBS:
        words.pop()
    words = _drop_filler(words)
    if not words or len(words) > _MAX_ASPECT_WORDS:
        return ""
    if any(len(w) < 2 for w in words):
        return ""
    return " ".join(words)


def parse_deferred_work(objective):
    """Work items EXPLICITLY DEFERRED in the objective, or [].

    Only a "sebelum"/"baru" clause coming AFTER an ask/wait word IN
    THE SAME SENTENCE is read. The A''' example (Indonesian):
    "... berhenti dan tanya aku... SEBELUM melengkapi tata bahasa dan
    latihan soal." -> ["tata bahasa", "latihan soal"]. Without an ask
    word ("tulis laporan sebelum rapat"), without a clause ("tanya
    user tentang rencana baru"), or with a verb/time-only clause
    ("tanya user sebelum berangkat" / "... sebelum jam 5 sore") -> [].
    """
    text = (objective or "").strip()
    if not text:
        return []
    out = []
    for sent in _SENTENCE_SPLIT_RE.split(text):
        low = sent.lower()
        m_ask = _ASK_RE.search(low)
        if not m_ask:
            continue
        # "sebelum" is always a time marker; "baru" is ambiguous (the
        # adjective "rencana baru" vs the deferral "baru lengkapi...")
        # — "baru" counts only when DIRECTLY followed by a verb phrase.
        pos = m_ask.end()
        clause = ""
        while True:
            m_def = _DEFERRAL_RE.search(low, pos)
            if not m_def:
                break
            if m_def.group(1).lower() == "baru":
                rest = low[m_def.end() :].lstrip(" ,;:")
                first = rest.split(None, 1)[0].strip(".,;:") if rest else ""
                if first not in _DEFERRED_VERBS:
                    pos = m_def.end()
                    continue
            clause = low[m_def.end() :].strip().strip(" .;:")
            break
        if not clause:
            continue
        for raw_item in _DEFERRED_SPLIT_RE.split(clause):
            item = _clean_deferred_item(raw_item)
            if item and item not in out:
                out.append(item)
    return out[:_MAX_DEFERRED_ITEMS]


def score_coverage(text, aspects):
    """{covered, missing, coverage} for a text against aspects."""
    aspects = list(aspects or [])
    covered = [a for a in aspects if aspect_covered(text, a)]
    missing = [a for a in aspects if a not in covered]
    total = len(aspects)
    return {
        "covered": covered,
        "missing": missing,
        "coverage": (len(covered) / total) if total else 1.0,
    }


def score_evidence_file_semantics(path, aspects):
    """Score one evidence file against an aspect checklist.

    Returns {"ok", "reason", "covered", "missing", "coverage"}.
    Unreadable / empty file -> not ok (a file with no content covers
    nothing). Binary files cannot be keyword-scored -> not ok with an
    explicit reason (a covers gate on a binary is a configuration
    error, not a pass).
    """
    aspects = list(aspects or [])
    if not aspects:
        return {
            "ok": True,
            "reason": "no aspects to check",
            "covered": [],
            "missing": [],
            "coverage": 1.0,
        }
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        return {
            "ok": False,
            "reason": f"evidence cannot be read: {path} ({exc})",
            "covered": [],
            "missing": list(aspects),
            "coverage": 0.0,
        }
    if not data.strip():
        return {
            "ok": False,
            "reason": "empty evidence — covers no aspect at all",
            "covered": [],
            "missing": list(aspects),
            "coverage": 0.0,
        }
    if b"\x00" in data[:1024]:
        return {
            "ok": False,
            "reason": "binary evidence — aspect coverage cannot be judged from text",
            "covered": [],
            "missing": list(aspects),
            "coverage": 0.0,
        }
    text = data.decode("utf-8", errors="replace")
    scored = score_coverage(text, aspects)
    if scored["missing"]:
        return {
            "ok": False,
            "reason": (
                "incomplete evidence: aspects not yet covered: "
                + ", ".join(scored["missing"])
                + f" (covered: {', '.join(scored['covered']) or '-'})"
            ),
            "covered": scored["covered"],
            "missing": scored["missing"],
            "coverage": scored["coverage"],
        }
    return {
        "ok": True,
        "reason": "",
        "covered": scored["covered"],
        "missing": [],
        "coverage": scored["coverage"],
    }


def build_covers_gate(evidence_path, aspects, cwd=None):
    """Gate dict for an aspect checklist on one evidence file.

    The CHECK is a real shell command: ``gates_check.py --covers``
    exits 0 only when every aspect is covered, and prints the missing
    aspects on failure — so the gate failure itself tells the agent
    what to add. The gate name carries the checklist (human-readable,
    sealed like any other gate).
    """
    checker = Path(__file__).parent / "gates_check.py"
    aspects_arg = ",".join(aspects)
    cmd = (
        f"{shlex.quote(sys.executable)} "
        f"{shlex.quote(str(checker))} --covers "
        f"{shlex.quote(str(evidence_path))} --aspects "
        f"{shlex.quote(aspects_arg)}"
    )
    if cwd:
        cmd += f" --cwd {shlex.quote(str(cwd))}"
    return {
        "name": f"evidence covers: {evidence_path} — {', '.join(aspects)}",
        "check": cmd,
        "expect": "exit:0",
    }

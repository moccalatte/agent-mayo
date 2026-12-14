"""Shared deterministic text helpers (Indonesian/English).

Single source of truth for Indonesian suffix normalisation and the
EN->ID token bridge used by recall and mining. Keeping one copy
prevents the copies in different plugins from drifting apart. Pure
functions, stdlib only, no model calls.
"""

from __future__ import annotations

# Colloquial stems: "ingetin" -> "inget" -> "ingat",
# "mutusin" -> "mutus" -> "putus".
_COLLOQUIAL_STEMS = {
    "inget": "ingat",
    "mutus": "putus",
    "nginget": "ingat",
}


def normalize_token(tok: str) -> str:
    """Base form of one Indonesian token (lowercased). Idempotent.

    - possessive -ku/-mu/-nya: belajarku -> belajar, targetnya -> target
    - colloquial -in: ngobrolin -> ngobrol, ingetin -> ingat,
      mutusin -> putus
    - derivational -kan: kerjakan -> kerja, ingatkan -> ingat,
      ringkasannya -> ringkasan (via -nya first)
    """
    t = (tok or "").lower()
    for suf in ("nya", "ku", "mu"):
        if t.endswith(suf) and len(t) - len(suf) >= 3:
            t = t[: -len(suf)]
            break
    if t.endswith("in") and len(t) - 2 >= 4:
        t = t[:-2]
    if t.endswith("kan") and len(t) - 3 >= 3:
        t = t[:-3]
    return _COLLOQUIAL_STEMS.get(t, t)


def base_token(tok: str) -> str:
    """Possessive-only strip ('tesku'=='tes', 'targetku'=='target',
    'warnanya'=='warna'). A possessive suffix is not a new fact.
    Used ONLY by the explicit-correction gate; recall/session query
    expansion uses the fuller ``normalize_token``."""
    t = (tok or "").lower()
    for suf in ("nya", "ku", "mu"):
        if t.endswith(suf) and len(t) - len(suf) >= 3:
            return t[: -len(suf)]
    return t


# Shared stopwords (0.3.10, perbaikan-AB): function words
# dropped from recall queries so FTS5 OR-matching ranks on CONTENT
# words. Before 0.3.10 this set lived only in recall.py (hook path)
# while store.recall() (tool path) matched every token — a vague
# question like "binatang di akuariumku warnanya apa?" ranked on
# "di"/"apa" noise and buried the right claim outside the top 5
# (benchmark paraphrase, measured). Both paths now share
# this one set. session_inject.py (mayo-observe) keeps its own copy
# for now — unifying that one is a separate round (its list differs
# slightly); noted, not silently diverged.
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
        "dengan",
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
    ]
)


# Deterministic EN->ID bridge (minimal map +
# expansion). Only words attested in the 51-prompt matrix EN prompts
# (lesson/schedule/garden/lights) plus the test-claim vocabulary
# (cat/bike/book/bird/coffee/gym/toy + colours + favourite/food/...)
# and common everyday words. The vault claims are Indonesian, so an
# English question with no token overlap ("What colour is my test
# cat?") can only recall the claim via this bridge. NOT a general
# translator: unknown English words simply get no bridge entry and
# fall through to plain FTS (no match, no crash).
EN_TO_ID = {
    # minimal map (matrix //S7)
    "lesson": ("les", "pelajaran"),
    "schedule": ("jadwal",),
    "garden": ("taman", "kebun"),
    "lights": ("lampu",),
    "light": ("lampu",),
    # test-claim vocabulary
    "colour": ("warna",),
    "color": ("warna",),
    "cat": ("kucing",),
    "dog": ("anjing",),
    "bird": ("burung",),
    "bike": ("sepeda",),
    "bicycle": ("sepeda",),
    "book": ("buku",),
    "coffee": ("kopi",),
    "tea": ("teh",),
    "toy": ("mainan",),
    "test": ("tes",),
    "gym": ("gym",),
    "favourite": ("favorit",),
    "favorite": ("favorit",),
    "food": ("makanan",),
    "eat": ("makan",),
    "eats": ("makan",),
    "eating": ("makan",),
    "drink": ("minum", "minuman"),
    "drinks": ("minum", "minuman"),
    "author": ("penulis",),
    "read": ("baca",),
    "wrote": ("tulis", "menulis"),
    "write": ("tulis", "menulis"),
    "morning": ("pagi",),
    "afternoon": ("sore", "siang"),
    "evening": ("sore", "malam"),
    "night": ("malam",),
    "orange": ("oranye",),
    "yellow": ("kuning",),
    "red": ("merah",),
    "blue": ("biru",),
    "green": ("hijau",),
    "black": ("hitam",),
    "white": ("putih",),
    "name": ("nama",),
    "called": ("bernama", "nama"),
    "time": ("jam", "waktu"),
    "times": ("kali",),
    "many": ("banyak",),
    "session": ("sesi",),
    # common everyday words (same mechanism, same bound)
    "language": ("bahasa",),
    "learn": ("belajar",),
    "study": ("belajar",),
    "goal": ("tujuan", "target"),
    "speak": ("bicara",),
    "talk": ("bicara", "ngobrol"),
    "yesterday": ("kemarin",),
    "week": ("minggu",),
    "month": ("bulan",),
    "year": ("tahun",),
    "day": ("hari",),
    "house": ("rumah",),
    "home": ("rumah",),
    "car": ("mobil",),
    "phone": ("telepon", "hp"),
    "computer": ("komputer",),
    "laptop": ("laptop",),
    "work": ("kerja", "pekerjaan"),
    "like": ("suka",),
    "likes": ("suka",),
    "love": ("suka", "cinta"),
    # hardening (regression battery): everyday EN nouns
    # the live paraphrase battery attested as missing — "What colour is
    # my test umbrella?" / "Tell me the hue of my desk lamp" / "What
    # plant do I keep for testing?" / "Is my test pillow grey?" all
    # missed injection before these entries (6/11 -> 11/11 offline).
    # Same bound as the rest of the map: OR-alternatives only.
    "umbrella": ("payung",),
    "lamp": ("lampu",),
    "desk": ("meja",),
    "table": ("meja",),
    "hue": ("warna",),
    "plant": ("tanaman",),
    "pillow": ("bantal",),
    "cushion": ("bantal",),
    "grey": ("abu-abu",),
    "gray": ("abu-abu",),
    "wall": ("dinding",),
    "clock": ("jam",),
    "testing": ("tes",),
}

"""Skrip referensi skema korpus v2 — R4-1 (Q16 diputuskan 2026-12-04).

BUKAN plugin live, BUKAN pengganti mayo-corpus v0.1.0. Skrip latihan/offline:
membuat DB kosong dari schema_v2.sql, mengimpor item contoh dengan aturan
dedup + temporal v2, dan menjawab "post ini dari kapan" dengan jujur.

Stdlib only. Jalankan:  python3 corpus_v2.py --db /tmp/c2.db init
                       python3 -m unittest discover -s tests -v
"""

# R5-A4 (2026-12-04, dilipat ke kanonik di lipat Ronde 5): tanggal Jepang di
# resolve_posted_time ('YYYY年M月D日' / 'M月D日' / N秒前・分前・時間前・日前・
# 週間前・か月前/ヶ月前・年前 / 'たった今'). Perubahan HANYA di resolver waktu;
# skema + store tak berubah. Kanonik R4-1 sebelum patch: md5 aeb2fbec…;
# patch asli: ronde-5/r5-a4-dates/corpus_v2_jp.diff.
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.2.0-draft"
SCHEMA_VERSION = 2
PLATFORMS = ("x", "threads", "facebook", "instagram", "linkedin", "reddit")
KINDS = ("post", "reply", "quote", "repost", "comment", "article", "story")
# Provenance yang diterima skrip referensi ini. 'mining-live' /
# 'profile-scrape' / 'live-dom-replies' MASIH menunggu putusan koordinator
# (SCHEMA.md §6, §9) — di sini hanya berlaku untuk DB latihan, bukan DB live.
# 'live-dom-replies' = isi dari browser_read_replies (klik "show more
# replies"): read-only, tapi BUKAN jalur safe-collect — stempelnya harus
# beda supaya audit bisa membedakan (putusan R4-1 atas temuan R4-3,
# SCHEMA.md §7.1).
PROVENANCES = ("live-dom", "live-dom-replies", "mining-live",
               "profile-scrape", "manual",
               "export-x", "export-threads", "export-facebook",
               "export-instagram", "export-linkedin", "export-reddit")
FORBIDDEN_PROVENANCE_MARKERS = ("scraper", "extension", "digest",
                                "bridge")
MIN_TEXT_CHARS = 20
MAX_TEXT_CHARS = 10_000
WIB = timezone(timedelta(hours=7))

_POST_ID_PATTERNS = {
    "x": [re.compile(r"(?:x\.com|twitter\.com)/[^/]+/status/(\d+)")],
    "threads": [re.compile(r"threads\.com/(?:t|post)/([A-Za-z0-9_-]+)")],
    "facebook": [re.compile(r"facebook\.com/(?:groups/[^/]+/)?posts/(\d+)"),
                 re.compile(r"facebook\.com/[^/]+/posts/(\d+)"),
                 re.compile(r"facebook\.com/permalink\.php\?story_fbid=(\d+)")],
    "instagram": [re.compile(r"instagram\.com/(?:p|reel)/([A-Za-z0-9_-]+)")],
    "linkedin": [re.compile(r"linkedin\.com/posts/[^_]+_([0-9]+)"),
                 re.compile(r"linkedin\.com/feed/update/urn:li:activity:(\d+)")],
    "reddit": [re.compile(r"reddit\.com/r/[^/]+/comments/([a-z0-9]+)")],
}
_DM_URL_MARKERS = ("/messages/", "/direct/", "/inbox/", "/message/")
_TRACKING_PARAMS = ("s", "t", "fbclid", "igshid", "gclid", "mc_cid")
_MONTHS_EN = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"])}
_MONTHS_ID = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "mei": 5, "jun": 6,
              "jul": 7, "agu": 8, "sep": 9, "okt": 10, "nov": 11, "des": 12}
_RELATIVE_RE = re.compile(
    r"^(\d+)\s*(s|sec|second|seconds|m|min|minute|minutes|h|hr|hour|hours|"
    r"d|day|days|w|week|weeks|mo|month|months|y|year|years|"
    r"detik|menit|jam|hari|minggu|bulan|tahun)\b", re.IGNORECASE)
_ABSOLUTE_RE = re.compile(
    r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?", re.IGNORECASE)
_ABSOLUTE_WITH_TIME_RE = re.compile(
    r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})[,\s]+"
    r"(\d{1,2}):(\d{2})\s*([AP]M)?", re.IGNORECASE)
_UTC_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:?\d{2})?$")
# --- Jepang (R5-A4): X-UI Jepang ---
# Absolut: '2025年6月21日' (tahun beda) / '6月21日' (tahun sama).
# Relatif X-UI: N秒前 / N分前 / N時間前 / N日前, lalu absolut — X TIDAK
# memakai 週間前/か月前/年前 (didukung defensif: permukaan Jepang lain
# memakainya, mis. gaya YouTube). 'たった今' = baru saja.
_JA_ABSOLUTE_FULL_RE = re.compile(r"^(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日$")
_JA_ABSOLUTE_NO_YEAR_RE = re.compile(r"^(\d{1,2})月\s*(\d{1,2})日$")
_JA_RELATIVE_RE = re.compile(
    r"^(\d+)\s*(秒前|分前|時間前|日前|週間前|か月前|ヶ月前|年前)$")
_JA_JUST_NOW_RE = re.compile(r"^たった今$")


class CorpusError(Exception):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc)


def wib_display(utc_s: str | None) -> str:
    """Tampilan WIB dari stempel UTC — dihitung, tidak pernah disimpan."""
    if not utc_s:
        return "-"
    return parse_utc(utc_s).astimezone(WIB).strftime("%Y-%m-%d %H:%M WIB")


# ---------------------------------------------------------------------------
# Normalisasi + identitas
# ---------------------------------------------------------------------------

def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ",
                  unicodedata.normalize("NFKC", text or "")).strip().lower()


def content_hash(url: str, text: str) -> str:
    return hashlib.sha256(
        (normalize_text(url) + "\n" + normalize_text(text)
         ).encode("utf-8")).hexdigest()


def text_hash(text: str) -> str:
    """Hash teks saja — BUKAN kunci dedup otomatis (copy-paste teks identik
    antar post berbeda itu sah). Alat analisis: cari kandidat duplikat
    untuk ditinjau, bukan untuk menolak otomatis."""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def canonical_url(url: str) -> str:
    """URL kanonik untuk dedup: host kecil, twitter->x, buang query pelacak."""
    from urllib.parse import urlparse, parse_qsl, urlunparse
    try:
        p = urlparse((url or "").strip())
    except Exception:
        return ""
    host = p.netloc.lower()
    if host in ("twitter.com", "www.twitter.com", "mobile.twitter.com"):
        host = "x.com"
    elif host.startswith("www."):
        host = host[4:]
    kept = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
            if k.lower() not in _TRACKING_PARAMS
            and not k.lower().startswith("utm_")]
    from urllib.parse import urlencode
    return urlunparse((p.scheme.lower(), host, p.path.rstrip("/") or "/",
                       "", urlencode(kept), ""))


def post_id_from_url(platform: str, url: str) -> str:
    clean = (url or "").split("?")[0].split("#")[0].rstrip("/")
    for pat in _POST_ID_PATTERNS.get((platform or "").strip().lower(), []):
        m = pat.search(clean)
        if m:
            return m.group(1)
    return ""


# ---------------------------------------------------------------------------
# Resolusi waktu post (valid time) — pola Graphiti: reference timestamp
# ---------------------------------------------------------------------------

def _month_num(name: str) -> int | None:
    low = name.lower()[:3]
    return _MONTHS_EN.get(low) or _MONTHS_ID.get(low)


def _resolve_japanese(raw_s: str, reference: datetime | None = None
                      ) -> tuple[str | None, str, str] | None:
    """Tanggal Jepang (X-UI Jepang) -> (posted_at_utc, precision, source).

    Absolut: '2025年6月21日' / '6月21日' (tahun dari reference, cermin
    cabang 'Nov 3'); jam tak diketahui -> tengah hari UTC, presisi 'day',
    source 'platform_absolute'. Relatif terhadap `reference` (waktu
    scrape); tanpa reference, relatif -> unknown. Angka full-width
    ('２０２５年…') dinormalisasi NFKC dulu. Bukan Jepang -> None; Jepang
    tak valid (mis. 2025年2月29日, 13月) -> unknown — JANGAN tebak.
    """
    s = unicodedata.normalize("NFKC", raw_s).strip()
    if not s:
        return None
    m = _JA_ABSOLUTE_FULL_RE.match(s)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                          12, 0, tzinfo=timezone.utc)
        except ValueError:
            return None, "unknown", "unknown"
        return fmt_utc(dt), "day", "platform_absolute"
    m = _JA_ABSOLUTE_NO_YEAR_RE.match(s)
    if m:
        year = reference.year if reference else utc_now().year
        try:
            dt = datetime(year, int(m.group(1)), int(m.group(2)),
                          12, 0, tzinfo=timezone.utc)
        except ValueError:
            return None, "unknown", "unknown"
        return fmt_utc(dt), "day", "platform_absolute"
    if _JA_JUST_NOW_RE.match(s):
        if reference is None:
            return None, "unknown", "unknown"
        return fmt_utc(reference), "second", "platform_relative"
    m = _JA_RELATIVE_RE.match(s)
    if m:
        if reference is None:
            return None, "unknown", "unknown"
        n = int(m.group(1))
        unit = m.group(2)
        delta = {"秒前": timedelta(seconds=n),
                 "分前": timedelta(minutes=n),
                 "時間前": timedelta(hours=n),
                 "日前": timedelta(days=n),
                 "週間前": timedelta(weeks=n),
                 "か月前": timedelta(days=30 * n),
                 "ヶ月前": timedelta(days=30 * n),
                 "年前": timedelta(days=365 * n)}[unit]
        precision = ("second" if unit == "秒前"
                     else "minute" if unit == "分前"
                     else "hour" if unit == "時間前"
                     else "day")
        return fmt_utc(reference - delta), precision, "platform_relative"
    return None


def resolve_posted_time(raw: str, reference: datetime | None = None
                        ) -> tuple[str | None, str, str]:
    """Urai string waktu platform -> (posted_at_utc | None, precision, source).

    Mengembalikan NULL + ('unknown','unknown') bila tidak bisa diurai —
    JANGAN tebak. Waktu relatif diurai terhadap `reference` (waktu scrape);
    tanpa reference, relatif -> unknown.
    """
    raw_s = (raw or "").strip()
    if not raw_s:
        return None, "unknown", "unknown"
    if _UTC_RE.match(raw_s):
        try:
            dt = datetime.fromisoformat(raw_s.replace("Z", "+00:00"))
            return fmt_utc(dt), "second", "platform_timestamp"
        except ValueError:
            return None, "unknown", "unknown"
    m = _ABSOLUTE_WITH_TIME_RE.match(raw_s)
    if m:
        mon = _month_num(m.group(1))
        if mon:
            hour = int(m.group(4))
            if m.group(6) == "PM" and hour < 12:
                hour += 12
            if m.group(6) == "AM" and hour == 12:
                hour = 0
            dt = datetime(int(m.group(3)), mon, int(m.group(2)), hour,
                          int(m.group(5)), tzinfo=timezone.utc)
            return fmt_utc(dt), "minute", "platform_absolute"
    m = _ABSOLUTE_RE.match(raw_s)
    if m:
        mon = _month_num(m.group(1))
        if mon:
            year = int(m.group(3)) if m.group(3) else (
                reference.year if reference else utc_now().year)
            # Tengah hari UTC = nilai + presisi 'day' (jujur: jam tak diketahui).
            dt = datetime(year, mon, int(m.group(2)), 12, 0,
                          tzinfo=timezone.utc)
            return fmt_utc(dt), "day", "platform_absolute"
    m = _RELATIVE_RE.match(raw_s)
    if m:
        if reference is None:
            return None, "unknown", "unknown"
        n = int(m.group(1))
        unit = m.group(2).lower()
        delta = {"s": timedelta(seconds=n), "sec": timedelta(seconds=n),
                 "second": timedelta(seconds=n), "seconds": timedelta(seconds=n),
                 "detik": timedelta(seconds=n),
                 "m": timedelta(minutes=n), "min": timedelta(minutes=n),
                 "minute": timedelta(minutes=n), "minutes": timedelta(minutes=n),
                 "menit": timedelta(minutes=n),
                 "h": timedelta(hours=n), "hr": timedelta(hours=n),
                 "hour": timedelta(hours=n), "hours": timedelta(hours=n),
                 "jam": timedelta(hours=n),
                 "d": timedelta(days=n), "day": timedelta(days=n),
                 "days": timedelta(days=n), "hari": timedelta(days=n),
                 "w": timedelta(weeks=n), "week": timedelta(weeks=n),
                 "weeks": timedelta(weeks=n), "minggu": timedelta(weeks=n),
                 "mo": timedelta(days=30 * n), "month": timedelta(days=30 * n),
                 "months": timedelta(days=30 * n), "bulan": timedelta(days=30 * n),
                 "y": timedelta(days=365 * n), "year": timedelta(days=365 * n),
                 "years": timedelta(days=365 * n), "tahun": timedelta(days=365 * n),
                 }.get(unit)
        if delta is None:
            return None, "unknown", "unknown"
        precision = ("second" if unit in ("s", "sec", "second", "seconds", "detik")
                     else "minute" if unit in ("m", "min", "minute", "minutes", "menit")
                     else "hour" if unit in ("h", "hr", "hour", "hours", "jam")
                     else "day")
        return fmt_utc(reference - delta), precision, "platform_relative"
    jp = _resolve_japanese(raw_s, reference)
    if jp is not None:
        return jp
    return None, "unknown", "unknown"


def describe_posted_when(row: dict) -> str:
    """Jawaban jujur 'post ini dari kapan' — posted_at utama, collected
    HANYA sebagai 'pertama terlihat', tidak pernah menyamar jadi posted."""
    posted = row.get("posted_at_utc")
    if posted:
        prec = row.get("posted_at_precision", "unknown")
        src = row.get("posted_at_source", "unknown")
        return (f"diposting {posted} UTC ({wib_display(posted)}), "
                f"presisi {prec}, sumber {src}")
    return (f"waktu posting TIDAK DIKETAHUI — pertama terlihat "
            f"{row.get('collected_at_utc')} UTC "
            f"({wib_display(row.get('collected_at_utc'))})")


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------

def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    schema = Path(__file__).with_name("schema_v2.sql").read_text(
        encoding="utf-8")
    conn.executescript(schema)
    return conn


def _is_forbidden_provenance(prov: str) -> bool:
    return any(m in (prov or "").strip().lower()
               for m in FORBIDDEN_PROVENANCE_MARKERS)


def decide(item: dict, platform: str) -> str | None:
    """None = layak disimpan, else alasan penolakan (deterministik)."""
    prov = str(item.get("provenance") or "").strip()
    if _is_forbidden_provenance(prov):
        return "provenance_forbidden"
    if prov not in PROVENANCES:
        return "provenance_other"
    if (platform or "").strip().lower() not in PLATFORMS:
        return "platform_unknown"
    url = str(item.get("url") or "").strip()
    if not url or not url.lower().startswith(("http://", "https://")):
        return "no_url"
    if any(m in url.lower() for m in _DM_URL_MARKERS):
        return "dm_url"
    if len(normalize_text(str(item.get("text") or ""))) < MIN_TEXT_CHARS:
        return "too_short"
    if str(item.get("kind") or "post") not in KINDS:
        return "kind_unknown"
    return None


def _clean_item(item: dict, platform: str, batch_id: str, now: datetime,
                reference: datetime | None = None) -> dict:
    text = str(item.get("text") or "").strip()
    truncated = 0
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
        truncated = 1
    url = str(item.get("url") or "").strip()
    raw_time = str(item.get("posted_at_raw") or item.get("posted_at") or "")
    posted, prec, src = resolve_posted_time(raw_time, reference)
    # Override eksplisit dari pemanggil (mis. ekspor memberi ISO + presisi).
    if item.get("posted_at_utc"):
        posted = str(item["posted_at_utc"])
        prec = str(item.get("posted_at_precision") or prec)
        src = str(item.get("posted_at_source") or src)
    ref = reference or now
    return {
        "platform": platform.strip().lower(),
        "post_id": post_id_from_url(platform, url),
        "kind": str(item.get("kind") or "post"),
        "url": url, "canonical_url": canonical_url(url),
        "text": text, "text_first_seen": text,
        "text_lang": (str(item.get("text_lang") or "") or None),
        "content_hash": content_hash(url, text),
        "text_hash": text_hash(text),
        "author_handle": str(item.get("author_handle") or "").strip()[:80],
        "author_name": str(item.get("author_name") or item.get("author")
                           or "").strip()[:80],
        "author_id": str(item.get("author_id") or "").strip()[:80],
        "group_name": str(item.get("group_name") or "").strip()[:120],
        "group_slug": str(item.get("group_slug") or "").strip()[:120],
        "parent_post_id": str(item.get("parent_post_id") or "")[:80],
        "parent_post_url": str(item.get("parent_post_url") or "")[:500],
        "root_post_id": str(item.get("root_post_id") or "")[:80],
        "depth": int(item.get("depth") or 0),
        "quoted_post_id": str(item.get("quoted_post_id") or "")[:80],
        "reposted_post_id": str(item.get("reposted_post_id") or "")[:80],
        "article_url": str(item.get("article_url") or "").strip()[:500],
        "article_id": str(item.get("article_id") or "")[:80],
        "posted_at_utc": posted, "posted_at_precision": prec,
        "posted_at_source": src, "posted_at_raw": raw_time[:200],
        "reference_at_utc": fmt_utc(ref) if src == "platform_relative" else None,
        "collected_at_utc": fmt_utc(now), "updated_at_utc": fmt_utc(now),
        "last_seen_at_utc": fmt_utc(now),
        "provenance": str(item.get("provenance") or "").strip()[:40],
        "collection_method": str(item.get("collection_method") or ""),
        "collection_kind": str(item.get("collection_kind") or "mining"),
        "batch_id": batch_id,
        "run_id": str(item.get("run_id") or ""),
        "slice_id": str(item.get("slice_id") or ""),
        "topic": str(item.get("topic") or "").strip()[:200],
        "truncated": truncated,
        "source_file": str(item.get("source_file") or "")[:200],
        "source_sha256": str(item.get("source_sha256") or ""),
        "insight_flag": 1 if item.get("insight_flag") else 0,
        "insight_note": str(item.get("insight_note") or "")[:500],
        "insight_score": (int(item["insight_score"])
                          if item.get("insight_score") is not None else None),
        "insight_signals": str(item.get("insight_signals") or "")[:200],
        "collected_date_utc": fmt_utc(now)[:10],
    }


_COLS = ("platform, post_id, kind, url, canonical_url, text, "
         "text_first_seen, text_lang, content_hash, text_hash, author_handle, "
         "author_name, author_id, group_name, group_slug, parent_post_id, "
         "parent_post_url, root_post_id, depth, quoted_post_id, "
         "reposted_post_id, article_url, article_id, "
         "posted_at_utc, posted_at_precision, posted_at_source, posted_at_raw, "
         "reference_at_utc, collected_at_utc, updated_at_utc, "
         "last_seen_at_utc, provenance, collection_method, collection_kind, "
         "batch_id, run_id, "
         "slice_id, topic, truncated, source_file, source_sha256, "
         "insight_flag, insight_note, insight_score, insight_signals, "
         "collected_date_utc")
_KEYS = _COLS.split(", ")


def _bump_seen(conn, row_id: int, now_s: str) -> None:
    conn.execute("UPDATE posts SET seen_count = seen_count + 1, "
                 "last_seen_at_utc = ?, updated_at_utc = ? WHERE id = ?",
                 (now_s, now_s, row_id))


def _insert_or_duplicate(conn, row: dict, now_s: str) -> str:
    """'stored' | 'duplicate' | 'edited'. Edit = teks berubah, post_id sama:
    revisi tercatat, first_seen utuh."""
    try:
        conn.execute(
            f"INSERT INTO posts({_COLS}) VALUES ({', '.join('?' * len(_KEYS))})",
            tuple(row[k] for k in _KEYS))
        return "stored"
    except sqlite3.IntegrityError:
        pass
    hit = None
    if row["post_id"]:
        hit = conn.execute(
            "SELECT id, text FROM posts WHERE platform = ? AND post_id = ?",
            (row["platform"], row["post_id"])).fetchone()
    if hit is None:
        hit = conn.execute("SELECT id, text FROM posts WHERE content_hash = ?",
                           (row["content_hash"],)).fetchone()
    if hit is None and row["canonical_url"]:
        hit = conn.execute(
            "SELECT id, text FROM posts WHERE platform = ? AND "
            "canonical_url = ?", (row["platform"],
                                  row["canonical_url"])).fetchone()
    if hit is None:
        raise CorpusError("duplikat tak terlacak "
                          f"(hash {row['content_hash'][:12]})")
    row_id, old_text = hit
    if normalize_text(old_text) != normalize_text(row["text"]):
        conn.execute(
            "INSERT INTO post_revisions(post_rowid, old_text, new_text, "
            "edited_at_utc, observed_at_utc) VALUES (?, ?, ?, ?, ?)",
            (row_id, old_text, row["text"], row.get("posted_at_utc"),
             now_s))
        conn.execute(
            "UPDATE posts SET text = ?, status = 'edited', "
            "edited_at_utc = ?, updated_at_utc = ?, last_seen_at_utc = ?, "
            "seen_count = seen_count + 1 WHERE id = ?",
            (row["text"], row.get("posted_at_utc") or now_s, now_s, now_s,
             row_id))
        return "edited"
    _bump_seen(conn, row_id, now_s)
    return "duplicate"


def import_items(conn, items: list[dict], platform: str, batch_id: str,
                 provenance: str, now: datetime | None = None,
                 reference: datetime | None = None) -> dict:
    """Impor satu kumpulan item. Idempotent per (batch_id, provenance)."""
    now = now or utc_now()
    now_s = fmt_utc(now)
    if not batch_id:
        raise CorpusError("batch_id kosong")
    if not isinstance(items, list) or not items:
        raise CorpusError("'items' harus list non-kosong")
    done = conn.execute(
        "SELECT received, stored, duplicates, rejected_json FROM imports "
        "WHERE batch_id = ? AND provenance = ?",
        (batch_id, provenance)).fetchone()
    if done is not None:
        return {"ok": True, "batch_id": batch_id, "already_imported": True,
                "received": done[0], "stored": done[1],
                "duplicates": done[2],
                "rejected": json.loads(done[3] or "{}")}
    stored = duplicates = edited = 0
    rejected: dict[str, int] = {}
    for raw in items:
        if not isinstance(raw, dict):
            rejected["not_a_dict"] = rejected.get("not_a_dict", 0) + 1
            continue
        item = dict(raw)
        if not str(item.get("provenance") or "").strip():
            item["provenance"] = provenance
        reason = decide(item, platform)
        if reason is not None:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        row = _clean_item(item, platform, batch_id, now, reference)
        outcome = _insert_or_duplicate(conn, row, now_s)
        if outcome == "stored":
            stored += 1
        elif outcome == "duplicate":
            duplicates += 1
        else:
            edited += 1
            duplicates += 1  # edit dihitung juga sebagai duplikat identitas
    conn.execute(
        "INSERT INTO imports(batch_id, platform, provenance, received, "
        "stored, duplicates, rejected_json, at_utc) VALUES (?, ?, ?, ?, ?, "
        "?, ?, ?)", (batch_id, platform.strip().lower(), provenance,
                     len(items), stored, duplicates,
                     json.dumps(rejected, ensure_ascii=False), now_s))
    conn.commit()
    return {"ok": True, "batch_id": batch_id, "already_imported": False,
            "received": len(items), "stored": stored, "duplicates": duplicates,
            "edited": edited, "rejected": rejected}


def record_assessment(conn, post_rowid: int, rubric: str, score: int,
                      signals: str = "", verdict: str = "keep",
                      spans: dict | None = None,
                      assessed_by: str = "agent",
                      now: datetime | None = None) -> int:
    """Satu penilaian rubrik (insight/comment) — append-only. Penilaian
    ulang = baris baru, bukan timpa. 'drop' hanya tercatat bila barisnya
    sudah ada (kasus langka); yang ditolak sejak awal TIDAK masuk korpus
    dan jejaknya hanya di sidecar .loop.json."""
    if rubric not in ("insight", "comment"):
        raise CorpusError(f"rubric tidak dikenal: {rubric}")
    if verdict not in ("keep", "drop"):
        raise CorpusError(f"verdict tidak dikenal: {verdict}")
    cur = conn.execute(
        "INSERT INTO assessments(post_rowid, rubric, score, signals, "
        "verdict, spans_json, assessed_at_utc, assessed_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (post_rowid, rubric, int(score), signals,
         verdict, json.dumps(spans or {}, ensure_ascii=False),
         fmt_utc(now or utc_now()), assessed_by))
    conn.commit()
    return cur.lastrowid


def record_article(conn, post_rowid: int, article_id: str, title: str,
                   body_text: str, source_url: str = "",
                   now: datetime | None = None) -> None:
    """Isi penuh X Article — terpisah dari posts.text (yang hanya judul +
    awal isi, truncated=1). Satu article per post (UNIQUE post_rowid)."""
    conn.execute(
        "INSERT INTO articles(post_rowid, article_id, title, body_text, "
        "body_chars, source_url, fetched_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(post_rowid) DO UPDATE SET body_text = excluded.body_text,"
        " body_chars = excluded.body_chars, fetched_at_utc = excluded.fetched_at_utc",
        (post_rowid, article_id, title, body_text, len(body_text),
         source_url, fmt_utc(now or utc_now())))
    conn.commit()


def mark_deleted(conn, platform: str, post_id: str,
                 now: datetime | None = None) -> bool:
    """Tandai post hilang di platform — baris TETAP ADA (invalidate, bukan delete)."""
    now_s = fmt_utc(now or utc_now())
    cur = conn.execute(
        "UPDATE posts SET status = 'deleted', deleted_at_utc = ?, "
        "updated_at_utc = ? WHERE platform = ? AND post_id = ? "
        "AND status <> 'deleted'",
        (now_s, now_s, platform, post_id))
    conn.commit()
    return cur.rowcount > 0


def record_metrics(conn, post_rowid: int, metrics: dict,
                   now: datetime | None = None) -> None:
    """Satu snapshot angka engagement — append-only, jangan timpa."""
    conn.execute(
        "INSERT INTO metrics_snapshots(post_rowid, likes, reposts, replies, "
        "views, bookmarks, observed_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (post_rowid, metrics.get("likes"), metrics.get("reposts"),
         metrics.get("replies"), metrics.get("views"),
         metrics.get("bookmarks"), fmt_utc(now or utc_now())))
    conn.commit()


def posts_in_month(conn, platform: str, year: int, month: int) -> list[dict]:
    """Post yang DIPOSTING pada bulan itu (valid time) — bukan yang dikoleksi."""
    start = f"{year:04d}-{month:02d}-01T00:00:00Z"
    end_y, end_m = (year + 1, 1) if month == 12 else (year, month + 1)
    end = f"{end_y:04d}-{end_m:02d}-01T00:00:00Z"
    rows = conn.execute(
        "SELECT id, platform, post_id, kind, url, text, posted_at_utc, "
        "posted_at_precision, posted_at_source, collected_at_utc, status "
        "FROM posts WHERE platform = ? AND posted_at_utc >= ? "
        "AND posted_at_utc < ? AND status IN ('active','edited') "
        "ORDER BY posted_at_utc",
        (platform, start, end)).fetchall()
    cols = ("id", "platform", "post_id", "kind", "url", "text",
            "posted_at_utc", "posted_at_precision", "posted_at_source",
            "collected_at_utc", "status")
    return [dict(zip(cols, r)) for r in rows]


def stats(conn) -> dict:
    total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    by_platform = {r[0]: r[1] for r in conn.execute(
        "SELECT platform, COUNT(*) FROM posts GROUP BY platform")}
    by_status = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM posts GROUP BY status")}
    unknown_time = conn.execute(
        "SELECT COUNT(*) FROM posts WHERE posted_at_utc IS NULL").fetchone()[0]
    schema = conn.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return {"version": VERSION,
            "schema_version": int(schema[0]) if schema else None,
            "total_posts": total, "by_platform": by_platform,
            "by_status": by_status,
            "posted_time_unknown": unknown_time,
            "fts_rows": conn.execute(
                "SELECT COUNT(*) FROM posts_fts").fetchone()[0]}


def main() -> None:
    ap = argparse.ArgumentParser(description="Korpus v2 — skrip referensi")
    ap.add_argument("--db", required=True)
    ap.add_argument("cmd", choices=["init", "stats"])
    args = ap.parse_args()
    conn = connect(args.db)
    if args.cmd == "init":
        print(f"DB v2 dibuat: {args.db} (schema_version=2)")
    else:
        print(json.dumps(stats(conn), indent=2, ensure_ascii=False))
    conn.close()


if __name__ == "__main__":
    main()

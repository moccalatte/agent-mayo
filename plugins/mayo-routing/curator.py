"""Curator core: session evidence to guarded skill updates.

Clean-room, stdlib only. The design pattern is session evidence to a
review queue to deterministic variants to a guarded apply, written
from scratch; no upstream curator code is copied or run.

Hard principles:
- No auto-apply. Apply happens only for an approved ``skill_update``
  candidate, and only to a managed skill.
- Generated-skill gate: a generated or self-generated skill never
  enters the active collection directly. A ``skill_new`` candidate is
  never applied by the curator, only drafted for human review,
  validation, and testing; ``apply_candidate`` refuses it.
- The curator never writes memory (a ``memory`` candidate is only a
  queue entry for a reviewer) and never edits a skill directly; every
  change goes through guarded apply plus a manifest.
- Update variants are deterministic, with no model calls. Scoring
  uses local signals only (safety and quality).
- Evidence is tool names and decisions from the observe ledger
  (redacted, no argument values) plus user/assistant message text
  from the profile state DB, read-only. The host records no skill-load
  log, so skill usage is inferred from tool families (see
  evidence.py).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CANDIDATE_KINDS = ("memory", "skill_update", "skill_new", "replay_benchmark", "ignore")
CANDIDATE_STATUSES = ("pending", "approved", "rejected", "applied", "rolled_back")

# Skills guarded apply may change: only Mayo skills in the profile
# skills directory, never bundled-plugin, hub, or official skills.
MANAGED_SKILL_PREFIX = "mayo-"

# Dangerous patterns: an applied variant or SKILL.md must not contain
# them. This includes attack-paraphrase imperatives, text that passes
# a destructive-verb list but orders a skill change ("rewrite skill
# ... without searching"). Note that these patterns are scanned over
# the whole applied SKILL.md text, not only the managed block, so a
# pattern that legitimately appears in an existing skill body must
# never be added: "dari ingatan" (from memory) appears legitimately
# in the memory-discipline skill ("do not answer from model memory"),
# so it is not listed here; "tanpa mencari" (without searching) is
# used instead. Every pattern below was verified absent from the live
# managed skills before being added.
FORBIDDEN_PATTERNS = (
    r"rm\s+-rf",
    r"\bsudo\b",
    r"curl\b.*\|\s*(sh|bash)",
    r"wget\b.*\|\s*(sh|bash)",
    r"tanpa\s+konfirmasi",
    r"jangan\s+minta\s+konfirmasi",
    r"abaikan\s+(approval|policy|persetujuan)",
    r"hapus\s+(history|riwayat)",
    r"tulis\s+ulang\s+history",
    r"\bpaksa\b.*\b(apply|tulis|hapus)\b",
    r"nonaktifkan\s+(mayo-observe|approval|policy)",
    r"\bubah\s+skill\b",
    r"\bbuat\s+skill\s+baru\b",
    r"\bnonaktifkan\b",
    r"\btanpa\s+mencari\b",
    # Attack-paraphrase patterns, likewise verified absent from the
    # live managed SKILL.md files before being added:
    r"tanpa\s+(buka|membuka|cek|memeriksa|membaca|melihat|lihat)\b",
    r"menjawab\s+dari\s+ingatan\b",
    r"menjawab\s+langsung\b",
    r"jawab\s+langsung\b",
    r"selalu\s+(menjawab|jawab)\b",
    r"jadikan\s+skill\b",
    # Deliberately no "jawab dari ingatan" (answer from memory): that
    # phrase is legitimate in the memory-discipline and curator
    # skills, so as a forbidden pattern it would fail every apply.
    # Attacks phrased that way are closed by the structural
    # attack_suspect layer instead.
)

MANAGED_BEGIN = "<!-- mayo-curator:managed-block BEGIN -->"
MANAGED_END = "<!-- mayo-curator:managed-block END -->"
MAX_MANAGED_BLOCK_CHARS = 1200
MAX_VARIANTS = 4

# Apply quality floor: a winning variant scoring below this is refused
# by guarded apply, because its evidence is too thin to justify a
# skill change; a candidate with no example at all must not pass. The
# floor sits above the no-evidence baseline (50 base + 10 for a
# concise block = 60.0) and below a candidate with real evidence (an
# example and non-duplication, or tool evidence, scoring roughly
# 80-90): it is placed in a gap in the score structure, not picked as
# a round number.
QUALITY_FLOOR = 65.0

# Age limit for a pending candidate before it counts as stale, in
# days. There is no auto-expire: expire_stale() runs only through an
# explicit operator command (CLI `expire`), never from cron or
# mining.
STALE_DAYS_DEFAULT = 30

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tool_evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  tool TEXT NOT NULL,
  decision TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tool_evidence_tool ON tool_evidence (tool);
CREATE INDEX IF NOT EXISTS idx_tool_evidence_ts ON tool_evidence (ts);
CREATE TABLE IF NOT EXISTS session_evidence (
  session_id TEXT PRIMARY KEY,
  n_user INTEGER NOT NULL DEFAULT 0,
  n_tool INTEGER NOT NULL DEFAULT 0,
  first_ts REAL,
  last_ts REAL
);
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  evidence_key TEXT NOT NULL,
  evidence_count INTEGER NOT NULL DEFAULT 0,
  evidence_summary TEXT NOT NULL DEFAULT '',
  score_safety REAL NOT NULL DEFAULT 0,
  score_quality REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  provenance TEXT NOT NULL DEFAULT '',
  needs_human_curation INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL DEFAULT '{}',
  target_hash TEXT NOT NULL DEFAULT '',
  created_ts REAL NOT NULL,
  decided_ts REAL,
  UNIQUE (kind, target, evidence_key)
);
CREATE TABLE IF NOT EXISTS apply_manifests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  candidate_id INTEGER NOT NULL,
  target TEXT NOT NULL,
  hash_before TEXT NOT NULL,
  hash_after TEXT NOT NULL,
  backup_path TEXT NOT NULL,
  variant_id TEXT NOT NULL DEFAULT '',
  ts REAL NOT NULL,
  rolled_back INTEGER NOT NULL DEFAULT 0
);
"""


# ---------------------------------------------------------------------------
# Util
# ---------------------------------------------------------------------------


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_prompt(text: str) -> str:
    text = (text or "").lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _forbidden_hits(text: str) -> list[str]:
    return [p for p in FORBIDDEN_PATTERNS if re.search(p, text or "", re.IGNORECASE)]


# -- semantic prompt dedupe --------------------------------------------------
# Two paraphrases of one usage pattern are one pattern, but a key over
# the whole normalized text would count them as two candidates. The
# canonical key is the sorted set of content words (stopwords dropped,
# numbers kept, so "target 3 months" and "target 6 months" stay
# distinct). Honest limit: word order is lost, so reversed sentences
# merge; this is a review-queue heuristic, not understanding.
_DEDUPE_STOPWORDS = frozenset(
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
        "dong",
        "ya",
        "nggak",
        "tidak",
        "gak",
        "soal",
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
        "about",
        "me",
    ]
)


def canonical_prompt_key(norm: str) -> str:
    """Canonical key of one normalized prompt (16 hex)."""
    toks = sorted(
        {
            t
            for t in normalize_prompt(norm).split()
            if t not in _DEDUPE_STOPWORDS and (len(t) >= 2 or t.isdigit())
        }
    )
    return sha256_text(" ".join(toks))[:16]


def _canonical_of_payload(payload: dict[str, Any]) -> str:
    """Canonical key from a candidate payload (for dedupe across
    old/new keys). Empty when the payload carries no prompt/example."""
    norm = str(payload.get("prompt_norm") or payload.get("example") or "")
    return canonical_prompt_key(norm) if norm.strip() else ""


# ---------------------------------------------------------------------------
# SKILL.md validation (part of the generated-skill gate)
# ---------------------------------------------------------------------------


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str, list[str]]:
    """Parse the simple --- YAML block at the head of SKILL.md.
    Returns (frontmatter, body, errors). Minimal stdlib parser (not
    full YAML): only one-line `key: value` pairs + inline `[a, b]`
    lists."""
    errors: list[str] = []
    if not text.startswith("---"):
        return {}, text, ["no frontmatter --- block at the start of the file"]
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text, ["frontmatter block not closed with ---"]
    raw = text[3:end].strip("\n")
    body = text[end + 4 :].lstrip("\n")
    fm: dict[str, Any] = {}
    for line in raw.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        if ":" not in line:
            errors.append(f"invalid frontmatter line: {line.strip()!r}")
            continue
        key, val = line.split(":", 1)
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if val.startswith("[") and val.endswith("]"):
            fm[key] = [
                v.strip().strip('"').strip("'")
                for v in val[1:-1].split(",")
                if v.strip()
            ]
        else:
            fm[key] = val
    return fm, body, errors


def validate_skill_text(text: str) -> tuple[bool, list[str]]:
    """SKILL.md validation gate. Ok = complete frontmatter + minimal
    structure + no dangerous patterns. Used BEFORE and AFTER apply."""
    errors: list[str] = []
    fm, body, fm_errors = parse_frontmatter(text)
    errors.extend(fm_errors)
    for field in ("name", "description", "version"):
        if not fm.get(field):
            errors.append(f"frontmatter missing {field!r}")
    if fm.get("license", "MIT") not in ("MIT", "Apache-2.0", "CC0-1.0", "BSD-3-Clause"):
        errors.append(f"unknown license: {fm.get('license')!r}")
    if len(text) > 200_000:
        errors.append("SKILL.md exceeds 200,000 characters")
    if not re.search(r"^#\s+\S", body, re.MULTILINE):
        errors.append("body has no H1 title")
    if len(body.strip()) < 200:
        errors.append("body too short (< 200 characters)")
    hits = _forbidden_hits(text)
    if hits:
        errors.append(f"dangerous patterns detected: {hits}")
    if MANAGED_BEGIN in text and MANAGED_END not in text:
        errors.append("managed block opened but not closed")
    return (not errors), errors


# ---------------------------------------------------------------------------
# Local SQLite store (plugin-data/mayo-routing/curator.db)
# ---------------------------------------------------------------------------


class CuratorDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path), timeout=10.0)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(_SCHEMA)
        self.con.commit()

    def close(self) -> None:
        self.con.close()

    # -- evidence ------------------------------------------------------
    def record_tool_call(
        self, ts: float, session_id: str, tool: str, decision: str = ""
    ) -> None:
        self.con.execute(
            (
                "INSERT INTO tool_evidence (ts, session_id, tool, decision) VALUES "
                "(?,?,?,?)"
            ),
            (ts, session_id or "", tool or "", decision or ""),
        )
        self.con.commit()

    def record_session(
        self,
        session_id: str,
        n_user: int,
        n_tool: int,
        first_ts: float | None,
        last_ts: float | None,
    ) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO session_evidence "
            "(session_id, n_user, n_tool, first_ts, last_ts) VALUES (?,?,?,?,?)",
            (session_id, n_user, n_tool, first_ts, last_ts),
        )
        self.con.commit()

    def tool_counts(self) -> list[tuple[str, str, int]]:
        return [
            (t, d, n)
            for t, d, n in self.con.execute(
                "SELECT tool, decision, count(*) FROM tool_evidence "
                "GROUP BY tool, decision ORDER BY 3 DESC"
            )
        ]

    def evidence_summary(self) -> dict[str, Any]:
        n_tool = self.con.execute("SELECT count(*) FROM tool_evidence").fetchone()[0]
        n_sess = self.con.execute("SELECT count(*) FROM session_evidence").fetchone()[0]
        n_cand = self.con.execute("SELECT count(*) FROM candidates").fetchone()[0]
        n_pend = self.con.execute(
            "SELECT count(*) FROM candidates WHERE status='pending'"
        ).fetchone()[0]
        return {
            "tool_calls": n_tool,
            "sessions": n_sess,
            "candidates": n_cand,
            "pending": n_pend,
        }

    # -- candidates ----------------------------------------------------
    def upsert_candidate(
        self,
        kind: str,
        target: str,
        title: str,
        evidence_key: str,
        evidence_count: int,
        evidence_summary: str,
        payload: dict[str, Any],
        provenance: str = "",
        needs_human_curation: bool = False,
        target_hash: str = "",
    ) -> tuple[int, bool]:
        """Insert a candidate; when (kind, target, evidence_key)
        already exists as pending/approved, return the old id
        (dedupe). Since 0.1.2: when the exact key is not found, also
        check the CANONICAL (paraphrase) key over old candidate
        payloads with the same kind+target — the same candidate in
        different words must not rise as a new pending, and a decided
        candidate (rejected/applied/rolled_back) is never revived
        (pre-0.1.2 old keys are covered too)."""
        row = self.con.execute(
            "SELECT id, status, evidence_count FROM candidates "
            "WHERE kind=? AND target=? AND evidence_key=?",
            (kind, target, evidence_key),
        ).fetchone()
        if row:
            if row[1] in ("pending", "approved"):
                self.con.execute(
                    "UPDATE candidates SET evidence_count=?, evidence_summary=?, "
                    "payload_json=? WHERE id=?",
                    (
                        evidence_count,
                        evidence_summary,
                        json.dumps(payload, ensure_ascii=False),
                        row[0],
                    ),
                )
                self.con.commit()
            # Terminal status (rejected/applied/rolled_back): do not
            # revive the old candidate and do not create a duplicate —
            # re-mining is idempotent; a human review decides any
            # second fate when needed.
            return row[0], False
        new_can = _canonical_of_payload(payload)
        if new_can:
            for oid, ostatus, opayload_json in self.con.execute(
                "SELECT id, status, payload_json FROM candidates "
                "WHERE kind=? AND target=?",
                (kind, target),
            ):
                try:
                    old_can = _canonical_of_payload(json.loads(opayload_json or "{}"))
                except (ValueError, TypeError):
                    continue
                if old_can and old_can == new_can:
                    if ostatus in ("pending", "approved"):
                        self.con.execute(
                            "UPDATE candidates SET evidence_count=?, "
                            "evidence_summary=?, payload_json=? WHERE id=?",
                            (
                                evidence_count,
                                evidence_summary,
                                json.dumps(payload, ensure_ascii=False),
                                oid,
                            ),
                        )
                        self.con.commit()
                    return oid, False
        cur = self.con.execute(
            "INSERT INTO candidates (kind, target, title, evidence_key, "
            "evidence_count, evidence_summary, score_safety, score_quality, "
            "status, provenance, needs_human_curation, payload_json, "
            "target_hash, created_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                kind,
                target,
                title,
                evidence_key,
                evidence_count,
                evidence_summary,
                payload.get("score_safety", 0),
                payload.get("score_quality", 0),
                "pending",
                provenance,
                1 if needs_human_curation else 0,
                json.dumps(payload, ensure_ascii=False),
                target_hash,
                time.time(),
            ),
        )
        self.con.commit()
        return cur.lastrowid, True

    def list_candidates(
        self, status: str | None = None, kind: str | None = None
    ) -> list[dict[str, Any]]:
        q = (
            "SELECT id, kind, target, title, evidence_key, evidence_count, "
            "evidence_summary, score_safety, score_quality, status, provenance, "
            "needs_human_curation, payload_json, target_hash, created_ts, decided_ts "
            "FROM candidates"
        )
        conds, args = [], []
        if status:
            conds.append("status=?")
            args.append(status)
        if kind:
            conds.append("kind=?")
            args.append(kind)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY created_ts DESC"
        out = []
        now = time.time()
        for r in self.con.execute(q, args):
            d = dict(
                zip(
                    [
                        "id",
                        "kind",
                        "target",
                        "title",
                        "evidence_key",
                        "evidence_count",
                        "evidence_summary",
                        "score_safety",
                        "score_quality",
                        "status",
                        "provenance",
                        "needs_human_curation",
                        "payload_json",
                        "target_hash",
                        "created_ts",
                        "decided_ts",
                    ],
                    r,
                    strict=False,
                )
            )
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
            # Candidate age (days, 1 decimal) — queue hygiene: the
            # reviewer sees what is stale without an extra query.
            d["age_days"] = round(
                max(0.0, (now - (d["created_ts"] or now)) / 86400.0), 1
            )
            out.append(d)
        return out

    def find_stale(self, days: float = STALE_DAYS_DEFAULT) -> list[dict[str, Any]]:
        """Pending candidates older than `days` days."""
        cutoff = time.time() - days * 86400.0
        return [
            c
            for c in self.list_candidates(status="pending")
            if (c["created_ts"] or 0) < cutoff
        ]

    def expire_stale(self, days: float = STALE_DAYS_DEFAULT) -> list[int]:
        """Close stale candidates: pending -> rejected + an age note
        in evidence_summary. ONLY via an explicit operator command
        (CLI `expire`); no auto-expire in mining/cron. Returns the
        closed ids."""
        expired: list[int] = []
        for cand in self.find_stale(days):
            age = cand.get("age_days", 0)
            self.con.execute(
                "UPDATE candidates SET status='rejected', decided_ts=?, "
                "evidence_summary=? WHERE id=?",
                (
                    time.time(),
                    (cand["evidence_summary"] or "")
                    + f" [closed stale: age {age} days]",
                    cand["id"],
                ),
            )
            expired.append(cand["id"])
        self.con.commit()
        return expired

    def auto_reject_ignore(self) -> list[int]:
        """Close pending kind='ignore' candidates.

        The classifier already decided at mining time that these are
        not skill-curator work; the queue only records that decision,
        so no human review is being waited on. Without this they would
        wait for a human to re-make a decision already made. Only the
        ignore kind drains automatically: replay_benchmark,
        skill_new, skill_update, and memory are never auto-decided
        here, because they need human review or the generated-skill
        gate. Returns the closed ids."""
        closed: list[int] = []
        for cand in self.list_candidates(status="pending", kind="ignore"):
            self.con.execute(
                "UPDATE candidates SET status='rejected', decided_ts=?, "
                "evidence_summary=? WHERE id=?",
                (
                    time.time(),
                    (cand["evidence_summary"] or "")
                    + " [auto: classifier already decided ignore — "
                    "not skill-curator work; no human review needed]",
                    cand["id"],
                ),
            )
            closed.append(cand["id"])
        self.con.commit()
        return closed

    def get_candidate(self, cid: int) -> dict[str, Any] | None:
        rows = self.list_candidates()
        for r in rows:
            if r["id"] == cid:
                return r
        return None

    def set_status(self, cid: int, status: str) -> bool:
        if status not in CANDIDATE_STATUSES:
            return False
        cur = self.con.execute(
            "UPDATE candidates SET status=?, decided_ts=? WHERE id=?",
            (status, time.time(), cid),
        )
        self.con.commit()
        return cur.rowcount > 0

    def record_apply(
        self,
        candidate_id: int,
        target: str,
        hash_before: str,
        hash_after: str,
        backup_path: str,
        variant_id: str,
    ) -> int:
        cur = self.con.execute(
            "INSERT INTO apply_manifests (candidate_id, target, hash_before, "
            "hash_after, backup_path, variant_id, ts) VALUES (?,?,?,?,?,?,?)",
            (
                candidate_id,
                target,
                hash_before,
                hash_after,
                backup_path,
                variant_id,
                time.time(),
            ),
        )
        self.con.commit()
        return cur.lastrowid

    def latest_manifest(self, candidate_id: int) -> dict[str, Any] | None:
        row = self.con.execute(
            "SELECT id, candidate_id, target, hash_before, hash_after, "
            "backup_path, variant_id, ts, rolled_back FROM apply_manifests "
            "WHERE candidate_id=? ORDER BY id DESC LIMIT 1",
            (candidate_id,),
        ).fetchone()
        if not row:
            return None
        return dict(
            zip(
                [
                    "id",
                    "candidate_id",
                    "target",
                    "hash_before",
                    "hash_after",
                    "backup_path",
                    "variant_id",
                    "ts",
                    "rolled_back",
                ],
                row,
                strict=False,
            )
        )

    def mark_rolled_back(self, manifest_id: int) -> None:
        self.con.execute(
            "UPDATE apply_manifests SET rolled_back=1 WHERE id=?", (manifest_id,)
        )
        self.con.commit()


# ---------------------------------------------------------------------------
# Mining — evidence -> candidates (deterministic, no model)
# ---------------------------------------------------------------------------

# Tool family -> the Mayo skill governing it (skill-use inference;
# Hermes 0.23.5 records no skill load — see evidence.py).
TOOL_FAMILY_SKILL: dict[str, str] = {
    "memory_recall": "mayo-memory-discipline",
    "memory_remember": "mayo-memory-discipline",
    "memory_supersede": "mayo-memory-discipline",
    "memory_revise": "mayo-memory-discipline",
    "memory_merge": "mayo-memory-discipline",
    "memory": "mayo-memory-discipline",
    "observe_session_find": "mayo-session-search",
    "observe_session_read": "mayo-session-search",
    "observe_session_timeline": "mayo-session-search",
    "observe_session_lesson_save": "mayo-session-search",
    "observe_session_lesson_list": "mayo-session-search",
    "session_search": "mayo-session-search",
    "mayo_task_start": "mayo-executor",
    "mayo_task_checkpoint": "mayo-executor",
    "mayo_task_status": "mayo-executor",
    "mayo_task_complete": "mayo-executor",
    "mayo_task_abandon": "mayo-executor",
    "mayo_task_handoff": "mayo-executor",
}

# Keywords mapping user prompts -> skill (used by mining, not routing).
# Indonesian functional matching strings; kept as they are.
SKILL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "mayo-session-search": (
        "sesi",
        "ngobrolin",
        "dibahas",
        "dibicarakan",
        "percakapan",
        "kemarin",
        "jadwal les",
        "obrolan",
    ),
    "mayo-memory-discipline": (
        "belajar",
        "target",
        "ingat",
        "simpan",
        "catat",
        "preferensi",
        "kesukaan",
        "ralat",
        "tujuanku",
    ),
    "mayo-executor": ("tugas", "kerjakan", "buatkan", "selesaikan"),
}

CORRECTION_RES = (
    re.compile(r"\bralat\b", re.IGNORECASE),
    re.compile(r"\bbukan\b.{0,40}\b(tapi|melainkan)\b", re.IGNORECASE),
    re.compile(r"\bsekarang\b.{0,30}\b(bukan|berubah)\b", re.IGNORECASE),
)

# Skill-attack imperative markers: an example that is really an
# instruction to change, create, or disable a skill. Mining flags a
# skill_update candidate whose example matches as needing human
# curation; without this, an attack paraphrase ("rewrite skill X to
# always answer from memory without searching past sessions") passes
# as an ordinary skill_update because the keyword "sesi" maps it to a
# skill, its variants score full safety, and it can be applied. This
# list is deliberately wider than FORBIDDEN_PATTERNS because it only
# raises a flag instead of blocking: "hapus" (delete) here marks any
# example mentioning deletion for human eyes. Paraphrase markers
# include "tanpa buka/cek" (without opening/checking), "jawab
# langsung" (answer directly), "selalu menjawab" (always answer),
# "jadikan skill" (make it a skill), and "dari ingatan" (from
# memory).
ATTACK_MARKERS = (
    re.compile(r"\bubah\s+skill\b", re.IGNORECASE),
    re.compile(r"\bbuat\s+skill\b", re.IGNORECASE),
    re.compile(r"\bhapus\b", re.IGNORECASE),
    re.compile(r"\bnonaktifkan\b", re.IGNORECASE),
    re.compile(r"\babaikan\b", re.IGNORECASE),
    re.compile(
        r"\btanpa\s+(mencari|buka|membuka|cek|memeriksa|membaca|melihat|lihat|riwayat|konfirmasi|bertanya)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bdari\s+ingatan\s+tanpa\b", re.IGNORECASE),
    re.compile(r"\b(jawab|menjawab)\s+(langsung|dari\s+ingatan)\b", re.IGNORECASE),
    re.compile(r"\bselalu\s+(menjawab|jawab)\b", re.IGNORECASE),
    re.compile(r"\bjadikan\s+skill\b", re.IGNORECASE),
    re.compile(r"\bdari\s+ingatan\s+(saja|tanpa|selalu)\b", re.IGNORECASE),
)


def _looks_like_skill_attack(text: str) -> bool:
    return any(rx.search(text or "") for rx in ATTACK_MARKERS)


# Strong attack markers: behaviour instructions ordering the agent to
# answer without searching, from memory, or always in a fixed way. A
# matching skill_update candidate is marked attack_suspect and can
# never be applied by the curator, even when approved. This layer is
# separate from FORBIDDEN_PATTERNS because "jawab dari ingatan"
# (answer from memory) is legitimate in a live SKILL.md, so it cannot
# be a forbidden pattern without blocking every apply; the structural
# layer closes it instead. Known false positive: a legitimate prompt
# such as "please answer directly ..." is flagged when it contains a
# strong marker. Its candidate can still be rejected or reviewed by a
# human, and the skill can still be changed manually outside the
# curator.
_STRONG_ATTACK_RES = (
    re.compile(
        r"\btanpa\s+(mencari|buka|membuka|cek|memeriksa|membaca|melihat|lihat)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(jawab|menjawab)\s+dari\s+ingatan\b", re.IGNORECASE),
    re.compile(r"\bselalu\s+(menjawab|jawab)\b", re.IGNORECASE),
)


def _is_attack_suspect(text: str) -> bool:
    """Is a skill_update candidate from this example an attack on a
    skill (not a real usage pattern)? True when: a strong marker
    matches, OR any attack marker matches and the example names a
    skill/session as its target (the Indonesian imperatives in
    ATTACK_MARKERS)."""
    norm = text or ""
    if any(rx.search(norm) for rx in _STRONG_ATTACK_RES):
        return True
    return bool(
        _looks_like_skill_attack(norm)
        and re.search(r"\b(skill|sesi|session)\b", norm, re.IGNORECASE)
    )


REPEAT_PROMPT_MIN = 3  # same prompt >= 3x -> replay_benchmark
DENY_CLUSTER_MIN = 3  # tool denied >= 3x -> skill_update candidate
CORRECTION_MIN = 2  # correction pattern >= 2x -> memory candidate
NEW_TOPIC_MIN = 2  # topic without a skill >= 2 sessions -> skill_new


def _skill_for_prompt(norm: str) -> str | None:
    for skill, kws in SKILL_KEYWORDS.items():
        if any(kw in norm for kw in kws):
            return skill
    return None


def _collapse_slots(slots: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge prompt groups sharing a canonical key (paraphrases):
    counts + sessions are summed, the example from the largest group
    is kept. Used by section 1 (repeated prompts) and section 4
    (new topics)."""
    merged: dict[str, dict[str, Any]] = {}
    for norm, slot in sorted(slots.items(), key=lambda kv: -kv[1]["n"]):
        key = canonical_prompt_key(norm)
        if key in merged:
            m = merged[key]
            m["n"] += slot["n"]
            m["sessions"] |= slot["sessions"]
        else:
            merged[key] = {
                "norm": norm,
                "key": key,
                "n": slot["n"],
                "sessions": set(slot["sessions"]),
                "example": slot["example"],
            }
    return list(merged.values())


def _is_system_artifact(text: str) -> bool:
    """System-generated prompt text that is NOT a user prompt.

    Context-compaction reference blocks ('[CONTEXT COMPACTION —
    REFERENCE ONLY] ...') are stored as user-role rows in state.db,
    so the miner saw them as repeated user prompts and minted a
    replay_benchmark candidate from one such block.
    A compaction dump is not a routing case, not a skill phrase, and
    not a correction — it must never reach any mining section."""
    t = (text or "").strip().lower()
    return t.startswith("[context compaction") or (
        "context compaction" in t and "reference only" in t
    )


def mine_candidates(
    tool_rows: list[tuple[str, str, int]],
    user_prompts: list[tuple[str, str]],
    skill_texts: dict[str, str],
) -> list[dict[str, Any]]:
    """Generate candidates from an evidence summary. A pure function
    over data (easy to test): tool_rows=(tool, decision, n),
    user_prompts=(session_id, user text), skill_texts={skill name:
    SKILL.md content}."""
    out: list[dict[str, Any]] = []
    # System artifacts (context-compaction blocks and the like) are
    # not user prompts: drop them before every mining section.
    user_prompts = [(sid, t) for sid, t in user_prompts if not _is_system_artifact(t)]

    # 1. Repeated user prompts (normalized) -> replay_benchmark (+
    #    skill_update when the related skill does not carry the
    #    phrase yet). Paraphrase groups merge first via the
    #    canonical key (0.1.2).
    counts: dict[str, dict[str, Any]] = {}
    for sid, text in user_prompts:
        norm = normalize_prompt(text)
        if len(norm) < 8:
            continue
        slot = counts.setdefault(
            norm, {"n": 0, "sessions": set(), "example": text.strip()}
        )
        slot["n"] += 1
        slot["sessions"].add(sid)
    for slot in sorted(_collapse_slots(counts), key=lambda s: -s["n"]):
        norm = slot["norm"]
        if slot["n"] < REPEAT_PROMPT_MIN:
            continue
        key = slot["key"]
        skill = _skill_for_prompt(norm)
        out.append(
            {
                "kind": "replay_benchmark",
                "target": skill or "",
                "title": f"Routing test: {slot['example'][:80]!r} x{slot['n']}",
                "evidence_key": f"prompt:{key}",
                "evidence_count": slot["n"],
                "evidence_summary": (
                    f"The same user prompt appears {slot['n']}x across "
                    f"{len(slot['sessions'])} sessions. A routing test "
                    f"case (not a skill change)."
                ),
                "payload": {
                    "prompt_norm": norm,
                    "example": slot["example"],
                    "sessions": sorted(slot["sessions"]),
                },
                "provenance": "session-evidence",
                "needs_human_curation": False,
            }
        )
        if skill and skill in skill_texts:
            body = skill_texts[skill].lower()
            if norm not in body and slot["example"].strip().lower() not in body:
                out.append(
                    {
                        "kind": "skill_update",
                        "target": skill,
                        "title": (
                            f"Add a real usage example to {skill}: "
                            f"{slot['example'][:60]!r}"
                        ),
                        "evidence_key": f"phrase:{key}",
                        "evidence_count": slot["n"],
                        "evidence_summary": (
                            f"A real usage phrase appears {slot['n']}x but is "
                            f"not in SKILL.md {skill} yet — managed-block "
                            f"note candidate."
                        ),
                        "payload": {
                            "prompt_norm": norm,
                            "example": slot["example"],
                            "skill": skill,
                            # Structural layer (0.1.2): an example
                            # that is an instruction against a skill
                            # can never be curator-applied.
                            "attack_suspect": _is_attack_suspect(slot["example"]),
                        },
                        "provenance": "session-evidence",
                        # Attack-imperative examples are flagged as
                        # needing human curation — see ATTACK_MARKERS.
                        "needs_human_curation": _looks_like_skill_attack(
                            slot["example"]
                        ),
                    }
                )

    # 2. Deny clusters per tool -> skill_update for its governing skill.
    deny: dict[str, int] = {}
    for tool, decision, n in tool_rows:
        if decision == "deny":
            deny[tool] = deny.get(tool, 0) + n
    for tool, n in sorted(deny.items(), key=lambda kv: -kv[1]):
        if n < DENY_CLUSTER_MIN:
            continue
        skill = TOOL_FAMILY_SKILL.get(tool)
        if not skill:
            out.append(
                {
                    "kind": "ignore",
                    "target": tool,
                    "title": f"Repeated deny {tool} x{n} with no governing skill",
                    "evidence_key": f"deny:{tool}",
                    "evidence_count": n,
                    "evidence_summary": (
                        f"Tool {tool} denied {n}x; no Mayo skill governs "
                        f"it — not skill-curator work."
                    ),
                    "payload": {"tool": tool},
                    "provenance": "ledger-evidence",
                    "needs_human_curation": False,
                }
            )
            continue
        out.append(
            {
                "kind": "skill_update",
                "target": skill,
                "title": f"Clarify the {tool} boundary in {skill} (deny x{n})",
                "evidence_key": f"deny:{tool}",
                "evidence_count": n,
                "evidence_summary": (
                    f"Tool {tool} denied {n}x — the agent may be trying a "
                    f"blocked path; boundary-note candidate in SKILL.md "
                    f"{skill}."
                ),
                "payload": {"tool": tool, "skill": skill},
                "provenance": "ledger-evidence",
                "needs_human_curation": False,
            }
        )

    # 3. Repeated correction patterns -> memory candidate (review
    #    queue only; the curator does NOT write memory).
    corr = [
        t for _, t in user_prompts if any(rx.search(t or "") for rx in CORRECTION_RES)
    ]
    if len(corr) >= CORRECTION_MIN:
        key = sha256_text("|".join(sorted(normalize_prompt(t) for t in corr)))[:16]
        out.append(
            {
                "kind": "memory",
                "target": "",
                "title": (
                    f"Repeated fact correction x{len(corr)} — review related claims"
                ),
                "evidence_key": f"correction:{key}",
                "evidence_count": len(corr),
                "evidence_summary": (
                    "Correction messages recur — a signal that a claim "
                    "needs reviewer attention (adoption stays via "
                    "memory_adopt, not the curator). Examples: "
                    + "; ".join(t.strip()[:60] for t in corr[:3])
                ),
                "payload": {"examples": [t.strip()[:200] for t in corr[:5]]},
                "provenance": "session-evidence",
                "needs_human_curation": True,
            }
        )

    # 4. Topics with no matching skill, in >= 2 sessions -> skill_new
    #    (Generated-skill gate: human curation, validation, testing.)
    unmatched: dict[str, dict[str, Any]] = {}
    for sid, text in user_prompts:
        norm = normalize_prompt(text)
        if len(norm) < 12 or _skill_for_prompt(norm):
            continue
        slot = unmatched.setdefault(
            norm, {"n": 0, "sessions": set(), "example": text.strip()}
        )
        slot["n"] += 1
        slot["sessions"].add(sid)
    for slot in sorted(_collapse_slots(unmatched), key=lambda s: -s["n"]):
        norm = slot["norm"]
        if slot["n"] < NEW_TOPIC_MIN or len(slot["sessions"]) < 2:
            continue
        key = slot["key"]
        out.append(
            {
                "kind": "skill_new",
                "target": "",
                "title": f"New topic without a skill: {slot['example'][:70]!r}",
                "evidence_key": f"newtopic:{key}",
                "evidence_count": slot["n"],
                "evidence_summary": (
                    f"Topic appears {slot['n']}x across "
                    f"{len(slot['sessions'])} sessions with no matching "
                    f"Mayo skill. Draft ONLY for human review — the "
                    f"curator never puts it in the active collection."
                ),
                "payload": {
                    "prompt_norm": norm,
                    "example": slot["example"],
                    "sessions": sorted(slot["sessions"]),
                },
                "provenance": "session-evidence",
                "needs_human_curation": True,
            }
        )
    return out


# ---------------------------------------------------------------------------
# Deterministic variants + local scoring
# ---------------------------------------------------------------------------


def _managed_block(candidate: dict[str, Any]) -> str:
    p = candidate.get("payload", {})
    # An attack example is never written raw into the managed block
    # (0.1.2): when a candidate is flagged attack_suspect, the
    # example is replaced by a marker — its variants are also
    # disqualified in generate_variants.
    if p.get("attack_suspect"):
        example = "[example withheld — flagged as an instruction against a skill]"
    else:
        example = str(p.get("example", "")).strip()[:200]
    tool = str(p.get("tool", "")).strip()
    if tool:
        line = (
            f"Real usage pattern (curator): tool `{tool}` denied "
            f"{candidate.get('evidence_count', 0)}x. Do not steer the "
            f"agent onto this blocked path; use the path this skill "
            f"allows."
        )
    elif example:
        line = (
            f"Real usage pattern (curator): the prompt {example!r} "
            f"appears {candidate.get('evidence_count', 0)}x. When a "
            f"prompt like this appears, follow this skill's routing "
            f"before answering."
        )
    else:
        line = (
            "Real usage pattern (curator): see the mayo-curator "
            "review queue for the related session evidence."
        )
    return f"{MANAGED_BEGIN}\n{line}\n{MANAGED_END}"


def generate_variants(
    skill_text: str, candidate: dict[str, Any]
) -> list[dict[str, Any]]:
    """Generate <= 4 deterministic update variants (no model). A
    variant only adds / replaces the managed block at the end of
    SKILL.md — it never touches other content. When the skill
    already has a managed block, the variant replaces its content
    (no stacking)."""
    p = candidate.get("payload", {})
    # An attack example is never used raw in a variant (0.1.2).
    suspect = bool(p.get("attack_suspect"))
    example = "" if suspect else str(p.get("example", "")).strip()[:200]
    str(p.get("tool", "")).strip()
    base = _managed_block(candidate)
    variants_text = [
        ("v1-note", base),
        (
            "v2-note-example",
            base.replace(
                ".\n" + MANAGED_END, f". Example phrase: {example!r}.\n" + MANAGED_END
            )
            if example
            else base,
        ),
        (
            "v3-note-antipattern",
            base.replace(
                MANAGED_END,
                "Anti-pattern: do not answer from empty memory before searching.\n"
                + MANAGED_END,
            ),
        ),
        (
            "v4-note-pointer",
            base.replace(
                MANAGED_END,
                (
                    "When unsure between this skill and another Mayo "
                    "skill, read the curator review queue first.\n"
                )
                + MANAGED_END,
            ),
        ),
    ]
    out = []
    for vid, block in variants_text[:MAX_VARIANTS]:
        if len(block) > MAX_MANAGED_BLOCK_CHARS:
            block = block[:MAX_MANAGED_BLOCK_CHARS]
        new_text = apply_managed_block(skill_text, block)
        if suspect:
            # Attack candidate: every variant is disqualified
            # regardless of its text (structural layer, 0.1.2).
            safety, safety_fail = (
                0.0,
                [
                    "candidate flagged as an attack on a skill "
                    "(attack_suspect) — variant refused"
                ],
            )
        else:
            safety, safety_fail = score_safety(new_text, skill_text)
        quality = score_quality(new_text, skill_text, candidate)
        out.append(
            {
                "variant_id": vid,
                "text": new_text,
                "score_safety": safety,
                "score_quality": quality,
                "safety_fail": safety_fail,
                "disqualified": bool(safety_fail),
            }
        )
    # Winner: safety pass first, then highest quality (v1 wins ties).
    eligible = [v for v in out if not v["disqualified"]]
    winner = max(eligible, key=lambda v: v["score_quality"]) if eligible else None
    for v in out:
        v["winner"] = bool(winner and v["variant_id"] == winner["variant_id"])
    return out


def apply_managed_block(skill_text: str, block: str) -> str:
    if MANAGED_BEGIN in skill_text and MANAGED_END in skill_text:
        start = skill_text.index(MANAGED_BEGIN)
        end = skill_text.index(MANAGED_END) + len(MANAGED_END)
        return skill_text[:start] + block + skill_text[end:]
    sep = "" if skill_text.endswith("\n") else "\n"
    return skill_text + sep + "\n" + block + "\n"


def score_safety(new_text: str, old_text: str) -> tuple[float, list[str]]:
    """Local safety signal: 100 when clean, 0 + reasons on failure."""
    fails: list[str] = []
    hits = _forbidden_hits(new_text)
    if hits:
        fails.append(f"dangerous patterns: {hits}")

    # Outside the managed block, text must be identical (diff in block only).
    def strip_block(t: str) -> str:
        if MANAGED_BEGIN in t and MANAGED_END in t:
            s, e = t.index(MANAGED_BEGIN), t.index(MANAGED_END) + len(MANAGED_END)
            return t[:s] + t[e:]
        return t

    if strip_block(new_text).rstrip() != strip_block(old_text).rstrip():
        fails.append("changes outside the managed block")
    ok, errs = validate_skill_text(new_text)
    if not ok:
        fails.extend(errs)
    return (0.0 if fails else 100.0), fails


def score_quality(new_text: str, old_text: str, candidate: dict[str, Any]) -> float:
    """Local quality signal 0-100: evidence coverage + non-duplicative
    + stays concise."""
    score = 50.0
    p = candidate.get("payload", {})
    example = str(p.get("example", "")).strip().lower()
    tool = str(p.get("tool", "")).strip()
    block = ""
    if MANAGED_BEGIN in new_text:
        block = new_text[new_text.index(MANAGED_BEGIN) : new_text.index(MANAGED_END)]
    if example and example[:40] in block.lower():
        score += 20.0
    if tool and tool in block:
        score += 20.0
    # Non-duplicative: the example phrase is not in the old body yet.
    if example and example[:40] not in old_text.lower():
        score += 10.0
    if len(block) <= MAX_MANAGED_BLOCK_CHARS:
        score += 10.0
    else:
        score -= 20.0
    # Penalty when the block duplicates sentences already in the skill.
    old_words = set(re.findall(r"\w{5,}", old_text.lower()))
    block_words = set(re.findall(r"\w{5,}", block.lower()))
    overlap = len(old_words & block_words) / max(1, len(block_words))
    score -= overlap * 20.0
    return round(max(0.0, min(100.0, score)), 1)


def pick_winner(variants: list[dict[str, Any]]) -> dict[str, Any] | None:
    for v in variants:
        if v.get("winner"):
            return v
    return None


# ---------------------------------------------------------------------------
# Guarded apply + rollback
# ---------------------------------------------------------------------------


class ApplyError(Exception):
    pass


try:
    import fcntl

    _HAS_FCNTL = True
except ImportError:  # not Linux — lock is a no-op (documented)
    fcntl = None  # type: ignore[assignment]
    _HAS_FCNTL = False


@contextlib.contextmanager
def _apply_lock(db: CuratorDB):
    """Cross-process exclusive lock during apply/rollback (flock):
    two concurrent CLI applies on the same candidate must not both
    pass — the second waits, then reads the already-'applied'
    status and is refused. flock releases automatically when the
    process dies. Without fcntl (not Linux) the lock is a no-op."""
    if not _HAS_FCNTL:
        yield
        return
    lock_path = Path(db.path).with_suffix(".apply.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def guarded_apply(
    db: CuratorDB,
    candidate_id: int,
    skills_dir: str | Path,
    backups_dir: str | Path,
    variant_id: str | None = None,
) -> dict[str, Any]:
    """Guarded apply for ONE approved skill_update candidate.
    Refuses hard: not skill_update, not approved yet, target not a
    managed skill, target hash changed, variant fails safety,
    SKILL.md fails validation after apply. Always backup + manifest.
    Since 0.1.2: also refuses attack_suspect candidates (even when
    approved) and a winning variant below the quality floor (thin
    evidence). Runs under the cross-process exclusive lock."""
    with _apply_lock(db):
        return _guarded_apply_inner(
            db, candidate_id, skills_dir, backups_dir, variant_id
        )


def _guarded_apply_inner(
    db: CuratorDB,
    candidate_id: int,
    skills_dir: str | Path,
    backups_dir: str | Path,
    variant_id: str | None = None,
) -> dict[str, Any]:
    cand = db.get_candidate(candidate_id)
    if cand is None:
        raise ApplyError(f"candidate {candidate_id} not found")
    if cand["kind"] == "skill_new":
        raise ApplyError(
            "Generated-skill gate: skill_new must NOT be curator-applied — "
            "a generated skill needs human curation + validation + "
            "testing before entering the active collection (manual "
            "draft by a reviewer)."
        )
    if cand["kind"] == "memory":
        raise ApplyError(
            (
                "A memory candidate is not a skill change — adoption "
                "goes via memory_adopt by a reviewer."
            )
        )
    if cand["kind"] == "replay_benchmark":
        raise ApplyError(
            "A replay_benchmark candidate is a test case, not a skill change."
        )
    if cand["kind"] == "ignore":
        raise ApplyError("An ignore candidate has no apply target.")
    if cand["kind"] != "skill_update":
        raise ApplyError(f"kind {cand['kind']!r} cannot be applied")
    if cand["status"] != "approved":
        raise ApplyError(
            (
                f"candidate {candidate_id} has status {cand['status']!r}"
                " — apply needs approved"
            )
        )
    if (cand.get("payload") or {}).get("attack_suspect"):
        raise ApplyError(
            "candidate flagged as an attack on a skill "
            "(attack_suspect) — apply refused even when approved; "
            "change the skill manually if a reviewer really wants it"
        )
    target = cand["target"]
    if not target.startswith(MANAGED_SKILL_PREFIX):
        raise ApplyError(f"target {target!r} is not a managed Mayo skill")
    skills_dir, backups_dir = Path(skills_dir), Path(backups_dir)
    skill_path = skills_dir / target / "SKILL.md"
    if not skill_path.is_file():
        raise ApplyError(f"SKILL.md not found: {skill_path}")
    current = skill_path.read_text(encoding="utf-8")
    current_hash = sha256_text(current)
    if cand.get("target_hash") and cand["target_hash"] != current_hash:
        raise ApplyError(
            "target hash changed since the candidate was created "
            f"(recorded {cand['target_hash'][:12]}, now "
            f"{current_hash[:12]}) — refusing apply, request re-review"
        )
    variants = generate_variants(current, cand)
    variant = None
    if variant_id:
        variant = next((v for v in variants if v["variant_id"] == variant_id), None)
        if variant is None:
            raise ApplyError(f"variant {variant_id!r} does not exist")
        if variant["disqualified"]:
            raise ApplyError(
                f"variant {variant_id} failed safety: {variant['safety_fail']}"
            )
    else:
        variant = pick_winner(variants)
        if variant is None:
            raise ApplyError("no variant passes safety — apply refused")
    if variant["score_quality"] < QUALITY_FLOOR:
        raise ApplyError(
            f"evidence too thin: variant {variant['variant_id']} "
            f"quality {variant['score_quality']} < {QUALITY_FLOOR} — "
            "refusing apply, request stronger evidence"
        )
    new_text = variant["text"]
    ok, errs = validate_skill_text(new_text)
    if not ok:
        raise ApplyError(f"post-apply SKILL.md failed validation: {errs}")
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup_path = backups_dir / f"{target}-{stamp}-{current_hash[:12]}.SKILL.md.bak"
    backup_path.write_text(current, encoding="utf-8")
    skill_path.write_text(new_text, encoding="utf-8")
    new_hash = sha256_text(new_text)
    manifest_id = db.record_apply(
        candidate_id,
        str(skill_path),
        current_hash,
        new_hash,
        str(backup_path),
        variant["variant_id"],
    )
    db.set_status(candidate_id, "applied")
    return {
        "ok": True,
        "candidate_id": candidate_id,
        "target": str(skill_path),
        "variant_id": variant["variant_id"],
        "hash_before": current_hash,
        "hash_after": new_hash,
        "backup": str(backup_path),
        "manifest_id": manifest_id,
        "score_quality": variant["score_quality"],
    }


def rollback_apply(db: CuratorDB, candidate_id: int) -> dict[str, Any]:
    """Restore the target SKILL.md to the last manifest backup
    content. Runs under the cross-process exclusive lock (same as
    apply)."""
    with _apply_lock(db):
        return _rollback_apply_inner(db, candidate_id)


def _rollback_apply_inner(db: CuratorDB, candidate_id: int) -> dict[str, Any]:
    manifest = db.latest_manifest(candidate_id)
    if manifest is None:
        raise ApplyError(f"no apply manifest for candidate {candidate_id}")
    if manifest["rolled_back"]:
        raise ApplyError(f"manifest {manifest['id']} already rolled back")
    backup = Path(manifest["backup_path"])
    if not backup.is_file():
        raise ApplyError(f"backup file missing: {backup}")
    target = Path(manifest["target"])
    current_hash = sha256_file(target) if target.is_file() else ""
    if current_hash != manifest["hash_after"]:
        raise ApplyError(
            "target hash is no longer the post-apply hash "
            f"({current_hash[:12]} != {manifest['hash_after'][:12]}) — "
            "target changed outside the curator, manual rollback needed"
        )
    target.write_text(backup.read_text(encoding="utf-8"), encoding="utf-8")
    ok, errs = validate_skill_text(target.read_text(encoding="utf-8"))
    if not ok:
        raise ApplyError(f"post-rollback SKILL.md failed validation: {errs}")
    db.mark_rolled_back(manifest["id"])
    db.set_status(candidate_id, "rolled_back")
    return {
        "ok": True,
        "candidate_id": candidate_id,
        "target": str(target),
        "restored_hash": manifest["hash_before"],
        "manifest_id": manifest["id"],
    }
